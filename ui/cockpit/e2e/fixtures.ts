import type { Page, Route } from "@playwright/test";

export const REC_V2_PENDING_ESC_ID = "11111111-1111-4111-8111-111111111111";
export const REC_V2_PENDING_OK_ID = "22222222-2222-4222-8222-222222222222";
export const REC_V2_APPROVED_ID = "33333333-3333-4333-8333-333333333333";
export const REC_V2_PAGE2_A_ID = "44444444-4444-4444-8444-444444444444";
export const REC_V2_PAGE2_B_ID = "55555555-5555-4555-8555-555555555555";
export const REC_V2_PAGE2_C_ID = "66666666-6666-4666-8666-666666666666";
export const REC_V2_OFFPAGE_SKU_ID = "77777777-7777-4777-8777-777777777777";
export const REC_V1_LEGACY_ID = "88888888-8888-4888-8888-888888888888";

const HEX64_A = "a".repeat(64);
const HEX64_B = "b".repeat(64);
const HEX64_C = "c".repeat(64);

export const ME_EMPLOYEE = {
  actor_id: "simulated:demo.employee",
  role: "employee_contributor",
  allowed_categories: ["cooking_oils", "snacks"],
  simulated: true,
  auth_mode: "demo",
  available_demo_principals: [
    "demo.category.director",
    "demo.employee",
    "demo.oils.manager",
    "demo.pricing.manager",
    "demo.viewer",
  ],
  permissions: [
    "respond_info_request",
    "save_draft",
    "submit_observation",
    "view_data",
    "view_own_submissions",
    "write_notes",
  ],
};

export const ME_PRICING_MANAGER = {
  actor_id: "simulated:demo.pricing.manager",
  role: "pricing_manager",
  allowed_categories: null,
  simulated: true,
  permissions: [
    "accept_submission",
    "approve_recommendation",
    "convert_submission",
    "decline_submission",
    "escalate_recommendation",
    "reject_recommendation",
    "request_info",
    "respond_info_request",
    "save_draft",
    "submit_observation",
    "view_data",
    "view_own_submissions",
    "view_team_submissions",
    "write_notes",
  ],
};

export const ME_DIRECTOR = {
  actor_id: "simulated:demo.category.director",
  role: "category_director",
  allowed_categories: null,
  simulated: true,
  permissions: [
    "accept_submission",
    "approve_recommendation",
    "convert_submission",
    "decline_submission",
    "escalate_recommendation",
    "reject_recommendation",
    "request_info",
    "respond_info_request",
    "review_escalated",
    "save_draft",
    "submit_observation",
    "view_data",
    "view_own_submissions",
    "view_team_submissions",
    "write_notes",
  ],
};

export const ME_OILS_MANAGER = {
  actor_id: "simulated:demo.oils.manager",
  role: "pricing_manager",
  allowed_categories: ["cooking_oils"],
  simulated: true,
  permissions: ME_PRICING_MANAGER.permissions,
};

export const ME_VIEWER = {
  actor_id: "simulated:demo.viewer",
  role: "viewer",
  allowed_categories: null,
  simulated: true,
  permissions: ["view_data"],
};

export const ME_MALFORMED = {
  actor_id: "simulated:demo.pricing.manager",
  // Missing required `role` field -> must fail closed
  allowed_categories: null,
  simulated: true,
};

export const HEALTH_FIXTURE = {
  status: "ok",
  database: "fixture",
  latest_data_date: "2026-11-29",
  pending_recommendations: 1,
};

function makeAlternative(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    action_type: "HOLD_CURRENT_PRICE",
    price: "1.99",
    unit_cost: "1.2000",
    expected_demand_units: 210,
    available_inventory_units: 180,
    expected_fulfilled_units: 180,
    expected_lost_units: 30,
    expected_revenue: "358.20",
    expected_product_contribution: "142.20",
    incremental_contribution_vs_hold: "0.00",
    incremental_halo_margin: "0.00",
    transfer_cost_low: "0.00",
    transfer_cost_high: "0.00",
    incremental_handling_cost: "0.00",
    incremental_holding_cost: "0.00",
    donor_opportunity_cost: "0.00",
    net_incremental_impact_low: "0.00",
    net_incremental_impact_high: "0.00",
    stock_feasible: false,
    admissible: true,
    financial_status: "FINANCIALLY_BENEFICIAL",
    reason_codes: ["INVENTORY_SHORTAGE"],
    ...overrides,
  };
}

