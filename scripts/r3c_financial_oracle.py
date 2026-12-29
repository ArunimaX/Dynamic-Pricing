"""Independent Financial & Lineage Oracle for UC4 Phase 5.1-R3C.

CRITICAL INDEPENDENCE RULE:
This module MUST NEVER import from `engines`, `agents`, `contracts`, or `mockworld`.
All expectations are derived strictly from raw PostgreSQL facts and pure stdlib `Decimal`
arithmetic with explicit `ROUND_HALF_UP`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from sqlalchemy import Connection, text

CENT = Decimal("0.01")
Q4 = Decimal("0.0001")

ALL_DEFECT_CLASSES: tuple[str, ...] = (
    "WRONG_COST_FX",
    "WRONG_FULFILLED_QTY",
    "MISSING_HOLD",
    "INFLATED_DEMAND",
    "INVALID_DURATION",
    "FUNDING_EXCEEDS_CAP",
    "MISSING_FIXED_COST",
    "WRONG_SIGN_DELTA",
    "WRONG_SELECTED_ACTION",
    "BROKEN_PROMO_LINEAGE",
    "UNRELATED_UPSTREAM_REC",
    "DUPLICATE_DECISION_EVENT_RECEIPT",
    "STALE_APPROVAL_ACCEPTED",
    "MISSING_AUDIT_RECORD",
    "DELIVERY_WITHOUT_BUSINESS_EFFECT",
)


def q2(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def q4(v: Decimal) -> Decimal:
    return v.quantize(Q4, rounding=ROUND_HALF_UP)


@dataclass
class OracleCheck:
    check_id: str
    case_id: str
    expected: str
    observed: str
    passed: bool
    detail: str = ""


@dataclass
class OracleReport:
    case_id: str
    checks: list[OracleCheck] = field(default_factory=list)
    injected_defect: str | None = None

    @property
    def all_passed(self) -> bool:
        return len(self.checks) > 0 and all(c.passed for c in self.checks)

    def add(self, check_id: str, expected: Any, observed: Any, detail: str = "") -> bool:
        exp_s = str(expected)
        obs_s = str(observed)
        ok = exp_s == obs_s
        self.checks.append(OracleCheck(check_id, self.case_id, exp_s, obs_s, ok, detail))
        return ok

    def add_bool(self, check_id: str, cond: bool, expected: Any, observed: Any, detail: str = "") -> bool:
        self.checks.append(OracleCheck(check_id, self.case_id, str(expected), str(observed), bool(cond), detail))
        return bool(cond)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "injected_defect": self.injected_defect,
            "all_passed": self.all_passed,
            "total_checks": len(self.checks),
            "passed_checks": sum(1 for c in self.checks if c.passed),
            "failed_checks": [c.__dict__ for c in self.checks if not c.passed],
            "checks": [c.__dict__ for c in self.checks],
        }


def indep_break_even(
    *,
    regular_price: Decimal,
    promo_price: Decimal,
    unit_cost: Decimal,
    baseline_units: int,
    funding_per_unit: Decimal,
    funding_cap: Decimal | None,
    funding_verified: bool,
    fixed_cost: Decimal,
) -> int | None:
    """Independent exact integer search for smallest q >= 0 with net(q) >= base_contrib."""
    base_contrib = (regular_price - unit_cost) * Decimal(baseline_units)
    for q in range(0, 100001):
        fund = Decimal("0.00")
        if funding_verified and q > 0:
            fund = funding_per_unit * Decimal(q)
            if funding_cap is not None:
                fund = min(fund, funding_cap)
        net = (promo_price - unit_cost) * Decimal(q) + fund - fixed_cost
        if net >= base_contrib:
            return q
    return None


def indep_commodity_projected_cost(
    *,
    previous_unit_cost: Decimal,
    old_quote_price: Decimal,
    old_unit: str,
    new_quote_price: Decimal,
    new_unit: str,
    fx_rate_to_gbp: Decimal,
    material_qty_per_unit: Decimal,
    yield_factor: Decimal,
    exposure_fraction: Decimal,
    hedged_fraction: Decimal,
    fixed_price_fraction: Decimal,
    supplier_pass_through: Decimal,
) -> dict[str, Decimal]:
    def to_kg_factor(u: str) -> Decimal:
        ul = u.strip().lower()
        if ul in ("tonne", "mt"):
            return Decimal("1000")
        if ul == "kg":
            return Decimal("1")
        if ul == "g":
            return Decimal("0.001")
        raise ValueError(f"unsupported unit: {u}")

    old_gbp_kg = (old_quote_price * fx_rate_to_gbp) / to_kg_factor(old_unit)
    new_gbp_kg = (new_quote_price * fx_rate_to_gbp) / to_kg_factor(new_unit)
    eff_qty = q4(material_qty_per_unit / yield_factor)
    protected = min(Decimal("1"), hedged_fraction + fixed_price_fraction)
    exposed = max(Decimal("0"), min(Decimal("1") - protected, exposure_fraction))
    raw_saving = q4(eff_qty * exposed * (old_gbp_kg - new_gbp_kg))
    eff_saving = q4(raw_saving * supplier_pass_through)
    proj_cost = max(Decimal("0.0000"), q4(previous_unit_cost - eff_saving))
    return {
        "old_gbp_kg": q4(old_gbp_kg),
        "new_gbp_kg": q4(new_gbp_kg),
        "raw_saving": raw_saving,
        "eff_saving": eff_saving,
        "projected_unit_cost": proj_cost,
    }


def indep_audit_chain_verify(conn: Connection) -> tuple[bool, int]:
    """Pure SQL + stdlib SHA-256 recomputation of audit.log hash chain."""
    from datetime import UTC
    import hashlib
    import json

    rows = conn.execute(text("""
        SELECT seq, prev_hash, hash, actor, action, subject, payload, ts
        FROM audit.log
        ORDER BY seq ASC
    """)).mappings().all()
    if not rows:
        return True, 0
    expected_prev = "0" * 64
    for r in rows:
        body = json.dumps(
            {
                "prev_hash": r["prev_hash"],
                "actor": r["actor"],
                "action": r["action"],
                "subject": r["subject"],
                "payload": r["payload"],
                "ts": r["ts"].astimezone(UTC).isoformat(),
            },
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        recomputed = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if r["prev_hash"] != expected_prev or recomputed != r["hash"]:
            return False, len(rows)
        expected_prev = str(r["hash"])
    return True, len(rows)


def apply_defect_to_snapshot(snapshot: dict[str, Any], defect: str) -> dict[str, Any]:
    """Return a shallow-copied snapshot mutated with one exact defect class (for negative controls)."""
    import copy
    s = copy.deepcopy(snapshot)
    if defect == "WRONG_COST_FX":
        s["observed_projected_cost"] = str(Decimal(s["observed_projected_cost"]) + Decimal("0.2500"))
    elif defect == "WRONG_FULFILLED_QTY":
        s["observed_fulfilled_units"] = int(s["observed_fulfilled_units"]) - 10
    elif defect == "MISSING_HOLD":
        s["observed_usable_atp"] = int(s["observed_usable_atp"]) + 15
    elif defect == "INFLATED_DEMAND":
        s["observed_expected_demand"] = int(s["observed_expected_demand"]) + 25
    elif defect == "INVALID_DURATION":
        s["observed_window_days"] = 0
    elif defect == "FUNDING_EXCEEDS_CAP":
        s["observed_funding_applied"] = str(Decimal(s["expected_funding_cap"]) + Decimal("5.00"))
    elif defect == "MISSING_FIXED_COST":
        s["observed_fixed_cost"] = "0.00"
    elif defect == "WRONG_SIGN_DELTA":
        s["observed_delta"] = str(-Decimal(s["observed_delta"]))
    elif defect == "WRONG_SELECTED_ACTION":
        s["observed_action"] = "HOLD_CURRENT_PRICE" if s["observed_action"] != "HOLD_CURRENT_PRICE" else "MATCH_COMPETITOR"
    elif defect == "BROKEN_PROMO_LINEAGE":
        s["observed_promotion_ref_id"] = "00000000-0000-0000-0000-00000000dead"
    elif defect == "UNRELATED_UPSTREAM_REC":
        s["observed_upstream_sku"] = "UNRELATED-SKU-999"
    elif defect == "DUPLICATE_DECISION_EVENT_RECEIPT":
        s["observed_receipt_count"] = int(s["observed_receipt_count"]) + 1
    elif defect == "STALE_APPROVAL_ACCEPTED":
        s["observed_stale_approval_rejected"] = False
    elif defect == "MISSING_AUDIT_RECORD":
        s["observed_audit_valid"] = False
    elif defect == "DELIVERY_WITHOUT_BUSINESS_EFFECT":
        s["observed_downstream_effect_count"] = 0
    else:
        raise ValueError(f"Unknown defect class: {defect}")
    return s


def verify_snapshot_invariants(snapshot: dict[str, Any], *, injected_defect: str | None = None) -> OracleReport:
    """Validate all oracle checks on a structured case snapshot (used by both clean run & negative controls)."""
    rep = OracleReport(case_id=snapshot.get("case_id", "ALL"), injected_defect=injected_defect)
    s = apply_defect_to_snapshot(snapshot, injected_defect) if injected_defect else snapshot

    rep.add("COST_FX_PROJECTION", q4(Decimal(s["expected_projected_cost"])), q4(Decimal(s["observed_projected_cost"])))
    rep.add("FULFILLED_QTY", int(s["expected_fulfilled_units"]), int(s["observed_fulfilled_units"]))
    rep.add("USABLE_ATP_WITH_HOLDS", int(s["expected_usable_atp"]), int(s["observed_usable_atp"]))
    rep.add("DEMAND_UNITS", int(s["expected_demand"]), int(s["observed_expected_demand"]))
    rep.add_bool("WINDOW_DURATION_VALID", int(s["observed_window_days"]) > 0 and int(s["observed_window_days"]) == int(s["expected_window_days"]), f">{0} & =={s['expected_window_days']}", s["observed_window_days"])
    rep.add_bool("FUNDING_WITHIN_CAP", Decimal(s["observed_funding_applied"]) <= Decimal(s["expected_funding_cap"]) and q2(Decimal(s["observed_funding_applied"])) == q2(Decimal(s["expected_funding_applied"])), f"<={s['expected_funding_cap']} & =={s['expected_funding_applied']}", s["observed_funding_applied"])
    rep.add("FIXED_COST", q2(Decimal(s["expected_fixed_cost"])), q2(Decimal(s["observed_fixed_cost"])))
    rep.add("DELTA_SIGN_AND_VALUE", q2(Decimal(s["expected_delta"])), q2(Decimal(s["observed_delta"])))
    rep.add("SELECTED_ACTION", s["expected_action"], s["observed_action"])
    rep.add("PROMO_LINEAGE_REF", s["expected_promotion_ref_id"], s["observed_promotion_ref_id"])
    rep.add("UPSTREAM_SKU_MATCH", s["expected_sku"], s["observed_upstream_sku"])
    rep.add("RECEIPT_COUNT_EXACT", int(s["expected_receipt_count"]), int(s["observed_receipt_count"]))
    rep.add_bool("STALE_APPROVAL_REJECTED", bool(s["observed_stale_approval_rejected"]), True, s["observed_stale_approval_rejected"])
    rep.add_bool("AUDIT_CHAIN_VALID", bool(s["observed_audit_valid"]), True, s["observed_audit_valid"])
    rep.add_bool("DELIVERY_HAS_BUSINESS_EFFECT", int(s["observed_downstream_effect_count"]) == 1, 1, s["observed_downstream_effect_count"])
    return rep
