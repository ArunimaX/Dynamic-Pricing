"""Typed LangGraph state for the Commercial Decision Agent."""
from datetime import date
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from contracts.commercial_decisions import CommercialAlternative, CommercialRecommendation


class CommercialAgentState(TypedDict, total=False):
    run_id: UUID
    world_version: str
    scenario_id: str
    origin_date: date
    sku: str
    category: str
    location_scope: str
    current_price: Decimal
    match_price: Decimal
    unit_cost: Decimal
    hold_demand: int
    match_demand: int
    available_inventory: int
    transfer_qty: int
    transfer_cost_low: Decimal | None
    transfer_cost_high: Decimal | None
    kvi_halo_margin_per_extra_unit: Decimal
    alternatives: list[CommercialAlternative]
    recommendation: CommercialRecommendation
    status: str
    competitive_ref_id: UUID | None
    inventory_ref_id: UUID | None