function makeV2Contributions(opts?: {
  commoditySecondary?: boolean;
  missingInventory?: boolean;
}) {
  return [
    {
      agent: "competitive",
      source_record_id: "comp-rec-1001",
      source_table: "recs.recommendation",
      source_status: "PENDING",
      source_checksum_or_fingerprint: HEX64_A,
      source_observed_at: "2026-11-29",
      secondary_source_record: null,
      link_status: "LINKED",
      source_availability: "AVAILABLE",
      consumption_status: "CONSUMED",
      influence_status: "INFLUENTIAL",
      influence_scope: ["EVALUATED_ALTERNATIVES"],
      findings: {
        competitor_id: "comp_alpha",
        current_price: "1.99",
        competitor_price: "1.85",
        gap_pct: "7.57",
        persistent_days: 5,
      },
      evidence_refs: [{ kind: "price_gap", ref: "obs-comp-1001", note: "Fixture price check" }],
      rationale: "Competitor undercut observed for 5 consecutive days.",
      consumed_fields: ["competitor_price", "match_price"],
      decision_usage: {
        evaluated_alternatives: ["HOLD_CURRENT_PRICE", "MATCH_COMPETITOR"],
        selected_action: "HOLD_CURRENT_PRICE",
        selected_from_agent_option: false,
        summary: "Supplied competitor match price for alternative evaluation.",
      },
      missing_fields: [],
    },
    opts?.missingInventory
      ? {
          agent: "inventory",
          source_record_id: null,
          source_table: "inventory.recommendation",
          source_status: null,
          source_checksum_or_fingerprint: null,
          source_observed_at: null,
          secondary_source_record: null,
          link_status: "NOT_LINKED",
          source_availability: "NOT_APPLICABLE",
          consumption_status: "NOT_CONSUMED",
          influence_status: "NOT_ASSESSED",
          influence_scope: [],
          findings: {},
          evidence_refs: [],
          rationale: null,
          consumed_fields: [],
          decision_usage: {
            summary: "No inventory recommendation linked for this SKU.",
          },
          missing_fields: ["inventory_ref_id"],
        }
      : {
          agent: "inventory",
          source_record_id: "inv-rec-2001",
          source_table: "inventory.recommendation",
          source_status: "PENDING",
          source_checksum_or_fingerprint: HEX64_B,
          source_observed_at: "2026-11-29",
          secondary_source_record: null,
          link_status: "LINKED",
          source_availability: "AVAILABLE",
          consumption_status: "CONSUMED",
          influence_status: "INFLUENTIAL",
          influence_scope: ["CONSTRAINTS"],
          findings: {
            action_type: "TRANSFER",
            available_inventory: 180,
            transfer_qty: 20,
            residual_shortage_qty: 30,
            risk_classification: "HIGH",
          },
          evidence_refs: [{ kind: "inventory_snapshot", ref: "inv-snap-2001", note: "Warehouse ATP" }],
          rationale: "Transfer of 20 units narrows shortage at ST-M01.",
          consumed_fields: ["available_inventory", "transfer_cost_low", "transfer_cost_high"],
          decision_usage: {
            stock_feasible: false,
            fulfillment_delta_units: 20,
            summary: "Constrained stock feasibility and transfer cost bounds.",
          },
          missing_fields: [],
        },
    {
      agent: "commodity",
      source_record_id: "cmd-est-3001",
      source_table: "commodity.cost_estimate",
      source_status: "ESTIMATE",
      source_checksum_or_fingerprint: HEX64_C,
      source_observed_at: "2026-11-29",
      secondary_source_record: opts?.commoditySecondary
        ? {
            source_record_id: "cmd-rec-9001",
            source_table: "commodity.recommendation",
            source_status: "PENDING",
            source_availability: "AVAILABLE",
            source_checksum_or_fingerprint: HEX64_C,
            source_observed_at: "2026-11-29",
            commodity_id: "SUNFLOWER_OIL",
            recommended_action: "MONITOR_COST_PRESSURE",
            risk_classification: "MODERATE",
            evidence_quality: "MEDIUM",
            source_quote_ids: ["quote-501"],
            rationale: "Spot index increased 3.2% vs baseline.",
            consumption_status: "NOT_CONSUMED",
            note: "Linked separately from cost estimate.",
          }
        : null,
      link_status: "LINKED",
      source_availability: "AVAILABLE",
      consumption_status: "CONSUMED",
      influence_status: "NO_MEASURABLE_DELTA",
      influence_scope: ["NONE"],
      findings: {
        commodity_id: "SUNFLOWER_OIL",
        baseline_unit_cost: "1.2000",
        projected_unit_cost: "1.2000",
      },
      evidence_refs: [{ kind: "cost_estimate", ref: "cmd-est-3001", note: "Unit cost projection" }],
      rationale: "Projected cost matches baseline; zero margin delta.",
      consumed_fields: ["projected_unit_cost"],
      decision_usage: {
        unit_cost_delta: "0.0000",
        summary: "Consumed projected unit cost with no measurable delta vs baseline.",
      },
      missing_fields: opts?.commoditySecondary ? [] : ["commodity_recommendation_id"],
    },
  ];
}

