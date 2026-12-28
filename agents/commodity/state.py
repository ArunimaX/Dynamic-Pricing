"""Typed LangGraph state for the Commodity Intelligence Agent (Phase 3E)."""
from datetime import date, datetime
from decimal import Decimal
from typing import TypedDict
from uuid import UUID

from contracts.commodity import (
    CommodityForecastResult,
    CommoditySignal,
    CostDecomposition,
    NormalizedQuote,
    ProductExposure,
)
from contracts.commodity_recommendations import CommodityRecommendation


class CommodityAgentState(TypedDict, total=False):
    run_id: UUID
    world_version: str
    scenario_id: str
    business_date: date
    knowledge_cutoff: datetime
    sku: str
    commodity_id: str
    previous_unit_cost: Decimal
    retail_price: Decimal | None
    estimated_volume: int
    inventory_coverage_days: int
    exposure: ProductExposure | None
    quotes: list[NormalizedQuote]
    source_quote_ids: list[UUID]
    fx_quote_id: UUID | None
    candidate_markdown_price: Decimal | None
    candidate_demand_units: int | None
    signal: CommoditySignal
    forecast: CommodityForecastResult
    cost: CostDecomposition
    sensitivity: dict[str, object]
    recommendation: CommodityRecommendation
    status: str
