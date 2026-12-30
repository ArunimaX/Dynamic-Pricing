"""All database access for the API. Plain SQL so every query is visible.

Phase 1E-A1 guarantees in `decide()`:
- Single transaction with consistent lock ordering (per-SKU advisory lock -> rec row FOR UPDATE).
- Authorization runs FIRST after locking/finding the recommendation, BEFORE expiry mutation,
  status/clock/checksum checks, or audit writes (unauthorized reviewer cannot expire another category).
- Single business timestamp read inside the transaction; missing clock -> 503 (never wall time).
- Exact expiry precedence: expired PENDING item commits EXPIRED + single audit row -> 409
  even when shown_checksum is omitted.
- Fresh PENDING item requires valid shown_checksum (missing -> 422, mismatch -> 409).
- Material price changes NEVER bypass incomplete/legacy checks and NEVER silently fall back
  to historical proposal values when live DB inputs are missing.
- Live competitor evidence, pack size, persistence streak, winning competitor, sales coverage,
  unit cost, own price, market date, policy snapshot, and invalidation/conflict state are ALL
  revalidated transactionally at approval time with explicit machine-readable `reason_codes`.
"""
import hashlib
from collections import Counter
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from agents.competitive import data as comp_data
from engines import competitive as eng
from infra import audit, clock
from policy import load_policy_snapshot

REC_COLUMNS = """r.id, r.cycle_id, r.agent, r.action_type, r.scope_key, r.scope, r.proposal, r.evidence,
                 r.constraints_checked, r.confidence, r.narrative, r.narrative_source, r.model_versions,
                 r.data_snapshot_id, r.as_of_date, r.schema_version, r.status, r.created_at, r.expires_at,
                 r.policy_sha256, r.data_fingerprint, r.cycle_data_fingerprint,
                 r.recommendation_evidence_fingerprint, r.content_checksum,
                 r.invalidated_at, r.invalidation_reason"""

_DISPLAY_ONLY_KEYS = frozenset({
    "status",
    "decision",
    "shown_checksum",
    "is_expired",
    "business_now",
    "approvable",
    "blocked_reason",
    "reason_codes",
    "revision_conflict",
    "stale_reasons",
    "legacy_unchecked",
    "requires_risk_ack",
    "policy_current_sha256",
    "execution_status",
    "invalidated_at",
    "invalidation_reason",
})


_REGEN_REASON_CODES = frozenset({
    "INVALIDATED_BY_AGENT",
    "REVISION_CONFLICT_OPEN",
    "STALE_POLICY",
    "STALE_OWN_PRICE",
    "STALE_UNIT_COST",
    "STALE_MARKET_DATE",
    "STALE_COMPETITOR_OR_SALES_EVIDENCE",
    "MISSING_LIVE_COMPETITOR_EVIDENCE",
    "INCOMPLETE_LIVE_SALES_COVERAGE",
    "EVIDENCE_NO_LONGER_QUALIFIES",
    "COMPETITOR_WINNER_CHANGED",
    "EVIDENCE_QUARANTINED",
    "MISSING_EVIDENCE_FINGERPRINT",
    "MISSING_LIVE_OWN_PRICE",
    "MISSING_LIVE_UNIT_COST",
    "MISSING_LIVE_PRODUCT_METADATA",
})


def _parse_dec(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        d = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


class NotFound(Exception):
    pass


class Conflict(Exception):
    def __init__(self, message: str, *, reason_codes: list[str] | None = None,
                 requires_regeneration: bool | None = None):
        super().__init__(message)
        self.reason_codes = reason_codes or []
        if requires_regeneration is None:
            self.requires_regeneration = any(c in _REGEN_REASON_CODES for c in self.reason_codes)
        else:
            self.requires_regeneration = requires_regeneration


class ChecksumRequired(Exception):
    def __init__(self, message: str, *, reason_codes: list[str] | None = None):
        super().__init__(message)
        self.reason_codes = reason_codes or ["CHECKSUM_REQUIRED"]


class RiskAckRequired(Exception):
    def __init__(self, message: str, *, reason_codes: list[str] | None = None):
        super().__init__(message)
        self.reason_codes = reason_codes or ["RISK_ACK_REQUIRED"]


class ClockUnavailable(Exception):
    def __init__(self, message: str, *, reason_codes: list[str] | None = None):
        super().__init__(message)
        self.reason_codes = reason_codes or ["MISSING_BUSINESS_CLOCK"]


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in row.items():
        if isinstance(v, UUID):
            v = str(v)
        elif hasattr(v, "isoformat"):
            v = v.isoformat()
        elif isinstance(v, Decimal):
            v = str(v)
        out[k] = v
    return out


def checksum(detail: dict[str, Any]) -> str:
    """sha256 of immutable recommendation content and its impacts.
    Mutable/display fields are excluded so display refreshes never trigger false mismatches."""
    shown = {k: v for k, v in detail.items() if k not in _DISPLAY_ONLY_KEYS}
    return hashlib.sha256(audit.canonical(shown).encode("utf-8")).hexdigest()


def _lock_sku(conn: Connection, sku: str) -> None:
    conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                 {"k": f"national_price_sku:{sku}"})


