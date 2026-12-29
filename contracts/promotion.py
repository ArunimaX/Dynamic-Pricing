"""Typed contracts for the Promotion Optimization Agent (Phase 5, TCS FR-4.02).

All money is Decimal. All timestamps are timezone-aware UTC.
Campaign windows are half-open [start_date, end_date).
Proposed impacts are always ESTIMATE; execution is always DISABLED_NO_PROMOTION_EXECUTED.
"""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
import hashlib
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PROMOTION_CONTRACT_VERSION = "promotion@1.0.0"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(UTC)


def _canonical_json(obj: Any) -> str:
    def _norm(v: Any) -> Any:
        if isinstance(v, Decimal):
            if not v.is_finite():
                raise ValueError(f"non-finite Decimal: {v!r}")
            s = format(v.normalize(), "f")
            return "0" if s == "-0" else s
        if isinstance(v, UUID):
            return str(v)
        if isinstance(v, datetime):
            return _to_utc(v).isoformat()
        if isinstance(v, date):
            return v.isoformat()
        if isinstance(v, BaseModel):
            return {k: _norm(val) for k, val in sorted(v.model_dump(mode="python").items())}
        if isinstance(v, dict):
            return {str(k): _norm(val) for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))}
        if isinstance(v, (list, tuple)):
            return [_norm(x) for x in v]
        if isinstance(v, float):
            raise ValueError("floats forbidden in promotion contracts; use Decimal")
        return v

    return json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), allow_nan=False)


class PromotionMechanic(StrEnum):
    TPR = "TPR"
    MULTIBUY = "MULTIBUY"
    BUNDLE = "BUNDLE"
    LOYALTY_OFFER = "LOYALTY_OFFER"


class PromotionAction(StrEnum):
    RETAIN_BASELINE = "RETAIN_BASELINE"
    PROPOSE_PROMOTION = "PROPOSE_PROMOTION"
    ESCALATE_REVIEW = "ESCALATE_REVIEW"
    VETO_MARGIN = "VETO_MARGIN"
    VETO_STOCK = "VETO_STOCK"
    VETO_POLICY = "VETO_POLICY"


class PromotionStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"


class DiscountBasis(StrEnum):
    PERCENT_OFF_REGULAR = "PERCENT_OFF_REGULAR"
    FIXED_UNIT_PRICE = "FIXED_UNIT_PRICE"


class DataClassification(StrEnum):
    ESTIMATE = "ESTIMATE"
    HISTORICAL_OBSERVED = "HISTORICAL_OBSERVED"
    ASSUMPTION = "ASSUMPTION"


class FundingTerms(_Strict):
    funding_id: str | None = None
    supplier_name: str | None = None
    per_unit_funding: Decimal = Decimal("0.00")
    cap_amount: Decimal | None = None
    verified: bool = False
    currency: str = "GBP"
    evidence_origin: DataClassification = DataClassification.ASSUMPTION

    @field_validator("per_unit_funding", "cap_amount")
    @classmethod
    def _nonneg(cls, v: Decimal | None) -> Decimal | None:
        if v is not None and (not v.is_finite() or v < Decimal("0")):
            raise ValueError("funding amounts must be finite and >= 0")
        return v


class HalfOpenWindow(_Strict):
    start_date: date
    end_date: date  # exclusive
    business_timezone: str = "Europe/London"

    @model_validator(mode="after")
    def _valid(self) -> "HalfOpenWindow":
        if self.end_date <= self.start_date:
            raise ValueError("half-open window requires end_date > start_date")
        return self

    @property
    def duration_days(self) -> int:
        return (self.end_date - self.start_date).days


class PromotionEconomics(_Strict):
    """Exact Decimal economics for one promotional candidate vs. a single no-promo baseline."""
    regular_price: Decimal
    promo_price: Decimal
    unit_cost: Decimal
    currency: str = "GBP"
    baseline_fulfilled_units: int = Field(ge=0)
    expected_demand_units: int = Field(ge=0)
    available_stock_units: int = Field(ge=0)
    fulfilled_units: int = Field(ge=0)
    unmet_demand_units: int = Field(ge=0)
    baseline_revenue: Decimal
    baseline_contribution: Decimal
    promo_revenue: Decimal
    variable_cogs: Decimal
    gross_contribution_before_adjustments: Decimal
    verified_funding_applied: Decimal = Decimal("0.00")
    incremental_fixed_cost: Decimal = Decimal("0.00")
    markdown_cost: Decimal = Decimal("0.00")
    budget_exposure: Decimal = Decimal("0.00")
    incremental_logistics_cost: Decimal = Decimal("0.00")
    cannibalization_cost: Decimal = Decimal("0.00")
    post_event_displacement_cost: Decimal = Decimal("0.00")
    evidenced_halo_benefit: Decimal = Decimal("0.00")
    net_contribution: Decimal
    delta_vs_baseline: Decimal
    conservative_delta: Decimal
    upside_delta: Decimal
    unit_contribution_at_promo: Decimal
    break_even_units: int | None = None
    first_strictly_profitable_units: int | None = None
    classification: Literal["ESTIMATE"] = "ESTIMATE"

    @field_validator(
        "baseline_fulfilled_units",
        "expected_demand_units",
        "available_stock_units",
        "fulfilled_units",
        "unmet_demand_units",
        mode="before",
    )
    @classmethod
    def _reject_bool_units(cls, v: Any) -> Any:
        if isinstance(v, bool):
            raise ValueError("boolean values are forbidden for unit quantities")
        return v


