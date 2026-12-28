"""Typed LangGraph state for the Promotion Optimization Agent (Phase 5)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, TypedDict
from uuid import UUID

from contracts.promotion import (
    FundingTerms,
    HalfOpenWindow,
    PromotionCandidate,
    PromotionPlanResult,
    PromotionRecommendation,
)


class PromotionState(TypedDict, total=False):
    run_id: UUID
    world_version: str
    scenario_id: str
    campaign_ref: str
    campaign_revision: int
    category: str
    sku: str
    store_scope: str
    business_date: date
    knowledge_cutoff: datetime
    window: HalfOpenWindow
    regular_price: Decimal
    promo_price: Decimal
    unit_cost: Decimal
    baseline_fulfilled_units: int
    expected_demand_units: int
    available_stock_units: int
    incremental_fixed_cost: Decimal
    cannibalization_cost: Decimal
    funding: FundingTerms
    currency: str
    price_match_active: bool
    evidence_ids: tuple[str, ...]
    generate_grid: bool
    grid_demand_by_discount: dict[Decimal, int]
    extra_candidates: list[PromotionCandidate]
    policy: dict[str, Any]
    policy_version: str
    policy_digest: str
    candidates: list[PromotionCandidate]
    plan: PromotionPlanResult
    recommendation: PromotionRecommendation
    status: str
