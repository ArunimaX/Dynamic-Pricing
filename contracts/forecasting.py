"""Typed immutable contracts for Phase 2C demand forecasting, risk & replenishment."""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from contracts.models import _Strict

FORECASTING_CONTRACT_VERSION = "1.0.0"


class ForecastTargetType(StrEnum):
    OBSERVED_SALES = "OBSERVED_SALES"
    AVAILABILITY_AWARE_DEMAND = "AVAILABILITY_AWARE_DEMAND"
    CUMULATIVE_LEAD_TIME_DEMAND = "CUMULATIVE_LEAD_TIME_DEMAND"
    SYNTHETIC_ORACLE_DIAGNOSTIC = "SYNTHETIC_ORACLE_DIAGNOSTIC"


class ForecastStatus(StrEnum):
    ESTIMATE = "ESTIMATE"
    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    INSUFFICIENT_CALIBRATION_DATA = "INSUFFICIENT_CALIBRATION_DATA"
    INSUFFICIENT_FORECAST_HORIZON = "INSUFFICIENT_FORECAST_HORIZON"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class CalibrationScope(StrEnum):
    SERIES = "SERIES"
    CATEGORY_FALLBACK = "CATEGORY_FALLBACK"
    GLOBAL_FALLBACK = "GLOBAL_FALLBACK"
    INSUFFICIENT = "INSUFFICIENT"


class RiskClassification(StrEnum):
    LOW = "LOW"
    MODERATE = "MODERATE"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class OverstockClassification(StrEnum):
    NORMAL = "NORMAL"
    ELEVATED = "ELEVATED"
    OVERSTOCK = "OVERSTOCK"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class FinancialStatus(StrEnum):
    FINANCIALLY_BENEFICIAL = "FINANCIALLY_BENEFICIAL"
    FINANCIALLY_UNFAVORABLE = "FINANCIALLY_UNFAVORABLE"
    INSUFFICIENT_FINANCIAL_EVIDENCE = "INSUFFICIENT_FINANCIAL_EVIDENCE"


class QuantileEstimate(_Strict):
    p10: Decimal = Field(ge=0)
    p25: Decimal = Field(ge=0)
    p50: Decimal = Field(ge=0)
    p75: Decimal = Field(ge=0)
    p90: Decimal = Field(ge=0)
    p95: Decimal = Field(ge=0)
    calibration_scope: CalibrationScope = CalibrationScope.SERIES
    calibration_samples: int = Field(ge=0, default=0)
    monotonicity_repaired: bool = False
    warnings: tuple[str, ...] = ()

    @field_validator("p10", "p25", "p50", "p75", "p90", "p95")
    @classmethod
    def _finite_nonneg(cls, v: Decimal) -> Decimal:
        if not v.is_finite() or v < 0:
            raise ValueError("quantiles must be finite non-negative Decimals")
        return v

    @model_validator(mode="after")
    def _monotonic(self) -> "QuantileEstimate":
        vals = (self.p10, self.p25, self.p50, self.p75, self.p90, self.p95)
        if any(vals[i] > vals[i + 1] for i in range(len(vals) - 1)):
            raise ValueError("quantiles must satisfy p10 <= p25 <= p50 <= p75 <= p90 <= p95")
        return self


class ForecastStep(_Strict):
    horizon_step: int = Field(ge=1)
    target_date: date
    point_forecast: Decimal = Field(ge=0)
    raw_point_forecast: Decimal | None = None
    clipped: bool = False
    quantiles: QuantileEstimate | None = None
    status: ForecastStatus = ForecastStatus.ESTIMATE
    reason_codes: tuple[str, ...] = ()

    @field_validator("point_forecast")
    @classmethod
    def _finite_nonneg(cls, v: Decimal) -> Decimal:
        if not v.is_finite() or v < 0:
            raise ValueError("point_forecast must be finite non-negative Decimal")
        return v


class SeriesForecastResult(_Strict):
    model_id: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    sku: str = Field(min_length=1)
    store_id: str = Field(min_length=1)
    origin_date: date
    target_type: ForecastTargetType = ForecastTargetType.OBSERVED_SALES
    steps: tuple[ForecastStep, ...] = ()
    status: ForecastStatus = ForecastStatus.ESTIMATE
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"
    fallback_used: bool = False
    reason_codes: tuple[str, ...] = ()
    diagnostics: dict[str, Any] = Field(default_factory=dict)


class ForecastMetricSummary(_Strict):
    model_id: str = Field(min_length=1)
    horizon_days: int = Field(ge=1)
    n_obs: int = Field(ge=0)
    mae: float | None = None
    rmse: float | None = None
    wape: float | None = None
    mase: float | None = None
    bias: float | None = None
    signed_error_sum: float | None = None
    medae: float | None = None
    pinball_p50: float | None = None
    pinball_p90: float | None = None
    coverage_p10_p90: float | None = None
    avg_width_p10_p90: float | None = None
    availability_rate: float = Field(ge=0.0, le=1.0, default=1.0)
    undefined_reasons: tuple[str, ...] = ()


