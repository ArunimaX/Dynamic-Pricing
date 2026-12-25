"""Typed LangGraph state for the Inventory Allocation Agent."""
from datetime import date
from typing import TypedDict
from uuid import UUID

from contracts.inventory_recommendations import (
    AllocationPlan,
    DonorLocationState,
    InventoryImpactEstimate,
    InventoryRecommendation,
    RecipientDemandState,
)


class InventoryAgentState(TypedDict, total=False):
    run_id: UUID
    world_version: str
    scenario_id: str
    origin_date: date
    sku: str
    case_pack_qty: int
    donors: list[DonorLocationState]
    recipients: list[RecipientDemandState]
    allowed_edges: set[tuple[str, str]] | None
    plan: AllocationPlan
    impacts: list[InventoryImpactEstimate]
    recommendations: list[InventoryRecommendation]
    status: str
    errors: list[str]
