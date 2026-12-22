"""Unit and boundary tests for Phase 2A-BV commercial economics and transfer profitability."""
from datetime import date
from decimal import Decimal

import pytest

from contracts.commercial_economics import (
    BreakEvenClassification,
    TransferEconomicsClassification,
)
from engines.commercial_economics import (
    compounded_hold_erosion_units,
    constant_elasticity_units,
    evaluate_option_economics,
    evaluate_transfer_economics,
    sku_gross_profit,
)
from scripts.commercial_validation import build_validation_report, render_markdown


class TestSkuGrossProfit:
    def test_exact_decimal(self):
        assert sku_gross_profit(Decimal("2.50"), Decimal("1.75"), Decimal("100")) == Decimal("75.00")

    def test_invalid_inputs_rejected(self):
        with pytest.raises(ValueError):
            sku_gross_profit(Decimal("0"), Decimal("1.00"), Decimal("10"))
        with pytest.raises(ValueError):
            sku_gross_profit(Decimal("2.00"), Decimal("-0.01"), Decimal("10"))
        with pytest.raises(ValueError):
            sku_gross_profit(Decimal("2.00"), Decimal("1.00"), Decimal("-1"))
        with pytest.raises(ValueError):
            sku_gross_profit(Decimal("NaN"), Decimal("1.00"), Decimal("10"))


class TestOptionEconomics:
    def test_profitable_without_halo(self):
        res = evaluate_option_economics(
            sku="TST-1",
            option_name="MATCH",
            current_price=Decimal("2.00"),
            proposed_price=Decimal("1.90"),
            unit_cost=Decimal("1.00"),
            hold_expected_units=Decimal("100"),
            proposed_expected_units=Decimal("120"),
            assumed_halo_per_extra_unit=Decimal("0.30"),
        )
        assert res.classification == BreakEvenClassification.PROFITABLE_WITHOUT_HALO
        assert res.break_even_halo_per_unit == Decimal("0.0000")
        assert res.delta_sku_gm == Decimal("8.00")
        assert res.delta_total_contribution == Decimal("14.00")

    def test_halo_dependent(self):
        res = evaluate_option_economics(
            sku="TST-2",
            option_name="MATCH",
            current_price=Decimal("2.00"),
            proposed_price=Decimal("1.80"),
            unit_cost=Decimal("1.00"),
            hold_expected_units=Decimal("100"),
            proposed_expected_units=Decimal("120"),
            assumed_halo_per_extra_unit=Decimal("0.30"),
        )
        assert res.classification == BreakEvenClassification.HALO_DEPENDENT
        assert res.delta_sku_gm == Decimal("-4.00")
        assert res.break_even_halo_per_unit == Decimal("0.2000")
        assert res.delta_total_contribution == Decimal("2.00")

    def test_no_finite_break_even_when_zero_or_negative_incremental_units(self):
        res = evaluate_option_economics(
            sku="TST-3",
            option_name="MATCH",
            current_price=Decimal("2.00"),
            proposed_price=Decimal("1.80"),
            unit_cost=Decimal("1.00"),
            hold_expected_units=Decimal("100"),
            proposed_expected_units=Decimal("100"),
        )
        assert res.classification == BreakEvenClassification.NO_FINITE_BREAK_EVEN
        assert res.break_even_halo_per_unit is None

    def test_missing_unit_cost_returns_insufficient_evidence(self):
        res = evaluate_option_economics(
            sku="TST-4",
            option_name="MATCH",
            current_price=Decimal("2.00"),
            proposed_price=Decimal("1.80"),
            unit_cost=None,
            hold_expected_units=Decimal("100"),
            proposed_expected_units=Decimal("120"),
        )
        assert res.classification == BreakEvenClassification.INSUFFICIENT_EVIDENCE
        assert res.delta_sku_gm is None
        assert res.break_even_halo_per_unit is None

    def test_infeasible_option_classified_commercially_infeasible(self):
        res = evaluate_option_economics(
            sku="TST-5",
            option_name="BEAT",
            current_price=Decimal("2.00"),
            proposed_price=Decimal("1.50"),
            unit_cost=Decimal("1.40"),
            hold_expected_units=Decimal("100"),
            proposed_expected_units=Decimal("150"),
            feasible=False,
        )
        assert res.classification == BreakEvenClassification.COMMERCIALLY_INFEASIBLE
        assert res.break_even_halo_per_unit is None

    def test_currency_and_horizon_mismatch_rejected(self):
        with pytest.raises(ValueError, match="currency mismatch"):
            evaluate_option_economics(
                sku="TST-6", option_name="MATCH",
                current_price=Decimal("2.00"), proposed_price=Decimal("1.90"),
                unit_cost=Decimal("1.00"),
                hold_expected_units=Decimal("100"), proposed_expected_units=Decimal("110"),
                currency="GBP", hold_currency="EUR",
            )
        with pytest.raises(ValueError, match="horizon mismatch"):
            evaluate_option_economics(
                sku="TST-6", option_name="MATCH",
                current_price=Decimal("2.00"), proposed_price=Decimal("1.90"),
                unit_cost=Decimal("1.00"),
                hold_expected_units=Decimal("100"), proposed_expected_units=Decimal("110"),
                horizon_days=28, hold_horizon_days=14,
            )


