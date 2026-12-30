import {
  isSameBackendTarget,
  type BackendAuthBootstrap,
  type FrontendAuthMode,
} from "./auth/authConfig";

// The ONLY place the UI talks to the backend. Types mirror api/repo.py responses.
// Money and ratios arrive as strings (exact decimals from PostgreSQL); we only format them.

export type Status = "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
export type ImpactKind = "ESTIMATE" | "SIMULATED_ACTUAL" | "HISTORICAL_ACTUAL";

export interface OrgHierarchyInfo {
  approval_authority_level: "NONE" | "MANAGER" | "DIRECTOR" | string;
  managed_categories: string[];
  responsible_manager_by_category: Record<string, string>;
  authorizing_director_by_category: Record<string, string>;
}

export interface PrincipalInfo {
  actor_id: string;
  role: string;
  allowed_categories: string[] | null;
  allowed_stores?: string[] | null;
  simulated: boolean;
  /** Optional authoritative backend fields returned by /api/me (Phase 7B-1/7B-3/8A-0). */
  auth_mode?: string;
  available_demo_principals?: string[];
  permissions?: string[];
  org_hierarchy?: OrgHierarchyInfo;
}

export interface GapHistoryPoint {
  date: string;
  our_price: string | null;
  our_pack: string | null;
  our_unit_price: string | null;
  competitor_price: string | null;
  competitor_pack: string | null;
  competitor_unit_price: string | null;
  gap_pct: string | null;
  competitor_discount_pct: string | null;
  at_or_above_threshold: boolean | null;
  status: string;
}

export interface HaloSensitivity {
  zero_halo_option: string;
  selected_option: string;
  depends_on_halo: boolean;
  halo_margin_per_extra_unit_gbp: string;
  selected_sku_gross_profit_p50: string;
  selected_basket_halo_contribution_p50: string;
  selected_total_gross_margin_p50: string;
  zero_halo_selected_gross_margin_p50: string;
  selected_without_halo_gross_margin_p50: string;
}

export interface RevisionConflict {
  id: string;
  existing_recommendation_id: string;
  existing_status: string;
  conflict_reason: string;
  existing_fingerprint: string | null;
  incoming_fingerprint: string;
  detected_at: string;
  status: string;
}

export interface RecSummary {
  id: string;
  agent: string;
  action_type: string;
  scope_key: string;
  scope: { sku: string; name: string; category: string; competitor_id: string; is_kvi: boolean };
  status: Status;
  confidence: string;
  narrative_source: "template" | "llm";
  as_of_date: string;
  created_at: string;
  expires_at: string;
  recommended_option: string;
  current_price: string;
  new_price: string;
  competitor_price: string;
  gap_pct: string;
  gap_direction?: string | null;
  persistent_days: number;
  margin_p10: string | null;
  margin_p50: string | null;
  margin_p90: string | null;
  margin_kind: ImpactKind | null;
  depends_on_unvalidated_assumption?: boolean;
  has_feasible_option?: boolean;
  has_revision_conflict?: boolean;
  is_expired?: boolean;
}

export interface Impact {
  option_name: string;
  metric: "units" | "revenue" | "gross_margin";
  kind: ImpactKind;
  p10: string | null;
  p50: string;
  p90: string | null;
  unit: string;
  method: string;
  model_version: string;
  as_of: string;
}

export interface OptionSummary {
  name: string;
  new_price: string;
  margin_pct: string;
  passes_guardrails: boolean;
  sku_gross_profit_p50?: string | null;
  halo_contribution_p50?: string | null;
}

export interface RecDetail extends Omit<RecSummary, "recommended_option" | "current_price" | "new_price" |
  "competitor_price" | "gap_pct" | "persistent_days" | "margin_p10" | "margin_p50" | "margin_p90" | "margin_kind"> {
  cycle_id: string;
  proposal: {
    proposal_schema_version?: string;
    recommended_option: string;
    current_price: string;
    new_price: string;
    competitor_price: string;
    competitor_pack: string;
    our_pack: string;
    unit_cost: string;
    gap_pct: string;
    gap_direction?: string;
    gap_threshold_pct?: string;
    competitor_discount_pct?: string;
    persistent_days: number;
    days_at_or_above_threshold?: number;
    horizon_days: number;
    gap_history_pct: (string | null)[];
    gap_history?: GapHistoryPoint[];
    has_feasible_option?: boolean;
    feasible_options?: string[];
    blocked?: boolean;
    blocked_reason?: string;
    depends_on_unvalidated_assumption?: boolean;
    unvalidated_assumptions?: string[];
    halo_sensitivity?: HaloSensitivity;
    template_narrative?: string | null;
    score_label?: string;
    policy_version?: string;
    policy_sha256?: string;
    engine_version?: string;
    seed?: number;
    data_fingerprint?: string;
    options: OptionSummary[];
  };
  evidence: { kind: string; ref: string; note: string | null }[];
  constraints_checked: { rule_id: string; passed: boolean; detail: string }[];
  narrative: string | null;
  model_versions: string[];
  data_snapshot_id: string;
  schema_version: string;
  policy_sha256?: string | null;
  data_fingerprint?: string | null;
  impacts: Impact[];
  decision: { actor: string; outcome: "APPROVED" | "REJECTED"; reason: string; decided_at: string } | null;
  business_now?: string | null;
  shown_checksum: string;
  approvable?: boolean;
  blocked_reason?: string | null;
  reason_codes?: string[];
  revision_conflict?: RevisionConflict | null;
  stale_reasons?: string[];
  invalidated_at?: string | null;
  invalidation_reason?: string | null;
  cycle_data_fingerprint?: string | null;
  recommendation_evidence_fingerprint?: string | null;
  legacy_unchecked?: boolean;
  requires_risk_ack?: boolean;
  execution_status?: string;
}

export interface AuditItem {
  seq: number;
  ts: string;
  actor: string;
  action: string;
  subject: string;
  payload: Record<string, unknown>;
  prev_hash: string;
  hash: string;
}

export interface Product {
  sku: string;
  name: string;
  category: string;
  pack_size: string;
  unit: "l" | "kg";
  current_price: string;
  is_kvi: boolean;
}

export interface Health {
  status: string;
  database?: string;
  latest_data_date?: string | null;
  pending_recommendations?: number | null;
}

// ---------------------------------------------------------------------------
// Phase 2C–3 shared types & auth configuration (aligned with Promothesh/mvp1 @ af5280d)
// ---------------------------------------------------------------------------

export const DEMO_PRINCIPAL_HEADER = "X-UC4-Demo-Principal";

export type KnownDemoPrincipal =
  | "demo.pricing.manager"
  | "demo.category.director"
  | "demo.oils.manager"
  | "demo.viewer";

export const DEFAULT_DEMO_PRINCIPAL: KnownDemoPrincipal = "demo.pricing.manager";
export const DEMO_PRINCIPAL_STORAGE_KEY = "uc4.demo_principal";

function readSessionDemoPrincipal(): string | null {
  try {
    if (typeof sessionStorage === "undefined") return DEFAULT_DEMO_PRINCIPAL;
    const raw = sessionStorage.getItem(DEMO_PRINCIPAL_STORAGE_KEY);
    const trimmed = raw?.trim() ?? "";
    return trimmed.length > 0 ? trimmed : DEFAULT_DEMO_PRINCIPAL;
  } catch {
    return DEFAULT_DEMO_PRINCIPAL;
  }
}