def _open_revision_conflict(conn: Connection, rec_id: UUID) -> dict[str, Any] | None:
    row = conn.execute(text("""
        SELECT id, existing_recommendation_id, existing_status, conflict_reason,
               existing_fingerprint, incoming_fingerprint, detected_at, status
        FROM recs.revision_conflict
        WHERE existing_recommendation_id = :id AND status = 'OPEN'
        ORDER BY detected_at DESC
        LIMIT 1"""), {"id": rec_id}).mappings().first()
    return _jsonable(dict(row)) if row else None


def _policy_assumptions(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "kvi_halo_margin_per_extra_unit_gbp": str(p["kvi_halo_margin_per_extra_unit_gbp"]),
        "kvi_elasticity_multiplier": str(p["kvi_elasticity_multiplier"]),
        "hold_weekly_erosion_pct": str(p["hold_weekly_erosion_pct"]),
    }


def _evaluate_live_winning_competitor(
    live_ev: dict[str, Any], as_of: date, policy_data: dict[str, Any]
) -> tuple[str | None, str | None]:
    prod = live_ev.get("product")
    if prod is None:
        return None, "MISSING_LIVE_PRODUCT_METADATA"
    threshold = Decimal(str(policy_data["gap_threshold_pct"]))
    lookback_days = int(policy_data["lookback_days"])
    min_days = int(policy_data["persistence_min_days"])
    best: dict[str, Any] | None = None
    for comp_id, rows in sorted(live_ev["competitor_series"].items()):
        try:
            al = eng.align_dated_observations(
                own_rows=live_ev["our_price_series"],
                comp_rows=rows,
                as_of=as_of,
                lookback_days=lookback_days,
                threshold_pct=threshold,
                our_unit=prod["unit"],
                our_pack=prod["pack_size"],
            )
        except ValueError:
            return None, "EVIDENCE_QUARANTINED"
        if al.quarantine_reason is not None:
            continue
        if al.trailing_run < min_days:
            continue
        cand = {
            "competitor_id": comp_id,
            "gap_exact_num": al.current_gap_exact_num,
            "gap_exact_den": al.current_gap_exact_den,
            "persist_days": al.trailing_run,
        }
        if best is None or eng.compare_competitor_candidates(cand, best):
            best = cand
    if best is None:
        return None, "EVIDENCE_NO_LONGER_QUALIFIES"
    return str(best["competitor_id"]), None