function makeCommercialRec(overrides: Partial<Record<string, unknown>> & { recommendation_id: string; sku: string }) {
  const isV1 = overrides.provenance_schema_version === "1.0";
  const contributions = isV1
    ? [
        {
          agent: "competitive",
          source_record_id: "comp-v1-001",
          source_table: "recs.recommendation",
          source_status: null,
          source_checksum_or_fingerprint: null,
          source_observed_at: null,
          secondary_source_record: null,
          link_status: "LINKED",
          source_availability: "NOT_SNAPSHOTTED",
          consumption_status: "CONSUMED",
          influence_status: "INFLUENTIAL",
          influence_scope: ["EVALUATED_ALTERNATIVES"],
          findings: {},
          evidence_refs: [],
          rationale: null,
          consumed_fields: ["match_price"],
          decision_usage: {
            summary: "Historical v1 record: upstream metadata was not snapshotted.",
          },
          missing_fields: ["source_checksum_or_fingerprint", "source_observed_at"],
        },
        {
          agent: "inventory",
          source_record_id: "inv-v1-001",
          source_table: "inventory.recommendation",
          source_status: null,
          source_checksum_or_fingerprint: null,
          source_observed_at: null,
          secondary_source_record: null,
          link_status: "LINKED",
          source_availability: "NOT_SNAPSHOTTED",
          consumption_status: "NOT_CONSUMED",
          influence_status: "INDETERMINATE",
          influence_scope: [],
          findings: {},
          evidence_refs: [],
          rationale: null,
          consumed_fields: [],
          decision_usage: {
            summary: "Historical v1 record: upstream metadata was not snapshotted.",
          },
          missing_fields: ["source_checksum_or_fingerprint"],
        },
        {
          agent: "commodity",
          source_record_id: "cmd-v1-001",
          source_table: "commodity.cost_estimate",
          source_status: null,
          source_checksum_or_fingerprint: null,
          source_observed_at: null,
          secondary_source_record: null,
          link_status: "LINKED",
          source_availability: "NOT_SNAPSHOTTED",
          consumption_status: "CONSUMED",
          influence_status: "NO_MEASURABLE_DELTA",
          influence_scope: ["NONE"],
          findings: {},
          evidence_refs: [],
          rationale: null,
          consumed_fields: ["projected_unit_cost"],
          decision_usage: {
            summary: "Historical v1 record: upstream metadata was not snapshotted.",
          },
          missing_fields: ["source_observed_at"],
        },
      ]
    : makeV2Contributions({
        commoditySecondary: overrides.recommendation_id === REC_V2_PENDING_ESC_ID,
        missingInventory: overrides.recommendation_id === REC_V2_PENDING_OK_ID,
      });

  return {
    run_id: "run-fixture-001",
    agent_id: "commercial_decision_agent",
    agent_version: "comm-agent@1.0.0",
    world_version: "w1-fixture",
    scenario_id: "e2e-fixture",
    category: "cooking_oils",
    location_scope: "NATIONAL",
    origin_date: "2026-11-29",
    selected_action: "HOLD_CURRENT_PRICE",
    alternatives: [
      makeAlternative(),
      makeAlternative({
        action_type: "MATCH_COMPETITOR",
        price: "1.85",
        expected_revenue: "333.00",
        expected_product_contribution: "117.00",
        incremental_contribution_vs_hold: "-25.20",
        net_incremental_impact_low: "-25.20",
        net_incremental_impact_high: "-25.20",
        financial_status: "FINANCIALLY_UNFAVORABLE",
        reason_codes: ["INVENTORY_SHORTAGE", "NEGATIVE_NET_CONTRIBUTION"],
      }),
    ],
    revenue_impact_vs_hold: "0.00",
    gross_margin_impact_vs_hold: "0.00",
    net_contribution_low: "0.00",
    net_contribution_high: "0.00",
    stock_feasible: false,
    financial_status: "FINANCIALLY_BENEFICIAL",
    risk_classification: "MODERATE",
    assumption_sensitive: false,
    escalation_required: false,
    status: "PENDING",
    execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
    explanation: "Holding current price preserves margin under constrained stock.",
    explanation_source: "template",
    competitive_ref_id: "comp-rec-1001",
    inventory_ref_id: overrides.recommendation_id === REC_V2_PENDING_OK_ID ? null : "inv-rec-2001",
    commodity_ref_id: "cmd-est-3001",
    policy_version: "uc4-policy-1.0",
    calculation_version: "comm-calc@1.0.0",
    evidence_fingerprint: HEX64_A,
    content_checksum: HEX64_B,
    requires_human_approval: true,
    estimation_flag: "ESTIMATE",
    reason_codes: ["INVENTORY_SHORTAGE"],
    assumptions: ["Constant demand across price options (no elasticity estimate)."],
    evidence_snapshot: {
      snapshot_schema_version: isV1 ? "1.0" : "2.0",
      available_inventory: 180,
      projected_unit_cost: "1.2000",
      commodity_id: "SUNFLOWER_OIL",
      agent_contributions: contributions,
      forecast_coverage_by_store: {
        "ST-M01": { source: "PERSISTED_FORECAST", covered_days: 7, missing_days: 0, duplicate_target_dates: false },
      },
      match_location_demand: { "ST-M01": 210 },
      reconciliation: {
        HOLD_CURRENT_PRICE: {
          total_fulfilled: 180,
          total_lost: 30,
          in_transit_qty: 20,
          total_physical_before_sales: 200,
          post_transfer_stock: { "ST-M01": 180 },
        },
      },
    },
    provenance_schema_version: isV1 ? "1.0" : "2.0",
    agent_contributions: contributions,
    idempotency_key: `idem-${overrides.recommendation_id}`,
    expires_at: "2026-12-06T23:59:59Z",
    created_at: "2026-11-29T09:00:00Z",
    data_classification: "ESTIMATE",
    ...overrides,
  };
}

