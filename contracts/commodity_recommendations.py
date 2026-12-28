"""Typed recommendation & decision contracts for Phase 3 Commodity Agent (TCS FR-4.01)."""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator

from contracts.forecasting import RiskClassification
from contracts.models import _Strict

COMMODITY_REC_CONTRACT_VERSION = "1.0.0"


class CommodityActionType(StrEnum):
    PROCUREMENT_PRICE_REVIEW = "PROCUREMENT_PRICE_REVIEW"
    SUPPLIER_RENEGOTIATION_OPPORTUNITY = "SUPPLIER_RENEGOTIATION_OPPORTUNITY"
    POTENTIAL_MARGIN_EXPANSION = "POTENTIAL_MARGIN_EXPANSION"
    RETAIL_PRICE_REDUCTION_REVIEW = "RETAIL_PRICE_REDUCTION_REVIEW"
    COST_INCREASE_RISK = "COST_INCREASE_RISK"
    MARGIN_COMPRESSION_RISK = "MARGIN_COMPRESSION_RISK"
    MONITOR_MARKET = "MONITOR_MARKET"
    HOLD = "HOLD"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class CommodityRecStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"


class CommodityExecutionStatus(StrEnum):
    DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED = "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED"


class CommodityAlternative(_Strict):
    action_type: CommodityActionType
    candidate_price: Decimal | None = None
    projected_unit_cost: Decimal | None = None
    unit_contribution: Decimal | None = None
    contribution_margin_pct: Decimal | None = None
    expected_demand_units: int | None = None
    expected_revenue: Decimal | None = None
    expected_total_contribution: Decimal | None = None
    incremental_contribution_vs_projected_hold: Decimal | None = None
    breakeven_units_vs_projected_hold: int | None = None
    admissible: bool = True
    reason_codes: tuple[str, ...] = ()


class CommodityRecommendation(_Strict):
    recommendation_id: UUID
    agent_run_id: UUID
    agent_id: str = "commodity_intelligence_agent"
    agent_version: str = "comm-intel@1.0.0"
    commodity_id: str = Field(min_length=1)
    sku: str = Field(min_length=1)
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    business_date: date
    knowledge_cutoff: datetime
    source_quote_ids: tuple[UUID, ...] = ()
    fx_quote_id: UUID | None = None
    exposure_version: str = "exp@1.0.0"
    contract_version: str = "none"
    policy_version: str = "commodity_intelligence@1.0.0"
    calculation_version: str = "comm-cost@1.0.0"
    forecast_reference: str | None = None
    current_unit_cost: Decimal | None = None
    estimated_future_unit_cost: Decimal | None = None
    potential_unit_saving: Decimal | None = None
    estimated_volume: int | None = None
    estimated_total_saving: Decimal | None = None
    effective_date: date | None = None
    estimated_margin_impact: Decimal | None = None
    uncertainty: str = "PROVISIONAL_SYNTHETIC_ESTIMATE"
    recommended_action: CommodityActionType
    alternative_actions: tuple[CommodityAlternative, ...] = ()
    risk_classification: RiskClassification = RiskClassification.LOW
    status: CommodityRecStatus = CommodityRecStatus.PENDING
    execution_status: CommodityExecutionStatus = (
        CommodityExecutionStatus.DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED
    )
    explanation: str = ""
    explanation_source: Literal["template", "llm"] = "template"
    evidence_quality: Literal["HIGH", "MEDIUM", "LOW", "INSUFFICIENT"] = "MEDIUM"
    reason_codes: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    assumption_sensitive: bool = False
    escalation_required: bool = False
    requires_human_approval: bool = True
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    created_at: datetime
    expires_at: datetime


class CommodityDecisionRequest(_Strict):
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
