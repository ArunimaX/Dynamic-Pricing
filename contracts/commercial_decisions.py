"""Typed immutable contracts for Phase 2E Commercial Decision Agent (TCS FR-4.06)."""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from contracts.forecasting import FinancialStatus, RiskClassification
from contracts.models import _Strict

COMMERCIAL_CONTRACT_VERSION = "1.0.0"
EVIDENCE_SNAPSHOT_SCHEMA_V2 = "2.0"


class ProvenanceLinkStatus(StrEnum):
    LINKED = "LINKED"
    NOT_LINKED = "NOT_LINKED"


class ProvenanceSourceAvailability(StrEnum):
    AVAILABLE = "AVAILABLE"
    NOT_SNAPSHOTTED = "NOT_SNAPSHOTTED"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    MISSING = "MISSING"
    STALE = "STALE"
    MALFORMED = "MALFORMED"
    UNKNOWN = "UNKNOWN"


class ProvenanceConsumptionStatus(StrEnum):
    CONSUMED = "CONSUMED"
    NOT_CONSUMED = "NOT_CONSUMED"


class ProvenanceInfluenceStatus(StrEnum):
    INFLUENTIAL = "INFLUENTIAL"
    NO_MEASURABLE_DELTA = "NO_MEASURABLE_DELTA"
    INDETERMINATE = "INDETERMINATE"
    NOT_ASSESSED = "NOT_ASSESSED"


class ProvenanceInfluenceScope(StrEnum):
    EVALUATED_ALTERNATIVES = "EVALUATED_ALTERNATIVES"
    SELECTED_ACTION = "SELECTED_ACTION"
    CONSTRAINTS = "CONSTRAINTS"
    ESCALATION = "ESCALATION"
    NONE = "NONE"


class AgentContribution(_Strict):
    agent: Literal["competitive", "inventory", "commodity", "promotion"]
    source_record_id: str | None = None
    source_table: Literal[
        "recs.recommendation",
        "inventory.recommendation",
        "commodity.cost_estimate",
        "promotion.recommendation",
    ]
    source_status: str | None = None
    source_checksum_or_fingerprint: str | None = None
    source_observed_at: str | None = None
    secondary_source_record: dict[str, Any] | None = None
    link_status: ProvenanceLinkStatus
    source_availability: ProvenanceSourceAvailability
    consumption_status: ProvenanceConsumptionStatus
    influence_status: ProvenanceInfluenceStatus
    influence_scope: list[ProvenanceInfluenceScope] = Field(default_factory=list)
    findings: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    rationale: str | None = None
    consumed_fields: list[str] = Field(default_factory=list)
    decision_usage: dict[str, Any] = Field(default_factory=dict)
    missing_fields: list[str] = Field(default_factory=list)


class CommercialActionType(StrEnum):
    HOLD_CURRENT_PRICE = "HOLD_CURRENT_PRICE"
    HOLD_WITH_TRANSFER = "HOLD_WITH_TRANSFER"
    MATCH_COMPETITOR = "MATCH_COMPETITOR"
    BEAT_COMPETITOR = "BEAT_COMPETITOR"
    MATCH_WITH_TRANSFER = "MATCH_WITH_TRANSFER"
    MATCH_WITH_REPLENISHMENT = "MATCH_WITH_REPLENISHMENT"
    MATCH_WITH_COMBINED_INVENTORY_SUPPORT = "MATCH_WITH_COMBINED_INVENTORY_SUPPORT"
    PROMOTE = "PROMOTE"
    DEFER_PRICE_CHANGE = "DEFER_PRICE_CHANGE"
    INVENTORY_ACTION_ONLY = "INVENTORY_ACTION_ONLY"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class CommercialRecStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"


class CommercialExecutionStatus(StrEnum):
    DISABLED_NO_COMMERCIAL_ACTION_EXECUTED = "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED"