function writeSessionDemoPrincipal(principal: string | null): void {
  try {
    if (typeof sessionStorage === "undefined") return;
    if (principal === null) sessionStorage.removeItem(DEMO_PRINCIPAL_STORAGE_KEY);
    else sessionStorage.setItem(DEMO_PRINCIPAL_STORAGE_KEY, principal);
  } catch {
    /* ignore storage unavailability */
  }
}

/** Explicit, centralized demo principal state (session-scoped only, never localStorage).
 *  Never switched automatically on 403. */
let currentDemoPrincipal: string | null = readSessionDemoPrincipal();

export function getDemoPrincipal(): string | null {
  return currentDemoPrincipal;
}

/**
 * Explicitly update the active demo principal for the current session.
 * When `allowedPrincipals` is supplied, arbitrary values outside the allowlist
 * are rejected and state is left unchanged.
 */
export function setDemoPrincipal(
  principal: string | null,
  allowedPrincipals?: readonly string[],
): boolean {
  if (principal === null) {
    currentDemoPrincipal = null;
    writeSessionDemoPrincipal(null);
    return true;
  }
  const trimmed = principal.trim();
  if (!trimmed) {
    return false;
  }
  if (allowedPrincipals && !allowedPrincipals.includes(trimmed)) {
    return false;
  }
  currentDemoPrincipal = trimmed;
  writeSessionDemoPrincipal(trimmed);
  return true;
}

export function clearDemoPrincipal(): void {
  currentDemoPrincipal = null;
  writeSessionDemoPrincipal(null);
}

export type DataClassification =
  | "ESTIMATE"
  | "SYNTHETIC_MASTER"
  | "SYNTHETIC_FEED"
  | "ASSUMPTION"
  | "SIMULATED_ACTUAL"
  | "HISTORICAL_ACTUAL"
  | string;

export type AgentRecStatus =
  | "PENDING"
  | "APPROVED"
  | "REJECTED"
  | "EXPIRED"
  | "SUPERSEDED"
  | "BLOCKED";

export type RiskClassification =
  | "LOW"
  | "MODERATE"
  | "HIGH"
  | "CRITICAL"
  | "INSUFFICIENT_EVIDENCE";

export type FinancialStatus =
  | "FINANCIALLY_BENEFICIAL"
  | "FINANCIALLY_UNFAVORABLE"
  | "INSUFFICIENT_FINANCIAL_EVIDENCE";

export type ExplanationSource = "template" | "llm";

export interface PaginatedResponse<T> {
  items: T[];
  limit: number;
  offset: number;
  data_classification: DataClassification;
}

export interface LimitListResponse<T> {
  items: T[];
  limit: number;
  data_classification: DataClassification;
}

export interface PaginationFilter {
  limit?: number;
  offset?: number;
}

/** Strict 3-field request body for Inventory, Commercial & Commodity decisions (`extra="forbid"`). */
export interface AgentDecisionPayload {
  reason: string;
  shown_checksum: string;
  acknowledge_unvalidated_assumptions?: boolean;
}

export interface CompetitiveDecisionReceipt {
  id: string;
  status: Status;
  actor: string;
  audit_hash: string;
  execution_status: string;
  message: string;
}

export interface InventoryDecisionReceipt {
  approval_id: string;
  recommendation_id: string;
  planning_commitment_id: string | null;
  outcome: "APPROVED" | "REJECTED";
  execution_status: "DISABLED_NO_STOCK_MOVED" | string;
}

export interface CommercialDecisionReceipt {
  approval_id: string;
  recommendation_id: string;
  outcome: "APPROVED" | "REJECTED";
  execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED" | string;
}

export interface CommodityDecisionReceipt {
  approval_id: string;
  recommendation_id: string;
  outcome: "APPROVED" | "REJECTED";
  execution_status: "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED" | string;
}

export interface ValidationErrorItem {
  loc: (string | number)[];
  msg: string;
  type: string;
}

// ---- Forecasting & Demand (Phase 2C) ----

export interface ForecastRun {
  run_id: string;
  world_version: string;
  scenario_id: string;
  origin_date: string;
  knowledge_cutoff: string;
  model_id: string;
  algorithm_version: string;
  target_type: string;
  horizon_days: number;
  feature_fingerprint: string;
  evidence_fingerprint: string;
  policy_version: string;
  calculation_version: string;
  status: string;
  idempotency_key: string;
  row_count: number;
  created_at: string;
}

export interface Forecast {
  forecast_id: string;
  run_id: string;
  world_version: string;
  scenario_id: string;
  sku: string;
  store_id: string;
  origin_date: string;
  horizon_step: number;
  target_date: string;
  point_forecast: string;
  p10: string | null;
  p25: string | null;
  p50: string | null;
  p75: string | null;
  p90: string | null;
  p95: string | null;
  calibration_scope: string | null;
  calibration_samples: number | null;
  model_id: string;
  algorithm_version: string;
  status: string;
  estimation_flag: "ESTIMATE" | string;
  reason_codes: string[];
  created_at: string;
}

export interface ForecastModel {
  model_id: string;
  algorithm_version: string;
  feature_profile: string | null;
  feature_spec_version: string;
  training_world: string;
  training_cutoff: string | null;
  training_fingerprint: string;
  target_type: string;
  lifecycle_state: "CANDIDATE" | "CHAMPION" | "FALLBACK" | "RETIRED" | string;
  parameters: Record<string, unknown>;
  metrics: Record<string, unknown>;
  selection_rationale: string;
  seed: number;
  created_at: string;
}

export interface ForecastPerformance {
  model_id: string;
  algorithm_version: string;
  lifecycle_state: string;
  training_world: string;
  metrics: Record<string, unknown>;
}

export interface InventoryRisk {
  risk_id: string;
  world_version: string;
  scenario_id: string;
  sku: string;
  location_id: string;
  origin_date: string;
  review_horizon_days: number;
  lead_time_days: number;
  opening_physical_stock: number;
  opening_active_reservations: number;
  opening_raw_atp: number;
  inbound_included_qty: number;
  inbound_excluded_delayed_qty: number;
  stockout_prob_before_replenishment: string;
  stockout_prob_in_horizon: string;
  shortage_prob_horizon_end: string;
  expected_lost_units: string;
  expected_shortage_days: string;
  earliest_stockout_date: string | null;
  expected_fill_rate: string | null;
  expected_ending_inventory: string;
  overstock_prob: string;
  expected_excess_units: string;
  days_of_supply: string | null;
  projected_carrying_cost: string | null;
  risk_classification: RiskClassification | string;
  overstock_classification: string;
  status: string;
  estimation_flag: "ESTIMATE" | string;
  policy_version: string;
  calculation_version: string;
  evidence_fingerprint: string;
  reason_codes: string[];
  created_at: string;
}