def evaluate_approvability(
    conn: Connection,
    detail: dict[str, Any],
    now: datetime | None,
    *,
    include_overlap: bool = False,
) -> dict[str, Any]:
    """Server-side guard checking completeness, constraints, invalidation, conflicts,
    live competitor/sales/price/cost/product freshness, policy snapshot, and overlap."""
    raw_proposal = detail.get("proposal")
    proposal = raw_proposal if isinstance(raw_proposal, dict) else {}
    raw_scope = detail.get("scope")
    scope = raw_scope if isinstance(raw_scope, dict) else {}
    raw_sku = scope.get("sku")
    sku = raw_sku.strip() if isinstance(raw_sku, str) else ""
    raw_comp_id = scope.get("competitor_id")
    comp_id = raw_comp_id.strip() if isinstance(raw_comp_id, str) else ""
    raw_cat = scope.get("category")
    scope_category = raw_cat.strip() if isinstance(raw_cat, str) else ""
    scope_key = str(detail.get("scope_key") or "").strip()
    rec_id = UUID(str(detail["id"]))
    rec_opt = proposal.get("recommended_option")
    raw_options = proposal.get("options")
    raw_checks = detail.get("constraints_checked")
    raw_evidence = detail.get("evidence")
    raw_model_versions = detail.get("model_versions")
    as_of_raw = detail.get("as_of_date")
    as_of = None
    if as_of_raw:
        try:
            as_of = date.fromisoformat(str(as_of_raw))
        except ValueError:
            as_of = None

    reason_codes: list[str] = []
    stale_reasons: list[str] = []
    blocked_reasons: list[str] = []
    legacy_unchecked = False

    def _add(code: str, msg: str, *, stale: bool = False) -> None:
        if code not in reason_codes:
            reason_codes.append(code)
        (stale_reasons if stale else blocked_reasons).append(msg)

    # 0. Strict JSONB container validation (fail closed instead of crashing with AttributeError)
    if raw_options is None:
        options: list[dict[str, Any]] = []
    elif isinstance(raw_options, list) and all(isinstance(o, dict) for o in raw_options):
        options = raw_options
    else:
        _add("MALFORMED_OPTIONS", "proposal.options must be a list of option objects")
        options = [o for o in raw_options if isinstance(o, dict)] if isinstance(raw_options, list) else []

    if raw_checks is None:
        checks: list[dict[str, Any]] = []
    elif isinstance(raw_checks, list) and all(isinstance(c, dict) for c in raw_checks):
        checks = raw_checks
    else:
        _add("MALFORMED_CONSTRAINT_CHECKS", "constraints_checked must be a list of constraint objects")
        checks = [c for c in raw_checks if isinstance(c, dict)] if isinstance(raw_checks, list) else []

    if raw_evidence is None:
        evidence: list[dict[str, Any]] = []
    elif isinstance(raw_evidence, list) and all(isinstance(e, dict) for e in raw_evidence):
        evidence = raw_evidence
    else:
        _add("MALFORMED_EVIDENCE", "evidence must be a list of evidence objects")
        evidence = [e for e in raw_evidence if isinstance(e, dict)] if isinstance(raw_evidence, list) else []

    if raw_model_versions is not None and (
        not isinstance(raw_model_versions, list)
        or not all(isinstance(m, str) and m.strip() for m in raw_model_versions)
    ):
        _add("MALFORMED_MODEL_VERSIONS", "model_versions must be a list of non-empty strings")

    # 1. Agent-recorded durable stale-evidence invalidation
    if detail.get("invalidated_at") or detail.get("invalidation_reason"):
        _add(
            "INVALIDATED_BY_AGENT",
            f"recommendation invalidated: {detail.get('invalidation_reason') or 'stale evidence'}",
            stale=True,
        )

    # 2. Open revision conflict
    conflict = _open_revision_conflict(conn, rec_id)
    if conflict is not None:
        _add("REVISION_CONFLICT_OPEN", f"revision conflict open: {conflict['conflict_reason']}", stale=True)

    # 3. Explicit infeasible/blocked marker
    if proposal.get("has_feasible_option") is False or proposal.get("blocked") is True:
        _add(
            "NO_FEASIBLE_OPTION",
            proposal.get("blocked_reason") or "no permitted options pass hard policy constraints",
        )

    # 4. Determine whether this is a material price change vs legacy no-action HOLD
    curr_p_raw = proposal.get("current_price")
    new_p_raw = proposal.get("new_price")
    unit_cost_raw = proposal.get("unit_cost")
    curr_p_dec = _parse_dec(curr_p_raw)
    new_p_dec = _parse_dec(new_p_raw)
    unit_cost_dec = _parse_dec(unit_cost_raw)
    price_differs = curr_p_dec is not None and new_p_dec is not None and curr_p_dec != new_p_dec
    is_material_price_change = bool(
        (rec_opt is not None and rec_opt != "HOLD")
        or price_differs
        or (detail.get("action_type") == "PRICE_CHANGE")
    )
    is_structured_rec = bool(
        options
        or unit_cost_raw is not None
        or proposal.get("proposal_schema_version") is not None
    )
    requires_strict_validation = is_material_price_change or is_structured_rec

    # 4b. Required scope & identity validation for material / structured recommendations (P1!)
    if requires_strict_validation:
        if not sku:
            _add("MISSING_OR_INVALID_SKU", "recommendation missing valid non-empty SKU", stale=True)
        if not comp_id:
            _add("MISSING_OR_INVALID_COMPETITOR_ID", "recommendation missing valid competitor_id", stale=True)
        if not scope_category:
            _add("MISSING_OR_INVALID_CATEGORY", "recommendation missing valid category", stale=True)
        if sku and comp_id:
            expected_prefix = f"sku={sku}|competitor={comp_id}"
            if scope_key != expected_prefix and not scope_key.startswith(f"{expected_prefix}|"):
                _add(
                    "INCONSISTENT_SCOPE_KEY",
                    f"scope_key {scope_key!r} does not match scope sku={sku!r}, competitor={comp_id!r}",
                    stale=True,
                )
        if as_of is None:
            _add("INVALID_AS_OF_DATE", f"invalid or missing as_of_date {as_of_raw!r}", stale=True)
        if curr_p_raw is not None and (curr_p_dec is None or curr_p_dec <= 0):
            _add("INVALID_PRICE_VALUE", f"invalid current_price {curr_p_raw!r}")
        if new_p_raw is not None and (new_p_dec is None or new_p_dec <= 0):
            _add("INVALID_PRICE_VALUE", f"invalid new_price {new_p_raw!r}")
        if unit_cost_raw is not None and (unit_cost_dec is None or unit_cost_dec < 0):
            _add("INVALID_PRICE_VALUE", f"invalid unit_cost {unit_cost_raw!r}")

    # 5. Consistency & completeness of options, prices, evidence, and policy
    if is_material_price_change:
        if not options:
            _add("INCOMPLETE_PRICE_CHANGE_PROPOSAL", "material price-change proposal missing options list")
        if curr_p_dec is None or new_p_dec is None:
            _add("INCOMPLETE_PRICE_CHANGE_PROPOSAL", "material price-change proposal missing valid current_price or new_price")
        if unit_cost_dec is None:
            _add("INCOMPLETE_PRICE_CHANGE_PROPOSAL", "material price-change proposal missing valid unit_cost")
        if not evidence:
            _add("INCOMPLETE_PRICE_CHANGE_PROPOSAL", "material price-change proposal missing source evidence")
        if not (detail.get("policy_sha256") or proposal.get("policy_sha256")):
            _add("INCOMPLETE_PRICE_CHANGE_PROPOSAL", "material price-change proposal missing policy_sha256")

    if options:
        matches = [o for o in options if o.get("name") == rec_opt]
        if not matches:
            _add("INCONSISTENT_PROPOSAL", f"inconsistent proposal: recommended_option {rec_opt!r} not in options")
        elif len(matches) > 1:
            _add("INCONSISTENT_PROPOSAL", f"inconsistent proposal: duplicate option {rec_opt!r}")
        else:
            sel = matches[0]
            if sel.get("passes_guardrails") is False:
                _add("CONSTRAINT_CHECK_FAILED", f"selected option {rec_opt!r} failed guardrails")
            opt_p_raw = sel.get("new_price")
            opt_p_dec = _parse_dec(opt_p_raw)
            if opt_p_raw is not None and (opt_p_dec is None or opt_p_dec <= 0):
                _add("INVALID_PRICE_VALUE", f"invalid selected option new_price {opt_p_raw!r}")
            elif new_p_dec is not None and opt_p_dec is not None and opt_p_dec != new_p_dec:
                _add(
                    "INCONSISTENT_PROPOSAL",
                    f"inconsistent proposal: new_price {new_p_raw} != option price {opt_p_raw}",
                )

    # 6. Constraint checks for SELECTED option (detect failed, missing, duplicated, contradictory)
    selected_checks = [c for c in checks if str(c.get("rule_id", "")).startswith(f"{rec_opt}:")]
    rule_results: dict[str, list[bool]] = {}
    for c in selected_checks:
        rid_str = str(c.get("rule_id", ""))
        rule_key = rid_str.split(":", 1)[1] if ":" in rid_str else rid_str
        rule_results.setdefault(rule_key, []).append(c.get("passed") is True)
        if c.get("passed") is not True:
            _add("CONSTRAINT_CHECK_FAILED", f"{rid_str} failed ({c.get('detail')})")

    for rule_key, vals in sorted(rule_results.items()):
        if len(vals) > 1:
            if len(set(vals)) > 1:
                _add("CONTRADICTORY_CONSTRAINT_CHECKS", f"contradictory constraint checks for {rec_opt}:{rule_key}")
            else:
                _add("DUPLICATE_CONSTRAINT_CHECKS", f"duplicate constraint checks for {rec_opt}:{rule_key}")

    if requires_strict_validation:
        missing_rules = sorted(eng.REQUIRED_RULES - set(rule_results.keys()))
        if missing_rules:
            _add("INCOMPLETE_CONSTRAINT_CHECKS", f"incomplete constraint checks for {rec_opt!r}: missing {missing_rules}")
    elif not checks:
        legacy_unchecked = True

    # 7. Policy snapshot freshness
    current_snap = load_policy_snapshot("competitive")
    rec_policy_sha = detail.get("policy_sha256") or proposal.get("policy_sha256")
    if rec_policy_sha and rec_policy_sha != current_snap.sha256:
        _add(
            "STALE_POLICY",
            f"policy changed since recommendation was generated (rec={rec_policy_sha[:12]}, current={current_snap.sha256[:12]})",
            stale=True,
        )

    # 8. Required live DB inputs — NO silent fallback to historical proposal values for structured/material recs
    rec_ev_fp = detail.get("recommendation_evidence_fingerprint") or proposal.get("recommendation_evidence_fingerprint")
    if is_material_price_change and not rec_ev_fp:
        _add(
            "MISSING_EVIDENCE_FINGERPRINT",
            "material price-change recommendation missing recommendation_evidence_fingerprint; regenerate before approval",
            stale=True,
        )
    if now is None:
        _add("MISSING_BUSINESS_CLOCK", "business clock unavailable; no price data exists", stale=True)
    elif as_of is not None and as_of > now.date() and requires_strict_validation:
        _add(
            "FUTURE_AS_OF_DATE",
            f"recommendation as_of_date {as_of.isoformat()} is after business clock date {now.date().isoformat()}",
            stale=True,
        )
    elif sku:
        # 8a. Market date freshness (newer business date supersedes older pending recommendation)
        if as_of is not None and as_of < now.date() and (rec_ev_fp or is_material_price_change):
            _add(
                "STALE_MARKET_DATE",
                f"newer market date {now.date().isoformat()} supersedes recommendation as_of {as_of.isoformat()}",
                stale=True,
            )

        live_prod = conn.execute(text("""
            SELECT sku, name, category, pack_size, unit, cost, is_kvi
            FROM core.product WHERE sku = :sku"""), {"sku": sku}).mappings().first()

        live_price_row = conn.execute(text("""
            SELECT price, price_date FROM facts.our_price
            WHERE sku = :sku AND price_date <= :d
            ORDER BY price_date DESC LIMIT 1"""), {"sku": sku, "d": now.date()}).mappings().first()

        if requires_strict_validation:
            if live_prod is None:
                _add("MISSING_LIVE_PRODUCT_METADATA", f"missing live core.product row for {sku}", stale=True)
            elif scope_category and str(live_prod["category"]) != scope_category:
                _add(
                    "INCONSISTENT_PRODUCT_CATEGORY",
                    f"scope category {scope_category!r} != live product category {live_prod['category']!r}",
                    stale=True,
                )
            if live_price_row is None:
                _add("MISSING_LIVE_OWN_PRICE", f"missing live facts.our_price row for {sku}", stale=True)
            if live_prod is not None and live_prod["cost"] is None:
                _add("MISSING_LIVE_UNIT_COST", f"missing live unit cost for {sku}", stale=True)

        if live_price_row is not None and curr_p_dec is not None:
            if Decimal(str(live_price_row["price"])) != curr_p_dec:
                _add(
                    "STALE_OWN_PRICE",
                    f"current shelf price changed since proposal (proposal={curr_p_raw}, live={live_price_row['price']})",
                    stale=True,
                )

        if live_prod is not None and unit_cost_dec is not None:
            if Decimal(str(live_prod["cost"])) != unit_cost_dec:
                _add(
                    "STALE_UNIT_COST",
                    f"unit cost changed since proposal (proposal={unit_cost_raw}, live={live_prod['cost']})",
                    stale=True,
                )

        # Live exact hard constraint check using LIVE values ONLY (never historical fallback when required)
        if live_price_row is not None and live_prod is not None and new_p_dec is not None and new_p_dec > 0:
            live_checks = eng.check_exact_price_constraints(
                current_price=Decimal(str(live_price_row["price"])),
                proposed_price=new_p_dec,
                cost=Decimal(str(live_prod["cost"])),
                margin_floor_pct=Decimal(str(current_snap.data["margin_floor_pct"])),
                max_price_step_pct=Decimal(str(current_snap.data["max_price_step_pct"])),
            )
            for r in live_checks:
                if not r.passed:
                    _add("LIVE_CONSTRAINT_FAILED", f"live policy check failed: {r.rule_id} ({r.detail})")

        # 8b. Live scoped competitor + sales evidence revalidation (P0!)
        if as_of is not None and (rec_ev_fp or is_material_price_change):
            lookback_days = int(proposal.get("lookback_days") or current_snap.data["lookback_days"])
            sales_window_days = int(proposal.get("sales_window_days") or current_snap.data["sales_window_days"])
            live_ev = comp_data.gather_sku_evidence(conn, sku, as_of, lookback_days, sales_window_days)

            comp_rows = live_ev["competitor_series"].get(comp_id, []) if comp_id else []
            has_comp_as_of = any(r["price_date"] == as_of for r in comp_rows)
            if not has_comp_as_of:
                _add(
                    "MISSING_LIVE_COMPETITOR_EVIDENCE",
                    f"missing live competitor_price for {sku}/{comp_id} on {as_of.isoformat()}",
                    stale=True,
                )
            if not live_ev["sales_coverage"]["complete"]:
                _add(
                    "INCOMPLETE_LIVE_SALES_COVERAGE",
                    f"incomplete live sales coverage for {sku}: "
                    f"{live_ev['sales_coverage']['row_count']}/{live_ev['sales_coverage']['expected_rows']}",
                    stale=True,
                )
            if rec_ev_fp and live_ev["product"] is not None:
                live_ev_fp = comp_data.compute_recommendation_evidence_fingerprint(
                    product=live_ev["product"],
                    our_price_series=live_ev["our_price_series"],
                    competitor_series=live_ev["competitor_series"],
                    sales_rows=live_ev["sales_rows"],
                    sales_coverage=live_ev["sales_coverage"],
                    store_count=live_ev["store_count"],
                    window=live_ev["window"],
                    sales_window=live_ev["sales_window"],
                    policy_sha256=current_snap.sha256,
                    engine_version=eng.MODEL_VERSION,
                    seed=current_snap.data["monte_carlo"]["seed"],
                    assumptions=_policy_assumptions(current_snap.as_mutable_dict()),
                )
                if live_ev_fp != rec_ev_fp:
                    _add(
                        "STALE_COMPETITOR_OR_SALES_EVIDENCE",
                        f"live scoped evidence changed for {sku} (rec={rec_ev_fp[:12]}, live={live_ev_fp[:12]})",
                        stale=True,
                    )
            if has_comp_as_of and live_ev["sales_coverage"]["complete"] and live_ev["product"] is not None:
                live_winner, win_err = _evaluate_live_winning_competitor(live_ev, as_of, current_snap.as_mutable_dict())
                if win_err is not None:
                    _add(win_err, f"live competitive evidence check failed for {sku}: {win_err}", stale=True)
                elif comp_id and live_winner != comp_id:
                    _add(
                        "COMPETITOR_WINNER_CHANGED",
                        f"winning competitor for {sku} changed from {comp_id} to {live_winner}",
                        stale=True,
                    )

    # 9. Overlapping national price change approval on same SKU (different competitors included)
    if include_overlap and sku and now is not None and rec_opt != "HOLD":
        overlap = conn.execute(text("""
            SELECT id, scope_key, proposal->>'new_price' AS new_price, expires_at
            FROM recs.recommendation
            WHERE scope->>'sku' = :sku
              AND id != :id
              AND status = 'APPROVED'
              AND proposal->>'recommended_option' != 'HOLD'
              AND expires_at > :now
            ORDER BY created_at DESC
            LIMIT 1"""), {"sku": sku, "id": rec_id, "now": now}).mappings().first()
        if overlap is not None:
            _add(
                "OVERLAPPING_NATIONAL_PRICE_APPROVAL",
                f"overlapping national price change already approved for {sku} ({overlap['scope_key']} at {overlap['new_price']})",
                stale=True,
            )

    all_reasons = blocked_reasons + stale_reasons
    return {
        "approvable": not all_reasons,
        "blocked_reason": "; ".join(all_reasons) if all_reasons else None,
        "reason_codes": reason_codes,
        "revision_conflict": conflict,
        "stale_reasons": stale_reasons,
        "legacy_unchecked": legacy_unchecked,
        "requires_risk_ack": bool(proposal.get("depends_on_unvalidated_assumption")),
        "policy_current_sha256": current_snap.sha256,
    }


