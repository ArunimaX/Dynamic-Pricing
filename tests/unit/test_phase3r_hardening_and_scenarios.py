"""Phase 3-R hardening, edge-branch coverage, and COM-S0..COM-S24 unit verification."""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from agents.commercial.graph import run_commercial_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.commodity import (
    CommodityQuoteStatus,
    CommoditySignal,
    FxQuote,
    MarketQuote,
    MarketSignalType,
    NormalizedQuote,
    ProductExposure,
)
from contracts.commodity_recommendations import CommodityActionType
from engines.commercial_decision import (
    compute_network_fulfillment,
    evaluate_commercial_alternative,
    select_commercial_action,
)
from engines.commodity_cost import compute_product_cost_impact
from engines.commodity_market import (
    CommodityNormalizationError,
    compute_market_signal,
    normalize_quote,
    validate_quote,
)
from engines.commodity_opportunities import (
    classify_commodity_opportunity,
    evaluate_retail_markdown_vs_projected_hold,
)


def _norm(p: str, d: date, cid: str = "POTATOES") -> NormalizedQuote:
    return NormalizedQuote(
        quote_id=uuid4(), commodity_id=cid, effective_date=d,
        original_price=Decimal(p), original_currency="GBP", original_unit="kg",
        normalized_price_gbp=Decimal(p), canonical_unit="kg",
        fx_rate_applied=Decimal("1"), conversion_method="DIRECT",
    )


def test_commodity_market_edge_branches():
    eff = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    # Published before effective & ingested before published
    q_bad_ts = MarketQuote(
        quote_id=uuid4(), source_obs_id="ts-bad", commodity_id="WHEAT",
        price=Decimal("100.00"), currency="GBP", unit="tonne",
        effective_at=eff, published_at=eff - timedelta(hours=1),
        ingested_at=eff - timedelta(hours=2), source_revision=1, source_id="s1",
    )
    vq = validate_quote(q_bad_ts)
    assert vq.status == CommodityQuoteStatus.QUARANTINED
    assert "PUBLISHED_BEFORE_EFFECTIVE" in vq.quarantine_reasons
    assert "INGESTED_BEFORE_PUBLISHED" in vq.quarantine_reasons

    # Cannot normalize quarantined quote
    with pytest.raises(CommodityNormalizationError) as exc_q:
        normalize_quote(vq, canonical_unit="kg")
    assert exc_q.value.reason_code == "QUARANTINED_QUOTE"

    # Non-positive price normalization error
    q_zero = q_bad_ts.model_copy(update={"status": CommodityQuoteStatus.VALID, "price": Decimal("0")})
    with pytest.raises(CommodityNormalizationError) as exc_np:
        normalize_quote(q_zero, canonical_unit="kg")
    assert exc_np.value.reason_code == "NON_POSITIVE_PRICE"

    # Volume -> volume conversion (ml -> l)
    q_ml = validate_quote(MarketQuote(
        quote_id=uuid4(), source_obs_id="ml-1", commodity_id="SUNFLOWER_OIL",
        price=Decimal("0.0020"), currency="GBP", unit="ml",
        effective_at=eff, published_at=eff, ingested_at=eff,
        source_revision=1, source_id="s1",
    ))
    n_l = normalize_quote(q_ml, canonical_unit="l")
    assert n_l.conversion_method == "VOL_TO_VOL"
    assert n_l.normalized_price_gbp == Decimal("2.0000")

    # Unsupported conversion (kg -> kwh)
    q_kg = validate_quote(MarketQuote(
        quote_id=uuid4(), source_obs_id="kg-1", commodity_id="ENERGY_ELEC",
        price=Decimal("1.00"), currency="GBP", unit="kg",
        effective_at=eff, published_at=eff, ingested_at=eff,
        source_revision=1, source_id="s1",
    ))
    with pytest.raises(CommodityNormalizationError) as exc_u:
        normalize_quote(q_kg, canonical_unit="kwh")
    assert exc_u.value.reason_code == "UNSUPPORTED_UNIT_CONVERSION"

    # Future FX excluded (no future leakage)
    q_usd = validate_quote(MarketQuote(
        quote_id=uuid4(), source_obs_id="usd-1", commodity_id="PALM_OIL",
        price=Decimal("1000.00"), currency="USD", unit="tonne",
        effective_at=eff, published_at=eff, ingested_at=eff,
        source_revision=1, source_id="s1",
    ))
    fx_future = FxQuote(
        fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP",
        rate=Decimal("0.75"), effective_date=date(2026, 12, 1),
        available_at=eff + timedelta(days=2), source_id="fx1",
    )
    with pytest.raises(CommodityNormalizationError) as exc_fx:
        normalize_quote(q_usd, canonical_unit="kg", fx_quotes=[fx_future], knowledge_cutoff=eff)
    assert exc_fx.value.reason_code == "MISSING_FX_EVIDENCE"

    # Signal: empty, stale, and sudden shock
    assert compute_market_signal(commodity_id="X", quotes=[], as_of_date=date(2026, 11, 29)).signal_type == MarketSignalType.INSUFFICIENT_DATA
    sig_stale = compute_market_signal(commodity_id="POTATOES", quotes=[_norm("1.00", date(2026, 10, 1))], as_of_date=date(2026, 11, 29), stale_max_age_days=7)
    assert sig_stale.is_stale is True
    shock_q = [
        _norm("0.99", date(2026, 11, 1)), _norm("1.01", date(2026, 11, 2)),
        _norm("0.98", date(2026, 11, 3)), _norm("1.02", date(2026, 11, 4)),
        _norm("1.00", date(2026, 11, 5)), _norm("1.01", date(2026, 11, 6)),
        _norm("0.99", date(2026, 11, 7)), _norm("2.50", date(2026, 11, 8)),
    ]
    sig_shock = compute_market_signal(commodity_id="POTATOES", quotes=shock_q, as_of_date=date(2026, 11, 8))
    assert sig_shock.signal_type == MarketSignalType.SUDDEN_PRICE_SHOCK


