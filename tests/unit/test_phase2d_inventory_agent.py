"""Unit tests for Phase 2D-0 fixes, INV-S5 cross-agent scenario & allocation oracle."""
from datetime import date
from decimal import Decimal

import numpy as np
import pytest

from agents.inventory.graph import run_allocation_agent
from contracts.forecasting import FinancialStatus
from contracts.inventory_recommendations import (
    DonorLocationState,
    ExecutionStatus,
    InventoryActionType,
    RecipientDemandState,
)
from engines.allocation import evaluate_transfer_impact, optimize_allocation
from engines.inventory_risk import assess_inventory_risk
from engines.replenishment import service_level_to_z


def test_2d0_4a_physical_ending_inventory_vs_net_position():
    # Physical=25, demand=[10,10,10,19], inbound=20 on Day 4 BEFORE_DEMAND
    # Total demand=49, fulfilled=44, lost=5, closing_physical=1 (NOT -4!)
    risk = assess_inventory_risk(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29), opening_physical_stock=25,
        daily_point_forecasts=np.array([10.0, 10.0, 10.0, 19.0]),
        inbound_schedule=[{"status": "CONFIRMED", "outstanding_qty": 20, "day_offset": 4}],
        inbound_event_order="BEFORE_DEMAND",
        lead_time_days=4, review_horizon_days=4,
    )
    assert risk.expected_lost_units == Decimal("5.0000")
    assert risk.expected_ending_inventory == Decimal("1.0000")
    assert risk.stock_path[-1].closing_raw_atp == Decimal("-4.0000")
    assert risk.stock_path[-1].expected_lost_units == Decimal("0.0000")


def test_2d0_4b_evidence_fingerprint_distinguishes_forecast_paths():
    fps = set()
    for path in ([10.0, 10.0, 10.0, 0.0], [0.0, 0.0, 0.0, 0.0], [10.0, 10.0, 10.0, 19.0]):
        r = assess_inventory_risk(
            world_version="W1", sku="OIL-001", location_id="ST-N01",
            origin_date=date(2026, 11, 29), opening_physical_stock=25,
            daily_point_forecasts=np.array(path),
            lead_time_days=3, review_horizon_days=4,
        )
        fps.add(r.evidence_fingerprint)
    assert len(fps) == 3  # ALL 3 paths produce distinct fingerprints!


def test_2d0_4d_exact_service_level_z_scores():
    assert service_level_to_z(Decimal("0.90")) == pytest.approx(service_level_to_z(Decimal("0.9")))
    assert service_level_to_z(Decimal("0.95")) == pytest.approx(service_level_to_z(Decimal("0.950")))
    # Daily std=2, L=9 -> sqrt(9)=3, ss = z * 6
    assert service_level_to_z(Decimal("0.90")) * 6.0 == pytest.approx(7.6893, abs=1e-3)
    assert service_level_to_z(Decimal("0.95")) * 6.0 == pytest.approx(9.8691, abs=1e-3)
    assert service_level_to_z(Decimal("0.97")) * 6.0 == pytest.approx(11.2848, abs=1e-3)
    with pytest.raises(ValueError):
        service_level_to_z(Decimal("1.0"))
    with pytest.raises(ValueError):
        service_level_to_z(Decimal("0.0"))


def test_inv_s5_scenario_a_and_b_exact_arithmetic():
    # North: physical=120, reserved=20, safety=10 -> ATP=100, commercially_available=90
    # MATCH demand=125 -> required=35, case_pack=10
    north = RecipientDemandState(
        location_id="NORTH", physical_stock=120, reserved_stock=20,
        safety_stock=10, scenario_demand=125,
    )
    assert north.raw_atp == 100
    assert north.commercially_available == 90
    assert north.required_qty == 35

    # Scenario A: donor spare = 30 -> max transfer=30, shortage=5, feasible=False
    donor_a = DonorLocationState(
        location_id="WH-1", physical_stock=50, reserved_stock=10, safety_stock=10,
        transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
    )
    assert donor_a.transferable_qty == 30
    plan_a = optimize_allocation(sku="SNK-004", donors=[donor_a], recipients=[north], case_pack_qty=10)
    assert plan_a.solver_method == "EXACT_ENUMERATION" and plan_a.is_optimal is True
    assert plan_a.total_allocated_qty == 30
    assert plan_a.remaining_shortage_qty == 5
    assert plan_a.stock_feasible is False

    # Scenario B: donor spare = 40 -> transfer=40, shortage=0, feasible=True, cost=£4.80..£12.80
    donor_b = donor_a.model_copy(update={"physical_stock": 60})
    assert donor_b.transferable_qty == 40
    plan_b = optimize_allocation(sku="SNK-004", donors=[donor_b], recipients=[north], case_pack_qty=10)
    assert plan_b.total_allocated_qty == 40
    assert plan_b.remaining_shortage_qty == 0
    assert plan_b.stock_feasible is True
    assert plan_b.total_transfer_cost_low == Decimal("4.80")
    assert plan_b.total_transfer_cost_high == Decimal("12.80")

    # Missing margin -> INSUFFICIENT_FINANCIAL_EVIDENCE (never infer ROI from stock feasibility!)
    imp = evaluate_transfer_impact(plan=plan_b, unit_contribution_margin=None, avoided_lost_units=35)
    assert imp.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE


def test_multi_donor_competing_recipients_no_oversubscription():
    d1 = DonorLocationState(location_id="WH-A", physical_stock=50, safety_stock=10, transfer_cost_per_unit_low=Decimal("0.10"), transfer_cost_per_unit_high=Decimal("0.20"))
    d2 = DonorLocationState(location_id="WH-B", physical_stock=30, safety_stock=10, transfer_cost_per_unit_low=Decimal("0.25"), transfer_cost_per_unit_high=Decimal("0.40"))
    r1 = RecipientDemandState(location_id="ST-1", physical_stock=0, scenario_demand=30)
    r2 = RecipientDemandState(location_id="ST-2", physical_stock=0, scenario_demand=30)
    plan = optimize_allocation(sku="OIL-001", donors=[d1, d2], recipients=[r1, r2], case_pack_qty=10)
    assert plan.is_optimal is True
    assert plan.stock_feasible is True
    assert plan.total_allocated_qty == 60
    # Verify donor never oversubscribed
    out_by_donor = {}
    for ln in plan.lines:
        out_by_donor[ln.source_location_id] = out_by_donor.get(ln.source_location_id, 0) + ln.quantity
    assert out_by_donor.get("WH-A", 0) <= d1.transferable_qty
    assert out_by_donor.get("WH-B", 0) <= d2.transferable_qty


def test_langgraph_inventory_agent_transfer_and_hold():
    donor = DonorLocationState(
        location_id="WH-1", physical_stock=60, reserved_stock=10, safety_stock=10,
        transfer_cost_per_unit_low=Decimal("0.12"), transfer_cost_per_unit_high=Decimal("0.32"),
    )
    north = RecipientDemandState(
        location_id="NORTH", physical_stock=120, reserved_stock=20,
        safety_stock=10, scenario_demand=125, unit_contribution_margin=Decimal("0.80"),
    )
    st = run_allocation_agent(
        sku="SNK-004", world_version="w1-44d77103e6", origin_date=date(2026, 11, 29),
        donors=[donor], recipients=[north], case_pack_qty=10,
    )
    assert st["status"] == "COMPLETED"
    rec = st["recommendations"][0]
    assert rec.action_type == InventoryActionType.TRANSFER
    assert rec.proposed_qty == 40
    assert rec.execution_status == ExecutionStatus.DISABLED_NO_STOCK_MOVED
    assert rec.impact.financial_status == FinancialStatus.FINANCIALLY_BENEFICIAL
    assert "ESTIMATE:" in rec.explanation

    # No-shortage HOLD path
    safe_r = north.model_copy(update={"scenario_demand": 50})
    st_hold = run_allocation_agent(
        sku="SNK-004", world_version="w1-44d77103e6", origin_date=date(2026, 11, 29),
        donors=[donor], recipients=[safe_r], case_pack_qty=10,
    )
    assert st_hold["recommendations"][0].action_type == InventoryActionType.HOLD
    assert st_hold["recommendations"][0].proposed_qty == 0


def test_r07_greedy_heuristic_and_edge_constraints():
    # Force greedy heuristic with max_states=1
    d1 = DonorLocationState(location_id="WH-1", physical_stock=50, safety_stock=10, transfer_cost_per_unit_low=Decimal("0.10"), transfer_cost_per_unit_high=Decimal("0.20"))
    d2 = DonorLocationState(location_id="WH-2", physical_stock=50, safety_stock=10, transfer_cost_per_unit_low=Decimal("0.30"), transfer_cost_per_unit_high=Decimal("0.40"))
    r1 = RecipientDemandState(location_id="ST-1", physical_stock=0, scenario_demand=40)
    r2 = RecipientDemandState(location_id="ST-2", physical_stock=0, scenario_demand=20)
    plan_h = optimize_allocation(sku="SNK-004", donors=[d1, d2], recipients=[r1, r2], case_pack_qty=10, max_states=1)
    assert plan_h.solver_method == "GREEDY_FEASIBLE_HEURISTIC"
    assert plan_h.is_optimal is False
    assert plan_h.stock_feasible is True
    assert plan_h.total_allocated_qty == 60

    # Zero-eligible donors & self-transfer prevention
    self_d = DonorLocationState(location_id="ST-1", physical_stock=100)
    plan_none = optimize_allocation(sku="SNK-004", donors=[self_d], recipients=[r1], case_pack_qty=10)
    assert plan_none.stock_feasible is False and plan_none.total_allocated_qty == 0