export interface ReplenishmentEstimate {
  estimate_id: string;
  world_version: string;
  scenario_id: string;
  sku: string;
  location_id: string;
  origin_date: string;
  lead_time_days: number;
  review_period_days: number;
  target_cycle_service_level: string;
  expected_lead_time_demand: string;
  safety_stock_units: string;
  safety_stock_method: string;
  reorder_point_units: string;
  order_up_to_level: string;
  inventory_position: number;
  preliminary_required_qty: number;
  recommended_order_qty: number;
  remaining_shortage_qty: number;
  case_pack_qty: number;
  moq_qty: number;
  max_order_qty: number | null;
  feasible: boolean;
  acquisition_cost: string | null;
  carrying_cost_estimate: string | null;
  shortage_cost_estimate: string | null;
  lost_margin_exposure: string | null;
  net_commercial_impact: string | null;
  financial_status: FinancialStatus | string;
  status: string;
  estimation_flag: "ESTIMATE" | string;
  policy_version: string;
  calculation_version: string;
  evidence_fingerprint: string;
  reason_codes: string[];
  created_at: string;
}

// ---- Inventory Allocation Agent (Phase 2D) ----

export interface InventorySummary {
  by_status: Record<string, number>;
  by_action_type: Record<string, number>;
  active_committed_units: number;
  execution_status: "DISABLED_NO_STOCK_MOVED" | string;
  data_classification: DataClassification;
}

export interface InventoryAgentRun {
  run_id: string;
  agent_id: string;
  agent_version: string;
  world_version: string;
  scenario_id: string;
  origin_date: string;
  status: string;
  opportunity_count: number;
  recommendation_count: number;
  policy_version: string;
  created_at: string;
}

export interface InventoryRecommendation {
  recommendation_id: string;
  run_id: string;
  agent_id: string;
  agent_version: string;
  world_version: string;
  scenario_id: string;
  sku: string;
  source_location_id: string | null;
  destination_location_id: string;
  origin_date: string;
  action_type:
    | "HOLD"
    | "TRANSFER"
    | "REPLENISH"
    | "TRANSFER_AND_REPLENISH"
    | "REVIEW_REQUIRED"
    | "INSUFFICIENT_EVIDENCE"
    | string;
  proposed_qty: number;
  residual_shortage_qty: number;
  case_pack_qty: number;
  stock_feasible: boolean;
  risk_classification: RiskClassification | string;
  financial_status: FinancialStatus | string;
  impact: Record<string, unknown>;
  status: AgentRecStatus | string;
  execution_status: "DISABLED_NO_STOCK_MOVED" | string;
  explanation: string;
  explanation_source: ExplanationSource;
  policy_version: string;
  calculation_version: string;
  evidence_fingerprint: string;
  content_checksum: string;
  requires_human_approval: boolean;
  estimation_flag: "ESTIMATE" | string;
  reason_codes: string[];
  assumptions: string[];
  idempotency_key: string;
  expires_at: string;
  created_at: string;
}

// ---- Commercial Decision Agent (Phase 2E) ----

export interface CommercialSummary {
  by_status: Record<string, number>;
  by_action: Record<string, number>;
  total_recommendations?: number;
  pending_escalations: number;
  awaiting_manager?: number;
  awaiting_director?: number;
  legacy_escalations_needing_reconciliation?: number;
  team_review_schema_available?: boolean;
  execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED" | string;
  data_classification: DataClassification;
}

export interface CommercialAgentRun {
  run_id: string;
  agent_id: string;
  agent_version: string;
  world_version: string;
  scenario_id: string;
  origin_date: string;
  status: string;
  recommendation_count: number;
  policy_version: string;
  created_at: string;
}

export interface CommercialAlternative {
  action_type: string;
  price: string;
  unit_cost: string;
  expected_demand_units: number;
  available_inventory_units: number;
  expected_fulfilled_units: number;
  expected_lost_units: number;
  expected_revenue: string;
  expected_product_contribution: string;
  incremental_contribution_vs_hold: string;
  incremental_halo_margin: string;
  transfer_cost_low: string | null;
  transfer_cost_high: string | null;
  incremental_handling_cost: string;
  incremental_holding_cost: string;
  donor_opportunity_cost: string;
  net_incremental_impact_low: string | null;
  net_incremental_impact_high: string | null;
  stock_feasible: boolean;
  admissible: boolean;
  financial_status: FinancialStatus | string;
  reason_codes: string[];
}

export type ProvenanceLinkStatus = "LINKED" | "NOT_LINKED";

export type ProvenanceSourceAvailability =
  | "AVAILABLE"
  | "NOT_SNAPSHOTTED"
  | "NOT_APPLICABLE"
  | "MISSING"
  | "STALE"
  | "MALFORMED"
  | "UNKNOWN";

export type ProvenanceConsumptionStatus = "CONSUMED" | "NOT_CONSUMED";

export type ProvenanceInfluenceStatus =
  | "INFLUENTIAL"
  | "NO_MEASURABLE_DELTA"
  | "INDETERMINATE"
  | "NOT_ASSESSED";

export type ProvenanceInfluenceScope =
  | "EVALUATED_ALTERNATIVES"
  | "SELECTED_ACTION"
  | "CONSTRAINTS"
  | "ESCALATION"
  | "NONE";

export interface CommoditySecondarySourceRecord {
  source_record_id: string | null;
  source_table: "commodity.recommendation" | string;
  source_status: string | null;
  source_availability?: ProvenanceSourceAvailability | string;
  source_checksum_or_fingerprint: string | null;
  source_observed_at: string | null;
  commodity_id?: string | null;
  recommended_action?: string | null;
  risk_classification?: string | null;
  evidence_quality?: string | null;
  source_quote_ids?: string[];
  rationale?: string | null;
  consumption_status?: ProvenanceConsumptionStatus | string;
  note?: string | null;
}

export interface AgentContributionDecisionUsage {
  evaluated_alternatives?: string[];
  selected_action?: string | null;
  selected_from_agent_option?: boolean;
  stock_feasible?: boolean | null;
  fulfillment_delta_units?: number | null;
  unit_cost_delta?: string | null;
  agent_triggered_escalation?: boolean;
  recommendation_escalation_required?: boolean;
  triggered_reason_codes?: string[];
  baseline_margin_floor_codes?: string[];
  malformed_fields?: string[];
  provenance_diagnostics?: string[];
  summary?: string | null;
}

export interface AgentContribution {
  agent: "competitive" | "inventory" | "commodity" | "promotion" | string;
  source_record_id: string | null;
  source_table: string;
  source_status: string | null;
  source_checksum_or_fingerprint: string | null;
  source_observed_at: string | null;
  secondary_source_record: CommoditySecondarySourceRecord | null;
  link_status: ProvenanceLinkStatus | string;
  source_availability: ProvenanceSourceAvailability | string;
  consumption_status: ProvenanceConsumptionStatus | string;
  influence_status: ProvenanceInfluenceStatus | string;
  influence_scope?: (ProvenanceInfluenceScope | string)[];
  findings: Record<string, unknown>;
  evidence_refs: Record<string, unknown>[];
  rationale: string | null;
  consumed_fields: string[];
  decision_usage: AgentContributionDecisionUsage;
  missing_fields: string[];
}