def test_commodity_cost_and_opportunity_edge_branches():
    exp = ProductExposure(
        exposure_id="EXP-EDGE", sku="SKU-E", commodity_id="POTATOES",
        material_qty_per_unit=Decimal("0.50"), measurement_unit="kg",
        supplier_pass_through=Decimal("0.0"), procurement_lag_days=14,
        valid_from=date(2026, 1, 1),
    )
    with pytest.raises(ValueError, match="previous_unit_cost"):
        compute_product_cost_impact(exposure=exp, previous_unit_cost=Decimal("-1"), old_commodity_price_gbp=Decimal("1"), new_commodity_price_gbp=Decimal("1"), as_of_date=date(2026, 11, 29))
    with pytest.raises(ValueError, match="supplier_pass_through"):
        compute_product_cost_impact(exposure=exp, previous_unit_cost=Decimal("1"), old_commodity_price_gbp=Decimal("1"), new_commodity_price_gbp=Decimal("1"), as_of_date=date(2026, 11, 29), pass_through_override=Decimal("1.5"))

    c_lag = compute_product_cost_impact(
        exposure=exp, previous_unit_cost=Decimal("0.00"),
        old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"),
        as_of_date=date(2026, 11, 29), inventory_coverage_days=21,
    )
    assert "PROCUREMENT_LAG_14D" in c_lag.reason_codes
    assert "INVENTORY_LAYER_DELAY_21D" in c_lag.reason_codes
    assert "ZERO_SUPPLIER_PASS_THROUGH" in c_lag.reason_codes
    assert c_lag.earliest_applicable_date == date(2026, 11, 29) + timedelta(days=21)

    # Markdown validation guards
    with pytest.raises(ValueError, match="prices must be > 0"):
        evaluate_retail_markdown_vs_projected_hold(retail_price=Decimal("0"), candidate_price=Decimal("1"), initial_cogs=Decimal("1"), projected_cogs=Decimal("1"), baseline_demand_units=10, candidate_demand_units=10)
    with pytest.raises(ValueError, match="demand units must be >= 0"):
        evaluate_retail_markdown_vs_projected_hold(retail_price=Decimal("2"), candidate_price=Decimal("1.9"), initial_cogs=Decimal("1"), projected_cogs=Decimal("1"), baseline_demand_units=-1, candidate_demand_units=10)

    md_bad = evaluate_retail_markdown_vs_projected_hold(
        retail_price=Decimal("2.00"), candidate_price=Decimal("1.00"),
        initial_cogs=Decimal("1.50"), projected_cogs=Decimal("1.40"),
        baseline_demand_units=100, candidate_demand_units=120, available_inventory_units=100,
    )
    assert md_bad["admissible"] is False
    assert "NON_POSITIVE_CANDIDATE_UNIT_CONTRIBUTION" in md_bad["reason_codes"]
    assert "BELOW_MARGIN_FLOOR" in md_bad["reason_codes"]
    assert "INVENTORY_CONSTRAINED" in md_bad["reason_codes"]

    # Classify branches: stale, shock, insufficient, markdown positive, margin expansion, cost increase risk, hold
    sig_ok = CommoditySignal(commodity_id="POTATOES", as_of_date=date(2026, 11, 29), signal_type=MarketSignalType.SUSTAINED_DECLINE, obs_count=10)
    sig_stale = sig_ok.model_copy(update={"is_stale": True})
    sig_shock = sig_ok.model_copy(update={"signal_type": MarketSignalType.SUDDEN_PRICE_SHOCK})
    exp_full = exp.model_copy(update={"supplier_pass_through": Decimal("1.0"), "procurement_lag_days": 0})
    c_drop = compute_product_cost_impact(exposure=exp_full, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("2.00"), new_commodity_price_gbp=Decimal("1.60"), as_of_date=date(2026, 11, 29))
    c_up = compute_product_cost_impact(exposure=exp_full, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("1.60"), new_commodity_price_gbp=Decimal("1.80"), as_of_date=date(2026, 11, 29))
    c_flat = compute_product_cost_impact(exposure=exp_full, previous_unit_cost=Decimal("1.50"), old_commodity_price_gbp=Decimal("1.60"), new_commodity_price_gbp=Decimal("1.60"), as_of_date=date(2026, 11, 29))

    assert classify_commodity_opportunity(cost=c_drop, signal=sig_stale)[0] == CommodityActionType.MONITOR_MARKET
    assert classify_commodity_opportunity(cost=c_drop, signal=sig_shock)[0] == CommodityActionType.PROCUREMENT_PRICE_REVIEW
    assert classify_commodity_opportunity(cost=c_drop, signal=sig_ok)[0] == CommodityActionType.POTENTIAL_MARGIN_EXPANSION
    assert classify_commodity_opportunity(cost=c_drop, signal=sig_ok, retail_price=Decimal("2.00"), candidate_markdown_price=Decimal("1.95"), candidate_demand_units=120)[0] == CommodityActionType.RETAIL_PRICE_REDUCTION_REVIEW
    assert classify_commodity_opportunity(cost=c_up, signal=sig_ok, retail_price=Decimal("2.00"))[0] == CommodityActionType.COST_INCREASE_RISK
    assert classify_commodity_opportunity(cost=c_up, signal=sig_ok, retail_price=None)[0] == CommodityActionType.COST_INCREASE_RISK
    assert classify_commodity_opportunity(cost=c_flat, signal=sig_ok)[0] == CommodityActionType.HOLD
    assert classify_commodity_opportunity(cost=c_drop.model_copy(update={"cost_status": "INSUFFICIENT_EVIDENCE"}), signal=sig_ok)[0] == CommodityActionType.INSUFFICIENT_EVIDENCE