# ------------------------------------------------------------------ reads
def readiness(engine: Engine) -> dict[str, str]:
    """Minimal operational readiness check without disclosing business data."""
    with engine.connect() as conn:
        conn.execute(text("SELECT 1")).scalar_one()
    return {"status": "ok", "database": "ok"}


def products(engine: Engine) -> list[dict[str, Any]]:
    sql = text("""
        SELECT p.sku, p.name, p.category, p.brand_tier, p.pack_size, p.unit, p.cost, p.is_kvi,
               op.price AS current_price, op.price_date, p.source
        FROM core.product p
        LEFT JOIN LATERAL (SELECT price, price_date FROM facts.our_price o
                           WHERE o.sku = p.sku ORDER BY price_date DESC LIMIT 1) op ON true
        ORDER BY p.category, p.sku""")
    with engine.connect() as conn:
        return [_jsonable(dict(r)) for r in conn.execute(sql).mappings()]


def list_recommendations(engine: Engine, status: str | None) -> list[dict[str, Any]]:
    # Static WHERE toggle only; :status value bound.
    sql = f"""
        SELECT r.id, r.agent, r.action_type, r.scope_key, r.scope, r.status, r.confidence,
               r.narrative_source, r.as_of_date, r.created_at, r.expires_at,
               r.invalidated_at, r.invalidation_reason,
               r.proposal->>'recommended_option' AS recommended_option,
               r.proposal->>'current_price' AS current_price,
               r.proposal->>'new_price' AS new_price,
               r.proposal->>'competitor_price' AS competitor_price,
               r.proposal->>'gap_pct' AS gap_pct,
               r.proposal->>'gap_direction' AS gap_direction,
               (r.proposal->>'persistent_days')::int AS persistent_days,
               COALESCE((r.proposal->>'depends_on_unvalidated_assumption')::boolean, false)
                   AS depends_on_unvalidated_assumption,
               COALESCE((r.proposal->>'has_feasible_option')::boolean, true)
                   AS has_feasible_option,
               (r.invalidated_at IS NOT NULL OR EXISTS (
                   SELECT 1 FROM recs.revision_conflict rc
                   WHERE rc.existing_recommendation_id = r.id AND rc.status = 'OPEN'))
                   AS has_revision_conflict,
               i.p10 AS margin_p10, i.p50 AS margin_p50, i.p90 AS margin_p90, i.kind AS margin_kind
        FROM recs.recommendation r
        LEFT JOIN recs.impact i ON i.recommendation_id = r.id AND i.metric = 'gross_margin'
                               AND i.option_name = r.proposal->>'recommended_option'
        {"WHERE r.status = :status" if status else ""}
        ORDER BY (r.status = 'PENDING') DESC, r.confidence DESC, r.scope_key ASC, r.created_at DESC"""  # nosec B608
    with engine.connect() as conn:
        now = clock.business_now(conn)
        rows = conn.execute(text(sql), {"status": status} if status else {}).mappings()
        out = []
        for r in rows:
            d = _jsonable(dict(r))
            d["is_expired"] = clock.is_expired(r["status"], r["expires_at"], now)
            out.append(d)
        return out


