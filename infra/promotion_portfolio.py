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
from engines.promotion import CALCULATION_VERSION, decide_action, load_promotion_policy, solve_promotion_portfolio
from infra import audit as audit_mod
from infra.inventory_store import lock_skus
from infra.promotion_store import PromotionConflictError, _lock_category, persist_agent_run, persist_recommendation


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
) -> dict[str, Any]:
    """Solve one category portfolio across multiple SKUs/windows and atomically persist parent + selected lines."""
    pol, pol_digest = load_promotion_policy()
    assm = pol["assumptions"]
    cooldown = int(assm["PR-04_cooldown_days"]["value"])
    max_exact = int(assm["PR-10_max_candidates_exact_solver"]["value"])

    if any(c.category != category for c in candidates):
        raise ValueError("CANDIDATE_CATEGORY_MISMATCH")

    # Lock category + sorted SKUs before checking cycle / existing budgets
    _lock_category(conn, world_version, scenario_id, category)
    if candidates:
        lock_skus(conn, sorted({c.sku for c in candidates}))

    eff_budget = budget_limit
    if cycle_id is not None:
        cyc = conn.execute(text("""
            SELECT cycle_id, world_version, scenario_id, category, cycle_start, cycle_end, budget_limit, currency, status
            FROM promotion.planning_cycle
            WHERE cycle_id = :cid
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
        if eff_budget is None:
            eff_budget = Decimal(str(cyc["budget_limit"]))
    if eff_budget is None:
        eff_budget = Decimal(str(assm["PR-06_default_category_budget_gbp"]["value"]))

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

    # Exact / conflicting replay check on idempotency_key
    existing = conn.execute(
        text("SELECT plan_id, evidence_fingerprint FROM promotion.portfolio_plan WHERE idempotency_key = :ik"),
        {"ik": idempotency_key},
    ).mappings().first()
    if existing is not None:
        if str(existing["evidence_fingerprint"]) != ev_fp:
            raise PromotionConflictError(
                "IDEMPOTENCY_CONTENT_CONFLICT",
                f"portfolio idempotency_key {idempotency_key} reused with differing evidence_fingerprint",
            )
        return {
            "persisted": True,
            "replayed": True,
            "plan_id": str(existing["plan_id"]),
            "cycle_id": cycle_id,
            "budget_used": str(plan.budget_used),
            "selected_count": len(selected_cands),
            "evaluated_count": len(updated),
            "selected_candidate_ids": list(plan.selected_candidate_ids),
        }

    run_id = uuid4()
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
            evidence_fingerprint, content_checksum, status, idempotency_key
        ) VALUES (
            :pid, :rid, :cid, :wv, :sc, :cat, 'GBP',
            :bd, :kc, :sol, :opt, :se,
            :blim, :buse, :tdel, :tcons,
            :scnt, :ecnt, :pv, :pd, :cv,
            :efp, :chk, 'PENDING', :ik
        )
    """), {
        "pid": plan_id, "rid": run_id, "cid": cycle_id, "wv": world_version,
        "sc": scenario_id, "cat": category, "bd": business_date, "kc": knowledge_cutoff,
        "sol": plan.solver_used, "opt": plan.is_optimal_proven, "se": plan.states_evaluated,
        "blim": plan.budget_limit, "buse": plan.budget_used,
        "tdel": plan.total_delta_vs_baseline, "tcons": plan.total_conservative_delta,
        "scnt": len(selected_cands), "ecnt": len(updated),
        "pv": pol["policy_version"], "pd": pol_digest, "cv": CALCULATION_VERSION,
        "efp": ev_fp, "chk": chk, "ik": idempotency_key,
    })

    # Persist ONE independently traceable promotion.recommendation + reservation per selected line
    rec_id_by_cand: dict[str, UUID] = {}
    for c in updated:
        if not c.is_selected:
            continue
        act, reasons = decide_action(c, [c])
        line_ev_fp = compute_evidence_fingerprint({
            "plan_id": plan_id,
            "cycle_id": cycle_id,
            "candidate": c.model_dump(mode="python"),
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
        )
        rec_id_by_cand[c.candidate_id] = rec_id

    for c in updated:
        conn.execute(text("""
            INSERT INTO promotion.portfolio_line (
                line_id, plan_id, recommendation_id, candidate_id, sku, store_scope,
                window_start, window_end, budget_exposure, delta_vs_baseline, conservative_delta,
                eligible, is_selected, portfolio_rank, veto_reasons
            ) VALUES (
                :lid, :pid, :rid, :cid, :sku, :scope,
                :ws, :we, :exp, :del, :cdel,
                :elig, :sel, :rank, CAST(:veto AS jsonb)
            )
        """), {
            "lid": uuid4(), "pid": plan_id, "rid": rec_id_by_cand.get(c.candidate_id),
            "cid": c.candidate_id, "sku": c.sku, "scope": c.store_scope,
            "ws": c.window.start_date, "we": c.window.end_date,
            "exp": c.economics.budget_exposure, "del": c.economics.delta_vs_baseline,
            "cdel": c.economics.conservative_delta, "elig": c.eligible,
            "sel": c.is_selected, "rank": c.portfolio_rank,
            "veto": json.dumps(list(c.veto_reasons)),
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
    return {
        "persisted": True,
        "replayed": False,
        "plan_id": str(plan_id),
        "cycle_id": cycle_id,
        "solver_used": plan.solver_used,
        "is_optimal_proven": plan.is_optimal_proven,
        "budget_limit": str(plan.budget_limit),
        "budget_used": str(plan.budget_used),
        "selected_count": len(selected_cands),
        "evaluated_count": len(updated),
        "total_delta_vs_baseline": str(plan.total_delta_vs_baseline),
        "selected_candidate_ids": list(plan.selected_candidate_ids),
        "recommendation_ids": {k: str(v) for k, v in rec_id_by_cand.items()},
        "evidence_fingerprint": ev_fp,
        "content_checksum": chk,
    }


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
    # Static WHERE predicates only; all filter values bound via params.
    rows = conn.execute(
        text(f"SELECT * FROM promotion.portfolio_plan {where} ORDER BY created_at DESC LIMIT :lim OFFSET :off"),  # nosec B608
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