class TestDemandHelpers:
    def test_constant_elasticity(self):
        q1 = constant_elasticity_units(Decimal("100"), Decimal("2.00"), Decimal("2.00"), -2.0)
        assert q1 == Decimal("100.0000")
        q_cut = constant_elasticity_units(Decimal("100"), Decimal("2.00"), Decimal("1.80"), -2.0)
        assert q_cut > Decimal("100")

    def test_compounded_hold_erosion(self):
        assert compounded_hold_erosion_units(Decimal("100"), Decimal("0"), Decimal("4")) == Decimal("100.0000")
        assert compounded_hold_erosion_units(Decimal("100"), Decimal("5"), Decimal("2")) == Decimal("90.2500")


class TestTransferEconomics:
    def test_inv_s5_transport_only_bounds(self):
        low = evaluate_transfer_economics(
            sku="OIL-001",
            recipient_shortage=35,
            case_pack_units=10,
            donor_spare=40,
            expected_recovered_units=35,
            unit_transfer_cost=Decimal("0.12"),
        )
        high = evaluate_transfer_economics(
            sku="OIL-001",
            recipient_shortage=35,
            case_pack_units=10,
            donor_spare=40,
            expected_recovered_units=35,
            unit_transfer_cost=Decimal("0.32"),
        )
        assert low.minimum_case_pack_transfer == 40
        assert low.excess_transferred_units == 5
        assert low.stock_feasible is True
        assert low.transfer_cost_total == Decimal("4.80")
        assert low.transport_only_break_even_unit_contribution == Decimal("0.1371")
        assert low.classification == TransferEconomicsClassification.INSUFFICIENT_FINANCIAL_EVIDENCE
        assert high.transfer_cost_total == Decimal("12.80")
        assert high.transport_only_break_even_unit_contribution == Decimal("0.3657")
        assert set(low.missing_cost_inputs) == {
            "unit_sales_contribution",
            "handling_cost_total",
            "donor_opportunity_loss",
            "incremental_holding_cost",
        }

    def test_profitable_vs_unprofitable_vs_infeasible(self):
        prof = evaluate_transfer_economics(
            sku="OIL-001", recipient_shortage=35, case_pack_units=10, donor_spare=40,
            unit_sales_contribution=Decimal("1.00"),
            unit_transfer_cost=Decimal("0.20"),
            handling_cost_total=Decimal("5.00"),
            donor_opportunity_loss=Decimal("2.00"),
            incremental_holding_cost=Decimal("1.00"),
        )
        assert prof.classification == TransferEconomicsClassification.FINANCIALLY_PROFITABLE
        assert prof.net_incremental_contribution == Decimal("19.00")

        unprof = evaluate_transfer_economics(
            sku="OIL-001", recipient_shortage=35, case_pack_units=10, donor_spare=40,
            unit_sales_contribution=Decimal("0.40"),
            unit_transfer_cost=Decimal("0.32"),
            handling_cost_total=Decimal("5.00"),
            donor_opportunity_loss=Decimal("2.00"),
            incremental_holding_cost=Decimal("1.00"),
        )
        assert unprof.classification == TransferEconomicsClassification.STOCK_FEASIBLE
        assert unprof.net_incremental_contribution == Decimal("-6.80")

        infeas = evaluate_transfer_economics(
            sku="OIL-001", recipient_shortage=35, case_pack_units=10, donor_spare=30,
            unit_transfer_cost=Decimal("0.12"),
        )
        assert infeas.stock_feasible is False
        assert infeas.classification == TransferEconomicsClassification.OPERATIONALLY_INFEASIBLE

        late = evaluate_transfer_economics(
            sku="OIL-001", recipient_shortage=35, case_pack_units=10, donor_spare=50,
            arrives_within_window=False,
        )
        assert late.classification == TransferEconomicsClassification.OPERATIONALLY_INFEASIBLE

        capped = evaluate_transfer_economics(
            sku="OIL-001", recipient_shortage=35, case_pack_units=10, donor_spare=50,
            lane_capacity_units=30,
        )
        assert capped.classification == TransferEconomicsClassification.OPERATIONALLY_INFEASIBLE


class TestCommercialValidationDeterminism:
    def test_empty_gathered_report_is_deterministic(self):
        gathered = {
            "products": [],
            "competitor_series": {},
            "our_price_series": {},
            "units_per_day": {},
            "window": {"from": "2026-11-16", "to": "2026-11-29"},
            "sales_window": {"from": "2026-11-02", "to": "2026-11-29"},
            "cycle_data_fingerprint": "deadbeef",
        }
        policy = {
            "version": "competitive@1.1.0",
            "lookback_days": 14,
            "sales_window_days": 28,
            "gap_threshold_pct": 6.0,
            "persistence_min_days": 3,
            "horizon_days": 28,
            "beat_pct": 2.0,
            "margin_floor_pct": 15.0,
            "max_price_step_pct": 12.0,
            "kvi_elasticity_multiplier": 1.8,
            "kvi_halo_margin_per_extra_unit_gbp": 0.30,
            "hold_weekly_erosion_pct": 0.0,
            "elasticity_prior": {"cooking_oils": {"mean": -1.4, "sd": 0.3}, "snacks": {"mean": -2.2, "sd": 0.4}},
            "monte_carlo": {"draws": 100, "seed": 42},
            "recommendation_ttl_days": 7,
        }
        r1 = build_validation_report(gathered, policy, "competitive@1.1.0", "0" * 64, date(2026, 11, 29))
        r2 = build_validation_report(gathered, policy, "competitive@1.1.0", "0" * 64, date(2026, 11, 29))
        assert r1 == r2
        assert render_markdown(r1) == render_markdown(r2)