def _detail(conn: Connection, rec_id: UUID, *, lock: bool = False,
            now: datetime | None = None, evaluate: bool = True) -> dict[str, Any]:
    # REC_COLUMNS is an internal constant and lock toggles static 'FOR UPDATE'; :id is bound.
    row = conn.execute(text(f"SELECT {REC_COLUMNS} FROM recs.recommendation r WHERE r.id = :id"  # nosec B608
                            + (" FOR UPDATE" if lock else "")), {"id": rec_id}).mappings().first()
    if row is None:
        raise NotFound(str(rec_id))
    if now is None:
        now = clock.business_now(conn)
    detail = _jsonable(dict(row))
    detail["impacts"] = [_jsonable(dict(i)) for i in conn.execute(text("""
        SELECT option_name, metric, kind, p10, p50, p90, unit, method, model_version, as_of
        FROM recs.impact WHERE recommendation_id = :id
        ORDER BY option_name, metric"""), {"id": rec_id}).mappings()]
    dec = conn.execute(text("""SELECT actor, outcome, reason, decided_at FROM decisions.approval
                               WHERE recommendation_id = :id"""), {"id": rec_id}).mappings().first()
    detail["decision"] = _jsonable(dict(dec)) if dec else None
    detail["is_expired"] = clock.is_expired(row["status"], row["expires_at"], now)
    detail["business_now"] = now.isoformat() if now is not None else None
    detail["execution_status"] = "DISABLED_NO_STORE_PRICE_CHANGED"
    detail["shown_checksum"] = checksum(detail)
    if evaluate:
        meta = evaluate_approvability(conn, detail, now, include_overlap=False)
        detail.update(meta)
    return detail


