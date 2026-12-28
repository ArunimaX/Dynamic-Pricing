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
    transfer_qty: int | None
    transfer_cost_low: Decimal | None
    transfer_cost_high: Decimal | None
    kvi_halo_margin_per_extra_unit: Decimal
    alternatives: list[CommercialAlternative]
    recommendation: CommercialRecommendation
    status: str
    competitive_ref_id: UUID | None
    inventory_ref_id: UUID | None
    commodity_ref_id: UUID | None
    projected_unit_cost: Decimal | None
    forecast_source: str | None
    forecast_run_id: UUID | None
    location_stock: dict[str, int] | None
    location_demand: dict[str, int] | None
    match_location_demand: dict[str, int] | None
    demand_basis: str | None
    forecast_fallback_stores: tuple[str, ...] | None
    forecast_missing_periods: dict[str, int] | None
    forecast_coverage_by_store: dict[str, dict[str, object]] | None
    price_response_basis: str | None
    demand_deadline: date | None
    transfer_lines: list[tuple[str, str, int, bool]] | None
    transfer_evidence: list[dict[str, object]] | None
    tracked_eta_revisions: dict[str, str] | None
    evidence_issues: tuple[str, ...] | None
    evidence_origin: str | None
    reconciliation: dict[str, object] | None
    competitive_source: dict[str, object] | None
    inventory_source: dict[str, object] | None
    commodity_source: dict[str, object] | None
    commodity_recommendation_source: dict[str, object] | None
    promotion_ref_id: UUID | None
    promotion_source: dict[str, object] | None
