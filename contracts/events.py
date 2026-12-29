"""Typed immutable event contracts and canonical fingerprinting (Phase 2B Part I).

Design rules:
- Agents communicate through versioned, typed contracts — never direct agent-to-agent calls.
- Events carry references and evidence fingerprints, never secrets or unnecessary PII.
- Events NEVER constitute authorization to execute a commercial price or stock action.
- All timestamps are timezone-aware and normalized to UTC.
"""
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
import hashlib
import json
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator, model_validator

from contracts.models import _Strict

EVENT_SCHEMA_VERSION_V1 = "1.0.0"

SUPPORTED_EVENT_TYPES: dict[str, set[str]] = {
    "competitive.recommendation.created.v1": {"1.0.0"},
    "inventory.snapshot.created.v1": {"1.0.0"},
    "inventory.receipt.recorded.v1": {"1.0.0"},
    "inventory.reservation.changed.v1": {"1.0.0"},
    "forecast.generated.v1": {"1.0.0"},
    "inventory.risk_assessed.v1": {"1.0.0"},
    "inventory.replenishment_estimated.v1": {"1.0.0"},
    "inventory.recommendation.created.v1": {"1.0.0"},
    "inventory.recommendation.decided.v1": {"1.0.0"},
    "inventory.allocation_feasibility_assessed.v1": {"1.0.0"},
    "commercial.recommendation.created.v1": {"1.0.0"},
    "commercial.recommendation.decided.v1": {"1.0.0"},
    "commercial.escalation_required.v1": {"1.0.0"},
    "commodity.quote.observed.v1": {"1.0.0"},
    "commodity.quote.corrected.v1": {"1.0.0"},
    "commodity.market_signal.detected.v1": {"1.0.0"},
    "commodity.cost_estimated.v1": {"1.0.0"},
    "commodity.recommendation.created.v1": {"1.0.0"},
    "commodity.recommendation.decided.v1": {"1.0.0"},
    "commodity.margin_risk.detected.v1": {"1.0.0"},
    "promotion.campaign_plan.requested.v1": {"1.0.0"},
    "promotion.recommendation.created.v1": {"1.0.0"},
    "promotion.recommendation.decided.v1": {"1.0.0"},
    "promotion.escalation_required.v1": {"1.0.0"},
}


class DeliveryStatus(StrEnum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    RETRY_WAIT = "RETRY_WAIT"
    SUCCEEDED = "SUCCEEDED"
    DEAD_LETTER = "DEAD_LETTER"


class FailureCategory(StrEnum):
    RETRYABLE_DB = "RETRYABLE_DB"
    RETRYABLE_CONSUMER = "RETRYABLE_CONSUMER"
    LEASE_EXPIRED = "LEASE_EXPIRED"
    PERMANENT_CONTRACT = "PERMANENT_CONTRACT"
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    INVALID_EVIDENCE = "INVALID_EVIDENCE"
    UNEXPECTED = "UNEXPECTED"


RETRYABLE_CATEGORIES: frozenset[FailureCategory] = frozenset({
    FailureCategory.RETRYABLE_DB,
    FailureCategory.RETRYABLE_CONSUMER,
    FailureCategory.LEASE_EXPIRED,
    FailureCategory.UNEXPECTED,
})


class PublishOutcome(StrEnum):
    CREATED = "CREATED"
    EXACT_REPLAY = "EXACT_REPLAY"


class EventConflictError(ValueError):
    """Raised when (producer, idempotency_key) is reused with contradictory semantic content."""


class InvalidLeaseError(RuntimeError):
    """Raised when a stale or unauthorized worker attempts to update a delivery."""


class RequeueError(ValueError):
    """Raised when an administrative requeue request violates safety or auth preconditions."""


class UnsupportedEventError(ValueError):
    """Raised for unsupported event types or schema versions."""


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return dt.astimezone(UTC)


def _canonical_value(v: Any) -> Any:
    if isinstance(v, Decimal):
        if not v.is_finite():
            raise ValueError(f"non-finite Decimal in event payload: {v!r}")
        # Normalize equivalent numeric representations consistently (e.g. 1.00 vs 1.0)
        s = format(v.normalize(), "f")
        return s if s != "-0" else "0"
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, datetime):
        return _to_utc(v).isoformat()
    if isinstance(v, BaseModel):
        return {k: _canonical_value(val) for k, val in sorted(v.model_dump(mode="python").items())}
    if isinstance(v, dict):
        return {str(k): _canonical_value(val) for k, val in sorted(v.items(), key=lambda kv: str(kv[0]))}
    if isinstance(v, (list, tuple)):
        return [_canonical_value(x) for x in v]
    if isinstance(v, float):
        raise ValueError("floats are forbidden in event payloads; use Decimal or str")
    return v


