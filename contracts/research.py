"""Strict typed contracts for isolated Phase 4 real-world data research.

Rules:
- Keeps SYNTHETIC_DEMO unchanged by default.
- REAL_DATA_RESEARCH must be explicit, read-only toward operational data, and fail closed.
- RETAILER_INTEGRATION remains unavailable until partner data/auth contracts exist.
- Research outputs are NEVER production models, operational events, or executable prices/stock.
"""
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import Field, model_validator

from contracts.models import _Strict

RESEARCH_CONTRACT_VERSION = "1.0.0"


class OperatingMode(StrEnum):
    SYNTHETIC_DEMO = "SYNTHETIC_DEMO"
    REAL_DATA_RESEARCH = "REAL_DATA_RESEARCH"
    RETAILER_INTEGRATION = "RETAILER_INTEGRATION"


class LicenseReviewStatus(StrEnum):
    APPROVED_RESEARCH_ONLY = "APPROVED_RESEARCH_ONLY"
    PENDING_REVIEW = "PENDING_REVIEW"
    RESTRICTED_AUTH_REQUIRED = "RESTRICTED_AUTH_REQUIRED"
    BLOCKED = "BLOCKED"


class FirstKnownAtStatus(StrEnum):
    KNOWN_EXPLICIT = "KNOWN_EXPLICIT"
    UNKNOWN_NOT_PUBLISHED = "UNKNOWN_NOT_PUBLISHED"
    INFERRED_PUBLICATION_LAG = "INFERRED_PUBLICATION_LAG"


class QuarantineReason(StrEnum):
    CONTENT_HASH_MISMATCH = "CONTENT_HASH_MISMATCH"
    MISSING_REQUIRED_COLUMNS = "MISSING_REQUIRED_COLUMNS"
    DUPLICATE_COMPOSITE_KEYS = "DUPLICATE_COMPOSITE_KEYS"
    INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
    NON_FINITE_VALUE = "NON_FINITE_VALUE"
    INCOMPATIBLE_UNIT = "INCOMPATIBLE_UNIT"
    UNKNOWN_OR_BLOCKED_LICENSE = "UNKNOWN_OR_BLOCKED_LICENSE"
    NORMALIZED_NON_PHYSICAL_UNITS = "NORMALIZED_NON_PHYSICAL_UNITS"
    SCHEMA_FIXTURE_ONLY = "SCHEMA_FIXTURE_ONLY"


class IngestionStatus(StrEnum):
    REGISTERED = "REGISTERED"
    IDEMPOTENT_REPLAY = "IDEMPOTENT_REPLAY"
    QUARANTINED = "QUARANTINED"
    FAILED = "FAILED"


class DatasetManifest(_Strict):
    dataset_id: str = Field(min_length=1)
    dataset_version: str = Field(min_length=1)
    release_revision: str = Field(min_length=1)
    file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    byte_size: int = Field(ge=0)
    source_uri: str = Field(min_length=1)
    source_timezone: str = Field(min_length=1)
    source_time_start: str | None = None
    source_time_end: str | None = None
    first_known_at: datetime | None = None
    first_known_at_status: FirstKnownAtStatus = FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED
    acquired_at: datetime
    license_reference: str = Field(min_length=1)
    license_review_status: LicenseReviewStatus
    attribution: str = Field(min_length=1)
    entity_id_columns: tuple[str, ...] = Field(min_length=1)
    grain: str = Field(min_length=1)
    unit: str = Field(min_length=1)
    currency: str | None = None
    is_physical_unit: bool = False
    transformation_version: str = Field(min_length=1)
    operating_mode: OperatingMode = OperatingMode.REAL_DATA_RESEARCH
    source_kind: Literal["LIVE_SOURCE", "LOCAL_VERIFIED_ARCHIVE", "SCHEMA_FIXTURE_NOT_LIVE_SOURCE"] = "LOCAL_VERIFIED_ARCHIVE"
    quarantine_reasons: tuple[QuarantineReason, ...] = ()

    @model_validator(mode="after")
    def _enforce_mode_and_availability(self) -> "DatasetManifest":
        if self.operating_mode == OperatingMode.RETAILER_INTEGRATION:
            raise ValueError("RETAILER_INTEGRATION is unavailable in Phase 4")
        if self.operating_mode != OperatingMode.REAL_DATA_RESEARCH:
            raise ValueError(f"DatasetManifest requires REAL_DATA_RESEARCH mode, got {self.operating_mode}")
        if self.first_known_at_status == FirstKnownAtStatus.KNOWN_EXPLICIT and self.first_known_at is None:
            raise ValueError("first_known_at must be provided when status is KNOWN_EXPLICIT")
        if self.first_known_at_status == FirstKnownAtStatus.UNKNOWN_NOT_PUBLISHED and self.first_known_at is not None:
            raise ValueError("do not fabricate first_known_at when status is UNKNOWN_NOT_PUBLISHED")
        return self


class DataQualityReport(_Strict):
    dataset_id: str
    dataset_version: str
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_count: int = Field(ge=0)
    unique_key_count: int = Field(ge=0)
    duplicate_key_count: int = Field(ge=0)
    missing_required_columns: tuple[str, ...] = ()
    null_counts: dict[str, int] = Field(default_factory=dict)
    invalid_timestamp_count: int = Field(default=0, ge=0)
    non_finite_value_count: int = Field(default=0, ge=0)
    unit_check_passed: bool = True
    censoring_summary: dict[str, Any] = Field(default_factory=dict)
    calendar_summary: dict[str, Any] = Field(default_factory=dict)
    quarantine_reasons: tuple[QuarantineReason, ...] = ()
    passed: bool


class IngestionAuditRecord(_Strict):
    run_id: str = Field(min_length=1)
    dataset_id: str = Field(min_length=1)
    dataset_version: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: IngestionStatus
    rows_in: int = Field(ge=0)
    rows_out: int = Field(ge=0)
    quarantine_reasons: tuple[QuarantineReason, ...] = ()
    started_at: datetime
    completed_at: datetime
    output_sha256: str | None = None
    checkpoint_batches_completed: int = Field(default=0, ge=0)
    idempotency_key: str = Field(min_length=1)
    note: str = ""


class ModelRunRecord(_Strict):
    run_id: str = Field(min_length=1)
    operating_mode: OperatingMode = OperatingMode.REAL_DATA_RESEARCH
    dataset_id: str = Field(min_length=1)
    dataset_version: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model_id: str = Field(min_length=1)
    model_version: str = Field(min_length=1)
    feature_version: str = Field(min_length=1)
    feature_allowlist: tuple[str, ...]
    target_definition: str = Field(min_length=1)
    split_definition: dict[str, Any]
    metrics: dict[str, Any]
    slice_metrics: dict[str, Any] = Field(default_factory=dict)
    calibration_summary: dict[str, Any] = Field(default_factory=dict)
    resource_usage: dict[str, Any] = Field(default_factory=dict)
    code_sha: str = Field(min_length=1)
    created_at: datetime
    is_production_eligible: Literal[False] = False
    promotion_status: Literal["RESEARCH_ONLY_NOT_PROMOTED"] = "RESEARCH_ONLY_NOT_PROMOTED"
    execution_status: Literal["DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"] = "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"

    @model_validator(mode="after")
    def _enforce_research_only(self) -> "ModelRunRecord":
        if self.operating_mode != OperatingMode.REAL_DATA_RESEARCH:
            raise ValueError("ModelRunRecord requires REAL_DATA_RESEARCH mode")
        return self
