"""Unit tests for Phase 3 Commodity Intelligence & Phase 3-0D Network Conservation."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from agents.commodity.graph import run_commodity_agent
from contracts.commodity import (
    CommodityQuoteStatus,
    FxQuote,
    MarketQuote,
    MarketSignalType,
    NormalizedQuote,
    ProductExposure,
)
from contracts.commodity_recommendations import CommodityActionType, CommodityExecutionStatus
from engines.commercial_decision import compute_network_fulfillment
from engines.commodity_cost import compute_product_cost_impact
from engines.commodity_forecasting import forecast_commodity_prices
from engines.commodity_market import (
    CommodityNormalizationError,
    compute_market_signal,
    normalize_quote,
    validate_quote,
)
from engines.commodity_opportunities import (
    evaluate_retail_markdown_vs_projected_hold,
    run_pass_through_sensitivity,
)


def _mk_quote(price: Decimal, currency: str = "GBP", unit: str = "tonne", d: date = date(2026, 11, 29), cid: str = "POTATOES") -> MarketQuote:
    eff = datetime(d.year, d.month, d.day, 12, 0, tzinfo=UTC)
    return MarketQuote(
        quote_id=uuid4(), source_obs_id=f"{cid}-{d.isoformat()}-{uuid4().hex[:4]}",
        commodity_id=cid, price=price, currency=currency, unit=unit,
        effective_at=eff, published_at=eff + timedelta(hours=1),
        ingested_at=eff + timedelta(hours=2), source_revision=1, source_id="test-feed",
    )


def test_unit_and_fx_normalization_exact_decimal():
    # GBP 1,000 per metric tonne = GBP 1.00 per kg
    q_gbp = validate_quote(_mk_quote(Decimal("1000.00"), "GBP", "tonne"))
    assert q_gbp.status == CommodityQuoteStatus.VALID
    n_gbp = normalize_quote(q_gbp, canonical_unit="kg")
    assert n_gbp.normalized_price_gbp == Decimal("1.0000")

    # USD 1,000 per metric tonne @ GBP 0.80/USD = GBP 0.80 per kg
    fx = FxQuote(
        fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP",
        rate=Decimal("0.80"), effective_date=date(2026, 11, 29),
        available_at=datetime(2026, 11, 29, 10, 0, tzinfo=UTC), source_id="fx-test",
    )
    q_usd = validate_quote(_mk_quote(Decimal("1000.00"), "USD", "tonne"))
    n_usd = normalize_quote(q_usd, canonical_unit="kg", fx_quotes=[fx])
    assert n_usd.normalized_price_gbp == Decimal("0.8000")
    assert n_usd.fx_quote_id == fx.fx_quote_id

    # Missing FX raises MISSING_FX_EVIDENCE
    with pytest.raises(CommodityNormalizationError) as exc_fx:
        normalize_quote(q_usd, canonical_unit="kg", fx_quotes=[])
    assert exc_fx.value.reason_code == "MISSING_FX_EVIDENCE"

    # Mass-to-volume without density raises MISSING_DENSITY_ASSUMPTION
    with pytest.raises(CommodityNormalizationError) as exc_dens:
        normalize_quote(q_gbp, canonical_unit="l", density_kg_per_l=None)
    assert exc_dens.value.reason_code == "MISSING_DENSITY_ASSUMPTION"

    # Mass-to-volume WITH density succeeds: £1/kg * 0.91 kg/L = £0.91/L
    n_vol = normalize_quote(q_gbp, canonical_unit="l", density_kg_per_l=Decimal("0.91"))
    assert n_vol.normalized_price_gbp == Decimal("0.9100")


def test_quote_validation_quarantine_and_stale():
    bad = validate_quote(_mk_quote(Decimal("-5.00"), "ZZZ", "bushel"))
    assert bad.status == CommodityQuoteStatus.QUARANTINED
    assert "NON_POSITIVE_OR_NON_FINITE_PRICE" in bad.quarantine_reasons
    assert "UNSUPPORTED_CURRENCY:ZZZ" in bad.quarantine_reasons
    assert "UNSUPPORTED_UNIT:bushel" in bad.quarantine_reasons

    stale = validate_quote(_mk_quote(Decimal("1000.00"), d=date(2026, 11, 1)), as_of_date=date(2026, 11, 29), stale_max_age_days=7)
    assert stale.status == CommodityQuoteStatus.STALE

    jump = validate_quote(_mk_quote(Decimal("2000.00")), prior_valid_price=Decimal("1000.00"))
    assert jump.status == CommodityQuoteStatus.QUARANTINED
    assert "EXTREME_PRICE_JUMP_REVIEW" in jump.quarantine_reasons


def test_section_7b_mandatory_hand_calculated_commercial_fixture():
    # Commodity: £2.00/kg -> £1.60/kg, qty=0.50 kg/unit, pass-through=50%, yield=100%
    exp = ProductExposure(
        exposure_id="EXP-7B", sku="SNK-7B", commodity_id="POTATOES",
        material_qty_per_unit=Decimal("0.50"), measurement_unit="kg",
        yield_factor=Decimal("1.0"), supplier_pass_through=Decimal("0.50"),
        valid_from=date(2026, 1, 1),
    )
    cost = compute_product_cost_impact(
        exposure=exp,
        previous_unit_cost=Decimal("1.50"),
        old_commodity_price_gbp=Decimal("2.00"),
        new_commodity_price_gbp=Decimal("1.60"),
        as_of_date=date(2026, 11, 29),
    )
    assert cost.raw_material_saving_per_unit == Decimal("0.2000")
    assert cost.effective_saving_per_unit == Decimal("0.1000")
    assert cost.projected_unit_cost == Decimal("1.4000")

    # At 100 units: candidate contrib=£55.00, incremental vs projected HOLD=£-5.00
    r100 = evaluate_retail_markdown_vs_projected_hold(
        retail_price=Decimal("2.00"), candidate_price=Decimal("1.95"),
        initial_cogs=Decimal("1.50"), projected_cogs=Decimal("1.40"),
        baseline_demand_units=100, candidate_demand_units=100,
    )
    assert r100["initial_unit_contribution"] == Decimal("0.50")
    assert r100["projected_hold_unit_contribution"] == Decimal("0.60")
    assert r100["initial_total_contribution"] == Decimal("50.00")
    assert r100["projected_hold_total_contribution"] == Decimal("60.00")
    assert r100["candidate_unit_contribution"] == Decimal("0.55")
    assert r100["breakeven_units_vs_projected_hold"] == 110
    assert r100["candidate_total_contribution"] == Decimal("55.00")
    assert r100["incremental_vs_projected_hold"] == Decimal("-5.00")

    # At 110 units: £60.50 -> +£0.50
    r110 = evaluate_retail_markdown_vs_projected_hold(
        retail_price=Decimal("2.00"), candidate_price=Decimal("1.95"),
        initial_cogs=Decimal("1.50"), projected_cogs=Decimal("1.40"),
        baseline_demand_units=100, candidate_demand_units=110,
    )
    assert r110["candidate_total_contribution"] == Decimal("60.50")
    assert r110["incremental_vs_projected_hold"] == Decimal("0.50")

    # At 120 units: £66.00 -> +£6.00 (NEVER £16.00!)
    r120 = evaluate_retail_markdown_vs_projected_hold(
        retail_price=Decimal("2.00"), candidate_price=Decimal("1.95"),
        initial_cogs=Decimal("1.50"), projected_cogs=Decimal("1.40"),
        baseline_demand_units=100, candidate_demand_units=120,
    )
    assert r120["candidate_total_contribution"] == Decimal("66.00")
    assert r120["incremental_vs_projected_hold"] == Decimal("6.00")


def test_pass_through_sensitivity_reversal_and_langgraph_agent():
    exp = ProductExposure(
        exposure_id="EXP-S", sku="SNK-004", commodity_id="POTATOES",
        material_qty_per_unit=Decimal("0.50"), measurement_unit="kg",
        yield_factor=Decimal("1.0"), supplier_pass_through=Decimal("0.50"),
        valid_from=date(2026, 1, 1),
    )
    quotes = [
        NormalizedQuote(
            quote_id=uuid4(), commodity_id="POTATOES",
            effective_date=date(2026, 11, 20) + timedelta(days=i),
            original_price=Decimal("2000") - Decimal(i * 40),
            original_currency="GBP", original_unit="tonne",
            normalized_price_gbp=Decimal("2.00") - Decimal(str(i * 0.04)),
            canonical_unit="kg", fx_rate_applied=Decimal("1"), conversion_method="MASS_TO_MASS",
        )
        for i in range(10)
    ]
    sig = compute_market_signal(commodity_id="POTATOES", quotes=quotes, as_of_date=date(2026, 11, 29))
    assert sig.signal_type in (MarketSignalType.SUSTAINED_DECLINE, MarketSignalType.SUDDEN_PRICE_SHOCK)

    sens = run_pass_through_sensitivity(
        exposure=exp, signal=sig, previous_unit_cost=Decimal("1.50"),
        old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"),
        as_of_date=date(2026, 11, 29), retail_price=Decimal("2.00"),
    )
    assert sens["assumption_sensitive"] is True
    assert "pt_0pct" in sens["scenarios"] and "pt_50pct" in sens["scenarios"] and "pt_100pct" in sens["scenarios"]

    # Forecasting fallback on short history (<28)
    fc_short = forecast_commodity_prices(commodity_id="POTATOES", quotes=quotes, origin_date=date(2026, 11, 29))
    assert fc_short.fallback_used is True and fc_short.model_id == "last_observed"

    # Full LangGraph Commodity Agent (no LLM needed)
    st = run_commodity_agent(
        sku="SNK-004", commodity_id="POTATOES", world_version="w1-44d77103e6",
        business_date=date(2026, 11, 29), previous_unit_cost=Decimal("1.50"),
        retail_price=Decimal("2.00"), quotes=quotes, exposure=exp,
    )
    rec = st["recommendation"]
    assert rec.execution_status == CommodityExecutionStatus.DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED
    assert rec.estimation_flag == "ESTIMATE"

    # Missing exposure returns honest INSUFFICIENT_EVIDENCE
    st_miss = run_commodity_agent(
        sku="NO-MAP", commodity_id="POTATOES", world_version="w1-44d77103e6",
        business_date=date(2026, 11, 29), previous_unit_cost=Decimal("1.50"),
        quotes=quotes, exposure=None,
    )
    assert st_miss["recommendation"].recommended_action == CommodityActionType.INSUFFICIENT_EVIDENCE


def test_phase_3_0d_network_inventory_conservation():
    # Store A: stock=100, demand=50; Store B: stock=0, demand=50
    no_tx = compute_network_fulfillment(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
    )
    assert no_tx["total_physical_before_sales"] == 100
    assert no_tx["total_fulfilled"] == 50

    timely = compute_network_fulfillment(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        transfers=[("A", "B", 50, True)],
    )
    assert timely["total_physical_before_sales"] == 100
    assert timely["total_fulfilled"] == 100

    late = compute_network_fulfillment(
        location_stock={"A": 100, "B": 0}, location_demand={"A": 50, "B": 50},
        transfers=[("A", "B", 50, False)],
    )
    assert late["total_physical_before_sales"] == 100
    assert late["in_transit_qty"] == 50
    assert late["total_fulfilled"] == 50


def test_commodity_forecasting_long_series_and_edge_branches():
    from engines.commodity_opportunities import classify_commodity_opportunity

    long_quotes = [
        NormalizedQuote(
            quote_id=uuid4(), commodity_id="WHEAT",
            effective_date=date(2026, 10, 1) + timedelta(days=i),
            original_price=Decimal("250") + Decimal(i),
            original_currency="GBP", original_unit="tonne",
            normalized_price_gbp=(Decimal("0.25") + Decimal(str(i * 0.002))).quantize(Decimal("0.0001")),
            canonical_unit="kg", fx_rate_applied=Decimal("1"), conversion_method="MASS_TO_MASS",
        )
        for i in range(45)
    ]
    fc = forecast_commodity_prices(commodity_id="WHEAT", quotes=long_quotes, origin_date=date(2026, 11, 20), horizon_days=14)
    assert fc.fallback_used is False and len(fc.point_forecasts) == 14
    assert all(lb is not None and ub is not None and lb <= ub for lb, ub in zip(fc.lower_bounds, fc.upper_bounds))

    # Empty history
    fc_empty = forecast_commodity_prices(commodity_id="NONE", quotes=[], origin_date=date(2026, 11, 20))
    assert fc_empty.fallback_used is True and fc_empty.sample_size == 0

    # Protected contract & missing commodity price
    exp_prot = ProductExposure(
        exposure_id="EXP-PROT", sku="SKU-P", commodity_id="WHEAT",
        material_qty_per_unit=Decimal("1.0"), measurement_unit="kg",
        hedged_fraction=Decimal("0.6"), fixed_price_fraction=Decimal("0.4"),
        supplier_pass_through=Decimal("1.0"), valid_from=date(2026, 1, 1),
    )
    c_prot = compute_product_cost_impact(
        exposure=exp_prot, previous_unit_cost=Decimal("2.00"),
        old_commodity_price_gbp=Decimal("1.00"), new_commodity_price_gbp=Decimal("0.80"),
        as_of_date=date(2026, 11, 29),
    )
    assert c_prot.effective_saving_per_unit == Decimal("0.0000")
    assert "FULLY_PROTECTED_CONTRACT_EXPOSURE" in c_prot.reason_codes

    c_miss = compute_product_cost_impact(
        exposure=exp_prot, previous_unit_cost=Decimal("2.00"),
        old_commodity_price_gbp=None, new_commodity_price_gbp=None,
        as_of_date=date(2026, 11, 29),
    )
    assert c_miss.cost_status == "INSUFFICIENT_EVIDENCE"

    # Volume-to-mass conversion with density
    q_l = validate_quote(_mk_quote(Decimal("1.00"), "GBP", "l", cid="SUNFLOWER_OIL"))
    n_kg = normalize_quote(q_l, canonical_unit="kg", density_kg_per_l=Decimal("0.92"))
    assert n_kg.conversion_method == "VOL_TO_MASS_DENSITY"
    assert n_kg.normalized_price_gbp > Decimal("1.00")

    # Margin compression risk classification
    exp_open = ProductExposure(
        exposure_id="EXP-OPEN", sku="SKU-O", commodity_id="WHEAT",
        material_qty_per_unit=Decimal("1.0"), measurement_unit="kg",
        supplier_pass_through=Decimal("1.0"), valid_from=date(2026, 1, 1),
    )
    c_up = compute_product_cost_impact(
        exposure=exp_open, previous_unit_cost=Decimal("1.50"),
        old_commodity_price_gbp=Decimal("1.00"), new_commodity_price_gbp=Decimal("1.45"),
        as_of_date=date(2026, 11, 29),
    )
    sig_ok = compute_market_signal(commodity_id="WHEAT", quotes=long_quotes, as_of_date=date(2026, 11, 20))
    act, _, esc, _ = classify_commodity_opportunity(cost=c_up, signal=sig_ok, retail_price=Decimal("2.00"))
    assert act == CommodityActionType.MARGIN_COMPRESSION_RISK and esc is True
