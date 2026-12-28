"""Regression cases for simultaneous transfer plans and inconsistent scope."""
from datetime import date
from decimal import Decimal
from uuid import UUID
from engines.commercial_decision import compute_network_fulfillment


def test_simultaneous_plan_cannot_reuse_incoming_stock():
    lines = [("A","B",10,True), ("B","C",10,True)]
    for order in (lines, lines[::-1]):
        try:
            compute_network_fulfillment(location_stock={"A":10,"B":0,"C":0},
                                        location_demand={"C":10}, transfers=order)
        except ValueError as exc:
            assert "exceeds available donor stock" in str(exc)
        else:
            raise AssertionError("Plan borrowed incoming inventory")


def exercise_graph(run):
    base = dict(world_version="review", scenario_id="baseline",origin_date=date(2026,11,29),
                sku="SNK-004", category="snacks", location_scope="NATIONAL",current_price=Decimal(10),
                unit_cost=Decimal(6), match_price=Decimal(9), available_inventory=100,hold_demand=100,
                match_demand=100,forecast_run_id=UUID(int=2),forecast_source="PERSISTED_FORECAST",
                location_stock={"A":100,"B":0},location_demand={"A":50,"B":50},
                transfer_qty=50,transfer_lines=[("A","B",50,True)],
                transfer_cost_low=Decimal(5),transfer_cost_high=Decimal(5))
    for change, code in [
        ({"transfer_lines":[("A","B",50,"false")]}, "INVALID_TRANSFER_LINE_TYPE"),
        ({"transfer_lines":[("A","B",50.9,True)]}, "INVALID_TRANSFER_LINE_TYPE"),
        ({"match_location_demand":{"A":50,"C":50}}, "MISMATCHED_DEMAND_LOCATION_SCOPE"),
        ({"location_demand":{"A":50.2,"B":50}}, "NON_INTEGER_UNITS"),
    ]:
        try:
            run(base | change)
        except ValueError as exc:
            assert code in str(exc)
        else:
            raise AssertionError(code)
    rec = run(base | {"location_stock":{"A":100}})
    assert rec.selected_action.value == "HOLD_CURRENT_PRICE" and rec.escalation_required
    assert "MISSING_STORE_STOCK" in rec.reason_codes


def test_graph_rejects_malformed_plans():
    from agents.commercial.graph import run_commercial_agent
    exercise_graph(lambda kw: run_commercial_agent(**kw)["recommendation"])
