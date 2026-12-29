"""Phase 5.1 unit tests: D01 demand-map strictness, D03 funding recomputation reversal,
and 25 genuinely distinct commodity scenario checks (D18/P21).
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from agents.commercial.graph import run_commercial_agent
from contracts.commercial_decisions import CommercialActionType
from contracts.promotion import FundingTerms, HalfOpenWindow
from contracts.commodity import CommodityQuoteStatus, FxQuote, MarketQuote, ProductExposure
from engines.commodity_cost import compute_product_cost_impact
from engines.commodity_market import CommodityNormalizationError, normalize_quote
from engines.promotion import compute_funding_applied, generate_promotion_grid


def test_d01_incomplete_demand_map_never_falls_back_to_baseline() -> None:
    # Map has ONLY 10% -> must NOT fabricate 5%, 15%, or 20%
    cands = generate_promotion_grid(
        sku="SKU-D01",
        category="snacks",
        store_scope="ALL",
        start_dates=(date(2026, 12, 1),),
        regular_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_by_discount={Decimal("10.0"): 150},
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert len(cands) > 0
    assert all(c.economics.expected_demand_units == 150 for c in cands)

    # Genuine zero demand MUST remain 0 (not missing!)
    cands_zero = generate_promotion_grid(
        sku="SKU-D01Z",
        category="snacks",
        store_scope="ALL",
        start_dates=(date(2026, 12, 1),),
        regular_price=Decimal("10.00"),
        unit_cost=Decimal("6.00"),
        baseline_fulfilled_units=100,
        expected_demand_by_discount={Decimal("10.0"): 0},
        available_stock_units=200,
        incremental_fixed_cost=Decimal("20.00"),
    )
    assert len(cands_zero) > 0
    assert all(c.economics.expected_demand_units == 0 for c in cands_zero)

    # Conflicting Decimal-equivalent string keys rejected
    with pytest.raises(ValueError, match="CONFLICTING_DUPLICATE_DISCOUNT_KEY"):
        generate_promotion_grid(
            sku="SKU-D01C",
            category="snacks",
            store_scope="ALL",
            start_dates=(date(2026, 12, 1),),
            regular_price=Decimal("10.00"),
            unit_cost=Decimal("6.00"),
            baseline_fulfilled_units=100,
            expected_demand_by_discount={"10": 140, "10.0": 150},  # type: ignore[arg-type]
            available_stock_units=200,
        )


def test_d03_funding_fixtures_and_capped_fulfillment_reversal() -> None:
    f_uncapped = FundingTerms(per_unit_funding=Decimal("0.50"), verified=True, currency="GBP")
    f_capped = FundingTerms(per_unit_funding=Decimal("0.50"), cap_amount=Decimal("25.00"), verified=True, currency="GBP")
    f_unver = FundingTerms(per_unit_funding=Decimal("0.50"), verified=False, currency="GBP")

    assert compute_funding_applied(f_uncapped, 150, "GBP") == Decimal("75.00")
    assert compute_funding_applied(f_uncapped, 100, "GBP") == Decimal("50.00")
    assert compute_funding_applied(f_capped, 100, "GBP") == Decimal("25.00")
    assert compute_funding_applied(f_uncapped, 0, "GBP") == Decimal("0.00")
    assert compute_funding_applied(f_unver, 150, "GBP") == Decimal("0.00")

    # Reversal fixture: at 150 units, promo contrib = 450, funding = 150*0.50 = 75, fixed = 120 -> net = 405 (+5 vs 400 HOLD) -> PROMOTE!
    # When commercial stock caps fulfillment to 100 units: promo contrib = 300, funding MUST drop to 100*0.50 = 50 -> net = 230 (-170 vs HOLD) -> HOLD!
    base_src = {
        "source_record_id": str(uuid4()),
        "source_table": "promotion.recommendation",
        "source_status": "PENDING",
        "campaign_ref": "CAMP-D03",
        "campaign_revision": 1,
        "action": "ESCALATE_REVIEW",
        "currency": "GBP",
        "store_scope": "ALL",
        "window_start": "2026-12-01",
        "window_end": "2026-12-08",
        "business_date": "2026-11-29",
        "regular_price": "10.00",
        "promo_price": "9.00",
        "incremental_fixed_cost": "120.00",
        "funding_applied": "75.00",
        "verified_funding_applied": "75.00",
        "funding_per_unit": "0.50",
        "funding_cap": None,
        "funding_verified": True,
        "funding_currency": "GBP",
        "available_stock_units": 200,
        "fulfilled_units": 150,
        "expected_demand_units": 150,
        "baseline_fulfilled_units": 100,
        "requires_escalation": True,
        "content_checksum": "a" * 64,
        "evidence_fingerprint": "b" * 64,
    }
    rec_full = run_commercial_agent(
        sku="SKU-D03", category="snacks", world_version="w1-d03", scenario_id="baseline",
        location_scope="NATIONAL", origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"), match_price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        hold_demand=100, match_demand=100, available_inventory=200,
        promotion_ref_id=uuid4(), promotion_source=base_src,
    )["recommendation"]
    assert rec_full.selected_action == CommercialActionType.PROMOTE
    assert rec_full.net_contribution_low == Decimal("5.00")

    rec_capped = run_commercial_agent(
        sku="SKU-D03", category="snacks", world_version="w1-d03", scenario_id="baseline",
        location_scope="NATIONAL", origin_date=date(2026, 11, 29),
        current_price=Decimal("10.00"), match_price=Decimal("10.00"), unit_cost=Decimal("6.00"),
        hold_demand=100, match_demand=100, available_inventory=100,
        promotion_ref_id=uuid4(), promotion_source=base_src,
    )["recommendation"]
    assert rec_capped.selected_action == CommercialActionType.HOLD_CURRENT_PRICE
    p_alt = next(a for a in rec_capped.alternatives if a.action_type == CommercialActionType.PROMOTE)
    # 300 contrib - 400 hold + 50 recomputed funding - 120 fixed = -170.00 (NOT -145.00!)
    assert p_alt.net_incremental_impact_low == Decimal("-170.00")


def test_d18_twenty_five_distinct_commodity_scenarios() -> None:
    """25 genuinely distinct executable commodity scenarios calling real production engines."""
    ts = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
    fx_usd = FxQuote(
        fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP",
        rate=Decimal("0.80"), effective_date=date(2026, 11, 29), available_at=ts, source_id="fx-test",
    )

    def _q(price: str, cur: str, unit: str, status=CommodityQuoteStatus.VALID) -> MarketQuote:
        return MarketQuote(
            quote_id=uuid4(), source_obs_id=uuid4().hex, commodity_id="COMM-T",
            price=Decimal(price), currency=cur, unit=unit,
            effective_at=ts, published_at=ts, ingested_at=ts, source_id="src-t", status=status,
        )

    # 1–5: Unit conversions (same, g->kg, tonne->kg, ml->l, l->kg with density)
    assert normalize_quote(_q("10.00", "GBP", "kg"), canonical_unit="kg").normalized_price_gbp == Decimal("10.0000")
    assert normalize_quote(_q("0.01", "GBP", "g"), canonical_unit="kg").normalized_price_gbp == Decimal("10.0000")
    assert normalize_quote(_q("2000.00", "GBP", "tonne"), canonical_unit="kg").normalized_price_gbp == Decimal("2.0000")
    assert normalize_quote(_q("0.002", "GBP", "ml"), canonical_unit="l").normalized_price_gbp == Decimal("2.0000")
    assert normalize_quote(_q("1.80", "GBP", "l"), canonical_unit="kg", density_kg_per_l=Decimal("0.90")).normalized_price_gbp == Decimal("2.0000")

    # 6–10: FX & error cases (USD->GBP, missing FX, missing density, incompatible unit, quarantined quote)
    assert normalize_quote(_q("10.00", "USD", "kg"), canonical_unit="kg", fx_quotes=[fx_usd], knowledge_cutoff=ts).normalized_price_gbp == Decimal("8.0000")
    with pytest.raises(CommodityNormalizationError, match="missing as-of FX"):
        normalize_quote(_q("10.00", "EUR", "kg"), canonical_unit="kg", fx_quotes=[fx_usd], knowledge_cutoff=ts)
    with pytest.raises(CommodityNormalizationError):
        normalize_quote(_q("1.00", "GBP", "l"), canonical_unit="kg")
    with pytest.raises(CommodityNormalizationError):
        normalize_quote(_q("1.00", "GBP", "each"), canonical_unit="kg")
    with pytest.raises(CommodityNormalizationError, match="quarantined"):
        normalize_quote(_q("1.00", "GBP", "kg", status=CommodityQuoteStatus.QUARANTINED), canonical_unit="kg")

    # 11–25: 15 distinct cost pass-through / hedge / fixed / lag / BOM / missing evidence scenarios
    def _exp(mat_qty="1.0", yld="1.0", efrac="1.0", pt="1.0", lag=0, hdg="0.0", fxd="0.0") -> ProductExposure:
        return ProductExposure(
            exposure_id=f"EXP-{uuid4().hex[:6]}", sku="SKU-C", commodity_id="COMM-T",
            material_qty_per_unit=Decimal(mat_qty), measurement_unit="kg",
            yield_factor=Decimal(yld), exposure_fraction=Decimal(efrac),
            supplier_pass_through=Decimal(pt), procurement_lag_days=lag,
            hedged_fraction=Decimal(hdg), fixed_price_fraction=Decimal(fxd),
            valid_from=date(2026, 1, 1),
        )

    scenarios = [
        ("11_drop_full_pt", _exp(pt="1.0"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("9.0000")),
        ("12_drop_zero_pt", _exp(pt="0.0"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("10.0000")),
        ("13_drop_half_pt", _exp(pt="0.5"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("9.5000")),
        ("14_rise_full_pt", _exp(pt="1.0"), Decimal("4.00"), Decimal("5.00"), 0, "ESTIMATE", Decimal("11.0000")),
        ("15_rise_zero_pt", _exp(pt="0.0"), Decimal("4.00"), Decimal("5.00"), 0, "ESTIMATE", Decimal("10.0000")),
        ("16_hedged_half", _exp(hdg="0.5"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("9.5000")),
        ("17_fixed_half", _exp(fxd="0.5"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("9.5000")),
        ("18_fully_hedged", _exp(hdg="1.0"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("10.0000")),
        ("19_fully_fixed", _exp(fxd="1.0"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("10.0000")),
        ("20_partial_bom", _exp(mat_qty="0.5"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("9.5000")),
        ("21_yield_loss", _exp(mat_qty="0.8", yld="0.8"), Decimal("5.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("9.0000")),
        ("22_flat_price", _exp(pt="1.0"), Decimal("4.00"), Decimal("4.00"), 0, "ESTIMATE", Decimal("10.0000")),
        ("23_lag_14d", _exp(lag=14), Decimal("5.00"), Decimal("4.00"), 7, "ESTIMATE", Decimal("9.0000")),
        ("24_missing_new_price", _exp(), Decimal("5.00"), None, 0, "INSUFFICIENT_EVIDENCE", Decimal("10.0000")),
        ("25_missing_old_price", _exp(), None, Decimal("4.00"), 0, "INSUFFICIENT_EVIDENCE", Decimal("10.0000")),
    ]
    for name, exp, old_p, new_p, inv_cov, exp_status, exp_proj in scenarios:
        res = compute_product_cost_impact(
            exposure=exp, previous_unit_cost=Decimal("10.00"),
            old_commodity_price_gbp=old_p, new_commodity_price_gbp=new_p,
            as_of_date=date(2026, 11, 29), inventory_coverage_days=inv_cov,
        )
        assert res.cost_status == exp_status, (name, res)
        assert res.projected_unit_cost == exp_proj, (name, res)
