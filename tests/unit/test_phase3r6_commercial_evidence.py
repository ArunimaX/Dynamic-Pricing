"""Phase 3-R6 unit regressions covering all three R5 review findings and all valid R4 cases."""
from datetime import date
from decimal import Decimal as D
from uuid import UUID

import pytest

from agents.commercial.graph import run_commercial_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.forecasting import FinancialStatus


def _decide(**overrides):
    kw = dict(
        world_version="review", scenario_id="baseline", origin_date=date(2026, 11, 29),
        sku="SNK-004", category="snacks", location_scope="NATIONAL",
        current_price=D(10), unit_cost=D(6), match_price=D(10),
        available_inventory=100, hold_demand=100, match_demand=100,
        forecast_run_id=UUID(int=2), forecast_source="PERSISTED_FORECAST",
    )
    kw.update(overrides)
    return run_commercial_agent(**kw)["recommendation"]


def _alt(rec, action: str):
    return next(a for a in rec.alternatives if a.action_type.value == action)


def test_r6_ungrounded_transfer_qty_blocked_and_never_wins():
    rec = _decide(
        location_stock={"B": 50}, location_demand={"B": 100}, available_inventory=50,
        transfer_qty=50, transfer_lines=None, transfer_cost_low=D(5), transfer_cost_high=D(5),
    )
    assert rec.selected_action != CommercialActionType.MATCH_WITH_TRANSFER
    assert rec.selected_action != CommercialActionType.HOLD_WITH_TRANSFER
    assert rec.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert rec.escalation_required is True
    assert "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED" in rec.reason_codes
    tx = _alt(rec, "HOLD_WITH_TRANSFER")
    assert tx.admissible is False
    assert tx.stock_feasible is False
    assert tx.expected_fulfilled_units == 0
    assert tx.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    assert "UNGROUNDED_TRANSFER_QUANTITY_BLOCKED" in tx.reason_codes


def test_r6_contradictory_transfer_qty_and_missing_network_evidence_blocked():
    r_qty = _decide(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        transfer_qty=40, transfer_lines=[("A", "B", 50, True)],
        transfer_cost_low=D(5), transfer_cost_high=D(5),
    )
    assert r_qty.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert r_qty.escalation_required is True
    assert "CONTRADICTORY_TRANSFER_PLAN_QTY" in r_qty.reason_codes
    assert _alt(r_qty, "HOLD_WITH_TRANSFER").admissible is False

    r_nonet = _decide(
        transfer_qty=50, transfer_lines=[("A", "B", 50, True)],
        transfer_cost_low=D(5), transfer_cost_high=D(5),
    )
    assert r_nonet.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert "MISSING_NETWORK_EVIDENCE_FOR_TRANSFER" in r_nonet.reason_codes
    assert _alt(r_nonet, "HOLD_WITH_TRANSFER").admissible is False


def test_r6_hold_contradictory_direct_input_rejected_and_consistent_baseline_is_zero():
    with pytest.raises(ValueError, match="CONTRADICTORY_HOLD_DEMAND"):
        _decide(
            location_stock={"A": 100, "B": 100},
            location_demand={"A": 75, "B": 75},
            hold_demand=100, match_demand=100, available_inventory=200,
        )

    rec = _decide(
        location_stock={"A": 100, "B": 100},
        location_demand={"A": 50, "B": 50},
        hold_demand=100, match_demand=100, available_inventory=200,
    )
    hold = _alt(rec, "HOLD_CURRENT_PRICE")
    assert hold.expected_fulfilled_units == 100
    assert hold.expected_product_contribution == D("400.00")
    assert hold.incremental_contribution_vs_hold == D("0.00")


def test_r6_multistore_match_explicit_split_and_blocked_aggregate():
    # Without split: MUST block MATCH_COMPETITOR instead of silently scoring 100 fulfilled / -100.00
    blocked = _decide(
        location_stock={"A": 100, "B": 100},
        location_demand={"A": 50, "B": 50},
        hold_demand=100, match_demand=150, available_inventory=200,
        match_price=D(9),
    )
    mb = _alt(blocked, "MATCH_COMPETITOR")
    assert mb.admissible is False
    assert mb.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    assert mb.expected_fulfilled_units == 0
    assert mb.net_incremental_impact_low is None
    assert "MISSING_MATCH_LOCATION_DEMAND_SPLIT" in mb.reason_codes
    assert blocked.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert blocked.escalation_required is True

    # With explicit split A=75, B=75: HOLD £400, MATCH £450, net +£50 before extra costs
    valid = _decide(
        location_stock={"A": 100, "B": 100},
        location_demand={"A": 50, "B": 50},
        match_location_demand={"A": 75, "B": 75},
        hold_demand=100, match_demand=150, available_inventory=200,
        match_price=D(9),
    )
    hold = _alt(valid, "HOLD_CURRENT_PRICE")
    mv = _alt(valid, "MATCH_COMPETITOR")
    assert hold.expected_product_contribution == D("400.00")
    assert mv.expected_fulfilled_units == 150
    assert mv.expected_product_contribution == D("450.00")
    assert mv.net_incremental_impact_low == D("50.00")
    assert valid.selected_action == CommercialActionType.MATCH_COMPETITOR
    assert valid.evidence_snapshot["match_location_demand"] == {"A": 75, "B": 75}

    # Contradictory match_location_demand sum rejected loudly
    with pytest.raises(ValueError, match="CONTRADICTORY_MATCH_DEMAND"):
        _decide(
            location_stock={"A": 100, "B": 100},
            location_demand={"A": 50, "B": 50},
            match_location_demand={"A": 60, "B": 60},
            hold_demand=100, match_demand=150, available_inventory=200,
            match_price=D(9),
        )


def test_r6_same_price_transfer_labeled_inventory_intervention():
    rec = _decide(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        hold_demand=100, match_demand=100, match_price=D(10),
        transfer_qty=50, transfer_lines=[("A", "B", 50, True)],
        transfer_cost_low=D(5), transfer_cost_high=D(5),
    )
    assert rec.selected_action == CommercialActionType.HOLD_WITH_TRANSFER
    assert "INVENTORY_INTERVENTION_SAME_PRICE" in rec.reason_codes
    assert "inventory intervention" in rec.explanation.lower()


def test_r6_evidence_snapshot_binds_all_material_inputs():
    r1 = _decide(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        match_location_demand={"A": 50, "B": 50},
        transfer_qty=50, transfer_lines=[("A", "B", 50, True)],
        transfer_cost_low=D(250), transfer_cost_high=D(250),
    )
    r2 = _decide(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        match_location_demand={"A": 50, "B": 50},
        transfer_qty=50, transfer_lines=[("A", "B", 50, False)],
        transfer_cost_low=D(250), transfer_cost_high=D(250),
    )
    assert r1.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert r2.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert r1.evidence_fingerprint != r2.evidence_fingerprint
    assert r1.content_checksum != r2.content_checksum
    assert r1.evidence_snapshot["reconciliation"]["hold_with_transfer"]["in_transit_qty"] == 0
    assert r2.evidence_snapshot["reconciliation"]["hold_with_transfer"]["in_transit_qty"] == 50
    assert "policy_digest" in r1.evidence_snapshot
