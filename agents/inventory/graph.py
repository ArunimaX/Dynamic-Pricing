"""LangGraph orchestration for the Inventory Allocation Agent (Phase 2D-7).

Rules:
- Never imports other agents or `mockworld`.
- All math comes from `engines/allocation.py`.
- Deterministic grounded template explanations (no LLM required for CI).
- Never executes stock movements (`DISABLED_NO_STOCK_MOVED`).
"""
from datetime import UTC, date, datetime, timedelta
from uuid import UUID, uuid4

from langgraph.graph import END, StateGraph

from agents.inventory.state import InventoryAgentState
from contracts.forecasting import RiskClassification
from contracts.inventory_recommendations import (
    DonorLocationState,
    InventoryActionType,
    InventoryRecStatus,
    InventoryRecommendation,
    RecipientDemandState,
)
from engines.allocation import (
    ALLOCATION_ENGINE_VERSION,
    compute_evidence_fp,
    evaluate_transfer_impact,
    optimize_allocation,
)

AGENT_VERSION = "inv-agent@1.0.0"
POLICY_VERSION = "inventory_allocation@1.0.0"


def _optimize_node(state: InventoryAgentState) -> InventoryAgentState:
    plan = optimize_allocation(
        sku=state["sku"],
        donors=state["donors"],
        recipients=state["recipients"],
        case_pack_qty=state.get("case_pack_qty", 10),
        allowed_edges=state.get("allowed_edges"),
    )
    return {**state, "plan": plan}


