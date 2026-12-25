"""LangGraph orchestration for the Commodity Intelligence Agent (Phase 3E, TCS FR-4.01).

Rules:
- Never imports other agents or `mockworld`.
- All numerical work lives in `engines/commodity_*.py`.
- Works with zero LLM configured (deterministic grounded template explanation).
- Never executes procurement, supplier orders, stock moves, or retail prices.
"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from langgraph.graph import END, StateGraph

from agents.commodity.state import CommodityAgentState
from contracts.commodity import MarketSignalType, NormalizedQuote, ProductExposure
from contracts.commodity_recommendations import (
    CommodityActionType,
    CommodityRecStatus,
    CommodityRecommendation,
)
from contracts.forecasting import RiskClassification
from engines.commodity_cost import COST_ENGINE_VERSION, compute_product_cost_impact
from engines.commodity_forecasting import forecast_commodity_prices
from engines.commodity_market import compute_market_signal
from engines.commodity_opportunities import (
    classify_commodity_opportunity,
    compute_comm_intel_fp,
    run_pass_through_sensitivity,
)

AGENT_VERSION = "comm-intel@1.0.0"
POLICY_VERSION = "commodity_intelligence@1.0.0"


def _analyze_market_node(state: CommodityAgentState) -> CommodityAgentState:
    quotes = state.get("quotes") or []
    sig = compute_market_signal(
        commodity_id=state["commodity_id"],
        quotes=quotes,
        as_of_date=state["business_date"],
    )
    fc = forecast_commodity_prices(
        commodity_id=state["commodity_id"],
        quotes=quotes,
        origin_date=state["business_date"],
        horizon_days=14,
    )
    return {**state, "signal": sig, "forecast": fc}


def _estimate_cost_node(state: CommodityAgentState) -> CommodityAgentState:
    exp = state.get("exposure")
    quotes = sorted(
        [q for q in (state.get("quotes") or []) if q.commodity_id == state["commodity_id"] and q.effective_date <= state["business_date"]],
        key=lambda x: (x.effective_date, str(x.quote_id)),
    )
    old_p = quotes[0].normalized_price_gbp if len(quotes) >= 2 else (quotes[0].normalized_price_gbp if quotes else None)
    new_p = quotes[-1].normalized_price_gbp if quotes else None
    if exp is None:
        return {**state, "cost": None}  # type: ignore[typeddict-item]
    cost = compute_product_cost_impact(
        exposure=exp,
        previous_unit_cost=state["previous_unit_cost"],
        old_commodity_price_gbp=old_p,
        new_commodity_price_gbp=new_p,
        as_of_date=state["business_date"],
        inventory_coverage_days=state.get("inventory_coverage_days", 0),
    )
    sens = (
        run_pass_through_sensitivity(
            exposure=exp,
            signal=state["signal"],
            previous_unit_cost=state["previous_unit_cost"],
            old_commodity_price_gbp=old_p,
            new_commodity_price_gbp=new_p,
            as_of_date=state["business_date"],
            retail_price=state.get("retail_price"),
            estimated_volume=state.get("estimated_volume", 100),
        )
        if old_p is not None and new_p is not None
        else {"assumption_sensitive": False, "distinct_actions": [], "scenarios": {}}
    )
    return {**state, "cost": cost, "sensitivity": sens}


def _build_recommendation_node(state: CommodityAgentState) -> CommodityAgentState:
    sig = state["signal"]
    fc = state["forecast"]
    cost = state.get("cost")
    exp = state.get("exposure")
    sens = state.get("sensitivity") or {}
    now = datetime.now(UTC)
    kc = state.get("knowledge_cutoff") or now
    vol = state.get("estimated_volume", 100)

    if exp is None or cost is None:
        action = CommodityActionType.INSUFFICIENT_EVIDENCE
        alts = ()
        esc = True
        codes = ("MISSING_PRODUCT_EXPOSURE_MAPPING",)
        eq = "INSUFFICIENT"
        risk_cls = RiskClassification.HIGH
        asens = False
        cur_c = state.get("previous_unit_cost")
        fut_c = None
        u_sav = None
        t_sav = None
        eff_d = None
        expl = f"ESTIMATE: Insufficient exposure mapping for {state['sku']} / {state['commodity_id']}."
    else:
        action, alts, esc, codes = classify_commodity_opportunity(
            cost=cost,
            signal=sig,
            retail_price=state.get("retail_price"),
            estimated_volume=vol,
            candidate_markdown_price=state.get("candidate_markdown_price"),
            candidate_demand_units=state.get("candidate_demand_units"),
        )
        asens = bool(sens.get("assumption_sensitive", False))
        if asens and "PASS_THROUGH_ASSUMPTION_REVERSAL" not in codes:
            codes = (*codes, "PASS_THROUGH_ASSUMPTION_REVERSAL")
        eq = "INSUFFICIENT" if action == CommodityActionType.INSUFFICIENT_EVIDENCE else ("LOW" if sig.is_stale or fc.fallback_used else "MEDIUM")
        risk_cls = (
            RiskClassification.HIGH
            if esc or action in (CommodityActionType.COST_INCREASE_RISK, CommodityActionType.MARGIN_COMPRESSION_RISK, CommodityActionType.INSUFFICIENT_EVIDENCE)
            else (RiskClassification.MODERATE if asens else RiskClassification.LOW)
        )
        cur_c = cost.previous_unit_cost
        fut_c = cost.projected_unit_cost
        u_sav = cost.effective_saving_per_unit
        t_sav = (u_sav * Decimal(vol)).quantize(Decimal("0.01"))
        eff_d = cost.earliest_applicable_date
        expl = (
            f"ESTIMATE: {action.value} for {state['sku']} driven by {state['commodity_id']} "
            f"(signal={sig.signal_type.value}, current_cost={cur_c}, projected_cost={fut_c}, "
            f"unit_saving={u_sav}, total_saving={t_sav}, assumption_sensitive={asens})."
        )

    ev_fp = compute_comm_intel_fp({
        "wv": state["world_version"],
        "sc": state["scenario_id"],
        "sku": state["sku"],
        "cid": state["commodity_id"],
        "bd": state["business_date"].isoformat(),
        "qids": [str(x) for x in state.get("source_quote_ids", [])],
        "fx": str(state["fx_quote_id"]) if state.get("fx_quote_id") else None,
        "exp": exp.exposure_id if exp else None,
        "policy": POLICY_VERSION,
        "cur_c": str(cur_c),
        "fut_c": str(fut_c),
        "sig": sig.signal_type.value,
    })
    chk = compute_comm_intel_fp({"ev_fp": ev_fp, "action": action.value})

    rec = CommodityRecommendation(
        recommendation_id=uuid4(),
        agent_run_id=state["run_id"],
        agent_version=AGENT_VERSION,
        commodity_id=state["commodity_id"],
        sku=state["sku"],
        world_version=state["world_version"],
        scenario_id=state["scenario_id"],
        business_date=state["business_date"],
        knowledge_cutoff=kc,
        source_quote_ids=tuple(state.get("source_quote_ids", [])),
        fx_quote_id=state.get("fx_quote_id"),
        exposure_version=exp.exposure_id if exp else "missing",
        contract_version=(exp.contract_ref or "none") if exp else "none",
        policy_version=POLICY_VERSION,
        calculation_version=COST_ENGINE_VERSION,
        forecast_reference=f"{fc.model_id}@{fc.algorithm_version}:n={fc.sample_size}",
        current_unit_cost=cur_c,
        estimated_future_unit_cost=fut_c,
        potential_unit_saving=u_sav,
        estimated_volume=vol,
        estimated_total_saving=t_sav,
        effective_date=eff_d,
        estimated_margin_impact=t_sav,
        recommended_action=action,
        alternative_actions=alts,
        risk_classification=risk_cls,
        status=CommodityRecStatus.PENDING,
        explanation=expl,
        evidence_quality=eq,  # type: ignore[arg-type]
        reason_codes=codes,
        assumptions=(
            "ASSUMPTION: Synthetic commodity market feed and provisional pass-through parameters (CP-01..CP-08).",
            "ASSUMPTION: Approval authorizes review record ONLY; no procurement or price change executes.",
        ),
        assumption_sensitive=asens,
        escalation_required=esc,
        evidence_fingerprint=ev_fp,
        content_checksum=chk,
        created_at=now,
        expires_at=now + timedelta(days=7),
    )
    return {**state, "recommendation": rec, "status": "COMPLETED"}


def build_commodity_graph():
    g = StateGraph(CommodityAgentState)
    g.add_node("analyze_market", _analyze_market_node)
    g.add_node("estimate_cost", _estimate_cost_node)
    g.add_node("build_recommendation", _build_recommendation_node)
    g.set_entry_point("analyze_market")
    g.add_edge("analyze_market", "estimate_cost")
    g.add_edge("estimate_cost", "build_recommendation")
    g.add_edge("build_recommendation", END)
    return g.compile()


def run_commodity_agent(
    *,
    sku: str,
    commodity_id: str,
    world_version: str,
    business_date: date,
    previous_unit_cost: Decimal,
    quotes: list[NormalizedQuote],
    exposure: ProductExposure | None,
    retail_price: Decimal | None = None,
    estimated_volume: int = 100,
    inventory_coverage_days: int = 0,
    scenario_id: str = "baseline",
    knowledge_cutoff: datetime | None = None,
    source_quote_ids: list[UUID] | None = None,
    fx_quote_id: UUID | None = None,
    candidate_markdown_price: Decimal | None = None,
    candidate_demand_units: int | None = None,
    run_id: UUID | None = None,
) -> CommodityAgentState:
    app = build_commodity_graph()
    initial: CommodityAgentState = {
        "run_id": run_id or uuid4(),
        "world_version": world_version,
        "scenario_id": scenario_id,
        "business_date": business_date,
        "knowledge_cutoff": knowledge_cutoff or datetime.now(UTC),
        "sku": sku,
        "commodity_id": commodity_id,
        "previous_unit_cost": previous_unit_cost,
        "retail_price": retail_price,
        "estimated_volume": estimated_volume,
        "inventory_coverage_days": inventory_coverage_days,
        "exposure": exposure,
        "quotes": quotes,
        "source_quote_ids": source_quote_ids or [q.quote_id for q in quotes],
        "fx_quote_id": fx_quote_id,
        "candidate_markdown_price": candidate_markdown_price,
        "candidate_demand_units": candidate_demand_units,
    }
    return app.invoke(initial)