def test_commercial_conservation_guards_and_commodity_cost_propagation():
    with pytest.raises(ValueError, match="INVALID_TRANSFER_LINE"):
        compute_network_fulfillment(location_stock={"A": 10}, location_demand={"A": 5}, transfers=[("A", "B", -1, True)])
    with pytest.raises(ValueError, match="self-transfer"):
        compute_network_fulfillment(location_stock={"A": 10}, location_demand={"A": 5}, transfers=[("A", "A", 1, True)])
    with pytest.raises(ValueError, match="exceeds available"):
        compute_network_fulfillment(location_stock={"A": 10}, location_demand={"A": 5}, transfers=[("A", "B", 20, True)])

    # All-inadmissible without HOLD returns alternatives[0] escalated
    bad_alt = evaluate_commercial_alternative(
        action_type=CommercialActionType.MATCH_COMPETITOR,
        price=Decimal("1.00"), unit_cost=Decimal("0.98"),
        expected_demand_units=10, available_inventory_units=10,
        hold_product_contribution=Decimal("5.00"), min_gross_margin_pct=Decimal("10.0"),
    )
    chosen, esc, codes = select_commercial_action([bad_alt])
    assert esc is True and "NO_FULLY_FEASIBLE_ADMISSIBLE_ACTION_ESCALATED" in codes

    # Phase 3-R (7.1): Identical commercial inputs with two different commodity projected costs
    comm_id = uuid4()
    st_base = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.50"),
        hold_demand=100, match_demand=120, available_inventory=200,
    )
    st_lower = run_commercial_agent(
        sku="SNK-004", category="snacks", world_version="w1-44d77103e6",
        origin_date=date(2026, 11, 29),
        current_price=Decimal("2.00"), match_price=Decimal("1.80"), unit_cost=Decimal("1.50"),
        hold_demand=100, match_demand=120, available_inventory=200,
        commodity_ref_id=comm_id, projected_unit_cost=Decimal("1.40"),
    )
    r_base, r_lower = st_base["recommendation"], st_lower["recommendation"]
    assert r_base.evidence_fingerprint != r_lower.evidence_fingerprint
    assert r_lower.commodity_ref_id == comm_id
    hold_base = next(a for a in r_base.alternatives if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE)
    hold_lower = next(a for a in r_lower.alternatives if a.action_type == CommercialActionType.HOLD_CURRENT_PRICE)
    assert hold_lower.expected_product_contribution == hold_base.expected_product_contribution + Decimal("10.00")
