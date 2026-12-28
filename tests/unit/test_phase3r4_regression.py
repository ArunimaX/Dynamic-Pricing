"""Phase 3-R4 regression tests for shared worker registry and neutral HOLD preference."""
from decimal import Decimal

from contracts.commercial_decisions import CommercialActionType
from engines.commercial_decision import evaluate_commercial_alternative, select_commercial_action
from scripts.event_worker import build_default_consumer_handlers


def test_r4_shared_consumer_registry_non_empty_and_complete():
    reg = build_default_consumer_handlers()
    assert "commodity_intelligence_agent.v1" in reg
    assert "inventory_allocation_agent.v1" in reg
    assert "promotion_optimization_agent.v1" in reg
    assert "commercial_decision_agent.v1" in reg
    assert len(reg) == 4


def test_r4_neutral_intervention_prefers_hold_without_spurious_escalation():
    hold = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
    )
    noop = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
    )
    chosen, esc, codes = select_commercial_action([hold, noop])
    assert chosen.action_type == CommercialActionType.HOLD_CURRENT_PRICE
    assert esc is False
    assert "NEUTRAL_INTERVENTION_HOLD_PREFERRED" in codes


def test_r4_forecast_run_id_changes_fingerprint_and_network_conservation_in_graph():
    from datetime import date
    from uuid import UUID
    from agents.commercial.graph import run_commercial_agent

    kw = dict(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"), match_price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        hold_demand=100, match_demand=100, available_inventory=100,
        forecast_source="PERSISTED_FORECAST",
    )
    r1 = run_commercial_agent(**kw, forecast_run_id=UUID(int=2))["recommendation"]
    r2 = run_commercial_agent(**kw, forecast_run_id=UUID(int=3))["recommendation"]
    assert r1.evidence_fingerprint != r2.evidence_fingerprint
    assert r1.content_checksum != r2.content_checksum

    # Mandatory fixture inside live Commercial Agent graph:
    # A: stock=100, demand=50; B: stock=0, demand=50 -> 50 without transfer, 100 with timely, 50 with late
    loc_kw = dict(kw, location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50})
    r_none = run_commercial_agent(**loc_kw)["recommendation"]
    hold_none = next(a for a in r_none.alternatives if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE)
    assert hold_none.expected_fulfilled_units == 50

    r_timely = run_commercial_agent(**loc_kw, transfer_lines=[("A", "B", 50, True)], transfer_cost_low=Decimal("5.00"), transfer_cost_high=Decimal("5.00"))["recommendation"]
    tx_timely = next(a for a in r_timely.alternatives if a.action_type == CommercialActionType.HOLD_WITH_TRANSFER)
    assert tx_timely.expected_fulfilled_units == 100

    r_late = run_commercial_agent(**loc_kw, transfer_lines=[("A", "B", 50, False)], transfer_cost_low=Decimal("5.00"), transfer_cost_high=Decimal("5.00"))["recommendation"]
    tx_late = next(a for a in r_late.alternatives if a.action_type == CommercialActionType.HOLD_WITH_TRANSFER)
    assert tx_late.expected_fulfilled_units == 50
