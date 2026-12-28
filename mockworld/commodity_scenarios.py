"""Deterministic synthetic commodity market fixtures for Phase 3 evaluation (COM-S0..COM-S24).

Kept strictly separate from immutable reference world `w1-44d77103e6`.
No operational agent imports this module.
"""
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
import random
from uuid import uuid4

from contracts.commodity import (
    CommodityInstrument,
    EvidenceOrigin,
    FxQuote,
    MarketQuote,
    ProductExposure,
)


def default_instruments(valid_from: date = date(2024, 1, 1)) -> list[CommodityInstrument]:
    return [
        CommodityInstrument(
            commodity_id="PALM_OIL", name="Crude Palm Oil", category="edible_oils",
            canonical_unit="kg", quote_currency="USD", source_id="synth-comm-v1",
            valid_from=valid_from, density_kg_per_l=Decimal("0.9100"),
        ),
        CommodityInstrument(
            commodity_id="SUNFLOWER_OIL", name="Refined Sunflower Oil", category="edible_oils",
            canonical_unit="kg", quote_currency="EUR", source_id="synth-comm-v1",
            valid_from=valid_from, density_kg_per_l=Decimal("0.9200"),
        ),
        CommodityInstrument(
            commodity_id="SOYBEAN_OIL", name="Soybean Oil", category="edible_oils",
            canonical_unit="kg", quote_currency="USD", source_id="synth-comm-v1",
            valid_from=valid_from, density_kg_per_l=Decimal("0.9200"),
        ),
        CommodityInstrument(
            commodity_id="WHEAT", name="Milling Wheat", category="grains",
            canonical_unit="kg", quote_currency="GBP", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="SUGAR", name="White Sugar", category="sweeteners",
            canonical_unit="kg", quote_currency="USD", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="COCOA", name="Cocoa Beans", category="cocoa",
            canonical_unit="kg", quote_currency="GBP", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="MILK_SOLIDS", name="Skimmed Milk Powder", category="dairy",
            canonical_unit="kg", quote_currency="EUR", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="POTATOES", name="Crisping Potatoes", category="produce",
            canonical_unit="kg", quote_currency="GBP", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="CORN", name="Feed/Food Corn", category="grains",
            canonical_unit="kg", quote_currency="USD", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="PACKAGING_PLASTIC", name="Food-Grade Resin Packaging", category="packaging",
            canonical_unit="kg", quote_currency="GBP", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
        CommodityInstrument(
            commodity_id="ENERGY_ELEC", name="Industrial Electricity", category="energy",
            canonical_unit="kwh", quote_currency="GBP", source_id="synth-comm-v1",
            valid_from=valid_from,
        ),
    ]


def generate_commodity_series(
    *,
    commodity_id: str,
    start_date: date,
    days: int = 730,
    base_price: Decimal = Decimal("1000.00"),
    currency: str = "GBP",
    unit: str = "tonne",
    daily_drift: Decimal = Decimal("0.0000"),
    volatility: float = 0.015,
    seed: int = 42,
) -> list[MarketQuote]:
    rng = random.Random(seed)
    p = float(base_price)
    quotes: list[MarketQuote] = []
    for d_idx in range(days):
        d = start_date + timedelta(days=d_idx)
        shock = rng.gauss(float(daily_drift), volatility)
        p = max(1.0, p * (1.0 + shock))
        px = Decimal(str(p)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        eff = datetime(d.year, d.month, d.day, 12, 0, tzinfo=UTC)
        quotes.append(MarketQuote(
            quote_id=uuid4(),
            source_obs_id=f"{commodity_id}-{d.isoformat()}",
            commodity_id=commodity_id,
            price=px,
            currency=currency,
            unit=unit,
            effective_at=eff,
            published_at=eff + timedelta(hours=1),
            ingested_at=eff + timedelta(hours=2),
            source_revision=1,
            source_id="synth-comm-v1",
            evidence_origin=EvidenceOrigin.SYNTHETIC_FEED,
        ))
    return quotes


def sample_fx_quotes(start_date: date, days: int = 1) -> list[FxQuote]:
    out: list[FxQuote] = []
    for d_idx in range(days):
        d = start_date + timedelta(days=d_idx)
        avail = datetime(d.year, d.month, d.day, 10, 0, tzinfo=UTC)
        out.append(FxQuote(
            fx_quote_id=uuid4(), base_currency="USD", quote_currency="GBP",
            rate=Decimal("0.800000"), effective_date=d, available_at=avail,
            source_id="synth-fx-v1",
        ))
        out.append(FxQuote(
            fx_quote_id=uuid4(), base_currency="EUR", quote_currency="GBP",
            rate=Decimal("0.850000"), effective_date=d, available_at=avail,
            source_id="synth-fx-v1",
        ))
    return out


def sample_exposures(valid_from: date = date(2024, 1, 1)) -> list[ProductExposure]:
    return [
        ProductExposure(
            exposure_id="EXP-OIL-001-SUN", sku="OIL-001", commodity_id="SUNFLOWER_OIL",
            material_qty_per_unit=Decimal("0.9200"), measurement_unit="kg",
            yield_factor=Decimal("0.9800"), supplier_pass_through=Decimal("0.60"),
            procurement_lag_days=14, valid_from=valid_from,
        ),
        ProductExposure(
            exposure_id="EXP-SNK-004-POT", sku="SNK-004", commodity_id="POTATOES",
            material_qty_per_unit=Decimal("0.5000"), measurement_unit="kg",
            yield_factor=Decimal("0.9500"), supplier_pass_through=Decimal("0.50"),
            procurement_lag_days=7, valid_from=valid_from,
        ),
        ProductExposure(
            exposure_id="EXP-SNK-004-PALM", sku="SNK-004", commodity_id="PALM_OIL",
            material_qty_per_unit=Decimal("0.0800"), measurement_unit="kg",
            yield_factor=Decimal("1.0000"), supplier_pass_through=Decimal("0.50"),
            procurement_lag_days=14, valid_from=valid_from,
        ),
    ]
