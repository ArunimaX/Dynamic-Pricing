"""Explicit Pydantic v2 API response DTOs for all 63 UC4 cockpit routes (Phase 5.1-R3B.3V).

Design rules:
- Uses `extra="allow"` on DTOs so existing/additive frontend fields are NEVER silently stripped.
- Declares every required field, optional/nullable field, identifier, enumeration, date/timestamp,
  pagination metadata, monetary string/numeric, and quantity.
- Genuinely dynamic nested JSON sub-objects (audit payload, model metrics, evidence_snapshot,
  free-form assumptions dicts) are explicitly documented with `Field(description=...)`.
- Eliminates all 60 generic `object` HTTP 200 schemas and all 3 generic array-item schemas in OpenAPI.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class _BaseResponse(BaseModel):
    model_config = ConfigDict(extra="allow", from_attributes=True)


# ---------------------------------------------------------------------------
# Core / Auth / Audit / Competitive
# ---------------------------------------------------------------------------

class HealthResponse(_BaseResponse):
    status: str
    database: str
    latest_data_date: str | None = None
    pending_recommendations: int


class MeResponse(_BaseResponse):
    actor_id: str
    role: str
    allowed_categories: list[str] | None = None
    simulated: bool


class ProductItem(_BaseResponse):
    sku: str
    name: str
    category: str
    brand_tier: str | None = None
    pack_size: Decimal | float | int | str | None = None
    unit: str | None = None
    cost: Decimal | float | str | None = None
    current_price: Decimal | float | str | None = None
    price_date: date | str | None = None
    is_kvi: bool | None = None
    source: str | None = None


class CompetitiveRecSummary(_BaseResponse):
    id: UUID | str
    agent: str
    action_type: str
    status: str
    scope: dict[str, Any] = Field(description="SKU/category/competitor scope metadata")
    scope_key: str | None = None
    as_of_date: date | str | None = None
    created_at: datetime | str | None = None
    expires_at: datetime | str | None = None
    is_expired: bool | None = None
    current_price: Decimal | float | str | None = None
    competitor_price: Decimal | float | str | None = None
    new_price: Decimal | float | str | None = None
    gap_pct: Decimal | float | str | None = None
    gap_direction: str | None = None
    persistent_days: int | None = None
    recommended_option: str | None = None
    confidence: str | None = None
    has_feasible_option: bool | None = None
    has_revision_conflict: bool | None = None


class CompetitiveDecisionInfo(_BaseResponse):
    outcome: str
    actor: str
    reason: str
    decided_at: datetime | str


class CompetitiveConstraintCheck(_BaseResponse):
    rule_id: str
    passed: bool
    detail: str


class CompetitiveEvidenceItem(_BaseResponse):
    kind: str
    ref: str | None = None
    note: str | None = None


class CompetitiveImpactItem(_BaseResponse):
    option_name: str | None = None
    metric: str
    unit: str | None = None
    kind: str | None = None
    method: str | None = None
    model_version: str | None = None
    as_of: date | str | None = None
    p10: Decimal | float | str | None = None
    p50: Decimal | float | str | None = None
    p90: Decimal | float | str | None = None


class CompetitiveRecDetail(_BaseResponse):
    id: UUID | str
    agent: str
    action_type: str
    status: str
    scope: dict[str, Any] = Field(description="Recommendation scope object")
    scope_key: str | None = None
    as_of_date: date | str | None = None
    created_at: datetime | str | None = None
    expires_at: datetime | str | None = None
    is_expired: bool
    approvable: bool
    execution_status: str
    content_checksum: str | None = None
    shown_checksum: str
    recommendation_evidence_fingerprint: str | None = None
    data_fingerprint: str | None = None
    cycle_data_fingerprint: str | None = None
    policy_sha256: str | None = None
    policy_current_sha256: str | None = None
    confidence: str | None = None
    narrative: str | None = None
    narrative_source: str | None = None
    proposal: dict[str, Any] = Field(description="Structured competitive pricing proposal payload")
    constraints_checked: list[CompetitiveConstraintCheck] = Field(default_factory=list)
    evidence: list[CompetitiveEvidenceItem] = Field(default_factory=list)
    impacts: list[CompetitiveImpactItem] = Field(default_factory=list)
    reason_codes: list[str] = Field(default_factory=list)
    stale_reasons: list[str] = Field(default_factory=list)
    requires_risk_ack: bool = False
    decision: CompetitiveDecisionInfo | None = None


class ConflictItem(_BaseResponse):
    id: UUID | str
    agent: str
    action_type: str | None = None
    sku: str | None = None
    scope_key: str | None = None
    status: str
    conflict_reason: str
    existing_recommendation_id: UUID | str | None = None
    existing_status: str | None = None
    existing_fingerprint: str | None = None
    incoming_fingerprint: str | None = None
    detected_at: datetime | str | None = None
    incoming_payload: dict[str, Any] | None = Field(default=None, description="Dynamic incoming recommendation snapshot")


class CompetitiveDecisionResponse(_BaseResponse):
    id: UUID | str
    status: str
    actor: str
    outcome: str | None = None
    reason: str | None = None
    message: str | None = None


class AuditChainStatus(_BaseResponse):
    valid: bool
    rows: int
    broken_at_seq: int | None = None


class AuditEntry(_BaseResponse):
    seq: int
    ts: datetime | str
    actor: str
    action: str
    subject: str
    payload: dict[str, Any] = Field(description="Dynamic domain-specific audit payload")
    prev_hash: str | None = None
    hash: str


class AuditLogResponse(_BaseResponse):
    chain: AuditChainStatus
    items: list[AuditEntry]


# ---------------------------------------------------------------------------
# Forecasting, Risk & Replenishment
# ---------------------------------------------------------------------------

class ForecastRunItem(_BaseResponse):
    run_id: UUID | str
    model_id: UUID | str | None = None
    world_version: str
    scenario_id: str
    origin_date: date | str
    horizon_days: int
    target_type: str
    algorithm_version: str
    calculation_version: str
    policy_version: str
    status: str
    row_count: int
    evidence_fingerprint: str
    feature_fingerprint: str | None = None
    knowledge_cutoff: datetime | str | None = None
    created_at: datetime | str | None = None


class ForecastRunListResponse(_BaseResponse):
    items: list[ForecastRunItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class ForecastRunDetailResponse(ForecastRunItem):
    data_classification: Literal["ESTIMATE"]


class DailyForecastItem(_BaseResponse):
    forecast_id: UUID | str
    run_id: UUID | str
    model_id: UUID | str | None = None
    world_version: str
    scenario_id: str
    sku: str
    store_id: str
    origin_date: date | str
    target_date: date | str
    horizon_step: int
    point_forecast: Decimal | str
    p10: Decimal | str | None = None
    p25: Decimal | str | None = None
    p50: Decimal | str | None = None
    p75: Decimal | str | None = None
    p90: Decimal | str | None = None
    p95: Decimal | str | None = None
    status: str
    estimation_flag: str
    algorithm_version: str
    reason_codes: list[str] = Field(default_factory=list)


class DailyForecastListResponse(_BaseResponse):
    items: list[DailyForecastItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class DailyForecastDetailResponse(DailyForecastItem):
    data_classification: Literal["ESTIMATE"]


class ForecastModelItem(_BaseResponse):
    model_id: UUID | str
    algorithm_version: str
    lifecycle_state: str
    training_world: str
    target_type: str | None = None
    metrics: dict[str, Any] = Field(default_factory=dict, description="Model backtest metrics dictionary")
    parameters: dict[str, Any] = Field(default_factory=dict, description="Algorithm hyperparameters")


class ForecastModelListResponse(_BaseResponse):
    items: list[ForecastModelItem]
    limit: int
    data_classification: Literal["ESTIMATE"]


class ForecastPerformanceItem(_BaseResponse):
    model_id: UUID | str
    algorithm_version: str
    lifecycle_state: str
    training_world: str
    metrics: dict[str, Any] = Field(default_factory=dict, description="Model evaluation metrics dictionary")


class ForecastPerformanceListResponse(_BaseResponse):
    items: list[ForecastPerformanceItem]
    limit: int
    data_classification: Literal["ESTIMATE"]


class InventoryRiskItem(_BaseResponse):
    risk_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    location_id: str
    origin_date: date | str
    review_horizon_days: int
    lead_time_days: int
    opening_physical_stock: int
    opening_active_reservations: int
    opening_raw_atp: int
    risk_classification: str
    overstock_classification: str
    stockout_prob_in_horizon: Decimal | str
    stockout_prob_before_replenishment: Decimal | str
    shortage_prob_horizon_end: Decimal | str
    overstock_prob: Decimal | str
    expected_fill_rate: Decimal | str
    expected_ending_inventory: Decimal | str
    days_of_supply: Decimal | str | None = None
    status: str
    estimation_flag: str
    reason_codes: list[str] = Field(default_factory=list)


class InventoryRiskListResponse(_BaseResponse):
    items: list[InventoryRiskItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class InventoryRiskDetailResponse(InventoryRiskItem):
    data_classification: Literal["ESTIMATE"]


class ReplenishmentEstimateItem(_BaseResponse):
    estimate_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    location_id: str
    origin_date: date | str
    lead_time_days: int
    review_period_days: int
    inventory_position: int
    expected_lead_time_demand: Decimal | str
    safety_stock_units: Decimal | str
    reorder_point_units: Decimal | str
    order_up_to_level: Decimal | str
    preliminary_required_qty: int
    recommended_order_qty: int
    remaining_shortage_qty: int
    moq_qty: int
    case_pack_qty: int
    feasible: bool
    acquisition_cost: Decimal | str | None = None
    net_commercial_impact: Decimal | str | None = None
    status: str
    financial_status: str
    estimation_flag: str
    reason_codes: list[str] = Field(default_factory=list)


class ReplenishmentEstimateListResponse(_BaseResponse):
    items: list[ReplenishmentEstimateItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class ReplenishmentEstimateDetailResponse(ReplenishmentEstimateItem):
    data_classification: Literal["ESTIMATE"]


# ---------------------------------------------------------------------------
# Inventory Allocation Agent
# ---------------------------------------------------------------------------

class InventoryAgentRunItem(_BaseResponse):
    run_id: UUID | str
    agent_id: str | None = None
    agent_version: str
    world_version: str
    scenario_id: str
    origin_date: date | str
    policy_version: str
    status: str
    opportunity_count: int
    recommendation_count: int
    created_at: datetime | str | None = None


class InventoryAgentRunListResponse(_BaseResponse):
    items: list[InventoryAgentRunItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class InventoryRecItem(_BaseResponse):
    recommendation_id: UUID | str
    run_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    origin_date: date | str
    action_type: str
    source_location_id: str | None = None
    destination_location_id: str | None = None
    proposed_qty: int
    case_pack_qty: int | None = None
    residual_shortage_qty: int | None = None
    stock_feasible: bool
    status: str
    execution_status: str
    financial_status: str
    estimation_flag: str
    risk_classification: str
    requires_human_approval: bool
    content_checksum: str
    evidence_fingerprint: str
    impact: dict[str, Any] = Field(default_factory=dict, description="Allocation economic impact estimate")
    reason_codes: list[str] = Field(default_factory=list)


class InventoryRecListResponse(_BaseResponse):
    items: list[InventoryRecItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class InventoryRecDetailResponse(InventoryRecItem):
    data_classification: Literal["ESTIMATE"]


class InventorySummaryResponse(_BaseResponse):
    by_status: dict[str, int]
    by_action_type: dict[str, int]
    active_committed_units: int
    execution_status: str
    data_classification: str


class AgentDecisionResponse(_BaseResponse):
    recommendation_id: UUID | str
    approval_id: UUID | str | None = None
    outcome: str
    status: str | None = None
    execution_status: str | None = None
    planning_commitment_id: UUID | str | None = None
    actor_id: str | None = None
    decided_by: str | None = None
    actor_role: str | None = None
    decided_role: str | None = None
    reason: str | None = None


# ---------------------------------------------------------------------------
# Commercial Decision Agent
# ---------------------------------------------------------------------------

class CommercialSummaryResponse(_BaseResponse):
    by_status: dict[str, int]
    by_action: dict[str, int]
    pending_escalations: int
    execution_status: str
    data_classification: str


class CommercialAgentRunItem(_BaseResponse):
    run_id: UUID | str
    agent_id: str | None = None
    agent_version: str
    world_version: str
    scenario_id: str
    origin_date: date | str
    policy_version: str
    status: str
    recommendation_count: int
    created_at: datetime | str | None = None


class CommercialAgentRunListResponse(_BaseResponse):
    items: list[CommercialAgentRunItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class CommercialAlternativeItem(_BaseResponse):
    action_type: str
    admissible: bool
    stock_feasible: bool
    price: Decimal | str | None = None
    unit_cost: Decimal | str | None = None
    expected_demand_units: int | None = None
    expected_fulfilled_units: int | None = None
    expected_lost_units: int | None = None
    available_inventory_units: int | None = None
    expected_revenue: Decimal | str | None = None
    expected_product_contribution: Decimal | str | None = None
    incremental_contribution_vs_hold: Decimal | str | None = None
    financial_status: str | None = None
    reason_codes: list[str] = Field(default_factory=list)


class AgentContributionEntry(_BaseResponse):
    agent: str
    link_status: str
    consumption_status: str
    influence_status: str
    source_record_id: str | None = None
    source_status: str | None = None
    source_table: str | None = None
    source_checksum_or_fingerprint: str | None = None


class CommercialRecItem(_BaseResponse):
    recommendation_id: UUID | str
    run_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    category: str
    location_scope: str | None = None
    origin_date: date | str
    selected_action: str
    status: str
    execution_status: str
    financial_status: str
    estimation_flag: str | None = None
    stock_feasible: bool
    assumption_sensitive: bool
    escalation_required: bool
    requires_human_approval: bool | None = None
    net_contribution_low: Decimal | str | None = None
    net_contribution_high: Decimal | str | None = None
    gross_margin_impact_vs_hold: Decimal | str | None = None
    revenue_impact_vs_hold: Decimal | str | None = None
    content_checksum: str
    evidence_fingerprint: str
    alternatives: list[CommercialAlternativeItem] = Field(default_factory=list)
    reason_codes: list[str] = Field(default_factory=list)


class CommercialRecListResponse(_BaseResponse):
    items: list[CommercialRecItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class CommercialRecDetailResponse(CommercialRecItem):
    provenance_schema_version: str
    agent_contributions: list[AgentContributionEntry] = Field(default_factory=list)
    data_classification: Literal["ESTIMATE"]


class CommercialAlternativesResponse(_BaseResponse):
    recommendation_id: str
    alternatives: list[CommercialAlternativeItem]
    data_classification: Literal["ESTIMATE"]


class CommercialEvidenceResponse(_BaseResponse):
    recommendation_id: str
    world_version: str
    scenario_id: str
    origin_date: str
    competitive_ref_id: str | None = None
    inventory_ref_id: str | None = None
    commodity_ref_id: str | None = None
    policy_version: str
    calculation_version: str
    evidence_fingerprint: str
    content_checksum: str
    assumptions: list[str] = Field(default_factory=list)
    evidence_snapshot: dict[str, Any] = Field(default_factory=dict, description="Immutable upstream evidence snapshot")
    provenance_schema_version: str
    agent_contributions: list[AgentContributionEntry] = Field(default_factory=list)
    data_classification: Literal["ESTIMATE"]


class CommercialSensitivityResponse(_BaseResponse):
    recommendation_id: str
    assumption_sensitive: bool
    financial_status: str
    net_contribution_low: Decimal | str | None = None
    net_contribution_high: Decimal | str | None = None
    assumptions: list[str] = Field(default_factory=list)
    data_classification: Literal["ESTIMATE"]


# ---------------------------------------------------------------------------
# Commodity Intelligence Agent
# ---------------------------------------------------------------------------

class CommoditySummaryResponse(_BaseResponse):
    by_status: dict[str, int]
    by_action: dict[str, int]
    instrument_count: int
    quarantined_quotes: int
    pending_escalations: int
    execution_status: str
    data_classification: str


class CommodityInstrumentItem(_BaseResponse):
    commodity_id: str
    name: str
    category: str | None = None
    canonical_unit: str
    quote_currency: str
    source_id: str | None = None
    source_quality: str | None = None


class CommodityInstrumentListResponse(_BaseResponse):
    items: list[CommodityInstrumentItem]
    limit: int
    offset: int
    data_classification: str


class CommodityQuoteItem(_BaseResponse):
    quote_id: UUID | str
    source_obs_id: str
    commodity_id: str
    price: Decimal | str
    currency: str
    unit: str
    canonical_unit: str
    fx_quote_id: UUID | str | None = None
    fx_rate_applied: Decimal | str | None = None
    normalized_price_gbp: Decimal | str | None = None
    status: str
    evidence_origin: str
    effective_at: datetime | str
    quarantine_reasons: list[str] = Field(default_factory=list)


class CommodityQuoteListResponse(_BaseResponse):
    items: list[CommodityQuoteItem]
    limit: int
    offset: int
    data_classification: str


class CommodityExposureItem(_BaseResponse):
    exposure_id: UUID | str
    sku: str
    commodity_id: str
    material_qty_per_unit: Decimal | str
    measurement_unit: str
    supplier_pass_through: Decimal | str
    contract_ref: str | None = None
    evidence_origin: str
    valid_from: date | str


class CommodityExposureListResponse(_BaseResponse):
    items: list[CommodityExposureItem]
    limit: int
    offset: int
    data_classification: str


class CommodityForecastItem(_BaseResponse):
    run_id: UUID | str
    commodity_id: str
    origin_date: date | str
    horizon_days: int
    algorithm_version: str
    fallback_used: bool | None = None


class CommodityForecastListResponse(_BaseResponse):
    items: list[CommodityForecastItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class CommodityCostEstimateItem(_BaseResponse):
    estimate_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    commodity_id: str
    as_of_date: date | str
    previous_unit_cost: Decimal | str
    projected_unit_cost: Decimal | str
    raw_material_saving_per_unit: Decimal | str | None = None
    effective_saving_per_unit: Decimal | str | None = None
    supplier_pass_through: Decimal | str | None = None
    cost_change_pct: Decimal | str | None = None
    cost_status: str
    evidence_fingerprint: str


class CommodityCostEstimateListResponse(_BaseResponse):
    items: list[CommodityCostEstimateItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class CommodityAgentRunItem(_BaseResponse):
    run_id: UUID | str
    agent_id: str | None = None
    agent_version: str
    world_version: str
    scenario_id: str
    business_date: date | str
    policy_version: str
    status: str
    recommendation_count: int


class CommodityAgentRunListResponse(_BaseResponse):
    items: list[CommodityAgentRunItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class CommodityRecItem(_BaseResponse):
    recommendation_id: UUID | str
    agent_run_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    commodity_id: str
    business_date: date | str
    recommended_action: str
    status: str
    execution_status: str
    evidence_quality: str
    estimation_flag: str
    current_unit_cost: Decimal | str | None = None
    estimated_future_unit_cost: Decimal | str | None = None
    potential_unit_saving: Decimal | str | None = None
    estimated_volume: int | None = None
    estimated_total_saving: Decimal | str | None = None
    estimated_margin_impact: Decimal | str | None = None
    assumption_sensitive: bool
    escalation_required: bool
    requires_human_approval: bool
    content_checksum: str
    evidence_fingerprint: str
    reason_codes: list[str] = Field(default_factory=list)


class CommodityRecListResponse(_BaseResponse):
    items: list[CommodityRecItem]
    limit: int
    offset: int
    data_classification: Literal["ESTIMATE"]


class CommodityRecDetailResponse(CommodityRecItem):
    data_classification: Literal["ESTIMATE"]


class CommodityEvidenceResponse(_BaseResponse):
    recommendation_id: str
    commodity_id: str
    sku: str
    source_quote_ids: list[str] = Field(default_factory=list)
    fx_quote_id: str | None = None
    exposure_version: str | None = None
    contract_version: str | None = None
    policy_version: str
    forecast_reference: str | None = None
    evidence_fingerprint: str
    content_checksum: str
    assumptions: list[str] = Field(default_factory=list)
    data_classification: Literal["ESTIMATE"]


class CommoditySensitivityResponse(_BaseResponse):
    recommendation_id: str
    assumption_sensitive: bool
    escalation_required: bool
    reason_codes: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    data_classification: Literal["ESTIMATE"]


class CommodityAlternativesResponse(_BaseResponse):
    recommendation_id: str
    alternative_actions: list[dict[str, Any]] = Field(default_factory=list, description="Alternative commodity sourcing actions")
    data_classification: Literal["ESTIMATE"]


# ---------------------------------------------------------------------------
# Promotion Optimization Agent
# ---------------------------------------------------------------------------

class PromotionSummaryResponse(_BaseResponse):
    counts_by_status: dict[str, int]
    pending_escalations: int
    impact_classification: str
    execution_status: str


class PromotionRunItem(_BaseResponse):
    run_id: UUID | str
    agent_version: str
    world_version: str
    scenario_id: str
    business_date: date | str
    policy_version: str
    policy_digest: str
    status: str
    recommendation_count: int


class PromotionRunListResponse(_BaseResponse):
    items: list[PromotionRunItem]
    limit: int
    offset: int


class PromotionHistoricalItem(_BaseResponse):
    record_id: UUID | str
    world_version: str
    scenario_id: str
    sku: str
    store_scope: str
    window_start: date | str
    window_end: date | str
    mechanic: str
    regular_price: Decimal | str | None = None
    effective_price: Decimal | str | None = None
    observed_units: int | None = None
    observed_revenue: Decimal | str | None = None
    stockout_exposed: bool | None = None
    classification: str


class PromotionHistoricalListResponse(_BaseResponse):
    items: list[PromotionHistoricalItem]
    limit: int
    offset: int


class PromotionAlternativeItem(_BaseResponse):
    candidate_id: str
    sku: str
    category: str
    store_scope: str
    mechanic: str
    eligible: bool
    is_selected: bool
    requires_escalation: bool
    discount_pct: Decimal | float | str | None = None
    economics: dict[str, Any] = Field(default_factory=dict, description="Promotion candidate economics breakdown")
    funding: dict[str, Any] | None = Field(default=None, description="Resolved supplier funding terms")
    veto_reasons: list[str] = Field(default_factory=list)


class PromotionRecItem(_BaseResponse):
    recommendation_id: UUID | str
    run_id: UUID | str
    world_version: str
    scenario_id: str
    cycle_id: str | None = None
    campaign_ref: str
    category: str
    sku: str
    store_scope: str
    currency: str
    action: str
    status: str
    execution_status: str
    impact_classification: str
    business_date: date | str
    window_start: date | str
    window_end: date | str
    regular_price: Decimal | str | None = None
    recommended_promo_price: Decimal | str | None = None
    recommended_discount_pct: Decimal | str | None = None
    available_stock_units: int | None = None
    fulfilled_units: int | None = None
    unmet_demand_units: int | None = None
    funding_applied: Decimal | str | None = None
    incremental_fixed_cost: Decimal | str | None = None
    net_contribution: Decimal | str | None = None
    delta_vs_baseline: Decimal | str | None = None
    conservative_delta: Decimal | str | None = None
    upside_delta: Decimal | str | None = None
    requires_escalation: bool
    content_checksum: str
    evidence_fingerprint: str
    source_inputs_json: dict[str, Any] = Field(default_factory=dict, description="Immutable authoritative promotion source inputs")
    reason_codes: list[str] = Field(default_factory=list)


class PromotionRecListResponse(_BaseResponse):
    items: list[PromotionRecItem]
    total: int
    limit: int
    offset: int


class PromotionRecDetailResponse(PromotionRecItem):
    pass


class PromotionAlternativesResponse(_BaseResponse):
    recommendation_id: str
    alternatives: list[PromotionAlternativeItem]
    impact_classification: str


class PromotionEvidenceResponse(_BaseResponse):
    recommendation_id: str
    evidence_ids: list[str] = Field(default_factory=list)
    evidence_fingerprint: str
    content_checksum: str
    policy_version: str
    policy_digest: str
    calculation_version: str
    knowledge_cutoff: str | datetime


class PromotionSensitivityScenario(_BaseResponse):
    scenario: str
    expected_demand_units: int
    fulfilled_units: int
    verified_funding_applied: str
    net_contribution: str
    delta_vs_baseline: str


class PromotionSensitivityResponse(_BaseResponse):
    recommendation_id: str
    currency: str | None = None
    scenarios: list[PromotionSensitivityScenario]
    impact_classification: str
    execution_status: str


class PromotionDraftPlanItem(_BaseResponse):
    recommendation_id: UUID | str
    campaign_ref: str
    world_version: str
    scenario_id: str
    category: str
    sku: str
    store_scope: str
    currency: str
    action: str
    cycle_id: str | None = None
    delta_vs_baseline: Decimal | str
    incremental_fixed_cost: Decimal | str
    reserved_amount: Decimal | str
    requires_escalation: bool
    reservation_expires_at: datetime | str


class PromotionDraftPlansResponse(_BaseResponse):
    filters: dict[str, str | None]
    draft_items: list[PromotionDraftPlanItem]
    total_reserved_budget: str | None = None
    mixed_currencies: bool = False
    impact_classification: str
    execution_status: str


class PromotionPortfolioItem(_BaseResponse):
    plan_id: UUID | str
    run_id: UUID | str
    world_version: str
    scenario_id: str
    cycle_id: str
    category: str
    currency: str
    business_date: date | str
    status: str
    budget_limit: Decimal | str
    budget_used: Decimal | str
    evaluated_count: int
    selected_count: int
    total_delta_vs_baseline: Decimal | str
    total_conservative_delta: Decimal | str | None = None
    solver_used: str
    is_optimal_proven: bool
    request_fingerprint: str
    request_fingerprint_version: str
    request_fingerprint_legacy: bool
    content_checksum: str
    evidence_fingerprint: str
    impact_classification: str
    execution_status: str


class PromotionPortfolioListResponse(_BaseResponse):
    items: list[PromotionPortfolioItem]
    limit: int
    offset: int
    impact_classification: str
    execution_status: str | None = None


class PromotionPortfolioLineItem(_BaseResponse):
    line_id: UUID | str
    plan_id: UUID | str
    candidate_id: str
    recommendation_id: UUID | str | None = None
    sku: str
    store_scope: str
    window_start: date | str
    window_end: date | str
    eligible: bool
    is_selected: bool
    portfolio_rank: int | None = None
    budget_exposure: Decimal | str
    delta_vs_baseline: Decimal | str
    conservative_delta: Decimal | str | None = None
    veto_reasons: list[str] = Field(default_factory=list)


class PromotionPortfolioDetailResponse(PromotionPortfolioItem):
    lines: list[PromotionPortfolioLineItem]


class PromotionDecisionResponse(_BaseResponse):
    recommendation_id: UUID | str
    status: str
    decision: str | None = None
    decided_by: str | None = None
    decided_role: str | None = None
    reason: str | None = None
    reservation_status: str | None = None
