"""LangGraph orchestration for the Commercial Decision Agent (Phase 2E-7, TCS FR-4.06).

Rules:
- Never imports other agents or `mockworld`.
- All math comes from `engines/commercial_decision.py`.
- Deterministic grounded template explanations (no LLM required for CI).
- Never executes prices, stock transfers, or POs (`DISABLED_NO_COMMERCIAL_ACTION_EXECUTED`).
"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from langgraph.graph import END, StateGraph

from agents.commercial.state import CommercialAgentState
from contracts.commercial_decisions import (
    CommercialActionType,
    CommercialAlternative,
    CommercialRecStatus,
    CommercialRecommendation,
)
from contracts.forecasting import RiskClassification
from engines.commercial_decision import (
    COMMERCIAL_ENGINE_VERSION,
    compute_comm_fp,
    evaluate_commercial_alternative,
    select_commercial_action,
)

AGENT_VERSION = "comm-agent@1.0.0"
POLICY_VERSION = "commercial_decision@1.0.0"


def _evaluate_scenarios_node(state: CommercialAgentState) -> CommercialAgentState:
    cur_p = state["current_price"]
    match_p = state["match_price"]
    cost = state["unit_cost"]
    hold_dem = state["hold_demand"]
    match_dem = state["match_demand"]
    avail = state["available_inventory"]
    t_qty = state.get("transfer_qty", 0)
    t_lo = state.get("transfer_cost_low")
    t_hi = state.get("transfer_cost_high")
    halo_unit = state.get("kvi_halo_margin_per_extra_unit", Decimal("0.00"))

    hold_fulfilled = min(hold_dem, avail)
    hold_contrib = (cur_p - cost) * hold_fulfilled

    hold_alt = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=cur_p, unit_cost=cost, expected_demand_units=hold_dem,
        available_inventory_units=avail, hold_product_contribution=hold_contrib,
    )
    extra_units_match = max(0, min(match_dem, avail) - hold_fulfilled)
    match_alt = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=match_p, unit_cost=cost, expected_demand_units=match_dem,
        available_inventory_units=avail, hold_product_contribution=hold_contrib,
        incremental_halo_margin=halo_unit * extra_units_match,
    )
    alts: list[CommercialAlternative] = [hold_alt, match_alt]

    if t_qty > 0:
        extra_units_t = max(0, min(match_dem, avail + t_qty) - hold_fulfilled)
        match_t_alt = evaluate_commercial_alternative(
            action_type=CommercialActionType.MATCH_WITH_TRANSFER,
            price=match_p, unit_cost=cost, expected_demand_units=match_dem,
            available_inventory_units=avail + t_qty, hold_product_contribution=hold_contrib,
            incremental_halo_margin=halo_unit * extra_units_t,
            transfer_cost_low=t_lo, transfer_cost_high=t_hi,
            requires_transfer_cost=True,
        )
        alts.append(match_t_alt)

    return {**state, "alternatives": alts}


def _select_and_build_node(state: CommercialAgentState) -> CommercialAgentState:
    alts = state["alternatives"]
    chosen, esc, codes = select_commercial_action(alts)
    hold_alt = next(a for a in alts if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE)

    # Phase 2E-F (F03): FULL counterfactual reevaluation with zero halo!
    assumption_sensitive = False
    codes_list = list(codes)
    if state.get("kvi_halo_margin_per_extra_unit", Decimal("0")) > Decimal("0"):
        cf_state = {**state, "kvi_halo_margin_per_extra_unit": Decimal("0.00")}
        cf_alts = _evaluate_scenarios_node(cf_state)["alternatives"]
        cf_chosen, _, _ = select_commercial_action(cf_alts)
        if cf_chosen.action_type != chosen.action_type:
            assumption_sensitive = True
            codes_list.append("HALO_ASSUMPTION_DECISION_REVERSAL")
    codes = tuple(codes_list)

    rev_delta = chosen.expected_revenue - hold_alt.expected_revenue
    gm_delta = chosen.incremental_contribution_vs_hold
    risk_cls = RiskClassification.HIGH if (esc or not chosen.stock_feasible) else (RiskClassification.MODERATE if assumption_sensitive else RiskClassification.LOW)

    ev_fp = compute_comm_fp({
        "wv": state["world_version"], "sc": state["scenario_id"],
        "sku": state["sku"], "loc": state.get("location_scope", "NATIONAL"),
        "origin": state["origin_date"].isoformat(),
        "cur_p": str(state["current_price"]), "match_p": str(state["match_price"]),
        "cost": str(state["unit_cost"]), "hold_d": state["hold_demand"],
        "match_d": state["match_demand"], "avail": state["available_inventory"],
        "t_qty": state.get("transfer_qty", 0),
        "t_lo": str(state.get("transfer_cost_low")), "t_hi": str(state.get("transfer_cost_high")),
        "halo": str(state.get("kvi_halo_margin_per_extra_unit", Decimal("0"))),
        "comp_ref": str(state["competitive_ref_id"]) if state.get("competitive_ref_id") else None,
        "inv_ref": str(state["inventory_ref_id"]) if state.get("inventory_ref_id") else None,
        "policy": POLICY_VERSION,
    })
    chk = compute_comm_fp({"ev_fp": ev_fp, "action": chosen.action_type.value})

    expl = (
        f"ESTIMATE: Recommended {chosen.action_type.value} for {state['sku']} "
        f"(rev_delta={rev_delta}, gm_delta={gm_delta}, net_low={chosen.net_incremental_impact_low}, "
        f"net_high={chosen.net_incremental_impact_high}, feasible={chosen.stock_feasible}, "
        f"financial={chosen.financial_status.value}, assumption_sensitive={assumption_sensitive})."
    )
    rec = CommercialRecommendation(
        recommendation_id=uuid4(),
        run_id=state["run_id"],
        world_version=state["world_version"],
        scenario_id=state["scenario_id"],
        sku=state["sku"],
        category=state["category"],
        location_scope=state.get("location_scope", "NATIONAL"),
        origin_date=state["origin_date"],
        selected_action=chosen.action_type,
        alternatives=tuple(alts),
        revenue_impact_vs_hold=rev_delta,
        gross_margin_impact_vs_hold=gm_delta,
        net_contribution_low=chosen.net_incremental_impact_low,
        net_contribution_high=chosen.net_incremental_impact_high,
        stock_feasible=chosen.stock_feasible,
        financial_status=chosen.financial_status,
        risk_classification=risk_cls,
        assumption_sensitive=assumption_sensitive,
        escalation_required=esc,
        status=CommercialRecStatus.PENDING,
        explanation=expl,
        competitive_ref_id=state.get("competitive_ref_id"),
        inventory_ref_id=state.get("inventory_ref_id"),
        policy_version=POLICY_VERSION,
        calculation_version=COMMERCIAL_ENGINE_VERSION,
        evidence_fingerprint=ev_fp,
        content_checksum=chk,
        expires_at=datetime.now(UTC) + timedelta(days=7),
        reason_codes=codes,
        assumptions=(
            "ASSUMPTION: KVI halo & elasticity are provisional synthetic assumptions (PA-01/PA-02).",
            "ASSUMPTION: Future Commodity, Promotion, and Customer Intent agents are NOT implemented.",
        ),
    )
    return {**state, "recommendation": rec, "status": "COMPLETED"}


def build_commercial_graph():
    g = StateGraph(CommercialAgentState)
    g.add_node("evaluate_scenarios", _evaluate_scenarios_node)
    g.add_node("select_and_build", _select_and_build_node)
    g.set_entry_point("evaluate_scenarios")
    g.add_edge("evaluate_scenarios", "select_and_build")
    g.add_edge("select_and_build", END)
    return g.compile()


def run_commercial_agent(
    *,
    sku: str,
    category: str,
    world_version: str,
    origin_date: date,
    current_price: Decimal,
    match_price: Decimal,
    unit_cost: Decimal,
    hold_demand: int,
    match_demand: int,
    available_inventory: int,
    transfer_qty: int = 0,
    transfer_cost_low: Decimal | None = None,
    transfer_cost_high: Decimal | None = None,
    kvi_halo_margin_per_extra_unit: Decimal = Decimal("0.00"),
    location_scope: str = "NATIONAL",
    scenario_id: str = "baseline",
    competitive_ref_id: UUID | None = None,
    inventory_ref_id: UUID | None = None,
    run_id: UUID | None = None,
) -> CommercialAgentState:
    app = build_commercial_graph()
    initial: CommercialAgentState = {
        "run_id": run_id or uuid4(),
        "world_version": world_version,
        "scenario_id": scenario_id,
        "origin_date": origin_date,
        "sku": sku,
        "category": category,
        "location_scope": location_scope,
        "current_price": current_price,
        "match_price": match_price,
        "unit_cost": unit_cost,
        "hold_demand": hold_demand,
        "match_demand": match_demand,
        "available_inventory": available_inventory,
        "transfer_qty": transfer_qty,
        "transfer_cost_low": transfer_cost_low,
        "transfer_cost_high": transfer_cost_high,
        "kvi_halo_margin_per_extra_unit": kvi_halo_margin_per_extra_unit,
        "competitive_ref_id": competitive_ref_id,
        "inventory_ref_id": inventory_ref_id,
    }
    return app.invoke(initial)