class CommercialAlternative(_Strict):
    action_type: CommercialActionType
    price: Decimal = Field(gt=0)
    unit_cost: Decimal = Field(ge=0)
    expected_demand_units: int = Field(ge=0)
    available_inventory_units: int = Field(ge=0)
    expected_fulfilled_units: int = Field(ge=0)
    expected_lost_units: int = Field(ge=0)
    expected_revenue: Decimal
    expected_product_contribution: Decimal
    incremental_contribution_vs_hold: Decimal
    incremental_halo_margin: Decimal = Decimal("0.00")
    transfer_cost_low: Decimal | None = None
    transfer_cost_high: Decimal | None = None
    incremental_handling_cost: Decimal = Decimal("0.00")
    incremental_holding_cost: Decimal = Decimal("0.00")
    donor_opportunity_cost: Decimal = Decimal("0.00")
    net_incremental_impact_low: Decimal | None = None
    net_incremental_impact_high: Decimal | None = None
    stock_feasible: bool = True
    admissible: bool = True
    financial_status: FinancialStatus = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    reason_codes: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_intervals(self) -> "CommercialAlternative":
        for name, val in (
            ("transfer_cost_low", self.transfer_cost_low),
            ("transfer_cost_high", self.transfer_cost_high),
            ("net_incremental_impact_low", self.net_incremental_impact_low),
            ("net_incremental_impact_high", self.net_incremental_impact_high),
        ):
            if val is not None and not val.is_finite():
                raise ValueError(f"{name} must be finite, got {val!r}")
        if self.transfer_cost_low is not None and self.transfer_cost_low < 0:
            raise ValueError(f"transfer_cost_low must be >= 0, got {self.transfer_cost_low!r}")
        if self.transfer_cost_high is not None and self.transfer_cost_high < 0:
            raise ValueError(f"transfer_cost_high must be >= 0, got {self.transfer_cost_high!r}")
        if (
            self.transfer_cost_low is not None
            and self.transfer_cost_high is not None
            and self.transfer_cost_low > self.transfer_cost_high
        ):
            raise ValueError(
                f"transfer_cost_low ({self.transfer_cost_low}) must be <= transfer_cost_high ({self.transfer_cost_high})"
            )
        if (
            self.net_incremental_impact_low is not None
            and self.net_incremental_impact_high is not None
            and self.net_incremental_impact_low > self.net_incremental_impact_high
        ):
            raise ValueError(
                f"net_incremental_impact_low ({self.net_incremental_impact_low}) must be <= net_incremental_impact_high ({self.net_incremental_impact_high})"
            )
        return self


class CommercialRecommendation(_Strict):
    recommendation_id: UUID
    run_id: UUID
    agent_id: str = "commercial_decision_agent"
    agent_version: str = "comm-agent@1.0.0"
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    sku: str = Field(min_length=1)
    category: str = Field(min_length=1)
    location_scope: str = Field(default="NATIONAL")
    origin_date: date
    selected_action: CommercialActionType
    alternatives: tuple[CommercialAlternative, ...] = ()
    revenue_impact_vs_hold: Decimal = Decimal("0.00")
    gross_margin_impact_vs_hold: Decimal = Decimal("0.00")
    net_contribution_low: Decimal | None = None
    net_contribution_high: Decimal | None = None
    stock_feasible: bool = True
    financial_status: FinancialStatus = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    risk_classification: RiskClassification = RiskClassification.LOW
    assumption_sensitive: bool = False
    escalation_required: bool = False
    status: CommercialRecStatus = CommercialRecStatus.PENDING
    execution_status: CommercialExecutionStatus = CommercialExecutionStatus.DISABLED_NO_COMMERCIAL_ACTION_EXECUTED
    explanation: str = ""
    explanation_source: Literal["template", "llm"] = "template"
    competitive_ref_id: UUID | None = None
    inventory_ref_id: UUID | None = None
    commodity_ref_id: UUID | None = None
    policy_version: str = "commercial_decision@1.0.0"
    calculation_version: str = "comm-engine@1.0.0"
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: datetime
    requires_human_approval: bool = True
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"
    reason_codes: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    evidence_snapshot: dict[str, Any] = Field(default_factory=dict)


class CommercialDecisionRequest(_Strict):
    reason: str = Field(min_length=3, max_length=500)
    shown_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    acknowledge_unvalidated_assumptions: bool = False

    @field_validator("reason")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        s = v.strip()
        if len(s) < 3:
            raise ValueError("reason must be at least 3 non-whitespace characters")
        return s
