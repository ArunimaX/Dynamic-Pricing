"""Unit tests for Phase 2C-5 inventory risk & 2C-6 replenishment (Cases F-J, M)."""
from datetime import date
from decimal import Decimal

import numpy as np
import pytest

from contracts.forecasting import FinancialStatus, ForecastStatus, RiskClassification
from engines.inventory_risk import assess_inventory_risk, estimate_lead_time_demand, simulate_stock_path
from engines.replenishment import analytical_safety_stock, calculate_replenishment, round_order_quantity


def test_case_f_deterministic_lead_time_demand():
    est = estimate_lead_time_demand(
        sku="OIL-001", location_id="ST-N01", world_version="W1",
        origin_date=date(2026, 11, 29), lead_time_days=7,
        daily_point_forecasts=np.full(7, 10.0),
        residual_series=np.zeros(20),
    )
    assert est.status == ForecastStatus.ESTIMATE
    assert est.expected_demand == Decimal("70.0000")

    # Insufficient forecast horizon
    short = estimate_lead_time_demand(
        sku="OIL-001", location_id="ST-N01", world_version="W1",
        origin_date=date(2026, 11, 29), lead_time_days=7,
        daily_point_forecasts=np.full(3, 10.0), residual_series=np.zeros(20),
    )
    assert short.status == ForecastStatus.INSUFFICIENT_FORECAST_HORIZON


def test_case_g_analytical_safety_stock_and_rop():
    ss = analytical_safety_stock(daily_std=2.0, lead_time_days=9.0, z_score=1.645)
    assert ss == Decimal("9.8700")
    rep = calculate_replenishment(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29), lead_time_days=9,
        expected_lead_time_demand=Decimal("90"),
        inventory_position=80, daily_std=2.0,
        target_cycle_service_level=Decimal("0.95"),
    )
    assert rep.safety_stock_units == Decimal("9.8691")
    assert rep.reorder_point_units == Decimal("99.8691")
    assert rep.financial_status == FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    assert rep.acquisition_cost is None  # never fabricated £0!


def test_case_h_replenishment_rounding_and_hard_max_cap():
    qty, shortage, feasible, codes = round_order_quantity(required_qty=35, case_pack_qty=10)
    assert (qty, shortage, feasible) == (40, 0, True) and codes == ()

    capped, shortage2, feasible2, codes2 = round_order_quantity(required_qty=35, case_pack_qty=10, max_order_qty=35)
    assert (capped, shortage2, feasible2) == (30, 5, True)
    assert "CAPPED_BY_MAX_ORDER_QTY" in codes2

    infeas, shortage3, feasible3, codes3 = round_order_quantity(required_qty=10, case_pack_qty=10, moq_qty=30, max_order_qty=20)
    assert (infeas, shortage3, feasible3) == (0, 10, False)
    assert "INFEASIBLE_MOQ_EXCEEDS_MAX" in codes3


def test_case_i_stockout_simulation_day_3():
    pts, lost, so_days, earliest = simulate_stock_path(
        opening_raw_atp=25, origin_date=date(2026, 11, 29),
        daily_demand=np.array([10.0, 10.0, 10.0]),
    )
    assert lost == pytest.approx(5.0)
    assert so_days == 1
    assert earliest == date(2026, 12, 2)  # day 3
    assert pts[-1].closing_raw_atp == Decimal("-5.0000")  # raw ATP NOT clamped!


def test_case_j_inbound_before_vs_after_demand_ordering():
    dem = np.array([10.0, 10.0, 10.0])
    inb = {3: 30}
    _, lost_before, _, _ = simulate_stock_path(
        opening_raw_atp=20, origin_date=date(2026, 11, 29),
        daily_demand=dem, inbound_by_day=inb, inbound_event_order="BEFORE_DEMAND",
    )
    _, lost_after, _, _ = simulate_stock_path(
        opening_raw_atp=20, origin_date=date(2026, 11, 29),
        daily_demand=dem, inbound_by_day=inb, inbound_event_order="AFTER_DEMAND",
    )
    assert lost_before == pytest.approx(0.0)
    assert lost_after == pytest.approx(10.0)


