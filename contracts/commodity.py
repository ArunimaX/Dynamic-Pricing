"""Typed immutable contracts for Phase 3 Commodity Intelligence (TCS FR-4.01)."""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from contracts.models import _Strict

COMMODITY_CONTRACT_VERSION = "1.0.0"


class CommodityQuoteStatus(StrEnum):
    VALID = "VALID"
    QUARANTINED = "QUARANTINED"
    STALE = "STALE"


class EvidenceOrigin(StrEnum):
    SYNTHETIC_FEED = "SYNTHETIC_FEED"
    LOCAL_FILE = "LOCAL_FILE"
    OBSERVED = "OBSERVED"
    ASSUMPTION = "ASSUMPTION"


class MarketSignalType(StrEnum):
    STABLE = "STABLE"
    SUSTAINED_DECLINE = "SUSTAINED_DECLINE"
    SUSTAINED_INCREASE = "SUSTAINED_INCREASE"
    SUDDEN_PRICE_SHOCK = "SUDDEN_PRICE_SHOCK"
    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"


class CommodityInstrument(_Strict):
    commodity_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=120)
    category: str = Field(min_length=1, max_length=64)
    grade: str = Field(default="STANDARD", min_length=1, max_length=64)
    market: str = Field(default="GLOBAL", min_length=1, max_length=64)
    canonical_unit: str = Field(min_length=1, max_length=16)  # kg, l, kwh, unit
    quote_currency: str = Field(pattern=r"^[A-Z]{3}$")
    source_id: str = Field(min_length=1, max_length=64)
    source_quality: Literal["HIGH", "MEDIUM", "LOW", "SYNTHETIC"] = "SYNTHETIC"
    valid_from: date
    valid_to: date | None = None
    density_kg_per_l: Decimal | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _check_dates(self) -> "CommodityInstrument":
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to must be >= valid_from")
        return self


class FxQuote(_Strict):
    fx_quote_id: UUID
    base_currency: str = Field(pattern=r"^[A-Z]{3}$")
    quote_currency: str = Field(pattern=r"^[A-Z]{3}$")
    rate: Decimal = Field(gt=0)
    effective_date: date
    available_at: datetime
    source_id: str = Field(min_length=1, max_length=64)
    evidence_origin: EvidenceOrigin = EvidenceOrigin.SYNTHETIC_FEED

    @field_validator("rate")
    @classmethod
    def _finite_pos(cls, v: Decimal) -> Decimal:
        if not v.is_finite() or v <= 0:
            raise ValueError("FX rate must be finite and > 0")
        return v


class MarketQuote(_Strict):
    quote_id: UUID
    source_obs_id: str = Field(min_length=1, max_length=128)
    commodity_id: str = Field(min_length=1, max_length=64)
    market: str = Field(default="GLOBAL", min_length=1, max_length=64)
    grade: str = Field(default="STANDARD", min_length=1, max_length=64)
    quote_type: Literal["SPOT", "FUTURES_FRONT", "INDEX", "CONTRACT_REF"] = "SPOT"
    price: Decimal
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    unit: str = Field(min_length=1, max_length=16)  # tonne, kg, g, l, ml
    effective_at: datetime
    published_at: datetime
    ingested_at: datetime
    source_revision: int = Field(default=1, ge=1)
    source_id: str = Field(min_length=1, max_length=64)
    evidence_origin: EvidenceOrigin = EvidenceOrigin.SYNTHETIC_FEED
    status: CommodityQuoteStatus = CommodityQuoteStatus.VALID
    quarantine_reasons: tuple[str, ...] = ()
    content_fingerprint: str = Field(default="", max_length=64)

    @field_validator("price")
    @classmethod
    def _finite(cls, v: Decimal) -> Decimal:
        if not v.is_finite():
            raise ValueError("quote price must be finite")
        return v


class NormalizedQuote(_Strict):
    quote_id: UUID
    commodity_id: str
    effective_date: date
    original_price: Decimal
    original_currency: str
    original_unit: str
    normalized_price_gbp: Decimal = Field(ge=0)
    canonical_unit: str
    fx_quote_id: UUID | None = None
    fx_rate_applied: Decimal = Field(gt=0)
    density_applied: Decimal | None = None
    conversion_method: str
    conversion_version: str = "norm@1.0.0"