export const COMMERCIAL_RECS = [
  makeCommercialRec({
    recommendation_id: REC_V2_PENDING_ESC_ID,
    sku: "OIL-001",
    escalation_required: true,
    team_escalation_state: "OPEN_TEAM_REVIEW",
    open_team_escalation: {
      escalation_id: "esc-fixture-oil-001",
      status: "OPEN",
      submitting_manager_id: "simulated:demo.pricing.manager",
      escalation_reason: "Fixture escalation awaiting Category Director review.",
      created_at: "2026-11-29T09:15:00Z",
    },
    status: "PENDING",
    explanation: "Escalated commercial hold recommendation linked to Sunflower Oil cost estimate and separate commodity recommendation.",
  }),
  makeCommercialRec({
    recommendation_id: REC_V2_PENDING_OK_ID,
    sku: "OIL-002",
    escalation_required: false,
    assumption_sensitive: true,
    status: "PENDING",
    explanation: "Pending non-escalated recommendation requiring assumption risk acknowledgement before approval.",
  }),
  makeCommercialRec({
    recommendation_id: REC_V2_APPROVED_ID,
    sku: "OIL-003",
    status: "APPROVED",
    escalation_required: true,
    explanation: "Already approved terminal commercial recommendation.",
  }),
  makeCommercialRec({
    recommendation_id: REC_V2_PAGE2_A_ID,
    sku: "SNK-010",
    category: "snacks",
    status: "PENDING",
    explanation: "Pending snacks recommendation for To-do navigation and pagination tests.",
  }),
  makeCommercialRec({
    recommendation_id: REC_V2_PAGE2_B_ID,
    sku: "SNK-011",
    category: "snacks",
    status: "REJECTED",
    explanation: "Rejected terminal recommendation.",
  }),
  makeCommercialRec({
    recommendation_id: REC_V2_PAGE2_C_ID,
    sku: "BEV-020",
    category: "beverages",
    status: "SUPERSEDED",
    explanation: "Superseded recommendation on page 2.",
  }),
  makeCommercialRec({
    recommendation_id: REC_V2_OFFPAGE_SKU_ID,
    sku: "SKU-OFFPAGE",
    category: "beverages",
    status: "SUPERSEDED",
    explanation: "Record located strictly on page 2 when page size is 5.",
  }),
];