def get_recommendation(engine: Engine, rec_id: UUID) -> dict[str, Any]:
    with engine.connect() as conn:
        return _detail(conn, rec_id)


def list_conflicts(engine: Engine, status: str | None = None) -> list[dict[str, Any]]:
    # Static WHERE toggle only; :status value bound.
    sql = f"""
        SELECT id, existing_recommendation_id, cycle_id, agent, action_type, scope_key, sku,
               as_of_date, existing_fingerprint, incoming_fingerprint, existing_status,
               conflict_reason, incoming_payload, status, detected_at
        FROM recs.revision_conflict
        {"WHERE status = :status" if status else ""}
        ORDER BY detected_at DESC"""  # nosec B608
    with engine.connect() as conn:
        return [_jsonable(dict(r)) for r in conn.execute(text(sql), {"status": status} if status else {}).mappings()]


def audit_log(
    engine: Engine,
    limit: int,
    subject: str | None,
    *,
    allowed_categories: frozenset[str] | set[str] | None = None,
    actor_id: str | None = None,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: dict[str, Any] = {"limit": limit}
    if subject:
        clauses.append("subject = :subject")
        params["subject"] = subject
    if allowed_categories is not None:
        params["_allowed_cats"] = sorted(allowed_categories)
        params["_actor_id"] = actor_id or ""
        clauses.append(
            "("
            "(action IN ('SUBMISSION_DRAFT_CREATED', 'SUBMISSION_DRAFT_DELETED') AND actor = :_actor_id) "
            "OR ("
            "action NOT IN ('SUBMISSION_DRAFT_CREATED', 'SUBMISSION_DRAFT_DELETED') "
            "AND ("
            "CASE "
            "WHEN NULLIF(btrim(COALESCE(payload->>'category', '')), '') IS NOT NULL "
            "THEN btrim(payload->>'category') = ANY(CAST(:_allowed_cats AS text[])) "
            "WHEN NULLIF(btrim(COALESCE(payload->>'sku', '')), '') IS NOT NULL "
            "THEN EXISTS ("
            "SELECT 1 FROM core.product _cp "
            "WHERE _cp.sku = btrim(payload->>'sku') "
            "AND _cp.category = ANY(CAST(:_allowed_cats AS text[]))"
            ") "
            "ELSE FALSE "
            "END"
            ")"
            ")"
            ")"
        )
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with engine.connect() as conn:
        # Predicates assembled strictly from internal literals; all filter values bound.
        rows = conn.execute(
            text(
                f"SELECT seq, ts, actor, action, subject, payload, prev_hash, hash "  # nosec B608
                f"FROM audit.log {where} ORDER BY seq DESC LIMIT :limit"
            ),
            params,
        ).mappings()
        items = [_jsonable(dict(r)) for r in rows]
        chain = audit.verify_chain(conn)
    return {"chain": chain, "items": items}


# ------------------------------------------------------------------ write
def decide(
    engine: Engine,
    rec_id: UUID,
    outcome: str,
    actor: str,
    reason: str,
    shown_checksum: str | None,
    *,
    acknowledge_unvalidated_assumptions: bool = False,
    authorize_category: Callable[[str | None], None] | None = None,
) -> dict[str, Any]:
    """APPROVED or REJECTED in ONE transaction with strict authorization-first precedence:
    1. Locate rec & SKU -> lock SKU advisory lock -> lock rec row FOR UPDATE.
    2. Authorize reviewer category BEFORE any status mutation, expiry write, or checksum probe (403).
    3. Already decided/expired -> 409.
    4. Read single business timestamp; missing clock -> 503 (never wall time).
    5. Expired PENDING -> commit EXPIRED + single audit row, then 409 (even if checksum omitted).
    6. Missing shown_checksum on fresh PENDING -> 422.
    7. Mismatched shown_checksum -> 409.
    8. For APPROVED: revalidate invalidation, conflicts, completeness, exact constraints, live
       product/price/cost/competitor/sales evidence, policy snapshot, market date, overlaps -> 409;
       require risk acknowledgement for assumption-dependent items -> 422.
    9. Write decision, status update, and hash-chained audit row atomically.
    """
    expired_msg: str | None = None
    audit_hash = ""
    with engine.begin() as conn:
        meta_row = conn.execute(
            text("SELECT scope->>'sku' AS sku, scope->>'category' AS category FROM recs.recommendation WHERE id = :id"),
            {"id": rec_id},
        ).mappings().first()
        if meta_row is None:
            raise NotFound(str(rec_id))
        if meta_row["sku"]:
            _lock_sku(conn, str(meta_row["sku"]))

        now = clock.business_now(conn)
        detail = _detail(conn, rec_id, lock=True, now=now, evaluate=False)

        # P2: Authorize reviewer category FIRST before ANY state change or expiry audit write
        if authorize_category is not None:
            authorize_category((detail.get("scope") or {}).get("category"))

        if detail["status"] != "PENDING":
            raise Conflict(f"recommendation is already {detail['status']}", reason_codes=["ALREADY_DECIDED"])
        if now is None:
            raise ClockUnavailable("business clock unavailable; no price data exists for decisions")

        expires_at = datetime.fromisoformat(detail["expires_at"]).astimezone(UTC)
        if expires_at <= now:
            conn.execute(text("UPDATE recs.recommendation SET status = 'EXPIRED' WHERE id = :id"),
                         {"id": rec_id})
            audit.append(conn, actor=actor, action="RECOMMENDATION_EXPIRED",
                         subject=f"recommendation:{rec_id}",
                         payload={"scope_key": detail["scope_key"],
                                  "expires_at": expires_at.isoformat(),
                                  "business_now": now.isoformat(),
                                  "trigger": f"decision_attempt:{outcome}"})
            expired_msg = f"recommendation expired at {expires_at.isoformat()}"
        else:
            if not shown_checksum:
                raise ChecksumRequired(
                    "shown_checksum is required to approve or reject a current pending recommendation"
                )
            if shown_checksum != detail["shown_checksum"]:
                raise Conflict(
                    "recommendation changed since you viewed it; reload and review again",
                    reason_codes=["CHECKSUM_MISMATCH"],
                )
            if outcome == "APPROVED":
                meta = evaluate_approvability(conn, detail, now, include_overlap=True)
                if not meta["approvable"]:
                    codes_str = ",".join(meta["reason_codes"])
                    raise Conflict(
                        f"approval blocked [{codes_str}]: {meta['blocked_reason']}",
                        reason_codes=meta["reason_codes"],
                    )
                if meta["requires_risk_ack"] and not acknowledge_unvalidated_assumptions:
                    raise RiskAckRequired(
                        "explicit acknowledgement is required before approving a recommendation "
                        "that depends on unvalidated assumptions"
                    )
            conn.execute(text("""
                INSERT INTO decisions.approval (id, recommendation_id, actor, outcome, reason, shown_checksum)
                VALUES (:id, :rid, :actor, :outcome, :reason, :checksum)"""),
                {"id": uuid4(), "rid": rec_id, "actor": actor, "outcome": outcome, "reason": reason,
                 "checksum": detail["shown_checksum"]})
            conn.execute(text("UPDATE recs.recommendation SET status = :s WHERE id = :id"),
                         {"s": outcome, "id": rec_id})
            audit_hash = audit.append(
                conn, actor=actor, action=f"RECOMMENDATION_{outcome}",
                subject=f"recommendation:{rec_id}",
                payload={
                    "reason": reason,
                    "shown_checksum": detail["shown_checksum"],
                    "scope_key": detail["scope_key"],
                    "recommended_option": detail["proposal"]["recommended_option"],
                    "new_price": detail["proposal"]["new_price"],
                    "business_now": now.isoformat(),
                    "policy_sha256": detail.get("policy_sha256"),
                    "cycle_data_fingerprint": detail.get("cycle_data_fingerprint"),
                    "recommendation_evidence_fingerprint": detail.get("recommendation_evidence_fingerprint"),
                    "acknowledge_unvalidated_assumptions": acknowledge_unvalidated_assumptions,
                    "execution_status": "DISABLED_NO_STORE_PRICE_CHANGED",
                },
            )
    if expired_msg is not None:
        raise Conflict(expired_msg, reason_codes=["RECOMMENDATION_EXPIRED"])
    return {
        "id": str(rec_id),
        "status": outcome,
        "actor": actor,
        "audit_hash": audit_hash,
        "execution_status": "DISABLED_NO_STORE_PRICE_CHANGED",
        "message": "Decision recorded. No store price changed.",
    }