def _evaluate_and_build_node(state: InventoryAgentState) -> InventoryAgentState:
    plan = state["plan"]
    rec_map = {r.location_id: r for r in state["recipients"]}
    recs: list[InventoryRecommendation] = []
    expires = datetime.now(UTC) + timedelta(days=7)

    if not plan.lines:
        for r in state["recipients"]:
            if r.required_qty <= 0:
                action = InventoryActionType.HOLD
                risk_cls = RiskClassification.LOW
                expl = f"ESTIMATE: {state['sku']} at {r.location_id} has sufficient available stock ({r.commercially_available} >= {r.scenario_demand})."
            else:
                action = InventoryActionType.REVIEW_REQUIRED
                risk_cls = RiskClassification.HIGH
                expl = f"ESTIMATE: {state['sku']} at {r.location_id} is short {r.required_qty} units with no eligible donor capacity."
            ev_fp = compute_evidence_fp({
                "wv": state["world_version"], "sc": state["scenario_id"],
                "sku": state["sku"], "dst": r.location_id, "origin": state["origin_date"].isoformat(),
                "action": action.value, "req": r.required_qty, "phys": r.physical_stock,
            })
            chk = compute_evidence_fp({"ev_fp": ev_fp, "action": action.value, "qty": 0})
            imp = evaluate_transfer_impact(plan=plan, unit_contribution_margin=r.unit_contribution_margin, avoided_lost_units=0)
            recs.append(InventoryRecommendation(
                recommendation_id=uuid4(), run_id=state["run_id"],
                world_version=state["world_version"], scenario_id=state["scenario_id"],
                sku=state["sku"], source_location_id=None, destination_location_id=r.location_id,
                origin_date=state["origin_date"], action_type=action, proposed_qty=0,
                residual_shortage_qty=r.required_qty, case_pack_qty=state.get("case_pack_qty", 10),
                stock_feasible=plan.stock_feasible, risk_classification=risk_cls, impact=imp,
                status=InventoryRecStatus.PENDING, explanation=expl,
                policy_version=POLICY_VERSION, calculation_version=ALLOCATION_ENGINE_VERSION,
                evidence_fingerprint=ev_fp, content_checksum=chk, expires_at=expires,
                reason_codes=plan.reason_codes,
                assumptions=("ASSUMPTION: Synthetic MVP parameters; no stock movement executes on approval.",),
            ))
    else:
        # Phase 2E-0D: line-level financial attribution (avoid double-counting full plan cost!)
        rem_need_by_rec = {r.location_id: r.required_qty for r in state["recipients"]}
        for ln in plan.lines:
            r = rec_map[ln.destination_location_id]
            rem_need = rem_need_by_rec[ln.destination_location_id]
            avoided = min(ln.quantity, rem_need)
            rem_need_by_rec[ln.destination_location_id] = max(0, rem_need - avoided)
            line_plan = plan.model_copy(update={
                "lines": (ln,),
                "total_allocated_qty": ln.quantity,
                "total_transfer_cost_low": ln.transfer_cost_low,
                "total_transfer_cost_high": ln.transfer_cost_high,
            })
            imp = evaluate_transfer_impact(
                plan=line_plan, unit_contribution_margin=r.unit_contribution_margin, avoided_lost_units=avoided,
            )
            action = InventoryActionType.TRANSFER if plan.stock_feasible else InventoryActionType.REVIEW_REQUIRED
            risk_cls = RiskClassification.MODERATE if plan.stock_feasible else RiskClassification.HIGH
            ev_fp = compute_evidence_fp({
                "wv": state["world_version"], "sc": state["scenario_id"],
                "sku": state["sku"], "src": ln.source_location_id, "dst": ln.destination_location_id,
                "origin": state["origin_date"].isoformat(), "qty": ln.quantity,
                "req": r.required_qty, "phys": r.physical_stock, "res": r.reserved_stock,
            })
            chk = compute_evidence_fp({"ev_fp": ev_fp, "action": action.value, "qty": ln.quantity})
            expl = (
                f"ESTIMATE: Propose {action.value} of {ln.quantity} units of {state['sku']} "
                f"from {ln.source_location_id} to {ln.destination_location_id} "
                f"(need={r.required_qty}, feasible={plan.stock_feasible}, financial={imp.financial_status.value})."
            )
            recs.append(InventoryRecommendation(
                recommendation_id=uuid4(), run_id=state["run_id"],
                world_version=state["world_version"], scenario_id=state["scenario_id"],
                sku=state["sku"], source_location_id=ln.source_location_id,
                destination_location_id=ln.destination_location_id,
                origin_date=state["origin_date"], action_type=action, proposed_qty=ln.quantity,
                residual_shortage_qty=plan.remaining_shortage_qty, case_pack_qty=ln.case_pack_qty,
                stock_feasible=plan.stock_feasible, risk_classification=risk_cls, impact=imp,
                status=InventoryRecStatus.PENDING, explanation=expl,
                policy_version=POLICY_VERSION, calculation_version=ALLOCATION_ENGINE_VERSION,
                evidence_fingerprint=ev_fp, content_checksum=chk, expires_at=expires,
                reason_codes=plan.reason_codes,
                assumptions=("ASSUMPTION: Transfer cost £0.12-£0.32/unit; approval does NOT move stock.",),
            ))

    return {**state, "recommendations": recs, "status": "COMPLETED"}


def build_inventory_graph():
    g = StateGraph(InventoryAgentState)
    g.add_node("optimize_allocation", _optimize_node)
    g.add_node("evaluate_and_build", _evaluate_and_build_node)
    g.set_entry_point("optimize_allocation")
    g.add_edge("optimize_allocation", "evaluate_and_build")
    g.add_edge("evaluate_and_build", END)
    return g.compile()


def run_allocation_agent(
    *,
    sku: str,
    world_version: str,
    scenario_id: str = "baseline",
    origin_date: date,
    donors: list[DonorLocationState],
    recipients: list[RecipientDemandState],
    case_pack_qty: int = 10,
    allowed_edges: set[tuple[str, str]] | None = None,
    run_id: UUID | None = None,
) -> InventoryAgentState:
    app = build_inventory_graph()
    initial: InventoryAgentState = {
        "run_id": run_id or uuid4(),
        "world_version": world_version,
        "scenario_id": scenario_id,
        "origin_date": origin_date,
        "sku": sku,
        "case_pack_qty": case_pack_qty,
        "donors": donors,
        "recipients": recipients,
        "allowed_edges": allowed_edges,
        "errors": [],
    }
    return app.invoke(initial)