export const COMMERCIAL_REC_V1 = makeCommercialRec({
  recommendation_id: REC_V1_LEGACY_ID,
  sku: "OIL-V1",
  status: "PENDING",
  provenance_schema_version: "1.0",
  explanation: "Historical v1 commercial recommendation without snapshotted upstream metadata.",
});

export function commercialRecById(id: string) {
  if (id === REC_V1_LEGACY_ID) return COMMERCIAL_REC_V1;
  return COMMERCIAL_RECS.find((r) => r.recommendation_id === id) ?? null;
}

export const COMMERCIAL_SUMMARY_FIXTURE = {
  by_status: { PENDING: 3, APPROVED: 1, REJECTED: 1, SUPERSEDED: 2 },
  by_action: { HOLD_CURRENT_PRICE: 7 },
  pending_escalations: 1,
  execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
  data_classification: "ESTIMATE",
};

export const COMMERCIAL_SUMMARY_ZERO = {
  by_status: { PENDING: 0, APPROVED: 1 },
  by_action: { HOLD_CURRENT_PRICE: 1 },
  pending_escalations: 0,
  execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
  data_classification: "ESTIMATE",
};

export const COMMODITY_SUMMARY_FIXTURE = {
  by_status: { PENDING: 1 },
  by_action: { MONITOR_COST_PRESSURE: 1 },
  pending_escalations: 1,
  instrument_count: 1,
  quarantined_quotes: 0,
  execution_status: "DISABLED_NO_PROCUREMENT_OR_PRICE_EXECUTED",
  data_classification: "ESTIMATE",
};

export const INVENTORY_SUMMARY_FIXTURE = {
  by_status: { PENDING: 1 },
  by_action_type: { TRANSFER: 1 },
  active_committed_units: 0,
  execution_status: "DISABLED_NO_STOCK_MOVED",
  data_classification: "ESTIMATE",
};

export const COMMODITY_PENDING_FIXTURE = {
  items: [
    {
      recommendation_id: "cmd-rec-9001",
      sku: "OIL-001",
      commodity_id: "SUNFLOWER_OIL",
      recommended_action: "MONITOR_COST_PRESSURE",
      evidence_quality: "MEDIUM",
      business_date: "2026-11-29",
      status: "PENDING",
      escalation_required: true,
      created_at: "2026-11-29T08:00:00Z",
    },
  ],
  limit: 100,
  offset: 0,
  data_classification: "ESTIMATE",
};

export const INVENTORY_PENDING_FIXTURE = {
  items: [
    {
      recommendation_id: "inv-rec-2001",
      sku: "OIL-001",
      action_type: "TRANSFER",
      proposed_qty: 20,
      source_location_id: "WH-01",
      destination_location_id: "ST-M01",
      origin_date: "2026-11-29",
      status: "PENDING",
      risk_classification: "HIGH",
      created_at: "2026-11-29T08:30:00Z",
    },
  ],
  limit: 100,
  offset: 0,
  data_classification: "ESTIMATE",
};

export const COMPETITIVE_PENDING_FIXTURE = [
  {
    id: "comp-rec-1001",
    agent: "competitive",
    action_type: "PRICE_GAP",
    scope_key: "OIL-001:comp_alpha",
    scope: {
      sku: "OIL-001",
      name: "Sunflower Oil 1L",
      category: "cooking_oils",
      competitor_id: "comp_alpha",
      is_kvi: true,
    },
    status: "PENDING",
    confidence: "0.85",
    narrative_source: "template",
    as_of_date: "2026-11-29",
    created_at: "2026-11-29T07:00:00Z",
    expires_at: "2026-12-06T23:59:59Z",
    recommended_option: "MATCH",
    current_price: "1.99",
    new_price: "1.85",
    competitor_price: "1.85",
    gap_pct: "7.57",
    persistent_days: 5,
    margin_p10: null,
    margin_p50: "117.00",
    margin_p90: null,
    margin_kind: "ESTIMATE",
  },
];

