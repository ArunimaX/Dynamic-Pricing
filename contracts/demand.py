"""Typed immutable contracts for Phase 2C-1 demand dataset and temporal features.

Rules:
- Distinguish observed sales from latent demand (never fabricate missing demand as zero).
- Never expose hidden simulator parameters or synthetic ground truth in operational features.
- All monetary values use exact `Decimal`.
"""
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, field_validator

from contracts.models import _Strict

DEMAND_SCHEMA_VERSION = "1.0.0"


class ObservationQuality(StrEnum):
    OBSERVED_AVAILABLE = "OBSERVED_AVAILABLE"
    POTENTIALLY_CENSORED = "POTENTIALLY_CENSORED"
    CONFIRMED_CENSORED = "CONFIRMED_CENSORED"
    ZERO_SALES_AVAILABLE = "ZERO_SALES_AVAILABLE"
    ZERO_STOCK = "ZERO_STOCK"
    MISSING_SALES = "MISSING_SALES"
    MISSING_STOCK = "MISSING_STOCK"
    INCONSISTENT_EVIDENCE = "INCONSISTENT_EVIDENCE"


class DemandEvidenceOrigin(StrEnum):
    OBSERVED = "OBSERVED"
    DERIVED = "DERIVED"
    INFERRED = "INFERRED"
    SYNTHETIC_OBSERVATION = "SYNTHETIC_OBSERVATION"
    SYNTHETIC_TRUTH = "SYNTHETIC_TRUTH"
    MISSING = "MISSING"


class DemandObservation(_Strict):
    sku: str = Field(min_length=1)
    store_id: str = Field(min_length=1)
    business_date: date
    observed_sales_units: int | None = None
    closing_stock_units: int | None = None
    opening_stock_units: int | None = None
    known_receipt_units: int | None = None
    shelf_price: Decimal | None = None
    competitor_min_unit_price: Decimal | None = None
    is_promo: bool | None = None
    quality: ObservationQuality
    reason_codes: tuple[str, ...] = ()
    world_version: str = Field(min_length=1)
    dataset_version: str = Field(default=DEMAND_SCHEMA_VERSION, min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    evidence_origin: DemandEvidenceOrigin = DemandEvidenceOrigin.SYNTHETIC_OBSERVATION
    knowledge_available_date: date | None = None
    source_ref: str = Field(default="", max_length=256)

    @field_validator("shelf_price", "competitor_min_unit_price")
    @classmethod
    def _finite_price(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and (not v.is_finite() or v <= 0):
            raise ValueError("prices must be positive finite Decimals")
        return v


class DemandFeatureSpec(_Strict):
    version: str = Field(min_length=1)
    lags: tuple[int, ...] = (1, 2, 3, 7, 14, 21, 28)
    rolling_windows: tuple[int, ...] = (3, 7, 14, 28)
    horizons: tuple[int, ...] = (1, 7, 14, 28)
    std_ddof: Literal[0, 1] = 1
    min_history_days: int = Field(default=28, ge=1)
    knowledge_cutoff_convention: str = Field(min_length=1)
    assumptions: tuple[str, ...] = ()


class TemporalSplitDefinition(_Strict):
    split_id: str = Field(min_length=1)
    mode: Literal["expanding", "sliding"]
    horizon_days: int = Field(gt=0)
    train_start: date
    train_end: date
    origin_date: date
    val_start: date
    val_end: date
    status: Literal["OK", "INSUFFICIENT_HISTORY"] = "OK"


class DemandDatasetValidationReport(_Strict):
    total_observations: int = Field(ge=0)
    series_count: int = Field(ge=0)
    eligible_count: int = Field(ge=0)
    potentially_censored_count: int = Field(ge=0)
    missing_count: int = Field(ge=0)
    error_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    quality_counts: dict[str, int] = Field(default_factory=dict)
    is_valid: bool = True


class DemandDatasetManifest(_Strict):
    dataset_id: str = Field(min_length=1)
    source_world_version: str = Field(min_length=1)
    dataset_type: Literal["REFERENCE", "EVALUATION"]
    feature_spec_version: str = Field(min_length=1)
    observation_version: str = Field(min_length=1)
    transformation_version: str = Field(min_length=1)
    seed: int | None = None
    source_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    feature_config_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    output_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    as_of_date: date
    date_start: date | None = None
    date_end: date | None = None
    products_count: int = Field(ge=0)
    stores_count: int = Field(ge=0)
    series_count: int = Field(ge=0)
    input_row_count: int = Field(ge=0)
    output_row_count: int = Field(ge=0)
    feature_count: int = Field(ge=0)
    quality_counts: dict[str, int] = Field(default_factory=dict)
    exclusion_reasons: dict[str, int] = Field(default_factory=dict)
    splits: tuple[TemporalSplitDefinition, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)


class DemandDatasetBuildRequest(_Strict):
    source: Literal["reference", "evaluation"]
    as_of_date: date | None = None
    seed: int = 42
    days: int = Field(default=730, ge=1, le=3650)
    horizon_days: int = Field(default=1, ge=1, le=90)