def test_case_m_delayed_inbound_excluded_and_missing_cost_none():
    risk = assess_inventory_risk(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29),
        opening_physical_stock=15, opening_active_reservations=5,
        daily_point_forecasts=np.full(14, 10.0),
        inbound_schedule=[
            {"status": "CONFIRMED", "outstanding_qty": 20, "day_offset": 2},
            {"status": "DELAYED", "outstanding_qty": 100, "day_offset": 1},
        ],
        lead_time_days=3, review_horizon_days=14,
    )
    assert risk.opening_raw_atp == 10
    assert risk.inbound_included_qty == 20
    assert risk.inbound_excluded_delayed_qty == 100
    assert risk.projected_carrying_cost is None  # missing cost != £0
    assert risk.risk_classification == RiskClassification.CRITICAL

    # Financial evaluation with complete inputs
    rep_fin = calculate_replenishment(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29), lead_time_days=3,
        expected_lead_time_demand=Decimal("30"), inventory_position=10,
        order_up_to_level=Decimal("50"), case_pack_qty=10,
        unit_cost=Decimal("1.00"), unit_margin=Decimal("0.80"),
        expected_shortage_avoided=Decimal("20"),
        holding_cost_per_unit_period=Decimal("0.05"),
    )
    assert rep_fin.recommended_order_qty == 40
    assert rep_fin.acquisition_cost == Decimal("40.00")
    assert rep_fin.carrying_cost_estimate == Decimal("2.00")
    assert rep_fin.shortage_cost_estimate == Decimal("16.00")
    assert rep_fin.net_commercial_impact == Decimal("14.00")
    assert rep_fin.financial_status == FinancialStatus.FINANCIALLY_BENEFICIAL


def test_r08_post_stockout_replenishment_does_not_double_deduct_lost_sales():
    # Day 1-3: opening=25, dem=10/d -> Day 3 loses 5 units, physical stock = 0 (net pos = -5)
    # Day 4: inbound=20 BEFORE_DEMAND, dem=0 -> physical stock MUST be 20 (NOT 15!)
    # Day 5: dem=18 -> fulfilled=18, lost=0 (proving lost 5 was NOT deducted twice!)
    pts, total_lost, so_days, earliest = simulate_stock_path(
        opening_raw_atp=25, origin_date=date(2026, 11, 29),
        daily_demand=np.array([10.0, 10.0, 10.0, 0.0, 18.0]),
        inbound_by_day={4: 20}, inbound_event_order="BEFORE_DEMAND",
    )
    assert total_lost == pytest.approx(5.0)  # ONLY Day 3's 5 units lost
    assert so_days == 1
    assert earliest == date(2026, 12, 2)
    assert pts[4].expected_lost_units == Decimal("0.0000")
    assert pts[2].closing_raw_atp == Decimal("-5.0000")  # unconstrained net position preserved


def test_r08_monte_carlo_risk_branches_and_short_horizon():
    # Short forecast horizon -> INSUFFICIENT_FORECAST_HORIZON
    short = assess_inventory_risk(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29), opening_physical_stock=50,
        daily_point_forecasts=np.full(5, 10.0), review_horizon_days=14,
    )
    assert short.status == ForecastStatus.INSUFFICIENT_FORECAST_HORIZON

    # Monte Carlo path with residuals (>= 14) + carrying cost + overstock
    res = np.linspace(-3.0, 3.0, 30)
    over = assess_inventory_risk(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29), opening_physical_stock=500,
        daily_point_forecasts=np.full(14, 5.0), residual_series=res,
        lead_time_days=3, review_horizon_days=14,
        daily_carrying_cost_per_unit=Decimal("0.02"), n_samples=100, seed=42,
    )
    assert over.stockout_prob_in_horizon == Decimal("0.0000")
    assert over.overstock_prob > Decimal("0.5000")
    assert over.projected_carrying_cost is not None and over.projected_carrying_cost > Decimal("0")

    # Zero-order replenishment & analytical fallback
    rep_zero = calculate_replenishment(
        world_version="W1", sku="OIL-001", location_id="ST-N01",
        origin_date=date(2026, 11, 29), lead_time_days=3,
        expected_lead_time_demand=Decimal("30"), inventory_position=200,
        order_up_to_level=Decimal("50"), case_pack_qty=10,
    )
    assert rep_zero.recommended_order_qty == 0 and rep_zero.safety_stock_method == "INSUFFICIENT_EVIDENCE"