export interface CommercialRecommendation {
  recommendation_id: string;
  run_id: string;
  agent_id: string;
  agent_version: string;
  world_version: string;
  scenario_id: string;
  sku: string;
  category: string;
  location_scope: string;
  origin_date: string;
  selected_action: string;
  alternatives: CommercialAlternative[];
  revenue_impact_vs_hold: string;
  gross_margin_impact_vs_hold: string;
  net_contribution_low: string | null;
  net_contribution_high: string | null;
  stock_feasible: boolean;
  financial_status: FinancialStatus | string;
  risk_classification: RiskClassification | string;
  assumption_sensitive: boolean;
  escalation_required: boolean;
  status: AgentRecStatus | string;
  execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED" | string;
  explanation: string;
  explanation_source: ExplanationSource;
  competitive_ref_id: string | null;
  inventory_ref_id: string | null;
  commodity_ref_id: string | null;
  policy_version: string;
  calculation_version: string;
  evidence_fingerprint: string;
  content_checksum: string;
  requires_human_approval: boolean;
  estimation_flag: "ESTIMATE" | string;
  reason_codes: string[];
  assumptions: string[];
  evidence_snapshot: Record<string, unknown>;
  provenance_schema_version?: string;
  agent_contributions?: AgentContribution[];
  team_escalation_state?:
    | "NONE"
    | "OPEN_TEAM_REVIEW"
    | "COMPLETED_TEAM_REVIEW"
    | "LEGACY_ESCALATION_REQUIRES_RECONCILIATION";
  open_team_escalation?: {
    escalation_id: string;
    status: string;
    submitting_manager_id?: string | null;
    escalation_reason?: string | null;
    created_at?: string | null;
  } | null;
  team_review_schema_available?: boolean;
  idempotency_key: string;
  expires_at: string;
  created_at: string;
}

export interface CommercialAlternativesResponse {
  recommendation_id: string;
  alternatives: CommercialAlternative[];
  data_classification: DataClassification;
}

export interface CommercialEvidence {
  recommendation_id: string;
  world_version: string;
  scenario_id: string;
  origin_date: string;
  competitive_ref_id: string | null;
  inventory_ref_id: string | null;
  commodity_ref_id: string | null;
  policy_version: string;
  calculation_version: string;
  evidence_fingerprint: string;
  content_checksum: string;
  assumptions: string[];
  evidence_snapshot: Record<string, unknown>;
  provenance_schema_version?: string;
  agent_contributions?: AgentContribution[];
  data_classification: DataClassification;
}

export interface CommercialSensitivity {
  recommendation_id: string;
  assumption_sensitive: boolean;
  financial_status: FinancialStatus | string;
  net_contribution_low: string | null;
  net_contribution_high: string | null;
  assumptions: string[];
  data_classification: DataClassification;
}

// ---- Commodity Intelligence Agent (Phase 3) ----

export interface CommoditySummary {
  by_status: Record<string, number>;
  by_action: Record<string, number>;
  pending_escalations: number;
  instrument_count: number;
  quarantined_quotes: number;
  execution_status: "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED" | string;
  data_classification: DataClassification;
}

export interface CommodityInstrument {
  commodity_id: string;
  name: string;
  category: string;
  grade: string;
  market: string;
  canonical_unit: string;
  quote_currency: string;
  source_id: string;
  source_quality: "HIGH" | "MEDIUM" | "LOW" | "SYNTHETIC" | string;
  density_kg_per_l: string | null;
  valid_from: string;
  valid_to: string | null;
  created_at: string;
}

export interface CommodityQuote {
  quote_id: string;
  source_obs_id: string;
  commodity_id: string;
  market: string;
  grade: string;
  quote_type: "SPOT" | "FUTURES_FRONT" | "INDEX" | "CONTRACT_REF" | string;
  price: string;
  currency: string;
  unit: string;
  normalized_price_gbp: string | null;
  canonical_unit: string | null;
  fx_quote_id: string | null;
  fx_rate_applied: string | null;
  conversion_method: string | null;
  effective_at: string;
  published_at: string;
  ingested_at: string;
  source_revision: number;
  source_id: string;
  evidence_origin: string;
  status: "VALID" | "QUARANTINED" | "STALE" | string;
  quarantine_reasons: string[];
  content_fingerprint: string;
  created_at: string;
}

export interface CommodityExposure {
  exposure_id: string;
  sku: string;
  commodity_id: string;
  exposure_basis: "QUANTITY_BOM" | "SPEND_SHARE" | string;
  material_qty_per_unit: string;
  measurement_unit: string;
  yield_factor: string;
  processing_loss_pct: string;
  exposure_fraction: string;
  supplier_pass_through: string;
  procurement_lag_days: number;
  hedged_fraction: string;
  fixed_price_fraction: string;
  contract_ref: string | null;
  valid_from: string;
  valid_to: string | null;
  evidence_origin: string;
  assumption_status: "PROVISIONAL" | "CALIBRATED" | "STAKEHOLDER_APPROVED" | string;
  created_at: string;
}

export interface CommodityForecast {
  run_id: string;
  commodity_id: string;
  model_id: string;
  algorithm_version: string;
  origin_date: string;
  horizon_days: number;
  sample_size: number;
  mae_backtest: string | null;
  wape_backtest: string | null;
  baseline_wape_backtest: string | null;
  fallback_used: boolean;
  warnings: string[];
  created_at: string;
  points?: unknown[];
}

export interface CommodityCostEstimate {
  estimate_id: string;
  sku: string;
  commodity_id: string;
  world_version: string;
  scenario_id: string;
  as_of_date: string;
  previous_unit_cost: string;
  projected_unit_cost: string;
  raw_material_saving_per_unit: string;
  effective_saving_per_unit: string;
  cost_change_pct: string | null;
  earliest_applicable_date: string;
  supplier_pass_through: string;
  cost_status: "ESTIMATE" | "INSUFFICIENT_EVIDENCE" | string;
  reason_codes: string[];
  evidence_fingerprint: string;
  created_at: string;
}

export interface CommodityAgentRun {
  run_id: string;
  agent_id: string;
  agent_version: string;
  world_version: string;
  scenario_id: string;
  business_date: string;
  status: string;
  recommendation_count: number;
  policy_version: string;
  created_at: string;
}

export interface CommodityAlternative {
  action_type: string;
  candidate_price: string | null;
  projected_unit_cost: string | null;
  unit_contribution: string | null;
  contribution_margin_pct: string | null;
  expected_demand_units: number | null;
  expected_revenue: string | null;
  expected_total_contribution: string | null;
  incremental_contribution_vs_projected_hold: string | null;
  breakeven_units_vs_projected_hold: number | null;
  admissible: boolean;
  reason_codes: string[];
}

