"""Atomic cycle-aware promotion portfolio persistence & queries (Phase 5-FINAL, migration 023).

- Consistent global lock order: category advisory lock -> lock_skus(sorted) -> row writes.
- Validates cycle boundaries, non-overlapping active cycles, exact solver reconciliation,
  and persists one independently reviewable promotion.recommendation + reservation per selected line.
- Never discards winning lines or fabricates budget commitments for unselected candidates.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import json
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import Connection, text

from contracts.promotion import (
    PromotionAction,
    PromotionCandidate,
    PromotionPlanResult,
    PromotionRecommendation,
    compute_evidence_fingerprint,
    compute_recommendation_checksum,
)
from contracts.promotion_source import (
    SOURCE_INPUTS_VERSION,
    SourceInputsValidationError,
    reconcile_candidate_economics,
    validate_financial_source_inputs,
)
from engines.promotion import CALCULATION_VERSION, decide_action, load_promotion_policy, solve_promotion_portfolio
from infra import audit as audit_mod
from infra.inventory_store import lock_skus
from infra.promotion_store import PromotionConflictError, _lock_category, _lock_store_world, persist_agent_run, persist_recommendation

CALLER_INTENT_FINGERPRINT_VERSION = "caller_intent_v1"


def _validate_money_2dp(val: Any, field: str) -> str:
    if isinstance(val, bool):
        raise ValueError(f"INVALID_MONEY_TYPE: {field} cannot be bool")
    d = Decimal(str(val))
    if not d.is_finite() or d < Decimal("0"):
        raise ValueError(f"INVALID_MONEY_VALUE: {field}={val!r}")
    norm = d.normalize()
    if norm.as_tuple().exponent < -2:
        raise ValueError(f"UNSUPPORTED_MONETARY_PRECISION: {field}={val!r} exceeds 2 decimal places")
    return str(d.quantize(Decimal("0.01")))


def compute_caller_intent_fingerprint(
    *,
    mode: str,
    world_version: str,
    scenario_id: str,
    category: str,
    cycle_id: str | None,
    business_date: date,
    explicit_knowledge_cutoff: datetime | None,
    budget_limit: Decimal | None,
    campaign_ref_prefix: str = "PORT",
    raw_specs: list[dict[str, Any]] | None = None,
    policy_digest: str,
) -> str:
    """Section 2: Canonical caller-intent SHA-256 computed BEFORE any mutable DB evidence reads."""

    def _validate_int_qty(val: Any, field: str) -> int:
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"INVALID_QUANTITY: {field}={val!r} must be a non-negative integer")
        return val

    _allowed_spec_keys = {
        "candidate_id", "sku", "store_scope", "window_start", "window_end",
        "promo_price", "baseline_fulfilled_units", "expected_demand_units",
        "conservative_demand_units", "upside_demand_units",
        "available_stock_units", "incremental_fixed_cost", "cannibalization_cost",
    }

    def _norm_spec(sp: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(sp, dict):
            raise ValueError("INVALID_SPEC_TYPE: candidate spec must be a JSON object")
        unknown = set(sp.keys()) - _allowed_spec_keys
        if unknown:
            raise ValueError(f"UNKNOWN_REQUEST_FIELD: {sorted(unknown)}")
        if "window_start" in sp and "window_end" in sp:
            ws = date.fromisoformat(str(sp["window_start"]))
            we = date.fromisoformat(str(sp["window_end"]))
            if we <= ws:
                raise ValueError(f"INVALID_WINDOW: {ws}..{we}")
        out: dict[str, Any] = {}
        for k in sorted(sp.keys()):
            v = sp[k]
            if v is None:
                out[k] = None
            elif k in ("promo_price", "incremental_fixed_cost", "cannibalization_cost"):
                out[k] = _validate_money_2dp(v, k)
            elif k in (
                "baseline_fulfilled_units",
                "expected_demand_units",
                "conservative_demand_units",
                "upside_demand_units",
                "available_stock_units",
            ):
                out[k] = _validate_int_qty(v, k)
            else:
                out[k] = str(v).strip()
        # Preserve canonical raw scenario ordering validation before stock clamping collapses values
        exp_d = out.get("expected_demand_units")
        cons_d = out.get("conservative_demand_units")
        ups_d = out.get("upside_demand_units")
        if exp_d is not None and cons_d is not None and cons_d > exp_d:
            raise ValueError(
                f"INVALID_SCENARIO_ORDER: conservative_demand_units ({cons_d}) must be <= expected_demand_units ({exp_d})"
            )
        if exp_d is not None and ups_d is not None and ups_d < exp_d:
            raise ValueError(
                f"INVALID_SCENARIO_ORDER: upside_demand_units ({ups_d}) must be >= expected_demand_units ({exp_d})"
            )
        return out

    norm_specs = sorted((_norm_spec(s) for s in (raw_specs or [])), key=lambda x: json.dumps(x, sort_keys=True))
    seen_cids: set[str] = set()
    for ns in norm_specs:
        cid = ns.get("candidate_id")
        if cid:
            if cid in seen_cids:
                raise ValueError(f"DUPLICATE_CANDIDATE_ID: {cid}")
            seen_cids.add(cid)
    return compute_evidence_fingerprint({
        "fingerprint_version": CALLER_INTENT_FINGERPRINT_VERSION,
        "mode": mode,
        "world_version": world_version,
        "scenario_id": scenario_id,
        "category": category,
        "cycle_id": cycle_id,
        "campaign_ref_prefix": campaign_ref_prefix,
        "business_date": business_date.isoformat(),
        "explicit_knowledge_cutoff": (
            explicit_knowledge_cutoff.astimezone(UTC).isoformat()
            if explicit_knowledge_cutoff is not None
            else None
        ),
        "budget_limit_arg": _validate_money_2dp(budget_limit, "budget_limit") if budget_limit is not None else None,
        "policy_digest": policy_digest,
        "calculation_version": CALCULATION_VERSION,
        "raw_specs": norm_specs,
    })


def _serialize_portfolio_result(
    *,
    replayed: bool,
    plan_id: str,
    cycle_id: str | None,
    status: str,
    solver_used: str,
    is_optimal_proven: bool,
    budget_limit: Any,
    budget_used: Any,
    selected_count: int,
    evaluated_count: int,
    total_delta_vs_baseline: Any,
    selected_candidate_ids: list[str],
    recommendation_ids: dict[str, str],
    request_fingerprint: str,
    request_fingerprint_version: str,
    evidence_fingerprint: str,
    content_checksum: str,
    discovery_summary: dict[str, Any] | None = None,
    include_discovery_summary: bool = False,
) -> dict[str, Any]:
    """V3 canonical serializer shared by initial creation and replay for recursive key/type parity.

    Lifecycle `status` reflects the current persisted status of the portfolio plan on replay
    ('PENDING' on initial creation). Only `replayed` (False vs True) and mutable `status`
    differ between initial creation and subsequent replay.
    """
    payload: dict[str, Any] = {
        "persisted": True,
        "replayed": replayed,
        "plan_id": plan_id,
        "cycle_id": cycle_id,
        "status": status,
        "solver_used": solver_used,
        "is_optimal_proven": is_optimal_proven,
        "budget_limit": str(Decimal(str(budget_limit)).quantize(Decimal("0.01"))),
        "budget_used": str(Decimal(str(budget_used)).quantize(Decimal("0.01"))),
        "selected_count": selected_count,
        "evaluated_count": evaluated_count,
        "total_delta_vs_baseline": str(Decimal(str(total_delta_vs_baseline)).quantize(Decimal("0.01"))),
        "selected_candidate_ids": selected_candidate_ids,
        "recommendation_ids": recommendation_ids,
        "request_fingerprint": request_fingerprint,
        "request_fingerprint_version": request_fingerprint_version,
        "evidence_fingerprint": evidence_fingerprint,
        "content_checksum": content_checksum,
    }
    if include_discovery_summary:
        payload["discovery_summary"] = discovery_summary
    return payload


def lookup_portfolio_replay(
    conn: Connection,
    *,
    world_version: str,
    scenario_id: str,
    category: str,
    idempotency_key: str,
    request_fingerprint: str,
    compatible_request_fingerprints: tuple[str, ...] = (),
) -> dict[str, Any] | None:
    """Section 2: Perform locked replay lookup BEFORE rebuilding candidates or reading mutable DB state."""
    _lock_category(conn, world_version, scenario_id, category)
    existing = conn.execute(
        text("""
            SELECT plan_id, cycle_id, status, solver_used, is_optimal_proven,
                   budget_limit, budget_used,
                   selected_count, evaluated_count, total_delta_vs_baseline,
                   request_fingerprint, request_fingerprint_version,
                   request_fingerprint_legacy, evidence_fingerprint, content_checksum,
                   discovery_summary_json
            FROM promotion.portfolio_plan
            WHERE idempotency_key = :ik
        """),
        {"ik": idempotency_key},
    ).mappings().first()
    if existing is None:
        return None
    ver = str(existing["request_fingerprint_version"])
    stored_req_fp = str(existing["request_fingerprint"])
    allowed_fps = (request_fingerprint,) + (
        compatible_request_fingerprints if ver == "derived_candidates_v0" else ()
    )
    if stored_req_fp not in allowed_fps:
        code = "LEGACY_FINGERPRINT_UNVERIFIABLE" if ver == "legacy_v0" else "IDEMPOTENCY_CONTENT_CONFLICT"
        raise PromotionConflictError(
            code,
            f"portfolio idempotency_key {idempotency_key} reused with differing request_fingerprint (version={ver})",
        )
    lines = conn.execute(
        text("""
            SELECT candidate_id, recommendation_id, is_selected, response_provenance
            FROM promotion.portfolio_line
            WHERE plan_id = :pid
            ORDER BY portfolio_rank NULLS LAST, candidate_id
        """),
        {"pid": existing["plan_id"]},
    ).mappings().all()
    return _serialize_portfolio_result(
        replayed=True,
        plan_id=str(existing["plan_id"]),
        cycle_id=existing["cycle_id"],
        status=str(existing["status"]),
        solver_used=str(existing["solver_used"]),
        is_optimal_proven=bool(existing["is_optimal_proven"]),
        budget_limit=existing["budget_limit"],
        budget_used=existing["budget_used"],
        selected_count=int(existing["selected_count"]),
        evaluated_count=int(existing["evaluated_count"]),
        total_delta_vs_baseline=existing["total_delta_vs_baseline"],
        selected_candidate_ids=[str(l["candidate_id"]) for l in lines if l["is_selected"]],
        recommendation_ids={str(l["candidate_id"]): str(l["recommendation_id"]) for l in lines if l["recommendation_id"] is not None},
        request_fingerprint=stored_req_fp,
        request_fingerprint_version=ver,
        evidence_fingerprint=str(existing["evidence_fingerprint"]),
        content_checksum=str(existing["content_checksum"]),
        discovery_summary=existing["discovery_summary_json"],
        include_discovery_summary=True,
    )


def create_planning_cycle(
    conn: Connection,
    *,
    cycle_id: str,
    world_version: str,
    scenario_id: str,
    category: str,
    cycle_start: date,
    cycle_end: date,
    budget_limit: Decimal,
    currency: str = "GBP",
) -> str:
    """Create a non-overlapping half-open planning cycle under the category advisory lock."""
    if cycle_end <= cycle_start:
        raise ValueError("INVALID_CYCLE_WINDOW: cycle_end must be > cycle_start")
    if not budget_limit.is_finite() or budget_limit < Decimal("0"):
        raise ValueError("INVALID_BUDGET_LIMIT")
    if currency != "GBP":
        raise ValueError(f"UNSUPPORTED_CURRENCY: {currency}")

    _lock_category(conn, world_version, scenario_id, category)
    existing = conn.execute(text("""
        SELECT cycle_id, cycle_start, cycle_end, budget_limit
        FROM promotion.planning_cycle
        WHERE world_version = :wv AND scenario_id = :sc AND category = :cat AND status = 'ACTIVE'
    """), {"wv": world_version, "sc": scenario_id, "cat": category}).mappings().all()
    for row in existing:
        if row["cycle_id"] == cycle_id:
            if (row["cycle_start"], row["cycle_end"], Decimal(str(row["budget_limit"]))) != (
                cycle_start, cycle_end, Decimal(str(budget_limit))
            ):
                raise PromotionConflictError(
                    "CYCLE_CONFLICT",
                    f"planning cycle {cycle_id} already exists with different parameters",
                )
            return cycle_id
        # Half-open overlap check
        if row["cycle_start"] < cycle_end and cycle_start < row["cycle_end"]:
            raise PromotionConflictError(
                "CYCLE_OVERLAP",
                f"cycle [{cycle_start}, {cycle_end}) overlaps existing active cycle {row['cycle_id']} [{row['cycle_start']}, {row['cycle_end']})",
            )

    conn.execute(text("""
        INSERT INTO promotion.planning_cycle (
            cycle_id, world_version, scenario_id, category, cycle_start, cycle_end, budget_limit, currency, status
        ) VALUES (
            :cid, :wv, :sc, :cat, :cs, :ce, :lim, :cur, 'ACTIVE'
        )
    """), {
        "cid": cycle_id, "wv": world_version, "sc": scenario_id, "cat": category,
        "cs": cycle_start, "ce": cycle_end, "lim": budget_limit, "cur": currency,
    })
    return cycle_id


def plan_and_persist_portfolio(
    conn: Connection,
    *,
    world_version: str,
    scenario_id: str,
    category: str,
    business_date: date,
    knowledge_cutoff: datetime,
    candidates: list[PromotionCandidate],
    cycle_id: str | None = None,
    budget_limit: Decimal | None = None,
    campaign_ref_prefix: str = "PORT",
    idempotency_key: str,
    persist: bool = True,
    emit_outbox: bool = True,
    explicit_knowledge_cutoff: datetime | None = None,
    caller_intent_fingerprint: str | None = None,
    provenance_by_candidate_id: dict[str, dict[str, Any]] | None = None,
    source_inputs_by_candidate_id: dict[str, dict[str, Any]] | None = None,
    conservative_demand_by_candidate_id: dict[str, int] | None = None,
    upside_demand_by_candidate_id: dict[str, int] | None = None,
    discovery_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Solve one category portfolio across multiple SKUs/windows and atomically persist parent + selected lines."""
    pol, pol_digest = load_promotion_policy()
    assm = pol["assumptions"]
    cooldown = int(assm["PR-04_cooldown_days"]["value"])
    max_exact = int(assm["PR-10_max_candidates_exact_solver"]["value"])

    if any(c.category != category for c in candidates):
        raise ValueError("CANDIDATE_CATEGORY_MISMATCH")

    # Lock category -> sorted SKUs -> store_world (when ALL) before checking cycle / idempotency / existing budgets
    _lock_category(conn, world_version, scenario_id, category)
    if candidates:
        lock_skus(conn, sorted({c.sku for c in candidates}))
        if any(c.store_scope.upper() == "ALL" for c in candidates):
            _lock_store_world(conn, world_version)

    # Validate explicit scenario demand maps reject booleans, negatives, and non-integers
    for _sname, _smap in (
        ("conservative_demand_by_candidate_id", conservative_demand_by_candidate_id),
        ("upside_demand_by_candidate_id", upside_demand_by_candidate_id),
    ):
        if _smap is not None:
            for _k, _v in _smap.items():
                if _v is not None and (isinstance(_v, bool) or not isinstance(_v, int) or _v < 0):
                    raise ValueError(f"INVALID_QUANTITY: {_sname}[{_k!r}]={_v!r} must be a non-negative integer")

    # Section A3 (R3B-D03) & D02 (R3B.2V3-B1): Validate budget_limit precision strictly on BOTH
    # caller_intent_v1 and derived_candidates_v0, while keeping derived_candidates_v0 backward-compatible
    # when no explicit scenario maps are provided (omitting null scenario keys matches pre-B historical rows!).
    norm_budget_arg = _validate_money_2dp(budget_limit, "budget_limit") if budget_limit is not None else None
    req_fp_ver = CALLER_INTENT_FINGERPRINT_VERSION if caller_intent_fingerprint is not None else "derived_candidates_v0"
    compatible_fps: tuple[str, ...] = ()
    if caller_intent_fingerprint is not None:
        req_fp = caller_intent_fingerprint
    else:
        base_derived_payload: dict[str, Any] = {
            "fingerprint_version": req_fp_ver,
            "world_version": world_version,
            "scenario_id": scenario_id,
            "category": category,
            "cycle_id": cycle_id,
            "campaign_ref_prefix": campaign_ref_prefix,
            "business_date": business_date.isoformat(),
            "explicit_knowledge_cutoff": (
                explicit_knowledge_cutoff.astimezone(UTC).isoformat()
                if explicit_knowledge_cutoff is not None
                else None
            ),
            "budget_limit_arg": norm_budget_arg,
            "policy_digest": pol_digest,
            "calculation_version": CALCULATION_VERSION,
            "candidates": [c.model_dump(mode="python") for c in sorted(candidates, key=lambda x: x.candidate_id)],
        }
        has_cons_map = bool(conservative_demand_by_candidate_id)
        has_ups_map = bool(upside_demand_by_candidate_id)
        if has_cons_map or has_ups_map:
            base_derived_payload["conservative_demand_by_candidate_id"] = (
                {str(k): v for k, v in sorted(conservative_demand_by_candidate_id.items())}
                if has_cons_map
                else None
            )
            base_derived_payload["upside_demand_by_candidate_id"] = (
                {str(k): v for k, v in sorted(upside_demand_by_candidate_id.items())}
                if has_ups_map
                else None
            )
            req_fp = compute_evidence_fingerprint(base_derived_payload)
        else:
            # Canonical historical derived_candidates_v0 (omits absent scenario keys).
            req_fp = compute_evidence_fingerprint(base_derived_payload)
            # K09: Exact transitional R3B.2V3-B representation compatibility (ONLY when no scenario maps
            # are supplied and stored row version is derived_candidates_v0).
            transitional_payload = {
                **base_derived_payload,
                "conservative_demand_by_candidate_id": None,
                "upside_demand_by_candidate_id": None,
            }
            compatible_fps = (compute_evidence_fingerprint(transitional_payload),)

    if persist:
        replayed = lookup_portfolio_replay(
            conn,
            world_version=world_version,
            scenario_id=scenario_id,
            category=category,
            idempotency_key=idempotency_key,
            request_fingerprint=req_fp,
            compatible_request_fingerprints=compatible_fps,
        )
        if replayed is not None:
            return replayed

    # D04: Compute authoritative remaining budget inside the category lock.
    # A caller-supplied ceiling may LOWER the effective budget, never enlarge it above remaining!
    if cycle_id is not None:
        cyc = conn.execute(text("""
            SELECT cycle_id, world_version, scenario_id, category, cycle_start, cycle_end, budget_limit, currency, status
            FROM promotion.planning_cycle
            WHERE cycle_id = :cid
            FOR UPDATE
        """), {"cid": cycle_id}).mappings().first()
        if cyc is None:
            raise LookupError(f"planning cycle {cycle_id!r} not found")
        if (cyc["world_version"], cyc["scenario_id"], cyc["category"]) != (world_version, scenario_id, category):
            raise PromotionConflictError("CYCLE_SCOPE_MISMATCH", f"cycle {cycle_id} does not match {world_version}/{scenario_id}/{category}")
        if cyc["status"] != "ACTIVE":
            raise PromotionConflictError("CYCLE_CLOSED", f"cycle {cycle_id} is closed")
        for c in candidates:
            if c.window.start_date < cyc["cycle_start"] or c.window.end_date > cyc["cycle_end"]:
                raise ValueError(f"CAMPAIGN_CROSSES_CYCLE_BOUNDARY: {c.candidate_id} [{c.window.start_date}, {c.window.end_date}) outside [{cyc['cycle_start']}, {cyc['cycle_end']})")
        auth_limit = Decimal(str(cyc["budget_limit"]))
        committed = Decimal(str(conn.execute(text("""
            SELECT COALESCE(SUM(b.reserved_amount), 0)
            FROM promotion.budget_reservation b
            JOIN promotion.recommendation r ON r.recommendation_id = b.recommendation_id
            WHERE b.world_version = :wv AND b.scenario_id = :sc
              AND b.category = :cat AND b.currency = 'GBP'
              AND b.cycle_id = :cid AND r.status = 'APPROVED'
        """), {"wv": world_version, "sc": scenario_id, "cat": category, "cid": cycle_id}).scalar() or 0))
    else:
        auth_limit = Decimal(str(assm["PR-06_default_category_budget_gbp"]["value"]))
        committed = Decimal(str(conn.execute(text("""
            SELECT COALESCE(SUM(b.reserved_amount), 0)
            FROM promotion.budget_reservation b
            JOIN promotion.recommendation r ON r.recommendation_id = b.recommendation_id
            WHERE b.world_version = :wv AND b.scenario_id = :sc
              AND b.category = :cat AND b.currency = 'GBP'
              AND b.cycle_id IS NULL AND r.status = 'APPROVED'
        """), {"wv": world_version, "sc": scenario_id, "cat": category}).scalar() or 0))

    remaining_budget = max(Decimal("0.00"), auth_limit - committed)
    eff_budget = min(remaining_budget, budget_limit) if budget_limit is not None else remaining_budget

    plan: PromotionPlanResult = solve_promotion_portfolio(
        candidates, budget_limit=eff_budget, cooldown_days=cooldown, max_exact=max_exact
    )
    selected_set = set(plan.selected_candidate_ids)

    # Reconcile solver totals directly against selected candidate rows
    selected_cands = [c for c in candidates if c.candidate_id in selected_set]
    sum_exposure = sum((c.economics.budget_exposure for c in selected_cands), Decimal("0.00"))
    sum_delta = sum((c.economics.delta_vs_baseline for c in selected_cands), Decimal("0.00"))
    if sum_exposure != plan.budget_used:
        raise ValueError(f"SOLVER_EXPOSURE_RECONCILIATION_ERROR: {sum_exposure} != {plan.budget_used}")
    if sum_delta != plan.total_delta_vs_baseline:
        raise ValueError(f"SOLVER_DELTA_RECONCILIATION_ERROR: {sum_delta} != {plan.total_delta_vs_baseline}")

    ranked = sorted(
        candidates,
        key=lambda c: (-c.economics.delta_vs_baseline, -c.economics.conservative_delta, c.economics.budget_exposure, c.candidate_id),
    )
    rank_map = {c.candidate_id: i + 1 for i, c in enumerate(ranked)}
    updated = [
        c.model_copy(update={"is_selected": c.candidate_id in selected_set, "portfolio_rank": rank_map[c.candidate_id]})
        for c in candidates
    ]

    ev_fp = compute_evidence_fingerprint({
        "world_version": world_version,
        "scenario_id": scenario_id,
        "category": category,
        "cycle_id": cycle_id,
        "business_date": business_date,
        "knowledge_cutoff": knowledge_cutoff,
        "budget_limit": eff_budget,
        "policy_digest": pol_digest,
        "calculation_version": CALCULATION_VERSION,
        "selected_candidate_ids": list(plan.selected_candidate_ids),
        "candidates": [c.model_dump(mode="python") for c in sorted(updated, key=lambda x: x.candidate_id)],
    })
    plan_id = uuid4()
    chk = compute_recommendation_checksum({
        "plan_id": plan_id,
        "cycle_id": cycle_id,
        "budget_used": plan.budget_used,
        "total_delta": plan.total_delta_vs_baseline,
        "selected_candidate_ids": list(plan.selected_candidate_ids),
        "evidence_fingerprint": ev_fp,
    })

    if not persist:
        return {
            "persisted": False,
            "plan_id": None,
            "cycle_id": cycle_id,
            "solver_used": plan.solver_used,
            "is_optimal_proven": plan.is_optimal_proven,
            "budget_limit": str(plan.budget_limit),
            "budget_used": str(plan.budget_used),
            "selected_count": len(selected_cands),
            "evaluated_count": len(updated),
            "total_delta_vs_baseline": str(plan.total_delta_vs_baseline),
            "selected_candidate_ids": list(plan.selected_candidate_ids),
            "evidence_fingerprint": ev_fp,
        }

    # V1 / V2: Validate ALL selected candidates' exact source inputs BEFORE the FIRST persistent write!
    validated_src_by_cid: dict[str, dict[str, Any]] = {}
    for c in updated:
        if not c.is_selected:
            continue
        raw_src = (source_inputs_by_candidate_id or {}).get(c.candidate_id)
        if raw_src is None:
            raise ValueError(
                f"EXACT_SOURCE_INPUTS_REQUIRED: missing exact source_inputs for selected candidate {c.candidate_id}"
            )
        try:
            vs = validate_financial_source_inputs(
                raw_src,
                expected_currency=c.economics.currency,
                expected_regular_price=c.economics.regular_price,
                expected_promo_price=c.economics.promo_price,
                expected_funding_applied=c.economics.verified_funding_applied,
                expected_fulfilled_units=c.economics.fulfilled_units,
            )
            reconcile_candidate_economics(
                vs,
                c.economics,
                conservative_demand_units=(conservative_demand_by_candidate_id or {}).get(c.candidate_id),
                upside_demand_units=(upside_demand_by_candidate_id or {}).get(c.candidate_id),
            )
        except SourceInputsValidationError as exc:
            raise PromotionConflictError(exc.code, exc.message, reason_codes=exc.reason_codes) from exc
        validated_src_by_cid[c.candidate_id] = vs.to_canonical_dict()

    run_id = uuid4()
    rec_id_by_cand: dict[str, UUID] = {}
    # V1: Savepoint protects surrounding caller transactions so partial failures roll back completely.
    with conn.begin_nested():
        persist_agent_run(
            conn,
            run_id=run_id,
            agent_version="promotion_portfolio_planner@1.0.0",
            world_version=world_version,
            scenario_id=scenario_id,
            business_date=business_date,
            policy_version=pol["policy_version"],
            policy_digest=pol_digest,
            status="SUCCEEDED",
            recommendation_count=len(selected_cands),
        )
        conn.execute(text("""
            INSERT INTO promotion.portfolio_plan (
                plan_id, run_id, cycle_id, world_version, scenario_id, category, currency,
                business_date, knowledge_cutoff, solver_used, is_optimal_proven, states_evaluated,
                budget_limit, budget_used, total_delta_vs_baseline, total_conservative_delta,
                selected_count, evaluated_count, policy_version, policy_digest, calculation_version,
                request_fingerprint, request_fingerprint_version, evidence_fingerprint, content_checksum, status, idempotency_key,
                discovery_summary_json
            ) VALUES (
                :pid, :rid, :cid, :wv, :sc, :cat, 'GBP',
                :bd, :kc, :sol, :opt, :se,
                :blim, :buse, :tdel, :tcons,
                :scnt, :ecnt, :pv, :pd, :cv,
                :rfp, :rfpv, :efp, :chk, 'PENDING', :ik,
                CAST(:dsumm AS jsonb)
            )
        """), {
            "pid": plan_id, "rid": run_id, "cid": cycle_id, "wv": world_version,
            "sc": scenario_id, "cat": category, "bd": business_date, "kc": knowledge_cutoff,
            "sol": plan.solver_used, "opt": plan.is_optimal_proven, "se": plan.states_evaluated,
            "blim": plan.budget_limit, "buse": plan.budget_used,
            "tdel": plan.total_delta_vs_baseline, "tcons": plan.total_conservative_delta,
            "scnt": len(selected_cands), "ecnt": len(updated),
            "pv": pol["policy_version"], "pd": pol_digest, "cv": CALCULATION_VERSION,
            "rfp": req_fp, "rfpv": req_fp_ver, "efp": ev_fp, "chk": chk, "ik": idempotency_key,
            "dsumm": json.dumps(discovery_summary, default=str) if discovery_summary is not None else None,
        })

        # Persist ONE independently traceable promotion.recommendation + reservation per selected line
        for c in updated:
            if not c.is_selected:
                continue
            act, reasons = decide_action(c, [c])
            line_src_inputs = validated_src_by_cid[c.candidate_id]
            line_ev_fp = compute_evidence_fingerprint({
                "plan_id": plan_id,
                "cycle_id": cycle_id,
                "candidate": c.model_dump(mode="python"),
                "source_inputs": line_src_inputs,
                "source_inputs_version": SOURCE_INPUTS_VERSION,
                "policy_digest": pol_digest,
            })
            rec_id = uuid4()
            line_chk = compute_recommendation_checksum({
                "recommendation_id": rec_id,
                "action": act.value,
                "selected_candidate_id": c.candidate_id,
                "delta_vs_baseline": c.economics.delta_vs_baseline,
                "net_contribution": c.economics.net_contribution,
                "evidence_fingerprint": line_ev_fp,
                "policy_digest": pol_digest,
            })
            rec = PromotionRecommendation(
                recommendation_id=rec_id,
                run_id=run_id,
                world_version=world_version,
                scenario_id=scenario_id,
                campaign_ref=f"{campaign_ref_prefix}-{c.candidate_id}",
                campaign_revision=1,
                category=c.category,
                sku=c.sku,
                store_scope=c.store_scope,
                business_date=business_date,
                knowledge_cutoff=knowledge_cutoff,
                window=c.window,
                action=act,
                recommended_discount_pct=c.discount_pct,
                recommended_promo_price=c.economics.promo_price,
                regular_price=c.economics.regular_price,
                currency=c.economics.currency,
                net_contribution=c.economics.net_contribution,
                delta_vs_baseline=c.economics.delta_vs_baseline,
                conservative_delta=c.economics.conservative_delta,
                upside_delta=c.economics.upside_delta,
                break_even_units=c.economics.break_even_units,
                first_strictly_profitable_units=c.economics.first_strictly_profitable_units,
                available_stock_units=c.economics.available_stock_units,
                fulfilled_units=c.economics.fulfilled_units,
                unmet_demand_units=c.economics.unmet_demand_units,
                funding_applied=c.economics.verified_funding_applied,
                incremental_fixed_cost=c.economics.incremental_fixed_cost,
                requires_escalation=c.requires_escalation,
                reason_codes=reasons,
                alternatives=(c,),
                explanation=(
                    f"Portfolio plan {plan_id} selected {c.candidate_id} for {c.sku} "
                    f"[{c.window.start_date}..{c.window.end_date}): action={act.value}, "
                    f"exposure=GBP {c.economics.budget_exposure}, delta=GBP {c.economics.delta_vs_baseline}. "
                    f"ESTIMATE. Execution status: DISABLED_NO_PROMOTION_EXECUTED."
                ),
                policy_version=pol["policy_version"],
                policy_digest=pol_digest,
                calculation_version=CALCULATION_VERSION,
                evidence_ids=(f"portfolio_plan:{plan_id}", f"candidate:{c.candidate_id}"),
                evidence_fingerprint=line_ev_fp,
                content_checksum=line_chk,
            )
            persist_recommendation(
                conn,
                rec,
                idempotency_key=f"portfolio:{idempotency_key}:{c.candidate_id}",
                emit_outbox=emit_outbox,
                correlation_id=run_id,
                cycle_id=cycle_id,
                source_inputs=line_src_inputs,
            )
            rec_id_by_cand[c.candidate_id] = rec_id

        for c in updated:
            prov = (provenance_by_candidate_id or {}).get(c.candidate_id)
            conn.execute(text("""
                INSERT INTO promotion.portfolio_line (
                    line_id, plan_id, recommendation_id, candidate_id, sku, store_scope,
                    window_start, window_end, budget_exposure, delta_vs_baseline, conservative_delta,
                    eligible, is_selected, portfolio_rank, veto_reasons, response_provenance
                ) VALUES (
                    :lid, :pid, :rid, :cid, :sku, :scope,
                    :ws, :we, :exp, :del, :cdel,
                    :elig, :sel, :rank, CAST(:veto AS jsonb), CAST(:prov AS jsonb)
                )
            """), {
                "lid": uuid4(), "pid": plan_id, "rid": rec_id_by_cand.get(c.candidate_id),
                "cid": c.candidate_id, "sku": c.sku, "scope": c.store_scope,
                "ws": c.window.start_date, "we": c.window.end_date,
                "exp": c.economics.budget_exposure, "del": c.economics.delta_vs_baseline,
                "cdel": c.economics.conservative_delta, "elig": c.eligible,
                "sel": c.is_selected, "rank": c.portfolio_rank,
                "veto": json.dumps(list(c.veto_reasons)),
                "prov": json.dumps(prov, default=str) if prov is not None else None,
            })

        audit_mod.append(
            conn,
            "promotion_portfolio_planner",
            "promotion.portfolio_plan.created",
            f"promotion_portfolio_plan:{plan_id}",
            {
                "category": category,
                "cycle_id": cycle_id,
                "selected_count": len(selected_cands),
                "budget_used": str(plan.budget_used),
                "total_delta": str(plan.total_delta_vs_baseline),
            },
        )
    return _serialize_portfolio_result(
        replayed=False,
        plan_id=str(plan_id),
        cycle_id=cycle_id,
        status="PENDING",
        solver_used=plan.solver_used,
        is_optimal_proven=plan.is_optimal_proven,
        budget_limit=plan.budget_limit,
        budget_used=plan.budget_used,
        selected_count=len(selected_cands),
        evaluated_count=len(updated),
        total_delta_vs_baseline=plan.total_delta_vs_baseline,
        selected_candidate_ids=list(plan.selected_candidate_ids),
        recommendation_ids={k: str(v) for k, v in rec_id_by_cand.items()},
        request_fingerprint=req_fp,
        request_fingerprint_version=req_fp_ver,
        evidence_fingerprint=ev_fp,
        content_checksum=chk,
    )