export const AUDIT_FIXTURE = {
  chain: { valid: true, rows: 3, broken_at_seq: null },
  items: [
    {
      seq: 3,
      ts: "2026-11-29T10:00:00Z",
      actor: "simulated:demo.category.director",
      action: "COMMERCIAL_RECOMMENDATION_APPROVED",
      subject: `commercial_recommendation:${REC_V2_APPROVED_ID}`,
      payload: { sku: "OIL-003", reason: "Approved in fixture" },
      prev_hash: "2".repeat(64),
      hash: "3".repeat(64),
    },
    {
      seq: 2,
      ts: "2026-11-29T09:00:00Z",
      actor: "commercial_decision_agent",
      action: "COMMERCIAL_RECOMMENDATION_CREATED",
      subject: `commercial_recommendation:${REC_V2_PENDING_ESC_ID}`,
      payload: { sku: "OIL-001" },
      prev_hash: "1".repeat(64),
      hash: "2".repeat(64),
    },
    {
      seq: 1,
      ts: "2026-11-28T15:30:00Z",
      actor: "competitive_agent",
      action: "RECOMMENDATION_CREATED",
      subject: "recommendation:comp-rec-1001",
      payload: { sku: "OIL-001" },
      prev_hash: "0".repeat(64),
      hash: "1".repeat(64),
    },
  ],
};

export interface MockApiOptions {
  me?: unknown;
  meStatus?: number;
  meDelayMs?: number;
  meHandler?: (route: Route) => Promise<void>;
  commercialSummary?: unknown;
  commercialSummaryStatus?: number;
  commercialSummaryAbort?: boolean;
  commercialSummaryHandler?: (route: Route, callCount: number) => Promise<void>;
  commercialRecs?: typeof COMMERCIAL_RECS;
  commercialEscalations?: typeof COMMERCIAL_RECS;
  commodityEscalations?: Record<string, unknown>[];
  conflicts?: Record<string, unknown>[];
  inventoryRisks?: Record<string, unknown>[];
  inventoryRisksStatus?: number;
  replenishmentEstimates?: Record<string, unknown>[];
  replenishmentStatus?: number;
  forecastRuns?: Record<string, unknown>[];
  forecastRunsStatus?: number;
  forecasts?: unknown;
  forecastsStatus?: number;
  forecastPerformance?: Record<string, unknown>[];
  products?: Record<string, unknown>[];
  audit?: typeof AUDIT_FIXTURE;
  overrideTodoPending?: Array<Record<string, unknown>>;
  authConfig?: unknown;
  authConfigStatus?: number;
}

export interface RecordedRequest {
  method: string;
  pathname: string;
  search: string;
}