def canonical_json(obj: Any) -> str:
    """Deterministic canonical JSON serialization (sorted keys, UTC timestamps, normalized Decimals)."""
    return json.dumps(_canonical_value(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def sha256_hex(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Typed Event Payloads (references + evidence fingerprints only; no PII/secrets)
# ---------------------------------------------------------------------------
class CompetitiveRecommendationCreatedPayload(_Strict):
    recommendation_id: UUID
    cycle_id: UUID
    sku: str = Field(min_length=1)
    competitor_id: str = Field(min_length=1)
    action: str = Field(min_length=1)
    current_price: Decimal = Field(gt=0)
    proposed_price: Decimal = Field(gt=0)
    currency: str = Field(default="GBP", pattern=r"^[A-Z]{3}$")
    policy_version: str = Field(min_length=1)
    policy_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    recommendation_evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("current_price", "proposed_price")
    @classmethod
    def _finite_pos(cls, v: Decimal) -> Decimal:
        if not v.is_finite() or v <= 0:
            raise ValueError("prices must be finite positive Decimals")
        return v


class InventorySnapshotCreatedPayload(_Strict):
    snapshot_id: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    physical_stock: int
    reserved_stock: int = Field(ge=0)
    commercially_available: int = Field(ge=0)
    dq_status: Literal["OK", "WARNING", "ERROR"]
    calculation_version: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class InventoryReceiptRecordedPayload(_Strict):
    shipment_id: UUID
    movement_id: UUID
    eta_revision_id: UUID | None = None
    sku: str = Field(min_length=1)
    destination_location_id: str = Field(min_length=1)
    received_qty: int = Field(gt=0)
    source_ref: str = Field(min_length=1)


class InventoryReservationChangedPayload(_Strict):
    reservation_id: UUID
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    previous_status: str | None = None
    new_status: Literal["ACTIVE", "RELEASED", "CONSUMED", "EXPIRED"]
    source_ref: str = Field(min_length=1)


class ForecastGeneratedPayload(_Strict):
    run_id: UUID
    model_id: str = Field(min_length=1)
    algorithm_version: str = Field(min_length=1)
    origin_date: str = Field(min_length=10, max_length=10)
    horizon_days: int = Field(ge=1)
    row_count: int = Field(ge=0)
    feature_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class InventoryRiskAssessedPayload(_Strict):
    risk_id: UUID
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    origin_date: str = Field(min_length=10, max_length=10)
    risk_classification: str = Field(min_length=1)
    overstock_classification: str = Field(min_length=1)
    stockout_prob_in_horizon: Decimal = Field(ge=0, le=1)
    calculation_version: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class InventoryReplenishmentEstimatedPayload(_Strict):
    estimate_id: UUID
    sku: str = Field(min_length=1)
    location_id: str = Field(min_length=1)
    origin_date: str = Field(min_length=10, max_length=10)
    recommended_order_qty: int = Field(ge=0)
    financial_status: str = Field(min_length=1)
    calculation_version: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class InventoryRecommendationCreatedPayload(_Strict):
    recommendation_id: UUID
    run_id: UUID
    sku: str = Field(min_length=1)
    source_location_id: str | None = None
    destination_location_id: str = Field(min_length=1)
    action_type: str = Field(min_length=1)
    proposed_qty: int = Field(ge=0)
    stock_feasible: bool
    financial_status: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")


class InventoryRecommendationDecidedPayload(_Strict):
    recommendation_id: UUID
    approval_id: UUID
    outcome: Literal["APPROVED", "REJECTED"]
    actor_id: str = Field(min_length=1)
    execution_status: Literal["DISABLED_NO_STOCK_MOVED"] = "DISABLED_NO_STOCK_MOVED"


class InventoryAllocationFeasibilityPayload(_Strict):
    sku: str = Field(min_length=1)
    destination_location_id: str = Field(min_length=1)
    required_qty: int = Field(ge=0)
    allocated_qty: int = Field(ge=0)
    residual_shortage_qty: int = Field(ge=0)
    stock_feasible: bool
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CommercialRecommendationCreatedPayload(_Strict):
    recommendation_id: UUID
    run_id: UUID
    sku: str = Field(min_length=1)
    category: str = Field(min_length=1)
    selected_action: str = Field(min_length=1)
    stock_feasible: bool
    financial_status: str = Field(min_length=1)
    escalation_required: bool
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")


class CommercialRecommendationDecidedPayload(_Strict):
    recommendation_id: UUID
    approval_id: UUID
    outcome: Literal["APPROVED", "REJECTED"]
    actor_id: str = Field(min_length=1)
    execution_status: Literal["DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"] = "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"


class CommercialEscalationRequiredPayload(_Strict):
    recommendation_id: UUID
    sku: str = Field(min_length=1)
    category: str = Field(min_length=1)
    reason_codes: tuple[str, ...] = ()


class CommodityQuoteEventPayload(_Strict):
    quote_id: UUID
    commodity_id: str = Field(min_length=1)
    source_obs_id: str = Field(min_length=1)
    source_revision: int = Field(ge=1)
    normalized_price_gbp: Decimal | None = None
    status: str = Field(min_length=1)
    content_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CommodityMarketSignalPayload(_Strict):
    commodity_id: str = Field(min_length=1)
    as_of_date: str = Field(min_length=10, max_length=10)
    signal_type: str = Field(min_length=1)
    latest_price_gbp: Decimal | None = None
    weekly_change_pct: Decimal | None = None


class CommodityCostEstimatedPayload(_Strict):
    estimate_id: UUID
    commodity_id: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    previous_unit_cost: Decimal = Field(ge=0)
    projected_unit_cost: Decimal = Field(ge=0)
    effective_saving_per_unit: Decimal
    cost_status: str = Field(min_length=1)
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class CommodityRecommendationCreatedPayload(_Strict):
    recommendation_id: UUID
    agent_run_id: UUID
    commodity_id: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    recommended_action: str = Field(min_length=1)
    escalation_required: bool
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")


class CommodityRecommendationDecidedPayload(_Strict):
    recommendation_id: UUID
    approval_id: UUID
    outcome: Literal["APPROVED", "REJECTED"]
    actor_id: str = Field(min_length=1)
    execution_status: Literal["DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED"] = "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED"


class CommodityMarginRiskPayload(_Strict):
    recommendation_id: UUID
    commodity_id: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    risk_classification: str = Field(min_length=1)
    reason_codes: tuple[str, ...] = ()


class PromotionCampaignPlanRequestedPayload(_Strict):
    campaign_ref: str = Field(min_length=1, max_length=120)
    sku: str = Field(min_length=1, max_length=80)
    category: str = Field(min_length=1, max_length=80)
    store_scope: str = Field(min_length=1, max_length=80)
    window_start: str
    window_end: str
    business_date: str
    regular_price: Decimal
    promo_price: Decimal
    unit_cost: Decimal
    baseline_fulfilled_units: int = Field(ge=0)
    expected_demand_units: int = Field(ge=0)
    available_stock_units: int = Field(ge=0)
    incremental_fixed_cost: Decimal = Decimal("0.00")
    cannibalization_cost: Decimal = Decimal("0.00")
    funding_per_unit: Decimal = Decimal("0.00")
    funding_cap: Decimal | None = None
    funding_verified: bool = False
    price_match_active: bool = False
    currency: str = "GBP"
    generate_grid: bool = False
    grid_demand_by_discount: dict[str, int] | None = None
    fixture_mode: bool = False


class PromotionRecommendationCreatedPayload(_Strict):
    recommendation_id: UUID
    campaign_ref: str
    campaign_revision: int = Field(ge=1)
    sku: str
    category: str
    store_scope: str
    action: str
    recommended_discount_pct: Decimal
    recommended_promo_price: Decimal
    net_contribution: Decimal
    delta_vs_baseline: Decimal
    conservative_delta: Decimal
    requires_escalation: bool
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    impact_classification: Literal["ESTIMATE"] = "ESTIMATE"
    execution_status: Literal["DISABLED_NO_PROMOTION_EXECUTED"] = "DISABLED_NO_PROMOTION_EXECUTED"


class PromotionRecommendationDecidedPayload(_Strict):
    recommendation_id: UUID
    decision_id: UUID
    sku: str
    store_scope: str
    decision: Literal["APPROVED", "REJECTED"]
    decided_by: str
    decided_role: str
    reason: str
    shown_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_status: Literal["DISABLED_NO_PROMOTION_EXECUTED"] = "DISABLED_NO_PROMOTION_EXECUTED"


class PromotionEscalationRequiredPayload(_Strict):
    recommendation_id: UUID
    sku: str
    store_scope: str
    reason_codes: tuple[str, ...]
    delta_vs_baseline: Decimal
    incremental_fixed_cost: Decimal
    required_role: str = "director"


PAYLOAD_MODELS: dict[str, type[_Strict]] = {
    "competitive.recommendation.created.v1": CompetitiveRecommendationCreatedPayload,
    "inventory.snapshot.created.v1": InventorySnapshotCreatedPayload,
    "inventory.receipt.recorded.v1": InventoryReceiptRecordedPayload,
    "inventory.reservation.changed.v1": InventoryReservationChangedPayload,
    "forecast.generated.v1": ForecastGeneratedPayload,
    "inventory.risk_assessed.v1": InventoryRiskAssessedPayload,
    "inventory.replenishment_estimated.v1": InventoryReplenishmentEstimatedPayload,
    "inventory.recommendation.created.v1": InventoryRecommendationCreatedPayload,
    "inventory.recommendation.decided.v1": InventoryRecommendationDecidedPayload,
    "inventory.allocation_feasibility_assessed.v1": InventoryAllocationFeasibilityPayload,
    "commercial.recommendation.created.v1": CommercialRecommendationCreatedPayload,
    "commercial.recommendation.decided.v1": CommercialRecommendationDecidedPayload,
    "commercial.escalation_required.v1": CommercialEscalationRequiredPayload,
    "commodity.quote.observed.v1": CommodityQuoteEventPayload,
    "commodity.quote.corrected.v1": CommodityQuoteEventPayload,
    "commodity.market_signal.detected.v1": CommodityMarketSignalPayload,
    "commodity.cost_estimated.v1": CommodityCostEstimatedPayload,
    "commodity.recommendation.created.v1": CommodityRecommendationCreatedPayload,
    "commodity.recommendation.decided.v1": CommodityRecommendationDecidedPayload,
    "commodity.margin_risk.detected.v1": CommodityMarginRiskPayload,
    "promotion.campaign_plan.requested.v1": PromotionCampaignPlanRequestedPayload,
    "promotion.recommendation.created.v1": PromotionRecommendationCreatedPayload,
    "promotion.recommendation.decided.v1": PromotionRecommendationDecidedPayload,
    "promotion.escalation_required.v1": PromotionEscalationRequiredPayload,
}


EventPayload = (
    CompetitiveRecommendationCreatedPayload
    | InventorySnapshotCreatedPayload
    | InventoryReceiptRecordedPayload
    | InventoryReservationChangedPayload
    | ForecastGeneratedPayload
    | InventoryRiskAssessedPayload
    | InventoryReplenishmentEstimatedPayload
    | InventoryRecommendationCreatedPayload
    | InventoryRecommendationDecidedPayload
    | InventoryAllocationFeasibilityPayload
    | CommercialRecommendationCreatedPayload
    | CommercialRecommendationDecidedPayload
    | CommercialEscalationRequiredPayload
    | CommodityQuoteEventPayload
    | CommodityMarketSignalPayload
    | CommodityCostEstimatedPayload
    | CommodityRecommendationCreatedPayload
    | CommodityRecommendationDecidedPayload
    | CommodityMarginRiskPayload
    | PromotionCampaignPlanRequestedPayload
    | PromotionRecommendationCreatedPayload
    | PromotionRecommendationDecidedPayload
    | PromotionEscalationRequiredPayload
)


class EventEnvelope(_Strict):
    """Immutable versioned event envelope persisted in `events.outbox`.

    Timestamp lifecycle:
    - `occurred_at`: business occurrence time (UTC)
    - `available_at`: when business evidence became available (UTC, >= occurred_at)
    - `recorded_at`: optional persistence timestamp (excluded from semantic replay identity)
    """
    event_id: UUID
    event_type: str = Field(min_length=1)
    schema_version: str = EVENT_SCHEMA_VERSION_V1
    producer: str = Field(min_length=1, max_length=120)
    aggregate_type: str = Field(min_length=1, max_length=80)
    aggregate_id: str = Field(min_length=1, max_length=200)
    aggregate_version: int | None = Field(default=None, ge=1)
    occurred_at: datetime
    available_at: datetime
    recorded_at: datetime | None = None
    correlation_id: UUID
    causation_id: UUID | None = None
    idempotency_key: str = Field(min_length=1, max_length=256)
    world_version: str | None = Field(default=None, min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    scope_key: str = Field(min_length=1, max_length=256)
    payload: EventPayload
    payload_fingerprint: str = Field(default="")
    evidence_fingerprint: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("producer", "aggregate_type", "aggregate_id", "idempotency_key", "scope_key", "scenario_id")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("identifier must not be blank")
        return s

    @field_validator("occurred_at", "available_at", "recorded_at")
    @classmethod
    def _normalize_ts(cls, v: datetime | None) -> datetime | None:
        return None if v is None else _to_utc(v)

    @model_validator(mode="after")
    def _validate_envelope(self) -> "EventEnvelope":
        versions = SUPPORTED_EVENT_TYPES.get(self.event_type)
        if versions is None:
            raise UnsupportedEventError(f"unsupported event_type: {self.event_type}")
        if self.schema_version not in versions:
            raise UnsupportedEventError(
                f"unsupported schema_version {self.schema_version} for {self.event_type}"
            )
        expected_cls = PAYLOAD_MODELS[self.event_type]
        if not isinstance(self.payload, expected_cls):
            raise ValueError(
                f"event_type {self.event_type} requires payload {expected_cls.__name__}, "
                f"got {type(self.payload).__name__}"
            )
        if self.available_at < self.occurred_at:
            raise ValueError("available_at must be >= occurred_at")
        computed = self.compute_payload_fingerprint()
        if self.payload_fingerprint and self.payload_fingerprint != computed:
            raise ValueError("payload_fingerprint does not match canonical semantic payload")
        object.__setattr__(self, "payload_fingerprint", computed)
        return self

    def semantic_identity_dict(self) -> dict[str, Any]:
        """Fields defining logical event equivalence (excludes volatile `recorded_at` & transport fields)."""
        return {
            "event_type": self.event_type,
            "schema_version": self.schema_version,
            "producer": self.producer,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "aggregate_version": self.aggregate_version,
            "occurred_at": self.occurred_at,
            "available_at": self.available_at,
            "idempotency_key": self.idempotency_key,
            "world_version": self.world_version,
            "scenario_id": self.scenario_id,
            "scope_key": self.scope_key,
            "evidence_fingerprint": self.evidence_fingerprint,
            "payload": self.payload,
        }

    def compute_payload_fingerprint(self) -> str:
        return sha256_hex(self.semantic_identity_dict())

    def payload_json_dict(self) -> dict[str, Any]:
        return _canonical_value(self.payload)


class PublishResult(_Strict):
    outcome: PublishOutcome
    event_id: UUID
    delivery_count: int = Field(ge=0)
    payload_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")


class ClaimedDelivery(_Strict):
    delivery_id: UUID
    event_id: UUID
    consumer_id: str
    attempt_count: int = Field(ge=1)
    lease_owner: str
    lease_token: UUID
    lease_generation: int = Field(ge=1)
    lease_expires_at: datetime
    envelope: EventEnvelope


def deserialize_payload(event_type: str, schema_version: str, raw: dict[str, Any]) -> EventPayload:
    versions = SUPPORTED_EVENT_TYPES.get(event_type)
    if versions is None:
        raise UnsupportedEventError(f"unsupported event_type: {event_type}")
    if schema_version not in versions:
        raise UnsupportedEventError(f"unsupported schema_version {schema_version} for {event_type}")
    return PAYLOAD_MODELS[event_type].model_validate(raw)
