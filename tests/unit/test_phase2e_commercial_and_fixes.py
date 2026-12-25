"""Unit tests for Phase 2E-0A/0B/0D fixes and Commercial Decision Agent (E1-E6, E10)."""
from datetime import date
from decimal import Decimal

import pytest

from agents.commercial.graph import run_commercial_agent
from agents.inventory.graph import run_allocation_agent
from contracts.commercial_decisions import (
    CommercialActionType,
    CommercialExecutionStatus,
)
from contracts.forecasting import FinancialStatus
from contracts.inventory_recommendations import DonorLocationState, RecipientDemandState
from engines.allocation import optimize_allocation
from engines.commercial_decision import evaluate_commercial_alternative, select_commercial_action


def test_2e0a_shared_destination_capacity_exact_and_greedy():
    da = DonorLocationState(location_id="A", physical_stock=30)
    db = DonorLocationState(location_id="B", physical_stock=30)
    rc = RecipientDemandState(location_id="C", physical_stock=0, scenario_demand=60, destination_capacity=30)

    for max_states, exp_method in ((50000, "EXACT_ENUMERATION"), (1, "GREEDY_FEASIBLE_HEURISTIC")):
        plan = optimize_allocation(sku="OIL-001", donors=[da, db], recipients=[rc], case_pack_qty=10, max_states=max_states)
        assert plan.solver_method == exp_method
        assert plan.total_allocated_qty == 30
        assert plan.remaining_shortage_qty == 30
        assert plan.stock_feasible is False

    # Duplicate donor/recipient rejected
    with pytest.raises(ValueError, match="duplicate donor"):
        optimize_allocation(sku="OIL-001", donors=[da, da], recipients=[rc])
    with pytest.raises(ValueError, match="duplicate recipient"):
        optimize_allocation(sku="OIL-001", donors=[da], recipients=[rc, rc])


def test_2e0b_unknown_transfer_cost_never_preferred_over_known():
    known = DonorLocationState(
        location_id="KNOWN", physical_stock=30,
        transfer_cost_per_unit_low=Decimal("0.15"), transfer_cost_per_unit_high=Decimal("0.20"),
    )
    unknown = DonorLocationState(
        location_id="UNKNOWN", physical_stock=30,
        transfer_cost_per_unit_low=None, transfer_cost_per_unit_high=None,
    )
    rec = RecipientDemandState(location_id="DST", physical_stock=0, scenario_demand=20)

    for max_states in (50000, 1):
        plan = optimize_allocation(sku="SNK-004", donors=[unknown, known], recipients=[rec], case_pack_qty=10, max_states=max_states)
        assert plan.total_allocated_qty == 20
        assert len(plan.lines) == 1
        assert plan.lines[0].source_location_id == "KNOWN"


def test_2e0d_multi_line_commercial_accounting_no_double_counting():
    d1 = DonorLocationState(location_id="D1", physical_stock=20, transfer_cost_per_unit_low=Decimal("0.10"), transfer_cost_per_unit_high=Decimal("0.20"))
    d2 = DonorLocationState(location_id="D2", physical_stock=20, transfer_cost_per_unit_low=Decimal("0.30"), transfer_cost_per_unit_high=Decimal("0.40"))
    r = RecipientDemandState(location_id="R1", physical_stock=0, scenario_demand=40, unit_contribution_margin=Decimal("1.00"))
    st = run_allocation_agent(sku="SNK-004", world_version="W1", origin_date=date(2026, 11, 29), donors=[d1, d2], recipients=[r], case_pack_qty=10)
    recs = st["recommendations"]
    assert len(recs) == 2
    # Sum of line-level transfer costs high MUST equal exact plan cost (20*0.20 + 20*0.40 = 12.00)
    total_hi = sum(x.impact.estimated_transfer_cost_high for x in recs)
    assert total_hi == Decimal("12.00")
    assert sum(x.impact.avoided_lost_units for x in recs) == 40