class PromotionCandidate(_Strict):
    candidate_id: str
    sku: str
    category: str
    store_scope: str
    window: HalfOpenWindow
    mechanic: PromotionMechanic = PromotionMechanic.TPR
    discount_basis: DiscountBasis = DiscountBasis.PERCENT_OFF_REGULAR
    discount_pct: Decimal
    funding: FundingTerms = Field(default_factory=FundingTerms)
    economics: PromotionEconomics
    eligible: bool
    veto_reasons: tuple[str, ...] = ()
    requires_escalation: bool = False
    is_selected: bool = False
    portfolio_rank: int | None = None
    evidence_classification: Literal["ESTIMATE"] = "ESTIMATE"


class PromotionPlanResult(_Strict):
    solver_used: Literal["EXACT_ENUMERATION", "DETERMINISTIC_GREEDY_FALLBACK"]
    is_optimal_proven: bool
    states_evaluated: int = Field(ge=0)
    budget_limit: Decimal
    budget_used: Decimal
    tie_break_rule: str
    selected_candidate_ids: tuple[str, ...]
    total_delta_vs_baseline: Decimal
    total_conservative_delta: Decimal
    fallback_triggered: bool = False


class PromotionHistoricalRecord(_Strict):
    record_id: UUID
    world_version: str
    scenario_id: str
    sku: str
    store_scope: str
    window: HalfOpenWindow
    mechanic: PromotionMechanic
    regular_price: Decimal
    effective_price: Decimal
    observed_units: int | None = None
    observed_revenue: Decimal | None = None
    stockout_exposed: bool | None = None
    classification: Literal["HISTORICAL_OBSERVED"] = "HISTORICAL_OBSERVED"
    knowledge_cutoff: datetime

    @field_validator("knowledge_cutoff")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return _to_utc(v)


class PromotionRecommendation(_Strict):
    recommendation_id: UUID
    run_id: UUID
    world_version: str
    scenario_id: str
    campaign_ref: str
    campaign_revision: int = Field(ge=1)
    category: str
    sku: str
    store_scope: str
    business_date: date
    knowledge_cutoff: datetime
    window: HalfOpenWindow
    action: PromotionAction
    recommended_discount_pct: Decimal
    recommended_promo_price: Decimal
    regular_price: Decimal
    currency: str = "GBP"
    net_contribution: Decimal
    delta_vs_baseline: Decimal
    conservative_delta: Decimal
    upside_delta: Decimal
    break_even_units: int | None = None
    first_strictly_profitable_units: int | None = None
    available_stock_units: int = Field(ge=0)
    fulfilled_units: int = Field(ge=0)
    unmet_demand_units: int = Field(ge=0)
    funding_applied: Decimal = Decimal("0.00")
    incremental_fixed_cost: Decimal = Decimal("0.00")
    requires_escalation: bool = False
    reason_codes: tuple[str, ...] = ()
    alternatives: tuple[PromotionCandidate, ...] = ()
    explanation: str
    policy_version: str
    policy_digest: str
    calculation_version: str
    evidence_ids: tuple[str, ...] = ()
    evidence_fingerprint: str
    content_checksum: str
    impact_classification: Literal["ESTIMATE"] = "ESTIMATE"
    execution_status: Literal["DISABLED_NO_PROMOTION_EXECUTED"] = "DISABLED_NO_PROMOTION_EXECUTED"
    status: PromotionStatus = PromotionStatus.PENDING

    @field_validator("knowledge_cutoff")
    @classmethod
    def _utc(cls, v: datetime) -> datetime:
        return _to_utc(v)


class PromotionDecisionRequest(_Strict):
    decision: Literal["APPROVED", "REJECTED"]
    reason: str = Field(min_length=3, max_length=1000)
    shown_checksum: str = Field(min_length=16, max_length=128)
    acknowledged_estimate: bool = False
    acknowledged_risks: bool = False

    @field_validator("reason")
    @classmethod
    def _trim_reason(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 3:
            raise ValueError("reason must contain at least 3 non-whitespace characters")
        return s


def compute_evidence_fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_recommendation_checksum(payload: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()
