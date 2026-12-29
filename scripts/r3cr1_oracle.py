"""Three-Layer Independent Financial & Provenance Oracle (UC4 Phase 5.1-R3C-R1 / R3C-D02).

CRITICAL INDEPENDENCE RULE:
This module MUST NEVER import from `engines`, `agents`, `contracts`, or `mockworld`.
All expectations are derived strictly from Layer A raw inputs using pure stdlib `Decimal`
(`ROUND_HALF_UP`). Every Layer C observed value MUST carry table + resource provenance.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
import hashlib
import json
from typing import Any

from sqlalchemy import Connection, text

CENT = Decimal("0.01")
TENTH = Decimal("0.10")
Q4 = Decimal("0.0001")


def q2(v: Decimal) -> Decimal:
    return v.quantize(CENT, rounding=ROUND_HALF_UP)


def q4(v: Decimal) -> Decimal:
    return v.quantize(Q4, rounding=ROUND_HALF_UP)


def indep_price_point_at_or_below(raw_competitor_price: Decimal) -> Decimal:
    """Pure independent Decimal derivation of the documented 9p-ending price-point rule.

    Computes the largest retail price ending in .x9 that is <= raw_competitor_price (min 0.09).
    Never imports production `engines.competitive`.
    """
    p = ((Decimal(str(raw_competitor_price)) + CENT) / TENTH).to_integral_value(rounding=ROUND_FLOOR) * TENTH - CENT
    return max(p, Decimal("0.09")).quantize(CENT)


@dataclass
class OracleCheck:
    check_id: str
    case_id: str
    expected: str
    observed: str
    passed: bool
    rule: str = ""
    raw_inputs: str = ""
    observed_source: str = ""
    detail: str = ""


@dataclass
class OracleReport:
    case_id: str
    checks: list[OracleCheck] = field(default_factory=list)

    @property
    def all_passed(self) -> bool:
        return len(self.checks) > 0 and all(c.passed for c in self.checks)

    def assert_eq(
        self,
        check_id: str,
        expected: Any,
        observed: Any,
        *,
        rule: str = "",
        raw_inputs: str = "",
        observed_source: str = "",
        detail: str = "",
    ) -> bool:
        ok = str(expected) == str(observed)
        self.checks.append(OracleCheck(
            check_id=check_id, case_id=self.case_id,
            expected=str(expected), observed=str(observed), passed=ok,
            rule=rule, raw_inputs=raw_inputs, observed_source=observed_source, detail=detail,
        ))
        return ok

    def assert_true(
        self,
        check_id: str,
        cond: bool,
        expected: Any,
        observed: Any,
        *,
        rule: str = "",
        raw_inputs: str = "",
        observed_source: str = "",
        detail: str = "",
    ) -> bool:
        self.checks.append(OracleCheck(
            check_id=check_id, case_id=self.case_id,
            expected=str(expected), observed=str(observed), passed=bool(cond),
            rule=rule, raw_inputs=raw_inputs, observed_source=observed_source, detail=detail,
        ))
        return bool(cond)

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "all_passed": self.all_passed,
            "total_checks": len(self.checks),
            "passed_checks": sum(1 for c in self.checks if c.passed),
            "failed_checks": [c.__dict__ for c in self.checks if not c.passed],
            "checks": [c.__dict__ for c in self.checks],
        }


def compute_promo_expected(raw: dict[str, Any]) -> dict[str, Any]:
    reg = Decimal(str(raw["regular_price"]))
    promo = Decimal(str(raw["promo_price"]))
    cost = Decimal(str(raw["unit_cost"]))
    base_u = int(raw["baseline_units"])
    dem_u = int(raw["expected_demand"])
    stk_u = int(raw["available_stock"])
    fixed = Decimal(str(raw["fixed_cost"]))
    f_pu = Decimal(str(raw["funding_per_unit"]))
    f_cap = Decimal(str(raw["funding_cap"])) if raw.get("funding_cap") is not None else None
    f_ver = bool(raw["funding_verified"])

    fulfilled = min(dem_u, max(0, stk_u))
    unmet = max(0, dem_u - fulfilled)
    fund = Decimal("0.00")
    if f_ver and fulfilled > 0:
        fund = f_pu * Decimal(fulfilled)
        if f_cap is not None:
            fund = min(fund, f_cap)
    base_contrib = (reg - cost) * Decimal(base_u)
    revenue = promo * Decimal(fulfilled)
    net = (promo - cost) * Decimal(fulfilled) + fund - fixed
    delta = net - base_contrib
    budget_exp = fixed + (reg - promo) * Decimal(fulfilled)
    be = None
    for q in range(0, 100001):
        qf = Decimal("0.00")
        if f_ver and q > 0:
            qf = f_pu * Decimal(q)
            if f_cap is not None:
                qf = min(qf, f_cap)
        if (promo - cost) * Decimal(q) + qf - fixed >= base_contrib:
            be = q
            break
    return {
        "fulfilled_units": fulfilled,
        "unmet_demand_units": unmet,
        "revenue": str(q2(revenue)),
        "funding_applied": str(q2(fund)),
        "baseline_contribution": str(q2(base_contrib)),
        "net_contribution": str(q2(net)),
        "delta_vs_baseline": str(q2(delta)),
        "budget_exposure": str(q2(budget_exp)),
        "break_even_units": be,
    }


def compute_commodity_expected(raw: dict[str, Any]) -> dict[str, str]:
    factors = {"tonne": Decimal("1000"), "mt": Decimal("1000"), "kg": Decimal("1"), "g": Decimal("0.001")}
    old_gbp_kg = (Decimal(str(raw["old_quote_price"])) * Decimal(str(raw["fx_rate"]))) / factors[raw["old_unit"].lower()]
    new_gbp_kg = (Decimal(str(raw["new_quote_price"])) * Decimal(str(raw["fx_rate"]))) / factors[raw["new_unit"].lower()]
    eff_qty = q4(Decimal(str(raw["material_qty_per_unit"])) / Decimal(str(raw["yield_factor"])))
    protected = min(Decimal("1"), Decimal(str(raw["hedged_fraction"])) + Decimal(str(raw["fixed_price_fraction"])))
    exposed = max(Decimal("0"), min(Decimal("1") - protected, Decimal(str(raw["exposure_fraction"]))))
    raw_saving = q4(eff_qty * exposed * (old_gbp_kg - new_gbp_kg))
    eff_saving = q4(raw_saving * Decimal(str(raw["supplier_pass_through"])))
    proj = max(Decimal("0.0000"), q4(Decimal(str(raw["previous_unit_cost"])) - eff_saving))
    return {
        "old_gbp_kg": str(q4(old_gbp_kg)),
        "new_gbp_kg": str(q4(new_gbp_kg)),
        "raw_saving": str(raw_saving),
        "eff_saving": str(eff_saving),
        "projected_unit_cost": str(proj),
    }


def compute_commercial_expected(
    *,
    current_price: Decimal,
    match_price: Decimal,
    unit_cost: Decimal,
    location_stock: dict[str, int],
    hold_location_demand: dict[str, int],
    match_location_demand: dict[str, int],
    transfer_lines: list[tuple[str, str, int]],
    transfer_unit_cost_low: Decimal = Decimal("0.12"),
    transfer_unit_cost_high: Decimal = Decimal("0.32"),
    halo_per_extra_unit: Decimal = Decimal("0.30"),
    min_gross_margin_pct: Decimal = Decimal("10.0"),
) -> dict[str, Any]:
    def eval_net(price: Decimal, loc_dem: dict[str, int], tx: list[tuple[str, str, int]], hold_c: Decimal, hold_f: int, act: str) -> dict[str, Any]:
        stk = dict(location_stock)
        for src, dst, qty in tx:
            stk[src] = stk.get(src, 0) - qty
            stk[dst] = stk.get(dst, 0) + qty
        fulfilled = sum(min(max(0, stk.get(s, 0)), d) for s, d in loc_dem.items())
        margin_pct = ((price - unit_cost) / price * Decimal("100")) if price > 0 else Decimal("0")
        contrib = q2((price - unit_cost) * Decimal(fulfilled))
        delta_c = q2(contrib - hold_c)
        halo = q2(halo_per_extra_unit * Decimal(max(0, fulfilled - hold_f)))
        tx_qty = sum(q for _, _, q in tx)
        tx_lo = q2(transfer_unit_cost_low * Decimal(tx_qty))
        tx_hi = q2(transfer_unit_cost_high * Decimal(tx_qty))
        net_lo = q2(delta_c + halo - tx_hi)
        net_hi = q2(delta_c + halo - tx_lo)
        admissible = margin_pct >= min_gross_margin_pct
        return {
            "action": act,
            "fulfilled": fulfilled,
            "contrib": str(contrib),
            "delta_c": str(delta_c),
            "halo": str(halo),
            "margin_pct": str(q4(margin_pct)),
            "tx_cost_low": str(tx_lo),
            "tx_cost_high": str(tx_hi),
            "net_low": str(net_lo),
            "net_high": str(net_hi),
            "admissible": admissible,
        }

    hold_ful = sum(min(max(0, location_stock.get(s, 0)), d) for s, d in hold_location_demand.items())
    hold_c = q2((current_price - unit_cost) * Decimal(hold_ful))
    alts = [eval_net(current_price, hold_location_demand, [], hold_c, hold_ful, "HOLD_CURRENT_PRICE")]
    if transfer_lines:
        alts.append(eval_net(current_price, hold_location_demand, transfer_lines, hold_c, hold_ful, "HOLD_WITH_TRANSFER"))
    if match_price != current_price:
        alts.append(eval_net(match_price, match_location_demand, [], hold_c, hold_ful, "MATCH_COMPETITOR"))
        if transfer_lines:
            alts.append(eval_net(match_price, match_location_demand, transfer_lines, hold_c, hold_ful, "MATCH_WITH_TRANSFER"))

    admissible = [a for a in alts if a["admissible"]]
    winner_action = max(admissible, key=lambda a: (Decimal(a["net_low"]), Decimal(a["net_high"]), a["action"]))["action"] if admissible else None
    return {"alternatives": {a["action"]: a for a in alts}, "expected_winner": winner_action}


def indep_audit_chain_verify(conn: Connection) -> dict[str, Any]:
    rows = conn.execute(text(
        "SELECT seq, prev_hash, hash, actor, action, subject, payload, ts FROM audit.log ORDER BY seq ASC"
    )).mappings().all()
    if not rows:
        return {"valid": True, "rows": 0, "broken_at_seq": None}
    expected_prev = "0" * 64
    for r in rows:
        body = json.dumps({
            "prev_hash": r["prev_hash"], "actor": r["actor"], "action": r["action"],
            "subject": r["subject"], "payload": r["payload"],
            "ts": r["ts"].astimezone(UTC).isoformat(),
        }, sort_keys=True, separators=(",", ":"), default=str)
        recomputed = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if r["prev_hash"] != expected_prev or recomputed != r["hash"]:
            return {"valid": False, "rows": len(rows), "broken_at_seq": r["seq"]}
        expected_prev = str(r["hash"])
    return {"valid": True, "rows": len(rows), "broken_at_seq": None}


def diff_layer_a_facts(left: dict[str, Any], right: dict[str, Any], *, ignore_keys: tuple[str, ...] = ("sku", "world_version", "store_id")) -> dict[str, Any]:
    """Programmatically compute changed vs invariant fields between two Layer A DB snapshots."""
    all_keys = sorted((set(left.keys()) | set(right.keys())) - set(ignore_keys))
    changed: dict[str, dict[str, Any]] = {}
    invariant: dict[str, Any] = {}
    for k in all_keys:
        lv, rv = left.get(k), right.get(k)
        if str(lv) != str(rv):
            changed[k] = {"left": lv, "right": rv}
        else:
            invariant[k] = lv
    return {
        "changed_keys": sorted(changed.keys()),
        "changed_count": len(changed),
        "changed": changed,
        "invariant_keys": sorted(invariant.keys()),
        "invariant_count": len(invariant),
        "invariant": invariant,
        "single_variable_isolated": len(changed) == 1,
    }