def test_commercial_scenarios_e1_to_e6_and_e10():
    # E4: Revenue grows (100*2.00=200 vs 140*1.50=210) but contribution collapses (80 vs 42)
    hold = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("2.00"), unit_cost=Decimal("1.20"),
        expected_demand_units=100, available_inventory_units=200,
        hold_product_contribution=Decimal("80.00"),
    )
    match_bad = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("1.50"), unit_cost=Decimal("1.20"),
        expected_demand_units=140, available_inventory_units=200,
        hold_product_contribution=Decimal("80.00"),
    )
    assert match_bad.expected_revenue > hold.expected_revenue
    assert match_bad.incremental_contribution_vs_hold < Decimal("0")
    assert match_bad.financial_status == FinancialStatus.FINANCIALLY_UNFAVORABLE
    chosen, _, _ = select_commercial_action([hold, match_bad])
    assert chosen.action_type == CommercialActionType.HOLD_CURRENT_PRICE  # E10: HOLD preferred!

    # E5: Missing transfer cost -> INSUFFICIENT_FINANCIAL_EVIDENCE
    miss_cost = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_WITH_TRANSFER,
        price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        expected_demand_units=125, available_inventory_units=130,
        hold_product_contribution=Decimal("68.00"),
        transfer_cost_low=None, transfer_cost_high=None,
        requires_transfer_cost=True,
    )
    assert miss_cost.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE

    # E3 + E6: Commercial LangGraph Agent with SNK-004 transfer-supported MATCH & halo (grounded lines)
    st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        hold_demand=85, match_demand=125, available_inventory=90,
        transfer_qty=40, transfer_cost_low=Decimal("4.80"), transfer_cost_high=Decimal("12.80"),
        kvi_halo_margin_per_extra_unit=Decimal("0.30"),
        location_stock={"ST-N01": 90, "WH-1": 40},
        location_demand={"ST-N01": 85},
        match_location_demand={"ST-N01": 125},
        transfer_lines=[("WH-1", "ST-N01", 40, True)],
    )
    rec = st["recommendation"]
    assert rec.selected_action == CommercialActionType.MATCH_WITH_TRANSFER
    assert rec.execution_status == CommercialExecutionStatus.DISABLED_NO_COMMERCIAL_ACTION_EXECUTED
    assert rec.financial_status == FinancialStatus.FINANCIALLY_BENEFICIAL
    assert "ESTIMATE:" in rec.explanation


def test_r07_hand_calculated_commercial_fixtures_and_policy_branches():
    # Fixture 1: HOLD (10 * 100 = 1000 rev, 400 contrib) vs MATCH (9 * 125 = 1125 rev, 375 contrib, transfer=10 -> net=-35)
    hold = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
    )
    match_125 = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_WITH_TRANSFER,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=125, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
        transfer_cost_low=Decimal("10.00"), transfer_cost_high=Decimal("10.00"),
        requires_transfer_cost=True,
    )
    assert hold.expected_revenue == Decimal("1000.00")
    assert hold.expected_product_contribution == Decimal("400.00")
    assert match_125.expected_revenue == Decimal("1125.00")
    assert match_125.expected_product_contribution == Decimal("375.00")
    assert match_125.incremental_contribution_vs_hold == Decimal("-25.00")
    assert match_125.net_incremental_impact_low == Decimal("-35.00")
    assert select_commercial_action([hold, match_125])[0].action_type == CommercialActionType.HOLD_CURRENT_PRICE

    # Fixture 2: MATCH (9 * 150 -> contrib=450, delta=+50, transfer=10 -> net=+40 -> eligible + escalated!)
    match_150 = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_WITH_TRANSFER,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=150, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
        transfer_cost_low=Decimal("10.00"), transfer_cost_high=Decimal("10.00"),
        requires_transfer_cost=True,
    )
    assert match_150.net_incremental_impact_low == Decimal("40.00")
    chosen, esc, codes = select_commercial_action([hold, match_150], high_value_escalation_gbp=Decimal("25.00"))
    assert chosen.action_type == CommercialActionType.MATCH_WITH_TRANSFER
    assert esc is True and "HIGH_VALUE_ESCALATION_REQUIRED" in codes

    # Below margin floor & breakeven crossing cost interval
    low_margin = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("6.20"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=100,
        hold_product_contribution=Decimal("10.00"), min_gross_margin_pct=Decimal("10.0"),
    )
    assert low_margin.admissible is False and "BELOW_MARGIN_FLOOR" in low_margin.reason_codes

    cross_be = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_WITH_TRANSFER,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=150, available_inventory_units=200,
        hold_product_contribution=Decimal("400.00"),
        transfer_cost_low=Decimal("10.00"), transfer_cost_high=Decimal("80.00"),
        requires_transfer_cost=True,
    )
    assert cross_be.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    assert "COST_INTERVAL_CROSSES_BREAKEVEN" in cross_be.reason_codes

    # All inadmissible -> escalates back to HOLD
    chosen_inadm, esc_inadm, codes_inadm = select_commercial_action([low_margin])
    assert esc_inadm is True and "NO_FULLY_FEASIBLE_ADMISSIBLE_ACTION_ESCALATED" in codes_inadm