class ModelCardRecord(_Strict):
    model_id: str = Field(min_length=1)
    algorithm_version: str = Field(min_length=1)
    feature_profile: str | None = None
    parameters: dict[str, Any] = Field(default_factory=dict)
    feature_spec_version: str = Field(default="demand_features@1.0.0")
    training_cutoff: date | None = None
    training_world: str = Field(min_length=1)
    training_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_type: ForecastTargetType = ForecastTargetType.OBSERVED_SALES
    lifecycle_state: Literal["CANDIDATE", "CHAMPION", "FALLBACK", "RETIRED"] = "CANDIDATE"
    selection_rationale: str = ""
    seed: int = 42
    metrics: dict[str, Any] = Field(default_factory=dict)


class LeadTimeDemandEstimate(_Strict):
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    origin_date: date
    lead_time_days: int = Field(ge=1)
    expected_demand: Decimal = Field(ge=0)
    std_demand: Decimal = Field(ge=0)
    quantiles: QuantileEstimate
    status: ForecastStatus = ForecastStatus.ESTIMATE
    reason_codes: tuple[str, ...] = ()


class StockPathPoint(_Strict):
    day_offset: int = Field(ge=1)
    target_date: date
    opening_available: Decimal
    inbound_qty: Decimal = Field(ge=0)
    expected_demand: Decimal = Field(ge=0)
    closing_raw_atp: Decimal
    expected_lost_units: Decimal = Field(ge=0)


class InventoryRiskAssessment(_Strict):
    risk_id: UUID | None = None
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    origin_date: date
    business_cutoff: datetime | None = None
    knowledge_cutoff: datetime | None = None
    review_horizon_days: int = Field(ge=1)
    lead_time_days: int = Field(ge=1)
    opening_physical_stock: int
    opening_active_reservations: int = Field(ge=0)
    opening_raw_atp: int
    inbound_included_qty: int = Field(ge=0)
    inbound_excluded_delayed_qty: int = Field(ge=0)
    stockout_prob_before_replenishment: Decimal = Field(ge=0, le=1)
    stockout_prob_in_horizon: Decimal = Field(ge=0, le=1)
    shortage_prob_horizon_end: Decimal = Field(ge=0, le=1)
    expected_lost_units: Decimal = Field(ge=0)
    expected_shortage_days: Decimal = Field(ge=0)
    earliest_stockout_date: date | None = None
    expected_fill_rate: Decimal | None = Field(default=None, ge=0, le=1)
    expected_ending_inventory: Decimal
    overstock_prob: Decimal = Field(ge=0, le=1)
    expected_excess_units: Decimal = Field(ge=0)
    days_of_supply: Decimal | None = None
    projected_carrying_cost: Decimal | None = None
    risk_classification: RiskClassification = RiskClassification.LOW
    overstock_classification: OverstockClassification = OverstockClassification.NORMAL
    status: ForecastStatus = ForecastStatus.ESTIMATE
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"
    policy_version: str = Field(min_length=1)
    calculation_version: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    stock_path: tuple[StockPathPoint, ...] = ()
    reason_codes: tuple[str, ...] = ()


class ReplenishmentEstimate(_Strict):
    estimate_id: UUID | None = None
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    origin_date: date
    lead_time_days: int = Field(ge=1)
    review_period_days: int = Field(ge=0)
    target_cycle_service_level: Decimal = Field(gt=0, lt=1)
    expected_lead_time_demand: Decimal = Field(ge=0)
    safety_stock_units: Decimal = Field(ge=0)
    safety_stock_method: Literal["DISTRIBUTION_QUANTILE", "ANALYTICAL_BENCHMARK", "INSUFFICIENT_EVIDENCE"]
    reorder_point_units: Decimal = Field(ge=0)
    order_up_to_level: Decimal = Field(ge=0)
    inventory_position: int
    preliminary_required_qty: int = Field(ge=0)
    recommended_order_qty: int = Field(ge=0)
    remaining_shortage_qty: int = Field(ge=0)
    case_pack_qty: int = Field(ge=1, default=1)
    moq_qty: int = Field(ge=0, default=0)
    max_order_qty: int | None = Field(default=None, ge=0)
    feasible: bool = True
    acquisition_cost: Decimal | None = None
    carrying_cost_estimate: Decimal | None = None
    shortage_cost_estimate: Decimal | None = None
    lost_margin_exposure: Decimal | None = None
    net_commercial_impact: Decimal | None = None
    financial_status: FinancialStatus = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    status: ForecastStatus = ForecastStatus.ESTIMATE
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"
    policy_version: str = Field(min_length=1)
    calculation_version: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason_codes: tuple[str, ...] = ()