class ProductExposure(_Strict):
    exposure_id: str = Field(min_length=1, max_length=128)
    sku: str = Field(min_length=1, max_length=64)
    commodity_id: str = Field(min_length=1, max_length=64)
    exposure_basis: Literal["QUANTITY_BOM", "SPEND_SHARE"] = "QUANTITY_BOM"
    material_qty_per_unit: Decimal = Field(ge=0)
    measurement_unit: str = Field(min_length=1, max_length=16)
    yield_factor: Decimal = Field(default=Decimal("1.0"), gt=0, le=1)
    processing_loss_pct: Decimal = Field(default=Decimal("0.0"), ge=0, lt=100)
    exposure_fraction: Decimal = Field(default=Decimal("1.0"), ge=0, le=1)
    supplier_pass_through: Decimal = Field(default=Decimal("0.5"), ge=0, le=1)
    procurement_lag_days: int = Field(default=0, ge=0)
    hedged_fraction: Decimal = Field(default=Decimal("0.0"), ge=0, le=1)
    fixed_price_fraction: Decimal = Field(default=Decimal("0.0"), ge=0, le=1)
    contract_ref: str | None = None
    valid_from: date
    valid_to: date | None = None
    evidence_origin: EvidenceOrigin = EvidenceOrigin.ASSUMPTION
    assumption_status: Literal["PROVISIONAL", "CALIBRATED", "STAKEHOLDER_APPROVED"] = "PROVISIONAL"

    @model_validator(mode="after")
    def _validate_fractions(self) -> "ProductExposure":
        if self.hedged_fraction + self.fixed_price_fraction > Decimal("1.0"):
            raise ValueError("hedged_fraction + fixed_price_fraction must be <= 1.0")
        if self.valid_to is not None and self.valid_to < self.valid_from:
            raise ValueError("valid_to must be >= valid_from")
        return self


class CostDecomposition(_Strict):
    sku: str
    commodity_id: str
    effective_input_qty: Decimal = Field(ge=0)
    market_exposed_fraction: Decimal = Field(ge=0, le=1)
    protected_fraction: Decimal = Field(ge=0, le=1)
    previous_unit_cost: Decimal = Field(ge=0)
    projected_unit_cost: Decimal = Field(ge=0)
    raw_material_saving_per_unit: Decimal
    effective_saving_per_unit: Decimal
    cost_change_pct: Decimal | None = None
    earliest_applicable_date: date
    supplier_pass_through: Decimal = Field(ge=0, le=1)
    inventory_coverage_days: int = Field(default=0, ge=0)
    other_non_commodity_cost: Decimal = Field(default=Decimal("0.00"), ge=0)
    cost_status: Literal["ESTIMATE", "INSUFFICIENT_EVIDENCE"] = "ESTIMATE"
    reason_codes: tuple[str, ...] = ()


class CommoditySignal(_Strict):
    commodity_id: str
    as_of_date: date
    latest_price_gbp: Decimal | None = None
    daily_change_pct: Decimal | None = None
    weekly_change_pct: Decimal | None = None
    ma_7d: Decimal | None = None
    ma_14d: Decimal | None = None
    ma_28d: Decimal | None = None
    ewma: Decimal | None = None
    volatility: Decimal | None = None
    median: Decimal | None = None
    mad: Decimal | None = None
    trend_slope: Decimal | None = None
    signal_type: MarketSignalType = MarketSignalType.INSUFFICIENT_DATA
    obs_count: int = Field(ge=0)
    days_since_last_obs: int | None = None
    is_stale: bool = False
    warnings: tuple[str, ...] = ()


class CommodityForecastResult(_Strict):
    commodity_id: str
    model_id: str
    algorithm_version: str = "comm-fc@1.0.0"
    origin_date: date
    horizon_days: int = Field(ge=1)
    point_forecasts: tuple[Decimal, ...]
    lower_bounds: tuple[Decimal | None, ...] = ()
    upper_bounds: tuple[Decimal | None, ...] = ()
    sample_size: int = Field(ge=0)
    mae_backtest: Decimal | None = None
    wape_backtest: Decimal | None = None
    baseline_wape_backtest: Decimal | None = None
    fallback_used: bool = False
    warnings: tuple[str, ...] = ()