export interface CommodityRecommendation {
  recommendation_id: string;
  agent_run_id: string;
  agent_id: string;
  agent_version: string;
  commodity_id: string;
  sku: string;
  world_version: string;
  scenario_id: string;
  business_date: string;
  knowledge_cutoff: string;
  source_quote_ids: string[];
  fx_quote_id: string | null;
  exposure_version: string;
  contract_version: string;
  policy_version: string;
  calculation_version: string;
  forecast_reference: string | null;
  current_unit_cost: string | null;
  estimated_future_unit_cost: string | null;
  potential_unit_saving: string | null;
  estimated_volume: number | null;
  estimated_total_saving: string | null;
  effective_date: string | null;
  estimated_margin_impact: string | null;
  uncertainty: string;
  recommended_action: string;
  alternative_actions: CommodityAlternative[];
  risk_classification: RiskClassification | string;
  status: AgentRecStatus | string;
  execution_status: "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED" | string;
  explanation: string;
  explanation_source: ExplanationSource;
  evidence_quality: "HIGH" | "MEDIUM" | "LOW" | "INSUFFICIENT" | string;
  reason_codes: string[];
  assumptions: string[];
  assumption_sensitive: boolean;
  escalation_required: boolean;
  requires_human_approval: boolean;
  estimation_flag: "ESTIMATE" | string;
  evidence_fingerprint: string;
  content_checksum: string;
  idempotency_key: string;
  expires_at: string;
  created_at: string;
}

export interface CommodityEvidence {
  recommendation_id: string;
  commodity_id: string;
  sku: string;
  source_quote_ids: string[];
  fx_quote_id: string | null;
  exposure_version: string;
  contract_version: string;
  policy_version: string;
  forecast_reference: string | null;
  evidence_fingerprint: string;
  content_checksum: string;
  assumptions: string[];
  data_classification: DataClassification;
}

export interface CommoditySensitivity {
  recommendation_id: string;
  assumption_sensitive: boolean;
  escalation_required: boolean;
  reason_codes: string[];
  assumptions: string[];
  data_classification: DataClassification;
}

export interface CommodityAlternativesResponse {
  recommendation_id: string;
  alternative_actions: CommodityAlternative[];
  data_classification: DataClassification;
}

// ---- Filter parameter types ----

export interface CommercialRecFilters extends PaginationFilter {
  status?: string;
  sku?: string;
  category?: string;
}

export interface CommodityQuoteFilters extends PaginationFilter {
  commodity_id?: string;
  status?: string;
}

export interface CommodityExposureFilters extends PaginationFilter {
  sku?: string;
  commodity_id?: string;
}

export interface CommodityForecastFilters extends PaginationFilter {
  commodity_id?: string;
}

export interface CommodityCostEstimateFilters extends PaginationFilter {
  sku?: string;
  commodity_id?: string;
}

export interface CommodityRecFilters extends PaginationFilter {
  status?: string;
  sku?: string;
  commodity_id?: string;
  evidence_quality?: string;
}

export interface InventoryRecFilters extends PaginationFilter {
  status?: string;
  sku?: string;
}

export interface InventoryRiskFilters extends PaginationFilter {
  sku?: string;
  location_id?: string;
  risk_classification?: string;
}

export interface ReplenishmentFilters extends PaginationFilter {
  sku?: string;
  location_id?: string;
}

export interface ForecastRunFilters extends PaginationFilter {
  world_version?: string;
}

export interface ForecastFilters extends PaginationFilter {
  sku?: string;
  store_id?: string;
  world_version?: string;
  origin_date?: string;
}

export type ApiErrorKind = "http" | "network" | "timeout" | "malformed";

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
    public reasonCodes: string[] = [],
    public requiresRegeneration = false,
    public validationErrors: ValidationErrorItem[] = [],
    public kind: ApiErrorKind = "http",
  ) {
    super(message);
  }
}

export const REASON_GUIDANCE: Record<string, string> = {
  STALE_COMPETITOR_OR_SALES_EVIDENCE: "Competitor or sales evidence changed — rerun the agent and review the updated proposal.",
  MISSING_LIVE_COMPETITOR_EVIDENCE: "Competitor price evidence is missing — wait for fresh data or reject this recommendation.",
  INCOMPLETE_LIVE_SALES_COVERAGE: "Sales history is incomplete — verify daily sales feeds before approving.",
  EVIDENCE_NO_LONGER_QUALIFIES: "This gap no longer meets policy thresholds — reject or rerun the agent.",
  COMPETITOR_WINNER_CHANGED: "A different competitor is now deeper — review the newer winning recommendation.",
  STALE_OWN_PRICE: "Our shelf price changed since this proposal — regenerate before deciding.",
  STALE_UNIT_COST: "Unit cost changed since this proposal — regenerate before deciding.",
  STALE_POLICY: "Pricing policy changed — regenerate under the active policy version.",
  STALE_MARKET_DATE: "Newer market data is available — review the latest date's recommendation.",
  INVALIDATED_BY_AGENT: "This recommendation was superseded or invalidated by a newer agent run.",
  REVISION_CONFLICT_OPEN: "A conflicting same-day revision exists — resolve or regenerate first.",
  MISSING_EVIDENCE_FINGERPRINT: "Legacy price change lacks a scoped evidence fingerprint — regenerate before approval.",
  MISSING_BUSINESS_CLOCK: "Business clock is unavailable; decisions are paused until price data loads.",
  RISK_ACK_REQUIRED: "Check the assumption acknowledgement box before approving.",
  CHECKSUM_REQUIRED: "Reload the recommendation so the review checksum binds to your decision.",
};

function buildQuery(params?: object): string {
  if (!params) return "";
  const qs = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) {
    if (v !== undefined && v !== null && v !== "") {
      qs.set(k, String(v));
    }
  }
  const encoded = qs.toString();
  return encoded ? `?${encoded}` : "";
}

function enc(id: string): string {
  return encodeURIComponent(id);
}

const HEX64_RE = /^[0-9a-f]{64}$/;

/** Validates and constructs the exact 3-key body for Inventory, Commercial & Commodity decisions. */
function buildAgentDecisionBody(payload: AgentDecisionPayload): {
  reason: string;
  shown_checksum: string;
  acknowledge_unvalidated_assumptions: boolean;
} {
  const reason = payload.reason.trim();
  if (reason.length < 3 || reason.length > 500) {
    throw new ApiError(422, "Reason must be between 3 and 500 characters.", ["REASON_LENGTH_INVALID"]);
  }
  if (!HEX64_RE.test(payload.shown_checksum)) {
    throw new ApiError(422, "Valid 64-character lowercase hex content_checksum is required.", ["CHECKSUM_REQUIRED"]);
  }
  return {
    reason,
    shown_checksum: payload.shown_checksum,
    acknowledge_unvalidated_assumptions: Boolean(payload.acknowledge_unvalidated_assumptions),
  };
}

interface CallOptions {
  /** Attach backend auth header (demo principal OR Bearer token, never both). */
  principal?: boolean;
}

export interface ApiAuthRuntime {
  mode: FrontendAuthMode;
  apiBaseUrl: string;
  getAccessToken?: (forceRefresh?: boolean) => Promise<string | null>;
  onAuthRequired?: () => void;
}

let apiAuthRuntime: ApiAuthRuntime = {
  mode: "demo",
  apiBaseUrl: "",
};

export function configureApiAuth(config: ApiAuthRuntime): void {
  apiAuthRuntime = { ...config };
}

export function resetApiAuth(): void {
  apiAuthRuntime = { mode: "demo", apiBaseUrl: "" };
}

export function getApiAuthMode(): FrontendAuthMode {
  return apiAuthRuntime.mode;
}

