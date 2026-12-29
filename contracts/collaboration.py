"""Pydantic contracts for Phase 7B-3 employee submissions, manager review, and team escalation."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SubmissionType = Literal[
    "COMPETITOR_PRICE_OBSERVATION",
    "CUSTOMER_FEEDBACK",
    "PROMOTION_PERFORMANCE",
    "INVENTORY_ISSUE",
    "COMMODITY_PRICE_CHANGE",
    "SUPPLIER_CONCERN",
    "PRICING_OPPORTUNITY",
    "OTHER",
]

SubmissionPriority = Literal["LOW", "NORMAL", "HIGH", "URGENT"]

SubmissionStatus = Literal[
    "DRAFT",
    "SUBMITTED",
    "UNDER_REVIEW",
    "INFORMATION_REQUESTED",
    "ACCEPTED",
    "DECLINED",
    "CONVERTED_TO_RECOMMENDATION",
    "CLOSED",
]

# Explicit permitted lifecycle transitions (invalid transitions rejected with HTTP 422/409).
SUBMISSION_TRANSITIONS: dict[str, frozenset[str]] = {
    "DRAFT": frozenset({"SUBMITTED"}),
    "SUBMITTED": frozenset({"UNDER_REVIEW"}),
    "UNDER_REVIEW": frozenset({"INFORMATION_REQUESTED", "ACCEPTED", "DECLINED"}),
    "INFORMATION_REQUESTED": frozenset({"UNDER_REVIEW"}),
    "ACCEPTED": frozenset({"CONVERTED_TO_RECOMMENDATION"}),
    "DECLINED": frozenset({"CLOSED"}),
    "CONVERTED_TO_RECOMMENDATION": frozenset({"CLOSED"}),
    "CLOSED": frozenset(),
}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CreateDraftRequest(_Strict):
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=10, max_length=4000)
    submission_type: SubmissionType
    category: str = Field(min_length=1, max_length=100)
    sku: str | None = Field(default=None, max_length=100)
    store_id: str | None = Field(default=None, max_length=100)
    priority: SubmissionPriority = "NORMAL"
    reason_for_attention: str = Field(default="", max_length=1000)
    evidence_refs: list[str] = Field(default_factory=list, max_length=20)
    idempotency_key: str | None = Field(default=None, max_length=120)


class UpdateDraftRequest(_Strict):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=3, max_length=200)
    description: str | None = Field(default=None, min_length=10, max_length=4000)
    submission_type: SubmissionType | None = None
    category: str | None = Field(default=None, min_length=1, max_length=100)
    sku: str | None = Field(default=None, max_length=100)
    store_id: str | None = Field(default=None, max_length=100)
    priority: SubmissionPriority | None = None
    reason_for_attention: str | None = Field(default=None, max_length=1000)
    evidence_refs: list[str] | None = Field(default=None, max_length=20)


class VersionedActionRequest(_Strict):
    expected_version: int | None = Field(default=None, ge=1)
    reason: str | None = Field(default=None, max_length=1000)


class MandatoryReasonRequest(_Strict):
    expected_version: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=3, max_length=1000)


class EscalateRecommendationRequest(_Strict):
    shown_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=3, max_length=1000)
    source_submission_id: str | None = None


class TeamDecisionRequest(_Strict):
    shown_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=3, max_length=500)
    acknowledge_unvalidated_assumptions: bool = False
