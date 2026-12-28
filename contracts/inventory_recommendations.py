"""Typed immutable contracts for Phase 2D Inventory Allocation Agent (TCS FR-4.03)."""
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, field_validator

from contracts.forecasting import FinancialStatus, RiskClassification
from contracts.models import _Strict

INV_AGENT_CONTRACT_VERSION = "1.0.0"


class InventoryActionType(StrEnum):
    HOLD = "HOLD"
    TRANSFER = "TRANSFER"
    REPLENISH = "REPLENISH"
    TRANSFER_AND_REPLENISH = "TRANSFER_AND_REPLENISH"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INSUFFICIENT_EVIDENCE = "INSUFFICIENT_EVIDENCE"


class InventoryRecStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    SUPERSEDED = "SUPERSEDED"
    BLOCKED = "BLOCKED"


class ExecutionStatus(StrEnum):
    DISABLED_NO_STOCK_MOVED = "DISABLED_NO_STOCK_MOVED"


class DonorLocationState(_Strict):
    location_id: str = Field(min_length=1)
    physical_stock: int = Field(ge=0)
    reserved_stock: int = Field(ge=0, default=0)
    safety_stock: int = Field(ge=0, default=0)
    projected_own_demand: int = Field(ge=0, default=0)
    transfer_cost_per_unit_low: Decimal | None = Field(default=None, ge=0)
    transfer_cost_per_unit_high: Decimal | None = Field(default=None, ge=0)
    transit_days: int = Field(ge=1, default=1)
    lane_capacity: int | None = Field(default=None, ge=0)
    eligible: bool = True

    @property
    def transferable_qty(self) -> int:
        if not self.eligible:
            return 0
        spare = self.physical_stock - self.reserved_stock - self.safety_stock - self.projected_own_demand
        return max(0, spare)


class RecipientDemandState(_Strict):
    location_id: str = Field(min_length=1)
    physical_stock: int = Field(ge=0)
    reserved_stock: int = Field(ge=0, default=0)
    safety_stock: int = Field(ge=0, default=0)
    scenario_demand: int = Field(ge=0)
    destination_capacity: int | None = Field(default=None, ge=0)
    unit_contribution_margin: Decimal | None = Field(default=None, ge=0)

    @property
    def raw_atp(self) -> int:
        return self.physical_stock - self.reserved_stock

    @property
    def commercially_available(self) -> int:
        return max(0, self.physical_stock - self.reserved_stock - self.safety_stock)

    @property
    def required_qty(self) -> int:
        return max(0, self.scenario_demand - self.commercially_available)


class AllocationPlanLine(_Strict):
    sku: str = Field(min_length=1)
    source_location_id: str = Field(min_length=1)
    destination_location_id: str = Field(min_length=1)
    quantity: int = Field(ge=0)
    case_pack_qty: int = Field(ge=1, default=1)
    transit_days: int = Field(ge=1, default=1)
    transfer_cost_low: Decimal | None = None
    transfer_cost_high: Decimal | None = None


class AllocationPlan(_Strict):
    sku: str = Field(min_length=1)
    solver_method: Literal["EXACT_ENUMERATION", "GREEDY_FEASIBLE_HEURISTIC"]
    is_optimal: bool
    lines: tuple[AllocationPlanLine, ...] = ()
    total_allocated_qty: int = Field(ge=0)
    remaining_shortage_qty: int = Field(ge=0)
    stock_feasible: bool
    total_transfer_cost_low: Decimal | None = None
    total_transfer_cost_high: Decimal | None = None
    binding_constraints: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()


class InventoryImpactEstimate(_Strict):
    avoided_lost_units: int = Field(ge=0)
    donor_lost_units_introduced: int = Field(ge=0, default=0)
    estimated_contribution_recovered: Decimal | None = None
    estimated_transfer_cost_low: Decimal | None = None
    estimated_transfer_cost_high: Decimal | None = None
    estimated_net_margin_low: Decimal | None = None
    estimated_net_margin_high: Decimal | None = None
    financial_status: FinancialStatus = FinancialStatus.INSUFFICIENT_FINANCIAL_EVIDENCE
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"


class InventoryRecommendation(_Strict):
    recommendation_id: UUID
    run_id: UUID
    agent_id: str = "inventory_allocation_agent"
    agent_version: str = "inv-agent@1.0.0"
    world_version: str = Field(min_length=1)
    scenario_id: str = Field(default="baseline", min_length=1)
    sku: str = Field(min_length=1)
    source_location_id: str | None = None
    destination_location_id: str = Field(min_length=1)
    origin_date: date
    action_type: InventoryActionType
    proposed_qty: int = Field(ge=0)
    residual_shortage_qty: int = Field(ge=0, default=0)
    case_pack_qty: int = Field(ge=1, default=1)
    stock_feasible: bool = True
    risk_classification: RiskClassification = RiskClassification.LOW
    impact: InventoryImpactEstimate
    status: InventoryRecStatus = InventoryRecStatus.PENDING
    execution_status: ExecutionStatus = ExecutionStatus.DISABLED_NO_STOCK_MOVED
    explanation: str = ""
    explanation_source: Literal["template", "llm"] = "template"
    policy_version: str = "inventory_allocation@1.0.0"
    calculation_version: str = "allocation-engine@1.0.0"
    evidence_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    expires_at: datetime
    requires_human_approval: bool = True
    estimation_flag: Literal["ESTIMATE"] = "ESTIMATE"
    reason_codes: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()


class InventoryDecisionRequest(_Strict):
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
