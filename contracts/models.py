"""Pydantic v2 models — trimmed from handbook Appendix A to what v1 needs.

Fields the handbook adds later (dependencies, reversibility, uncertainty drivers …) can
be added without breaking v1 because the schema is versioned (SCHEMA_VERSION).
"""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA_VERSION = "1.0.0"


class ActionType(StrEnum):
    SUPPLIER_COST_REVIEW = "SUPPLIER_COST_REVIEW"
    PRICE_CHANGE = "PRICE_CHANGE"
    PROMOTION_PLAN = "PROMOTION_PLAN"
    TRANSFER = "TRANSFER"
    REPLENISH = "REPLENISH"
    COMPETITIVE_RESPONSE = "COMPETITIVE_RESPONSE"
    TARGETED_OFFER = "TARGETED_OFFER"
    HOLD = "HOLD"


class ImpactKind(StrEnum):
    """MVP-6: an estimate must never be shown as an actual."""
    ESTIMATE = "ESTIMATE"
    SIMULATED_ACTUAL = "SIMULATED_ACTUAL"
    HISTORICAL_ACTUAL = "HISTORICAL_ACTUAL"


class NarrativeSource(StrEnum):
    TEMPLATE = "template"
    LLM = "llm"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ImpactValue(_Strict):
    option_name: str = Field(min_length=1)
    metric: str = Field(pattern=r"^(revenue|gross_margin|units|cost|service_level|risk)$")
    kind: ImpactKind
    p10: Decimal | None = None
    p50: Decimal
    p90: Decimal | None = None
    unit: str = Field(min_length=1)          # GBP, units, percent
    method: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    as_of: datetime

    @model_validator(mode="after")
    def _ordered_range(self) -> "ImpactValue":
        if self.p10 is not None and self.p10 > self.p50:
            raise ValueError("p10 must be <= p50")
        if self.p90 is not None and self.p90 < self.p50:
            raise ValueError("p90 must be >= p50")
        return self


class Evidence(_Strict):
    kind: str = Field(pattern=r"^(signal|table_snapshot|tool_output|source_url)$")
    ref: str = Field(min_length=1)
    note: str | None = None


class ConstraintCheck(_Strict):
    rule_id: str = Field(min_length=1)
    passed: bool
    detail: str


class Recommendation(_Strict):
    schema_version: str = SCHEMA_VERSION
    id: UUID
    cycle_id: UUID
    agent: str = Field(min_length=1)
    action_type: ActionType
    scope_key: str = Field(min_length=1)
    scope: dict[str, Any]
    proposal: dict[str, Any]
    expected_impact: list[ImpactValue] = Field(min_length=1)
    evidence: list[Evidence] = Field(min_length=1)       # DP-4: no evidence, no recommendation
    constraints_checked: list[ConstraintCheck]
    confidence: float = Field(ge=0, le=1)
    narrative: str | None = None
    narrative_source: NarrativeSource = NarrativeSource.TEMPLATE
    model_versions: list[str] = Field(min_length=1)
    data_snapshot_id: str = Field(min_length=1)
    as_of_date: date
    expires_at: datetime

    @field_validator("expected_impact")
    @classmethod
    def _agents_only_estimate(cls, v: list[ImpactValue]) -> list[ImpactValue]:
        # Agents predict; only the outcome simulator may write actuals (handbook 2.8).
        if any(i.kind != ImpactKind.ESTIMATE for i in v):
            raise ValueError("agent recommendations may only carry ESTIMATE impacts")
        return v


class DecisionRequest(_Strict):
    """What a human sends to approve or reject (MVP-2: a reason is mandatory).

    `shown_checksum` may be omitted ONLY at parse time so the service can enforce expiry
    precedence (409 + single committed expiry audit); missing checksum on a fresh pending
    record is rejected inside the service with HTTP 422 before any write.

    `actor` is kept for legacy payload compatibility only and is NEVER trusted by the
    server for authorization or audit attribution.
    """
    reason: str = Field(min_length=3, max_length=2000)
    actor: str = Field(default="pricing.manager", min_length=1, max_length=100)
    shown_checksum: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    acknowledge_unvalidated_assumptions: bool = False

    @field_validator("reason")
    @classmethod
    def _reason_not_blank(cls, v: str) -> str:
        if len(v.strip()) < 3:
            raise ValueError("a reason of at least 3 characters is required")
        return v.strip()


class ApiErrorDetail(_Strict):
    """Structured error payload preserved across the FastAPI boundary."""
    message: str
    reason_codes: list[str] = Field(default_factory=list)
    requires_regeneration: bool = False
