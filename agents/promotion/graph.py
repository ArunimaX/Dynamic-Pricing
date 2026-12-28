"""Deterministic LangGraph workflow for the Promotion Optimization Agent (Phase 5-R3).

Fixes:
- Complete canonical evidence fingerprint including `price_match_active`, `business_date`,
  `knowledge_cutoff`, `category`, `currency`, `funding`, `policy_digest`, `calculation_version`,
  and full evaluated candidate + selected plan material.
- Multi-candidate evaluation inside LangGraph when `extra_candidates` or `candidate_grid_specs`
  are supplied (supports winning candidate outside index 0!).
- Rejects unsupported currencies before applying GBP policy thresholds.
- Never imports other agents or `mockworld`.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from langgraph.graph import END, StateGraph

from agents.promotion.state import PromotionState
from contracts.promotion import (
    FundingTerms,
    HalfOpenWindow,
    PromotionCandidate,
    PromotionRecommendation,
    compute_evidence_fingerprint,
    compute_recommendation_checksum,
)
from engines.promotion import (
    CALCULATION_VERSION,
    decide_action,
    evaluate_candidate_eligibility,
    generate_promotion_grid,
    load_promotion_policy,
    solve_promotion_portfolio,
)

AGENT_VERSION = "promotion_optimization_agent@2.0.0"


def _node_load_policy(state: PromotionState) -> PromotionState:
    pol, digest = load_promotion_policy()
    return {
        "policy": pol,
        "policy_version": pol["policy_version"],
        "policy_digest": digest,
    }


def _node_evaluate_candidates(state: PromotionState) -> PromotionState:
    pol = state["policy"]
    f_terms = state.get("funding") or FundingTerms()
    currency = state.get("currency") or f_terms.currency or "GBP"
    if currency != "GBP":
        raise ValueError(f"UNSUPPORTED_CURRENCY: GBP policy cannot evaluate currency {currency}")
    if f_terms.currency != currency:
        raise ValueError(f"CURRENCY_MISMATCH: funding currency {f_terms.currency} != {currency}")

    cid = f"{state['campaign_ref']}-rev{state['campaign_revision']}-{state['sku']}"
    primary = evaluate_candidate_eligibility(
        candidate_id=cid,
        sku=state["sku"],
        category=state["category"],
        store_scope=state["store_scope"],
        window=state["window"],
        regular_price=state["regular_price"],
        promo_price=state["promo_price"],
        unit_cost=state["unit_cost"],
        baseline_fulfilled_units=state["baseline_fulfilled_units"],
        expected_demand_units=state["expected_demand_units"],
        available_stock_units=state["available_stock_units"],
        incremental_fixed_cost=state.get("incremental_fixed_cost", Decimal("0.00")),
        cannibalization_cost=state.get("cannibalization_cost", Decimal("0.00")),
        funding=f_terms,
        currency=currency,
        price_match_active=state.get("price_match_active", False),
        policy=pol,
    )
    cands: list[PromotionCandidate] = [primary]

    # Optional multi-candidate / grid expansion (keeps caller-provided primary exact when no grid specs supplied)
    extra_cands = state.get("extra_candidates") or []
    for ec in extra_cands:
        cands.append(ec)
    if state.get("generate_grid"):
        raw_demand_map = state.get("grid_demand_by_discount")
        if not raw_demand_map:
            raise ValueError("GRID_DEMAND_EVIDENCE_REQUIRED: explicit scoped demand map required when generate_grid=True")
        demand_map: dict[Decimal, int] = {}
        for k, v in raw_demand_map.items():
            dk = Decimal(str(k)).normalize()
            if not dk.is_finite() or dk <= Decimal("0"):
                raise ValueError(f"INVALID_GRID_DISCOUNT: {k!r}")
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"INVALID_GRID_DEMAND: discount={k!r}, demand={v!r}")
            if dk in demand_map and demand_map[dk] != v:
                raise ValueError(f"CONFLICTING_DUPLICATE_DISCOUNT_KEY: {k!r}")
            demand_map[dk] = v
        grid_cands = generate_promotion_grid(
            sku=state["sku"],
            category=state["category"],
            store_scope=state["store_scope"],
            start_dates=(state["window"].start_date,),
            regular_price=state["regular_price"],
            unit_cost=state["unit_cost"],
            baseline_fulfilled_units=state["baseline_fulfilled_units"],
            expected_demand_by_discount=demand_map,
            available_stock_units=state["available_stock_units"],
            incremental_fixed_cost=state.get("incremental_fixed_cost", Decimal("0.00")),
            cannibalization_cost=state.get("cannibalization_cost", Decimal("0.00")),
            funding=f_terms,
            currency=currency,
            price_match_active=state.get("price_match_active", False),
            policy=pol,
            campaign_prefix=f"{state['campaign_ref']}-G",
        )
        seen = {c.candidate_id for c in cands}
        for gc in grid_cands:
            if gc.candidate_id not in seen:
                cands.append(gc)
                seen.add(gc.candidate_id)

    return {"candidates": cands}


def _node_solve_portfolio(state: PromotionState) -> PromotionState:
    pol = state["policy"]
    assm = pol["assumptions"]
    budget = Decimal(str(assm["PR-06_default_category_budget_gbp"]["value"]))
    cooldown = int(assm["PR-04_cooldown_days"]["value"])
    max_exact = int(assm["PR-10_max_candidates_exact_solver"]["value"])
    plan = solve_promotion_portfolio(state["candidates"], budget_limit=budget, cooldown_days=cooldown, max_exact=max_exact)
    return {"plan": plan}


def _node_build_recommendation(state: PromotionState) -> PromotionState:
    cands = state["candidates"]
    plan = state["plan"]
    selected_set = set(plan.selected_candidate_ids)
    # A single recommendation row cannot represent multiple budget commitments.
    if len(selected_set) > 1:
        raise ValueError("MULTIPLE_LINES_REQUIRE_PORTFOLIO_PERSISTENCE")
    if any((c.sku, c.category, c.store_scope) !=
           (state["sku"], state["category"], state["store_scope"]) for c in cands):
        raise ValueError("CANDIDATE_SCOPE_MISMATCH")
    # Mark is_selected + portfolio_rank truthfully across ALL candidates
    ranked = sorted(cands, key=lambda c: (-c.economics.delta_vs_baseline, -c.economics.conservative_delta, c.economics.budget_exposure, c.candidate_id))
    rank_map = {c.candidate_id: i + 1 for i, c in enumerate(ranked)}
    updated_cands = tuple(
        c.model_copy(update={"is_selected": c.candidate_id in selected_set, "portfolio_rank": rank_map[c.candidate_id]})
        for c in cands
    )
    chosen_cand = next((c for c in updated_cands if c.is_selected), updated_cands[0])
    selected_updated = next((c for c in updated_cands if c.is_selected), None)
    selected_id = selected_updated.candidate_id if selected_updated else None
    action, reasons = decide_action(selected_updated, list(updated_cands))
    econ = chosen_cand.economics
    f_terms = state.get("funding") or FundingTerms()

    ev_fp = compute_evidence_fingerprint({
        "world_version": state["world_version"],
        "scenario_id": state["scenario_id"],
        "campaign_ref": state["campaign_ref"],
        "campaign_revision": state["campaign_revision"],
        "category": state["category"],
        "sku": state["sku"],
        "store_scope": state["store_scope"],
        "business_date": state["business_date"],
        "knowledge_cutoff": state["knowledge_cutoff"],
        "window_start": chosen_cand.window.start_date,
        "window_end": chosen_cand.window.end_date,
        "currency": econ.currency,
        "price_match_active": bool(state.get("price_match_active", False)),
        "regular_price": state["regular_price"],
        "promo_price": chosen_cand.economics.promo_price,
        "unit_cost": state["unit_cost"],
        "baseline_fulfilled_units": state["baseline_fulfilled_units"],
        "expected_demand_units": chosen_cand.economics.expected_demand_units,
        "available_stock_units": state["available_stock_units"],
        "incremental_fixed_cost": state.get("incremental_fixed_cost", Decimal("0.00")),
        "cannibalization_cost": state.get("cannibalization_cost", Decimal("0.00")),
        "funding": f_terms.model_dump(mode="python"),
        "policy_version": state["policy_version"],
        "policy_digest": state["policy_digest"],
        "calculation_version": CALCULATION_VERSION,
        "selected_candidate_ids": list(plan.selected_candidate_ids),
        "evaluated_candidate_count": len(updated_cands),
        "evaluated_candidates": [c.model_dump(mode="python") for c in sorted(
            updated_cands, key=lambda item: item.candidate_id
        )],
        "evidence_ids": list(state.get("evidence_ids", ())),
    })
    rec_id = uuid4()
    expl = (
        f"Campaign {state['campaign_ref']} (rev {state['campaign_revision']}) for {state['sku']} "
        f"[{chosen_cand.window.start_date}..{chosen_cand.window.end_date}): action={action.value}, "
        f"selected={selected_id or 'NONE'} (of {len(updated_cands)} evaluated). "
        f"ESTIMATE net contribution {econ.currency} {econ.net_contribution} vs baseline {econ.currency} {econ.baseline_contribution} "
        f"(delta {econ.currency} {econ.delta_vs_baseline}). Break-even={econ.break_even_units} units, "
        f"stock={econ.available_stock_units} units, fulfilled={econ.fulfilled_units} units. "
        f"Execution status: DISABLED_NO_PROMOTION_EXECUTED."
    )
    chk = compute_recommendation_checksum({
        "recommendation_id": rec_id,
        "action": action.value,
        "selected_candidate_id": selected_id,
        "delta_vs_baseline": econ.delta_vs_baseline,
        "net_contribution": econ.net_contribution,
        "evidence_fingerprint": ev_fp,
        "policy_digest": state["policy_digest"],
    })
    rec = PromotionRecommendation(
        recommendation_id=rec_id,
        run_id=state["run_id"],
        world_version=state["world_version"],
        scenario_id=state["scenario_id"],
        campaign_ref=state["campaign_ref"],
        campaign_revision=state["campaign_revision"],
        category=state["category"],
        sku=state["sku"],
        store_scope=state["store_scope"],
        business_date=state["business_date"],
        knowledge_cutoff=state["knowledge_cutoff"],
        window=chosen_cand.window,
        action=action,
        recommended_discount_pct=chosen_cand.discount_pct,
        recommended_promo_price=econ.promo_price,
        regular_price=econ.regular_price,
        currency=econ.currency,
        net_contribution=econ.net_contribution,
        delta_vs_baseline=econ.delta_vs_baseline,
        conservative_delta=econ.conservative_delta,
        upside_delta=econ.upside_delta,
        break_even_units=econ.break_even_units,
        first_strictly_profitable_units=econ.first_strictly_profitable_units,
        available_stock_units=econ.available_stock_units,
        fulfilled_units=econ.fulfilled_units,
        unmet_demand_units=econ.unmet_demand_units,
        funding_applied=econ.verified_funding_applied,
        incremental_fixed_cost=econ.incremental_fixed_cost,
        requires_escalation=chosen_cand.requires_escalation if selected_updated is not None else False,
        reason_codes=reasons,
        alternatives=updated_cands,
        explanation=expl,
        policy_version=state["policy_version"],
        policy_digest=state["policy_digest"],
        calculation_version=CALCULATION_VERSION,
        evidence_ids=state.get("evidence_ids", ()),
        evidence_fingerprint=ev_fp,
        content_checksum=chk,
    )
    return {"recommendation": rec, "candidates": list(updated_cands), "status": "SUCCEEDED"}


def build_promotion_graph():
    g = StateGraph(PromotionState)
    g.add_node("load_policy", _node_load_policy)
    g.add_node("evaluate_candidates", _node_evaluate_candidates)
    g.add_node("solve_portfolio", _node_solve_portfolio)
    g.add_node("build_recommendation", _node_build_recommendation)
    g.set_entry_point("load_policy")
    g.add_edge("load_policy", "evaluate_candidates")
    g.add_edge("evaluate_candidates", "solve_portfolio")
    g.add_edge("solve_portfolio", "build_recommendation")
    g.add_edge("build_recommendation", END)
    return g.compile()


_GRAPH = build_promotion_graph()


def run_promotion_agent(
    *,
    world_version: str,
    scenario_id: str,
    campaign_ref: str,
    campaign_revision: int = 1,
    category: str,
    sku: str,
    store_scope: str,
    business_date: date,
    knowledge_cutoff: datetime,
    window: HalfOpenWindow,
    regular_price: Decimal,
    promo_price: Decimal,
    unit_cost: Decimal,
    baseline_fulfilled_units: int,
    expected_demand_units: int,
    available_stock_units: int,
    incremental_fixed_cost: Decimal = Decimal("0.00"),
    cannibalization_cost: Decimal = Decimal("0.00"),
    funding: FundingTerms | None = None,
    currency: str = "GBP",
    price_match_active: bool = False,
    evidence_ids: tuple[str, ...] = (),
    generate_grid: bool = False,
    grid_demand_by_discount: dict[Decimal, int] | None = None,
    extra_candidates: list[PromotionCandidate] | None = None,
    run_id: UUID | None = None,
) -> PromotionState:
    init: PromotionState = {
        "run_id": run_id or uuid4(),
        "world_version": world_version,
        "scenario_id": scenario_id,
        "campaign_ref": campaign_ref,
        "campaign_revision": campaign_revision,
        "category": category,
        "sku": sku,
        "store_scope": store_scope,
        "business_date": business_date,
        "knowledge_cutoff": knowledge_cutoff,
        "window": window,
        "regular_price": regular_price,
        "promo_price": promo_price,
        "unit_cost": unit_cost,
        "baseline_fulfilled_units": baseline_fulfilled_units,
        "expected_demand_units": expected_demand_units,
        "available_stock_units": available_stock_units,
        "incremental_fixed_cost": incremental_fixed_cost,
        "cannibalization_cost": cannibalization_cost,
        "funding": funding or FundingTerms(currency=currency),
        "currency": currency,
        "price_match_active": price_match_active,
        "evidence_ids": evidence_ids,
        "generate_grid": generate_grid,
        "grid_demand_by_discount": grid_demand_by_discount or {},
        "extra_candidates": extra_candidates or [],
    }
    return _GRAPH.invoke(init)