def test_f01_f02_f03_commercial_correctness_and_halo_reversal():
    # F01: HOLD has stock shortage (dem=100, avail=80, price=10, cost=6 -> fulfilled=80, contrib=320)
    # MATCH_WITH_TRANSFER is stock-feasible (dem=125, avail=130, price=9, cost=6 -> contrib=375, delta=+55, transfer=100 -> net=-45)
    # Unfavorable intervention MUST NOT beat HOLD merely because HOLD has a stock shortage.
    hold_short = evaluate_commercial_alternative(
        action_type=CommercialActionType.HOLD_CURRENT_PRICE,
        price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=100, available_inventory_units=80,
        hold_product_contribution=Decimal("320.00"),
    )
    match_unfav = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_WITH_TRANSFER,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=125, available_inventory_units=130,
        hold_product_contribution=Decimal("320.00"),
        transfer_cost_low=Decimal("100.00"), transfer_cost_high=Decimal("100.00"),
        requires_transfer_cost=True,
    )
    assert hold_short.stock_feasible is False
    assert match_unfav.stock_feasible is True
    assert match_unfav.net_incremental_impact_low == Decimal("-45.00")
    assert match_unfav.financial_status == FinancialStatus.FINANCIALLY_UNFAVORABLE
    c_f01, e_f01, codes_f01 = select_commercial_action([hold_short, match_unfav])
    assert c_f01.action_type == CommercialActionType.HOLD_CURRENT_PRICE
    assert e_f01 is True
    assert "INTERVENTION_FINANCIALLY_UNFAVORABLE_REVIEW_REQUIRED" in codes_f01

    # F02: Missing transfer cost -> INSUFFICIENT_FINANCIAL_EVIDENCE MUST NOT beat HOLD
    match_missing_cost = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_WITH_TRANSFER,
        price=Decimal("9.00"), unit_cost=Decimal("6.00"),
        expected_demand_units=125, available_inventory_units=130,
        hold_product_contribution=Decimal("320.00"),
        transfer_cost_low=None, transfer_cost_high=None,
        requires_transfer_cost=True,
    )
    assert match_missing_cost.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    c_f02, e_f02, codes_f02 = select_commercial_action([hold_short, match_missing_cost])
    assert c_f02.action_type == CommercialActionType.HOLD_CURRENT_PRICE
    assert e_f02 is True
    assert "INTERVENTION_INSUFFICIENT_FINANCIAL_EVIDENCE_REVIEW_REQUIRED" in codes_f02

    # Empty alternatives rejected
    with pytest.raises(ValueError, match="must not be empty"):
        select_commercial_action([])

    # F03: Halo reversal via FULL counterfactual reevaluation in Commercial Agent (grounded lines)
    # SNK-004: 2.00->1.80, cost=1.20, hold=85, match=125, avail=90, transfer=40, cost=4.80..12.80, halo=0.30
    st = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.20"),
        hold_demand=85, match_demand=125, available_inventory=90,
        transfer_qty=40, transfer_cost_low=Decimal("4.80"), transfer_cost_high=Decimal("12.80"),
        kvi_halo_margin_per_extra_unit=Decimal("0.30"),
        location_stock={"ST-N01": 90, "WH-1": 40},
        location_demand={"ST-N01": 85},
        match_location_demand={"ST-N01": 125},
        transfer_lines=[("WH-1", "ST-N01", 40, True)],
    )
    rec = st["recommendation"]
    assert rec.selected_action == CommercialActionType.MATCH_WITH_TRANSFER
    assert rec.assumption_sensitive is True
    assert "HALO_ASSUMPTION_DECISION_REVERSAL" in rec.reason_codes