function parseErrorDetail(detail: unknown): {
  message: string;
  reasonCodes: string[];
  requiresRegeneration: boolean;
  validationErrors: ValidationErrorItem[];
} {
  if (typeof detail === "string") {
    return { message: detail, reasonCodes: [], requiresRegeneration: false, validationErrors: [] };
  }
  if (Array.isArray(detail)) {
    const items: ValidationErrorItem[] = detail
      .filter((it): it is Record<string, unknown> => Boolean(it) && typeof it === "object")
      .map((it) => ({
        loc: Array.isArray(it.loc) ? it.loc.filter((p): p is string | number => typeof p === "string" || typeof p === "number") : [],
        msg: typeof it.msg === "string" ? it.msg : JSON.stringify(it),
        type: typeof it.type === "string" ? it.type : "validation_error",
      }));
    const message = items.length > 0
      ? items.map((it) => (it.loc.length ? `${it.loc.join(".")}: ${it.msg}` : it.msg)).join("; ")
      : JSON.stringify(detail);
    return { message, reasonCodes: [], requiresRegeneration: false, validationErrors: items };
  }
  if (detail && typeof detail === "object") {
    const obj = detail as Record<string, unknown>;
    const message = typeof obj.message === "string" ? obj.message : JSON.stringify(detail);
    const reasonCodes = Array.isArray(obj.reason_codes) ? obj.reason_codes.map(String) : [];
    const requiresRegeneration = Boolean(obj.requires_regeneration);
    return { message, reasonCodes, requiresRegeneration, validationErrors: [] };
  }
  return { message: String(detail ?? ""), reasonCodes: [], requiresRegeneration: false, validationErrors: [] };
}

async function call<T>(
  path: string,
  init?: RequestInit,
  options?: CallOptions,
  hasRetriedAuth = false,
): Promise<T> {
  const targetUrl =
    apiAuthRuntime.apiBaseUrl && path.startsWith("/") && !path.startsWith("//")
      ? `${apiAuthRuntime.apiBaseUrl}${path}`
      : path;
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
  };
  const sameBackend = isSameBackendTarget(targetUrl, apiAuthRuntime.apiBaseUrl);

  if (options?.principal && sameBackend) {
    if (apiAuthRuntime.mode === "oidc") {
      // OIDC mode: NEVER attach X-UC4-Demo-Principal. Attach Bearer token ONLY.
      const token = await apiAuthRuntime.getAccessToken?.(hasRetriedAuth);
      if (token) {
        headers.Authorization = `Bearer ${token}`;
      }
    } else if (apiAuthRuntime.mode === "demo" && currentDemoPrincipal) {
      headers[DEMO_PRINCIPAL_HEADER] = currentDemoPrincipal;
    }
  }
  if (init?.headers) {
    Object.assign(headers, init.headers);
  }
  // Double-guard: guarantee demo header can never coexist with OIDC mode.
  if (apiAuthRuntime.mode === "oidc") {
    delete headers[DEMO_PRINCIPAL_HEADER];
  }

  const controller = !init?.signal ? new AbortController() : null;
  const timeoutId = controller ? setTimeout(() => controller.abort(), 15_000) : null;
  let res: Response;
  try {
    res = await fetch(targetUrl, {
      ...init,
      headers,
      signal: init?.signal ?? controller?.signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new ApiError(0, "Request timed out. The API did not respond in time.", [], false, [], "timeout");
    }
    throw new ApiError(0, "Cannot reach the API. Is it running on port 8000?", [], false, [], "network");
  } finally {
    if (timeoutId !== null) clearTimeout(timeoutId);
  }

  // OIDC HTTP 401: attempt AT MOST ONE silent token renewal & retry. Never logout on 403.
  if (
    res.status === 401 &&
    options?.principal &&
    apiAuthRuntime.mode === "oidc" &&
    !hasRetriedAuth &&
    apiAuthRuntime.getAccessToken
  ) {
    const renewed = await apiAuthRuntime.getAccessToken(true);
    if (renewed) {
      return call<T>(path, init, options, true);
    }
    apiAuthRuntime.onAuthRequired?.();
  }

  if (!res.ok) {
    if (res.status === 401 && options?.principal && apiAuthRuntime.mode === "oidc") {
      apiAuthRuntime.onAuthRequired?.();
    }
    let detail = res.statusText;
    let reasonCodes: string[] = [];
    let requiresRegeneration = false;
    let validationErrors: ValidationErrorItem[] = [];
    try {
      const body = await res.json();
      if (body && typeof body === "object" && "detail" in body) {
        const parsed = parseErrorDetail((body as { detail: unknown }).detail);
        if (parsed.message) detail = parsed.message;
        reasonCodes = parsed.reasonCodes;
        requiresRegeneration = parsed.requiresRegeneration;
        validationErrors = parsed.validationErrors;
      }
    } catch { /* not JSON */ }
    throw new ApiError(res.status, detail, reasonCodes, requiresRegeneration, validationErrors, "http");
  }
  if (res.status === 204 || res.status === 205) {
    return undefined as T;
  }
  try {
    return (await res.json()) as T;
  } catch {
    throw new ApiError(res.status, "Received an invalid response from the API.", [], false, [], "malformed");
  }
}

export type SubmissionType =
  | "COMPETITOR_PRICE_OBSERVATION"
  | "CUSTOMER_FEEDBACK"
  | "PROMOTION_PERFORMANCE"
  | "INVENTORY_ISSUE"
  | "COMMODITY_PRICE_CHANGE"
  | "SUPPLIER_CONCERN"
  | "PRICING_OPPORTUNITY"
  | "OTHER";

export type SubmissionPriority = "LOW" | "NORMAL" | "HIGH" | "URGENT";

export type SubmissionStatus =
  | "DRAFT"
  | "SUBMITTED"
  | "UNDER_REVIEW"
  | "INFORMATION_REQUESTED"
  | "ACCEPTED"
  | "DECLINED"
  | "CONVERTED_TO_RECOMMENDATION"
  | "CLOSED";

export interface SubmissionComment {
  comment_id: string;
  submission_id: string;
  author_id: string;
  author_role: string;
  comment_kind: string;
  body: string;
  created_at: string;
}

export interface SubmissionTransition {
  transition_id: string;
  submission_id: string;
  from_status: string | null;
  to_status: string;
  actor_id: string;
  actor_role: string;
  reason: string | null;
  created_at: string;
}

export interface EmployeeSubmission {
  submission_id: string;
  author_id: string;
  author_role: string;
  title: string;
  description: string;
  submission_type: SubmissionType;
  sku: string | null;
  category: string;
  store_id: string | null;
  priority: SubmissionPriority;
  reason_for_attention: string;
  evidence_refs: string[];
  status: SubmissionStatus;
  assigned_manager_id: string | null;
  expected_manager_id?: string | null;
  authorizing_director_id?: string | null;
  linked_recommendation_id: string | null;
  decision_reason: string | null;
  version: number;
  created_at: string;
  submitted_at: string | null;
  updated_at: string;
  comments?: SubmissionComment[];
  transitions?: SubmissionTransition[];
}