export async function installMockApi(page: Page, options: MockApiOptions = {}) {
  const requests: RecordedRequest[] = [];
  const mutations: RecordedRequest[] = [];
  let summaryCalls = 0;

  const fulfillJson = (route: Route, body: unknown, status = 200) =>
    route.fulfill({
      status,
      contentType: "application/json",
      body: JSON.stringify(body),
    });

  await page.route("**/api/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const entry: RecordedRequest = {
      method: req.method(),
      pathname: url.pathname,
      search: url.search,
    };
    requests.push(entry);
    if (["POST", "PUT", "PATCH", "DELETE"].includes(req.method().toUpperCase())) {
      mutations.push(entry);
      await fulfillJson(route, { detail: "Mutations are strictly blocked in E2E tests." }, 405);
      return;
    }

    const p = url.pathname;

    if (p === "/api/health") {
      await fulfillJson(route, HEALTH_FIXTURE);
      return;
    }

    if (p === "/api/auth/config") {
      if (options.authConfigStatus && options.authConfigStatus >= 400) {
        await fulfillJson(route, { detail: "Auth config unavailable" }, options.authConfigStatus);
        return;
      }
      await fulfillJson(
        route,
        options.authConfig ?? {
          auth_mode: "demo",
          available_demo_principals: [
            "demo.category.director",
            "demo.employee",
            "demo.oils.manager",
            "demo.pricing.manager",
            "demo.viewer",
          ],
        },
      );
      return;
    }

    if (p === "/api/me") {
      if (options.meHandler) {
        await options.meHandler(route);
        return;
      }
      if (options.meDelayMs) {
        await new Promise((r) => setTimeout(r, options.meDelayMs));
      }
      if (options.meStatus && options.meStatus >= 400) {
        await fulfillJson(route, { detail: "Unauthorized fixture" }, options.meStatus);
        return;
      }
      await fulfillJson(route, options.me ?? ME_PRICING_MANAGER);
      return;
    }

    if (p === "/api/commercial/summary") {
      summaryCalls += 1;
      if (options.commercialSummaryHandler) {
        await options.commercialSummaryHandler(route, summaryCalls);
        return;
      }
      if (options.commercialSummaryAbort) {
        await route.abort("failed");
        return;
      }
      if (options.commercialSummaryStatus && options.commercialSummaryStatus >= 400) {
        await fulfillJson(route, { detail: "Summary service failure" }, options.commercialSummaryStatus);
        return;
      }
      await fulfillJson(route, options.commercialSummary ?? COMMERCIAL_SUMMARY_FIXTURE);
      return;
    }

    if (p === "/api/commercial/recommendations") {
      const source = options.overrideTodoPending ?? options.commercialRecs ?? COMMERCIAL_RECS;
      const status = url.searchParams.get("status");
      const sku = url.searchParams.get("sku");
      const limit = Number(url.searchParams.get("limit") ?? "100");
      const offset = Number(url.searchParams.get("offset") ?? "0");
      let filtered = source as Record<string, unknown>[];
      if (status) filtered = filtered.filter((r) => r.status === status);
      if (sku) filtered = filtered.filter((r) => r.sku === sku);
      const paged = filtered.slice(offset, offset + limit);
      await fulfillJson(route, {
        items: paged,
        limit,
        offset,
        data_classification: "ESTIMATE",
      });
      return;
    }

    const detailMatch = p.match(/^\/api\/commercial\/recommendations\/([^/]+)$/);
    if (detailMatch) {
      const rec = commercialRecById(decodeURIComponent(detailMatch[1]));
      if (!rec) {
        await fulfillJson(route, { detail: "Recommendation not found" }, 404);
        return;
      }
      await fulfillJson(route, rec);
      return;
    }

    const altMatch = p.match(/^\/api\/commercial\/recommendations\/([^/]+)\/alternatives$/);
    if (altMatch) {
      const rec = commercialRecById(decodeURIComponent(altMatch[1]));
      await fulfillJson(route, {
        recommendation_id: altMatch[1],
        alternatives: rec?.alternatives ?? [],
        data_classification: "ESTIMATE",
      });
      return;
    }

    const evMatch = p.match(/^\/api\/commercial\/recommendations\/([^/]+)\/evidence$/);
    if (evMatch) {
      const rec = commercialRecById(decodeURIComponent(evMatch[1]));
      await fulfillJson(route, {
        recommendation_id: evMatch[1],
        world_version: rec?.world_version ?? "w1-fixture",
        scenario_id: rec?.scenario_id ?? "e2e-fixture",
        origin_date: rec?.origin_date ?? "2026-11-29",
        competitive_ref_id: rec?.competitive_ref_id ?? null,
        inventory_ref_id: rec?.inventory_ref_id ?? null,
        commodity_ref_id: rec?.commodity_ref_id ?? null,
        policy_version: rec?.policy_version ?? "uc4-policy-1.0",
        calculation_version: rec?.calculation_version ?? "comm-calc@1.0.0",
        evidence_fingerprint: rec?.evidence_fingerprint ?? HEX64_A,
        content_checksum: rec?.content_checksum ?? HEX64_B,
        assumptions: rec?.assumptions ?? [],
        evidence_snapshot: rec?.evidence_snapshot ?? {},
        provenance_schema_version: rec?.provenance_schema_version ?? "2.0",
        agent_contributions: rec?.agent_contributions ?? [],
        data_classification: "ESTIMATE",
      });
      return;
    }

    const sensMatch = p.match(/^\/api\/commercial\/recommendations\/([^/]+)\/sensitivity$/);
    if (sensMatch) {
      const rec = commercialRecById(decodeURIComponent(sensMatch[1]));
      await fulfillJson(route, {
        recommendation_id: sensMatch[1],
        assumption_sensitive: rec?.assumption_sensitive ?? false,
        financial_status: rec?.financial_status ?? "FINANCIALLY_BENEFICIAL",
        net_contribution_low: rec?.net_contribution_low ?? null,
        net_contribution_high: rec?.net_contribution_high ?? null,
        assumptions: rec?.assumptions ?? [],
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/commercial/escalations") {
      await fulfillJson(route, {
        items: options.commercialEscalations ?? [
          COMMERCIAL_RECS[0], // PENDING escalated -> active
          COMMERCIAL_RECS[2], // APPROVED escalated -> MUST be filtered out as inactive
        ],
        limit: 100,
        offset: 0,
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/commodity/summary") {
      await fulfillJson(route, COMMODITY_SUMMARY_FIXTURE);
      return;
    }
    if (p === "/api/commodity/recommendations") {
      await fulfillJson(route, COMMODITY_PENDING_FIXTURE);
      return;
    }
    if (p === "/api/commodity/escalations") {
      await fulfillJson(route, {
        items: options.commodityEscalations ?? COMMODITY_PENDING_FIXTURE.items,
        limit: 100,
        offset: 0,
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/inventory/summary") {
      await fulfillJson(route, INVENTORY_SUMMARY_FIXTURE);
      return;
    }
    if (p === "/api/inventory/recommendations") {
      await fulfillJson(route, INVENTORY_PENDING_FIXTURE);
      return;
    }
    if (p === "/api/inventory-risks") {
      if (options.inventoryRisksStatus && options.inventoryRisksStatus >= 400) {
        await fulfillJson(route, { detail: "Inventory risks unavailable" }, options.inventoryRisksStatus);
        return;
      }
      let items = (options.inventoryRisks ?? []) as Record<string, unknown>[];
      const sku = url.searchParams.get("sku");
      const loc = url.searchParams.get("location_id");
      const rc = url.searchParams.get("risk_classification");
      if (sku) items = items.filter((r) => r.sku === sku);
      if (loc) items = items.filter((r) => r.location_id === loc);
      if (rc) items = items.filter((r) => r.risk_classification === rc);
      await fulfillJson(route, {
        items,
        limit: Number(url.searchParams.get("limit") ?? "100"),
        offset: Number(url.searchParams.get("offset") ?? "0"),
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/replenishment-estimates") {
      if (options.replenishmentStatus && options.replenishmentStatus >= 400) {
        await fulfillJson(route, { detail: "Replenishment unavailable" }, options.replenishmentStatus);
        return;
      }
      let items = (options.replenishmentEstimates ?? []) as Record<string, unknown>[];
      const sku = url.searchParams.get("sku");
      const loc = url.searchParams.get("location_id");
      if (sku) items = items.filter((r) => r.sku === sku);
      if (loc) items = items.filter((r) => r.location_id === loc);
      await fulfillJson(route, {
        items,
        limit: Number(url.searchParams.get("limit") ?? "100"),
        offset: Number(url.searchParams.get("offset") ?? "0"),
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/products") {
      await fulfillJson(route, options.products ?? []);
      return;
    }

    if (p === "/api/forecast-runs") {
      if (options.forecastRunsStatus && options.forecastRunsStatus >= 400) {
        await fulfillJson(route, { detail: "Forecast runs unavailable" }, options.forecastRunsStatus);
        return;
      }
      await fulfillJson(route, {
        items: options.forecastRuns ?? [],
        limit: Number(url.searchParams.get("limit") ?? "50"),
        offset: Number(url.searchParams.get("offset") ?? "0"),
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/forecasts") {
      if (options.forecastsStatus && options.forecastsStatus >= 400) {
        await fulfillJson(route, { detail: "Forecasts unavailable" }, options.forecastsStatus);
        return;
      }
      if (options.forecasts !== undefined && !Array.isArray(options.forecasts)) {
        await fulfillJson(route, options.forecasts);
        return;
      }
      let items = (Array.isArray(options.forecasts) ? options.forecasts : []) as Record<string, unknown>[];
      const sku = url.searchParams.get("sku");
      const storeId = url.searchParams.get("store_id");
      if (sku) items = items.filter((r) => r.sku === sku);
      if (storeId) items = items.filter((r) => r.store_id === storeId);
      await fulfillJson(route, {
        items,
        limit: Number(url.searchParams.get("limit") ?? "100"),
        offset: Number(url.searchParams.get("offset") ?? "0"),
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/forecast-performance") {
      await fulfillJson(route, {
        items: options.forecastPerformance ?? [],
        limit: Number(url.searchParams.get("limit") ?? "50"),
        data_classification: "ESTIMATE",
      });
      return;
    }

    if (p === "/api/conflicts") {
      await fulfillJson(route, options.conflicts ?? []);
      return;
    }

    if (p === "/api/recommendations") {
      await fulfillJson(route, COMPETITIVE_PENDING_FIXTURE);
      return;
    }

    if (p === "/api/audit") {
      await fulfillJson(route, options.audit ?? AUDIT_FIXTURE);
      return;
    }

    if (p === "/api/submissions/mine" || p === "/api/submissions") {
      await fulfillJson(route, { items: [], count: 0 });
      return;
    }

    if (p === "/api/team-review") {
      await fulfillJson(route, { items: [], count: 0 });
      return;
    }

    if (p === "/api/workflow-notifications") {
      await fulfillJson(route, { items: [], count: 0 });
      return;
    }

    await fulfillJson(route, { detail: `Unmocked E2E endpoint: ${p}` }, 501);
  });

  return {
    requests,
    mutations,
    getSummaryCalls: () => summaryCalls,
  };
}
