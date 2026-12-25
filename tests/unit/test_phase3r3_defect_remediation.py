"""Phase 3-R3 regression tests for R3-01 (zero-gain intervention) and R3-02 (directed lanes)."""
from decimal import Decimal

from contracts.commercial_decisions import CommercialActionType
from contracts.forecasting import FinancialStatus
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from engines.allocation import optimize_allocation
from engines.commercial_decision import evaluate_commercial_alternative, select_commercial_action


def test_r3_01_zero_gain_interventions_never_beat_hold():
    # Case 1: zero demand, price 10 -> 9, cost 6, avail 200 -> net=0.00 -> NOT FINANCIALLY_BENEFICIAL!
    hold1 = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=0, available_inventory_units=200,
        hold_product_contribution=Decimal("0.00"),
    )
    match1 = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=0, available_inventory_units=200,
        hold_product_contribution=Decimal("0.00"),
    )
    assert match1.net_incremental_impact_low == Decimal("0.00")
    assert match1.financial_status != FinancialStatus.FINANCIALLY_BENEFICIAL
    assert "NEUTRAL_OR_NOOP_INTERVENTION" in match1.reason_codes
    chosen1, esc1, codes1 = select_commercial_action([hold1, match1])
    assert chosen1.action_type == CommercialActionType.HOLD_CURRENT_PRICE
    assert esc1 is False
    assert "NEUTRAL_INTERVENTION_HOLD_PREFERRED" in codes1

    # Case 2: identical price=10 & qty=100 -> net=0.00 -> NOT FINANCIALLY_BENEFICIAL!
    hold2 = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
    )
    match2 = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
    )
    assert match2.financial_status != FinancialStatus.FINANCIALLY_BENEFICIAL
    assert "NEUTRAL_OR_NOOP_INTERVENTION" in match2.reason_codes
    chosen2, _, _ = select_commercial_action([hold2, match2])
    assert chosen2.action_type == CommercialActionType.HOLD_CURRENT_PRICE

    # Strictly positive gain (e.g. +0.01) IS FINANCIALLY_BENEFICIAL
    pos = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=150, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
    )
    assert pos.financial_status == FinancialStatus.FINANCIALLY_BENEFICIAL


def test_r3_02_explicit_directed_lane_eligibility_prohibits_missing_edges():
    donor = DonorLocationState(location_id="WH-1", physical_stock=40)
    rec_a = RecipientDemandState(location_id="ST-A", physical_stock=0, scenario_demand=35)
    rec_b = RecipientDemandState(location_id="ST-B", physical_stock=0, scenario_demand=35)

    # Empty allowed_edges prohibits ALL transfers
    p_none = optimize_allocation(
        sku="SNK-004", donors=[donor], recipients=[rec_a], case_pack_qty=10,
        allowed_edges=set(),
    )
    assert p_none.total_allocated_qty == 0
    assert p_none.stock_feasible is False

    # Lane exists ONLY to ST-A, NOT to ST-B
    p_ab = optimize_allocation(
        sku="SNK-004", donors=[donor], recipients=[rec_a, rec_b], case_pack_qty=10,
        allowed_edges={("WH-1", "ST-A")},
    )
    assert all(ln.destination_location_id == "ST-A" for ln in p_ab.lines)
    assert p_ab.total_allocated_qty == 40
    assert p_ab.remaining_shortage_qty == 35
    assert p_ab.stock_feasible is False