export interface TeamEscalation {
  escalation_id: string;
  recommendation_id: string;
  source_submission_id: string | null;
  submitting_manager_id: string;
  submitting_manager_role: string;
  category: string;
  shown_checksum: string;
  escalation_reason: string;
  status: "OPEN" | "APPROVED" | "REJECTED";
  resolved_by: string | null;
  resolved_role: string | null;
  resolution_reason: string | null;
  created_at: string;
  resolved_at: string | null;
  sku?: string;
  selected_action?: string;
  recommendation_status?: string;
  content_checksum?: string;
  escalation_required?: boolean;
  assumption_sensitive?: boolean;
  financial_status?: string;
  explanation?: string;
  source_submission?: Partial<EmployeeSubmission> | null;
}

export interface WorkflowNotification {
  notification_id: string;
  recipient_role: string | null;
  recipient_actor_id: string | null;
  category: string | null;
  event_type: string;
  target_type: string;
  target_id: string;
  title: string;
  detail: string;
  created_at: string;
  /** Effective read timestamp for the authenticated principal (direct read_at or per-user receipt). */
  read_at: string | null;
}

export const api = {
  // ---- Public bootstrap & health ----
  health: () => call<Health>("/api/health"),
  authConfig: () => call<BackendAuthBootstrap>("/api/auth/config"),
  // ---- Core & Competitive (9 endpoints) ----
  me: () => call<PrincipalInfo>("/api/me", undefined, { principal: true }),
  products: () => call<Product[]>("/api/products", undefined, { principal: true }),
  recommendations: (status?: Status) =>
    call<RecSummary[]>(`/api/recommendations${buildQuery({ status })}`, undefined, { principal: true }),
  recommendation: (id: string) =>
    call<RecDetail>(`/api/recommendations/${enc(id)}`, undefined, { principal: true }),
  conflicts: (status?: "OPEN" | "RESOLVED") =>
    call<RevisionConflict[]>(`/api/conflicts${buildQuery({ status })}`, undefined, { principal: true }),
  decide: (
    id: string,
    outcome: "approve" | "reject",
    reason: string,
    shownChecksum: string,
    acknowledgeUnvalidatedAssumptions = false,
  ) =>
    call<CompetitiveDecisionReceipt>(
      `/api/recommendations/${enc(id)}/${outcome}`,
      {
        method: "POST",
        body: JSON.stringify({
          reason,
          shown_checksum: shownChecksum,
          acknowledge_unvalidated_assumptions: acknowledgeUnvalidatedAssumptions,
        }),
      },
      { principal: true },
    ),
  audit: (limit = 200, subject?: string) =>
    call<{ chain: { valid: boolean; rows: number; broken_at_seq: number | null }; items: AuditItem[] }>(
      `/api/audit${buildQuery({ limit, subject })}`,
      undefined,
      { principal: true },
    ),

  // ---- Commercial Decision Agent (10 endpoints) ----
  commercial: {
    summary: () =>
      call<CommercialSummary>("/api/commercial/summary", undefined, { principal: true }),
    agentRuns: (filters?: PaginationFilter) =>
      call<PaginatedResponse<CommercialAgentRun>>(
        `/api/commercial/agent-runs${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    recommendations: (filters?: CommercialRecFilters) =>
      call<PaginatedResponse<CommercialRecommendation>>(
        `/api/commercial/recommendations${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    recommendation: (id: string) =>
      call<CommercialRecommendation & { data_classification: DataClassification }>(
        `/api/commercial/recommendations/${enc(id)}`,
        undefined,
        { principal: true },
      ),
    alternatives: (id: string) =>
      call<CommercialAlternativesResponse>(
        `/api/commercial/recommendations/${enc(id)}/alternatives`,
        undefined,
        { principal: true },
      ),
    evidence: (id: string) =>
      call<CommercialEvidence>(
        `/api/commercial/recommendations/${enc(id)}/evidence`,
        undefined,
        { principal: true },
      ),
    sensitivity: (id: string) =>
      call<CommercialSensitivity>(
        `/api/commercial/recommendations/${enc(id)}/sensitivity`,
        undefined,
        { principal: true },
      ),
    escalations: (filters?: PaginationFilter) =>
      call<PaginatedResponse<CommercialRecommendation>>(
        `/api/commercial/escalations${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    /** Sends `detail.content_checksum` in `shown_checksum`. Never auto-retries on 409. */
    decide: (id: string, action: "approve" | "reject", payload: AgentDecisionPayload) =>
      call<CommercialDecisionReceipt>(
        `/api/commercial/recommendations/${enc(id)}/${action}`,
        {
          method: "POST",
          body: JSON.stringify(buildAgentDecisionBody(payload)),
        },
        { principal: true },
      ),
    escalate: (id: string, payload: { shown_checksum: string; reason: string; source_submission_id?: string | null }) =>
      call<TeamEscalation>(
        `/api/commercial/recommendations/${enc(id)}/escalate`,
        { method: "POST", body: JSON.stringify(payload) },
        { principal: true },
      ),
  },

  // ---- Phase 7B-3 Employee Submissions, Review Queue & Team Review ----
  submissions: {
    createDraft: (payload: {
      title: string;
      description: string;
      submission_type: SubmissionType;
      category: string;
      sku?: string | null;
      store_id?: string | null;
      priority?: SubmissionPriority;
      reason_for_attention?: string;
      evidence_refs?: string[];
    }) =>
      call<EmployeeSubmission>(
        "/api/submissions/drafts",
        { method: "POST", body: JSON.stringify(payload) },
        { principal: true },
      ),
    updateDraft: (id: string, payload: Record<string, unknown>) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}`,
        { method: "PATCH", body: JSON.stringify(payload) },
        { principal: true },
      ),
    deleteDraft: (id: string) =>
      call<void>(`/api/submissions/${enc(id)}`, { method: "DELETE" }, { principal: true }),
    submit: (id: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/submit`,
        { method: "POST", body: JSON.stringify(expected_version ? { expected_version } : {}) },
        { principal: true },
      ),
    mine: (filters?: { status?: string; limit?: number; offset?: number }) =>
      call<{ items: EmployeeSubmission[]; limit: number; offset: number; total: number }>(
        `/api/submissions/mine${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    listTeam: (filters?: { status?: string; category?: string; limit?: number; offset?: number }) =>
      call<{ items: EmployeeSubmission[]; limit: number; offset: number; total: number }>(
        `/api/submissions${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    get: (id: string) =>
      call<EmployeeSubmission>(`/api/submissions/${enc(id)}`, undefined, { principal: true }),
    respond: (id: string, reason: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/respond`,
        { method: "POST", body: JSON.stringify({ reason, expected_version }) },
        { principal: true },
      ),
    review: (id: string, reason?: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/review`,
        { method: "POST", body: JSON.stringify({ reason, expected_version }) },
        { principal: true },
      ),
    requestInfo: (id: string, reason: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/request-info`,
        { method: "POST", body: JSON.stringify({ reason, expected_version }) },
        { principal: true },
      ),
    accept: (id: string, reason?: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/accept`,
        { method: "POST", body: JSON.stringify({ reason, expected_version }) },
        { principal: true },
      ),
    decline: (id: string, reason: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/decline`,
        { method: "POST", body: JSON.stringify({ reason, expected_version }) },
        { principal: true },
      ),
    convert: (id: string, reason?: string, expected_version?: number) =>
      call<EmployeeSubmission>(
        `/api/submissions/${enc(id)}/convert`,
        { method: "POST", body: JSON.stringify({ reason, expected_version }) },
        { principal: true },
      ),
  },

  teamReview: {
    list: (filters?: { status?: string; limit?: number; offset?: number }) =>
      call<{ items: TeamEscalation[]; limit: number; offset: number; total: number }>(
        `/api/team-review${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    get: (id: string) =>
      call<TeamEscalation>(`/api/team-review/${enc(id)}`, undefined, { principal: true }),
    decide: (
      id: string,
      outcome: "approve" | "reject",
      payload: { shown_checksum: string; reason: string; acknowledge_unvalidated_assumptions?: boolean },
    ) =>
      call<CommercialDecisionReceipt & { escalation_id: string; escalation_status: string }>(
        `/api/team-review/${enc(id)}/${outcome}`,
        { method: "POST", body: JSON.stringify(payload) },
        { principal: true },
      ),
  },

  workflowNotifications: (limit = 50) =>
    call<{ items: WorkflowNotification[]; limit: number; unread_count?: number; total?: number }>(
      `/api/workflow-notifications${buildQuery({ limit })}`,
      undefined,
      { principal: true },
    ),

  markWorkflowNotificationRead: (notificationId: string) =>
    call<WorkflowNotification>(
      `/api/workflow-notifications/${enc(notificationId)}/read`,
      { method: "POST" },
      { principal: true },
    ),

  // ---- Commodity Intelligence Agent (15 endpoints) ----
  commodity: {
    summary: () =>
      call<CommoditySummary>("/api/commodity/summary", undefined, { principal: true }),
    instruments: (filters?: PaginationFilter) =>
      call<PaginatedResponse<CommodityInstrument>>(
        `/api/commodity/instruments${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    quotes: (filters?: CommodityQuoteFilters) =>
      call<PaginatedResponse<CommodityQuote>>(
        `/api/commodity/quotes${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    exposures: (filters?: CommodityExposureFilters) =>
      call<PaginatedResponse<CommodityExposure>>(
        `/api/commodity/exposures${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    forecasts: (filters?: CommodityForecastFilters) =>
      call<PaginatedResponse<CommodityForecast>>(
        `/api/commodity/forecasts${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    costEstimates: (filters?: CommodityCostEstimateFilters) =>
      call<PaginatedResponse<CommodityCostEstimate>>(
        `/api/commodity/cost-estimates${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    agentRuns: (filters?: PaginationFilter) =>
      call<PaginatedResponse<CommodityAgentRun>>(
        `/api/commodity/agent-runs${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    recommendations: (filters?: CommodityRecFilters) =>
      call<PaginatedResponse<CommodityRecommendation>>(
        `/api/commodity/recommendations${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    recommendation: (id: string) =>
      call<CommodityRecommendation & { data_classification: DataClassification }>(
        `/api/commodity/recommendations/${enc(id)}`,
        undefined,
        { principal: true },
      ),
    evidence: (id: string) =>
      call<CommodityEvidence>(
        `/api/commodity/recommendations/${enc(id)}/evidence`,
        undefined,
        { principal: true },
      ),
    sensitivity: (id: string) =>
      call<CommoditySensitivity>(
        `/api/commodity/recommendations/${enc(id)}/sensitivity`,
        undefined,
        { principal: true },
      ),
    alternatives: (id: string) =>
      call<CommodityAlternativesResponse>(
        `/api/commodity/recommendations/${enc(id)}/alternatives`,
        undefined,
        { principal: true },
      ),
    escalations: (filters?: PaginationFilter) =>
      call<PaginatedResponse<CommodityRecommendation>>(
        `/api/commodity/escalations${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    /** Sends `detail.content_checksum` in `shown_checksum`. Never auto-retries on 409. */
    decide: (id: string, action: "approve" | "reject", payload: AgentDecisionPayload) =>
      call<CommodityDecisionReceipt>(
        `/api/commodity/recommendations/${enc(id)}/${action}`,
        {
          method: "POST",
          body: JSON.stringify(buildAgentDecisionBody(payload)),
        },
        { principal: true },
      ),
  },

  // ---- Inventory Allocation Agent (6 endpoints) + Risk/Replenishment reads (4 endpoints) ----
  inventory: {
    summary: () =>
      call<InventorySummary>("/api/inventory/summary", undefined, { principal: true }),
    agentRuns: (filters?: PaginationFilter) =>
      call<PaginatedResponse<InventoryAgentRun>>(
        `/api/inventory/agent-runs${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    recommendations: (filters?: InventoryRecFilters) =>
      call<PaginatedResponse<InventoryRecommendation>>(
        `/api/inventory/recommendations${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    recommendation: (id: string) =>
      call<InventoryRecommendation & { data_classification: DataClassification }>(
        `/api/inventory/recommendations/${enc(id)}`,
        undefined,
        { principal: true },
      ),
    /** Sends `detail.content_checksum` in `shown_checksum`. Never auto-retries on 409. */
    decide: (id: string, action: "approve" | "reject", payload: AgentDecisionPayload) =>
      call<InventoryDecisionReceipt>(
        `/api/inventory/recommendations/${enc(id)}/${action}`,
        {
          method: "POST",
          body: JSON.stringify(buildAgentDecisionBody(payload)),
        },
        { principal: true },
      ),
    risks: (filters?: InventoryRiskFilters) =>
      call<PaginatedResponse<InventoryRisk>>(
        `/api/inventory-risks${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    risk: (id: string) =>
      call<InventoryRisk & { data_classification: DataClassification }>(
        `/api/inventory-risks/${enc(id)}`,
        undefined,
        { principal: true },
      ),
    replenishmentEstimates: (filters?: ReplenishmentFilters) =>
      call<PaginatedResponse<ReplenishmentEstimate>>(
        `/api/replenishment-estimates${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    replenishmentEstimate: (id: string) =>
      call<ReplenishmentEstimate & { data_classification: DataClassification }>(
        `/api/replenishment-estimates/${enc(id)}`,
        undefined,
        { principal: true },
      ),
  },

  // ---- Demand & Forecasting (6 endpoints; remaining 4 risk/replenishment exposed under api.inventory) ----
  forecasting: {
    runs: (filters?: ForecastRunFilters) =>
      call<PaginatedResponse<ForecastRun>>(
        `/api/forecast-runs${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    run: (id: string) =>
      call<ForecastRun & { data_classification: DataClassification }>(
        `/api/forecast-runs/${enc(id)}`,
        undefined,
        { principal: true },
      ),
    forecasts: (filters?: ForecastFilters) =>
      call<PaginatedResponse<Forecast>>(
        `/api/forecasts${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    forecast: (id: string) =>
      call<Forecast & { data_classification: DataClassification }>(
        `/api/forecasts/${enc(id)}`,
        undefined,
        { principal: true },
      ),
    models: (filters?: { limit?: number }) =>
      call<LimitListResponse<ForecastModel>>(
        `/api/forecast-models${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
    performance: (filters?: { limit?: number }) =>
      call<LimitListResponse<ForecastPerformance>>(
        `/api/forecast-performance${buildQuery(filters)}`,
        undefined,
        { principal: true },
      ),
  },
};
