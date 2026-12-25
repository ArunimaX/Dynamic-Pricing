"""Phase 3-R7 permanent regression tests covering the 4-option economic oracle and strict validation."""
from datetime import date
from decimal import Decimal as D
from uuid import UUID

import pytest

from agents.commercial.graph import run_commercial_agent
from contracts.commercial_decisions import CommercialActionType, CommercialAlternative
from contracts.forecasting import FinancialStatus
from engines.commercial_decision import evaluate_commercial_alternative


def _oracle_kwargs(**overrides):
    kw = dict(
        world_version="review", scenario_id="baseline", origin_date=date(2026, 11, 29),
        sku="SNK-004", category="snacks", location_scope="NATIONAL",
        current_price=D(10), unit_cost=D(6), match_price=D(9),
        available_inventory=100, hold_demand=100, match_demand=100,
        forecast_run_id=UUID(int=2), forecast_source="PERSISTED_FORECAST",
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        transfer_qty=50, transfer_lines=[("A", "B", 50, True)],
        transfer_cost_low=D(5), transfer_cost_high=D(5),
    )
    kw.update(overrides)
    return kw


def _alt(rec, action: CommercialActionType):
    return next(a for a in rec.alternatives if a.action_type == action)


def test_r7_four_option_economic_oracle_selects_hold_with_transfer():
    rec = run_commercial_agent(**_oracle_kwargs())["recommendation"]
    actions = [a.action_type for a in rec.alternatives]
    assert actions == [
        CommercialActionType.HOLD_CURRENT_PRICE,
        CommercialActionType.HOLD_WITH_TRANSFER,
        CommercialActionType.MATCH_COMPETITOR,
        CommercialActionType.MATCH_WITH_TRANSFER,
    ]
    hold = _alt(rec, CommercialActionType.HOLD_CURRENT_PRICE)
    h_tx = _alt(rec, CommercialActionType.HOLD_WITH_TRANSFER)
    match = _alt(rec, CommercialActionType.MATCH_COMPETITOR)
    m_tx = _alt(rec, CommercialActionType.MATCH_WITH_TRANSFER)

    assert (hold.price, hold.expected_fulfilled_units, hold.expected_product_contribution, hold.net_incremental_impact_low) == (D(10), 50, D("200.00"), D("0.00"))
    assert (h_tx.price, h_tx.expected_fulfilled_units, h_tx.expected_product_contribution, h_tx.net_incremental_impact_low) == (D(10), 100, D("400.00"), D("195.00"))
    assert (match.price, match.expected_fulfilled_units, match.expected_product_contribution, match.net_incremental_impact_low) == (D(9), 50, D("150.00"), D("-50.00"))
    assert (m_tx.price, m_tx.expected_fulfilled_units, m_tx.expected_product_contribution, m_tx.net_incremental_impact_low) == (D(9), 100, D("300.00"), D("95.00"))
    assert rec.selected_action == CommercialActionType.HOLD_WITH_TRANSFER
    assert rec.net_contribution_low == D("195.00")
    assert rec.escalation_required is True


def test_r7_no_duplicate_options_when_prices_and_demand_equal():
    rec = run_commercial_agent(**_oracle_kwargs(match_price=D(10)))["recommendation"]
    actions = [a.action_type for a in rec.alternatives]
    assert actions == [CommercialActionType.HOLD_CURRENT_PRICE, CommercialActionType.HOLD_WITH_TRANSFER]
    assert rec.selected_action == CommercialActionType.HOLD_WITH_TRANSFER
    assert rec.net_contribution_low == D("195.00")


def test_r7_explicit_zero_qty_negative_qty_and_inverted_cost_bounds_blocked():
    r_zero = run_commercial_agent(**_oracle_kwargs(transfer_qty=0))["recommendation"]
    assert r_zero.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert r_zero.escalation_required is True
    assert "CONTRADICTORY_TRANSFER_PLAN_QTY" in r_zero.reason_codes

    r_neg = run_commercial_agent(**_oracle_kwargs(transfer_qty=-5))["recommendation"]
    assert r_neg.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert "INVALID_TRANSFER_QTY" in r_neg.reason_codes

    r_inv = run_commercial_agent(**_oracle_kwargs(transfer_cost_low=D(15), transfer_cost_high=D(5)))["recommendation"]
    assert r_inv.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert r_inv.escalation_required is True
    assert "INVALID_TRANSFER_COST_INTERVAL" in r_inv.reason_codes

    r_nan = run_commercial_agent(**_oracle_kwargs(transfer_cost_low=D("NaN"), transfer_cost_high=D(5)))["recommendation"]
    assert r_nan.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert "INVALID_TRANSFER_COST_INTERVAL" in r_nan.reason_codes

    r_omitted = run_commercial_agent(**_oracle_kwargs(transfer_qty=None))["recommendation"]
    assert r_omitted.selected_action == CommercialActionType.HOLD_WITH_TRANSFER


def test_r7_incomplete_national_demand_blocks_actionable_transfer():
    rec = run_commercial_agent(**_oracle_kwargs(
        evidence_issues=("MISSING_DEMAND_STORE:C",),
        forecast_missing_periods={"C": 7},
    ))["recommendation"]
    assert rec.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    assert rec.escalation_required is True
    assert "INCOMPLETE_NATIONAL_DEMAND_BLOCKED" in rec.reason_codes
    assert _alt(rec, CommercialActionType.HOLD_WITH_TRANSFER).admissible is False
    assert _alt(rec, CommercialActionType.MATCH_WITH_TRANSFER).admissible is False


def test_r7_contract_and_engine_reject_inverted_negative_nonfinite_bounds():
    with pytest.raises(ValueError, match="INVALID_COST_INTERVAL"):
        evaluate_commercial_alternative(
            action_type=CommercialActionType.HOLD_WITH_TRANSFER,
            price=D(10), unit_cost=D(6), expected_demand_units=100, available_inventory_units=100,
            hold_product_contribution=D(200), transfer_cost_low=D(15), transfer_cost_high=D(5),
        )
    with pytest.raises(ValueError, match="NON_FINITE_VALUE"):
        evaluate_commercial_alternative(
            action_type=CommercialActionType.HOLD_WITH_TRANSFER,
            price=D(10), unit_cost=D(6), expected_demand_units=100, available_inventory_units=100,
            hold_product_contribution=D(200), transfer_cost_low=D("Infinity"), transfer_cost_high=D(5),
        )
    with pytest.raises(ValueError, match="transfer_cost_low"):
        CommercialAlternative(
            action_type=CommercialActionType.HOLD_WITH_TRANSFER,
            price=D(10), unit_cost=D(6), expected_demand_units=100, available_inventory_units=100,
            expected_fulfilled_units=100, expected_lost_units=0,
            expected_revenue=D(1000), expected_product_contribution=D(400),
            incremental_contribution_vs_hold=D(200),
            transfer_cost_low=D(15), transfer_cost_high=D(5),
            financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
        )
    with pytest.raises(ValueError, match="net_incremental_impact_low"):
        CommercialAlternative(
            action_type=CommercialActionType.HOLD_WITH_TRANSFER,
            price=D(10), unit_cost=D(6), expected_demand_units=100, available_inventory_units=100,
            expected_fulfilled_units=100, expected_lost_units=0,
            expected_revenue=D(1000), expected_product_contribution=D(400),
            incremental_contribution_vs_hold=D(200),
            net_incremental_impact_low=D(200), net_incremental_impact_high=D(100),
            financial_status=FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE,
        )