def list_portfolio_plans(
    conn: Connection,
    *,
    allowed_categories: frozenset[str] | None = None,
    category: str | None = None,
    cycle_id: str | None = None,
    world_version: str | None = None,
    scenario_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {"lim": limit, "off": offset}
    if allowed_categories is not None:
        if not allowed_categories:
            return []
        clauses.append("category = ANY(:allowed)")
        params["allowed"] = sorted(allowed_categories)
    if category:
        clauses.append("category = :cat")
        params["cat"] = category
    if cycle_id:
        clauses.append("cycle_id = :cid")
        params["cid"] = cycle_id
    if world_version:
        clauses.append("world_version = :wv")
        params["wv"] = world_version
    if scenario_id:
        clauses.append("scenario_id = :sc")
        params["sc"] = scenario_id
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        text(f"SELECT * FROM promotion.portfolio_plan {where} ORDER BY created_at DESC LIMIT :lim OFFSET :off"),
        params,
    ).mappings().all()
    return [dict(r) for r in rows]


def get_portfolio_plan(conn: Connection, plan_id: UUID) -> dict[str, Any] | None:
    plan = conn.execute(
        text("SELECT * FROM promotion.portfolio_plan WHERE plan_id = :pid"),
        {"pid": plan_id},
    ).mappings().first()
    if plan is None:
        return None
    lines = conn.execute(
        text("SELECT * FROM promotion.portfolio_line WHERE plan_id = :pid ORDER BY portfolio_rank NULLS LAST, candidate_id"),
        {"pid": plan_id},
    ).mappings().all()
    return {**dict(plan), "lines": [dict(r) for r in lines]}
