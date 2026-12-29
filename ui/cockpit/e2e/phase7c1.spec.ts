import { expect, test } from "@playwright/test";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  ME_DIRECTOR,
  ME_EMPLOYEE,
  ME_PRICING_MANAGER,
  ME_VIEWER,
  installMockApi,
} from "./fixtures";

const SNK_004_ID = "7b8468ab-c52f-45bd-894d-045f41535338";
const MGR_REC_ID = "7b8468ab-c52f-45bd-894d-045f41530001";
const LEGACY_REC_ID = "7b8468ab-c52f-45bd-894d-045f41530002";
const ESC_ID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";
const HEX64 = "9".repeat(64);

function makeRec(overrides: Record<string, unknown> = {}) {
  return {
    recommendation_id: SNK_004_ID,
    run_id: "f43f2377-3109-48d0-ab8b-5a570eee96b3",
    agent_id: "commercial_decision_agent",
    agent_version: "comm-agent@1.0.0",
    world_version: "w1-44d77103e6",
    scenario_id: "r6-accept-faa4a44b",
    sku: "SNK-004",
    category: "snacks",
    location_scope: "NATIONAL",
    origin_date: "2026-11-29",
    selected_action: "HOLD_CURRENT_PRICE",
    alternatives: [
      {
        action_type: "HOLD_CURRENT_PRICE",
        price: "0.99",
        unit_cost: "0.7000",
        expected_demand_units: 378,
        available_inventory_units: 295,
        expected_fulfilled_units: 295,
        expected_lost_units: 83,
        expected_revenue: "292.05",
        expected_product_contribution: "85.55",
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
      },
    ],
    revenue_impact_vs_hold: "0.00",
    gross_margin_impact_vs_hold: "0.00",
    net_contribution_low: "0.00",
    net_contribution_high: "0.00",
    stock_feasible: false,
    financial_status: "FINANCIALLY_BENEFICIAL",
    risk_classification: "HIGH",
    assumption_sensitive: false,
    escalation_required: true,
    status: "PENDING",
    execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
    explanation: "Hold current price while resolving stock shortage.",
    explanation_source: "template",
    competitive_ref_id: null,
    inventory_ref_id: null,
    commodity_ref_id: null,
    policy_version: "uc4-policy-1.0",
    calculation_version: "comm-calc@1.0.0",
    evidence_fingerprint: HEX64,
    content_checksum: HEX64,
    requires_human_approval: true,
    estimation_flag: "ESTIMATE",
    reason_codes: ["INVENTORY_SHORTAGE", "NO_FULLY_FEASIBLE_ADMISSIBLE_ACTION_ESCALATED"],
    assumptions: [],
    evidence_snapshot: { snapshot_schema_version: "2.0", agent_contributions: [] },
    provenance_schema_version: "2.0",
    agent_contributions: [],
    idempotency_key: "idem-snk-004",
    expires_at: "2027-01-01T20:30:54Z",
    created_at: "2026-11-29T09:00:00Z",
    data_classification: "ESTIMATE",
    ...overrides,
  };
}

const OPEN_ESC = {
  escalation_id: ESC_ID,
  recommendation_id: SNK_004_ID,
  source_submission_id: null,
  submitting_manager_id: "simulated:demo.pricing.manager",
  submitting_manager_role: "pricing_manager",
  category: "snacks",
  shown_checksum: HEX64,
  escalation_reason: "High inventory shortage requires Category Director sign-off.",
  status: "OPEN",
  resolved_by: null,
  resolved_role: null,
  resolution_reason: null,
  created_at: "2026-11-29T10:15:00Z",
  resolved_at: null,
  sku: "SNK-004",
  selected_action: "HOLD_CURRENT_PRICE",
  recommendation_status: "PENDING",
  content_checksum: HEX64,
  escalation_required: true,
  assumption_sensitive: false,
  financial_status: "FINANCIALLY_BENEFICIAL",
  explanation: "Hold current price while resolving stock shortage.",
  source_submission: null,
};

const SCREENSHOT_DIR = path.join(os.tmpdir(), "dynamic-pricing-phase7c3-preview");

test.describe("Phase 7C-3: Canonical Team Review exclusivity & legacy escalation reconciliation", () => {
  test("Verifies all states and roles at 1440x900 with screenshots", async ({ page }) => {
    fs.mkdirSync(SCREENSHOT_DIR, { recursive: true });
    await page.setViewportSize({ width: 1440, height: 900 });

    const recOpen = makeRec({
      team_escalation_state: "OPEN_TEAM_REVIEW",
      open_team_escalation: {
        escalation_id: ESC_ID,
        status: "OPEN",
        submitting_manager_id: OPEN_ESC.submitting_manager_id,
        escalation_reason: OPEN_ESC.escalation_reason,
        created_at: OPEN_ESC.created_at,
      },
    });
    const recMgr = makeRec({
      recommendation_id: MGR_REC_ID,
      sku: "OIL-MGR",
      category: "cooking_oils",
      escalation_required: false,
      stock_feasible: true,
      team_escalation_state: "NONE",
      open_team_escalation: null,
    });
    const recLegacy = makeRec({
      recommendation_id: LEGACY_REC_ID,
      sku: "SNK-LEG",
      escalation_required: true,
      team_escalation_state: "LEGACY_ESCALATION_REQUIRES_RECONCILIATION",
      open_team_escalation: null,
    });

    const recsById = new Map<string, Record<string, unknown>>([
      [SNK_004_ID, recOpen],
      [MGR_REC_ID, recMgr],
      [LEGACY_REC_ID, recLegacy],
    ]);

    let activeMe: Record<string, unknown> = { ...ME_PRICING_MANAGER };

    await installMockApi(page, {
      meHandler: async (route) => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(activeMe) });
      },
      commercialSummary: {
        by_status: { PENDING: 3, APPROVED: 1, REJECTED: 1 },
        by_action: { HOLD_CURRENT_PRICE: 5 },
        total_recommendations: 5,
        pending_escalations: 1,
        awaiting_director: 1,
        awaiting_manager: 1,
        legacy_escalations_needing_reconciliation: 1,
        team_review_schema_available: true,
        execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
        data_classification: "ESTIMATE",
      },
      commercialRecs: [recOpen, recMgr, recLegacy] as never,
    });

    await page.route("**/api/team-review**", async (route) => {
      const p = new URL(route.request().url()).pathname;
      if (p === "/api/team-review") {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [OPEN_ESC], count: 1 }) });
        return;
      }
      if (p === `/api/team-review/${ESC_ID}`) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(OPEN_ESC) });
        return;
      }
      await route.fallback();
    });

    for (const [id, rec] of recsById.entries()) {
      await page.route(`**/api/commercial/recommendations/${id}`, async (route) => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(rec) });
      });
      await page.route(`**/api/commercial/recommendations/${id}/alternatives`, async (route) => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ recommendation_id: id, alternatives: rec.alternatives, data_classification: "ESTIMATE" }) });
      });
      await page.route(`**/api/commercial/recommendations/${id}/evidence`, async (route) => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ recommendation_id: id, world_version: "w1", scenario_id: "r6", origin_date: "2026-11-29", policy_version: "1.0", calculation_version: "1.0", evidence_fingerprint: HEX64, content_checksum: HEX64, assumptions: [], evidence_snapshot: {}, provenance_schema_version: "2.0", agent_contributions: [], data_classification: "ESTIMATE" }) });
      });
      await page.route(`**/api/commercial/recommendations/${id}/sensitivity`, async (route) => {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ recommendation_id: id, assumption_sensitive: false, financial_status: "FINANCIALLY_BENEFICIAL", net_contribution_low: "0.00", net_contribution_high: "0.00", assumptions: [], data_classification: "ESTIMATE" }) });
      });
    }

    // 1. Pricing Manager viewing un-escalated recommendation
    await page.goto(`/#/decisions/${MGR_REC_ID}`);
    await expect(page.getByText("Pending Manager Decision").first()).toBeVisible();
    await expect(page.getByLabel("Decision reason")).toBeVisible();
    await expect(page.getByRole("button", { name: "Send for team review" })).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "01-manager-unescalated.png"), fullPage: true });

    // 2. Pricing Manager viewing actually escalated recommendation
    await page.goto(`/#/decisions/${SNK_004_ID}`);
    await expect(page.getByText("Awaiting Category Director Review").first()).toBeVisible();
    await expect(page.getByLabel("Decision reason")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Approve suggestion" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Send for team review" })).toHaveCount(0);
    await expect(page.getByRole("link", { name: /Track Team Review/ })).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "02-manager-escalated.png"), fullPage: true });

    // 3. Category Director Decisions overview (distinct KPIs)
    activeMe = { ...ME_DIRECTOR };
    await page.goto("/#/decisions");
    await page.reload();
    await expect(page.getByText("Awaiting Pricing Manager")).toBeVisible();
    await expect(page.getByText("Awaiting Category Director").first()).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "03-director-overview.png"), fullPage: true });

    // 4. Category Director viewing escalated recommendation on Decisions (exclusive Team Review!)
    await page.goto(`/#/decisions/${SNK_004_ID}`);
    await expect(page.getByText("Awaiting Category Director Review").first()).toBeVisible();
    await expect(page.getByLabel("Decision reason")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Approve suggestion" })).toHaveCount(0);
    await expect(page.getByRole("link", { name: /Open Team Review/ })).toBeVisible();

    // 5. Category Director opening Team Review workspace (authoritative decision form!)
    await page.goto("/#/team-review");
    await page.getByRole("button", { name: /SNK-004/ }).click();
    await expect(page.getByText("High inventory shortage requires Category Director sign-off.")).toBeVisible();
    await expect(page.getByRole("button", { name: "Approve Escalated Recommendation" })).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "04-director-team-review.png"), fullPage: true });

    // 6. Legacy escalation awaiting reconciliation
    await page.goto(`/#/decisions/${LEGACY_REC_ID}`);
    await expect(page.getByText(/Legacy escalation — requires reconciliation/).first()).toBeVisible();
    await expect(page.getByText(/LEGACY_ESCALATION_REQUIRES_RECONCILIATION/).first()).toBeVisible();
    await expect(page.getByLabel("Decision reason")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Send for team review" })).toHaveCount(0);
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "05-legacy-reconciliation.png"), fullPage: true });

    // 7. Viewer read-only
    activeMe = { ...ME_VIEWER };
    await page.goto(`/#/decisions/${SNK_004_ID}`);
    await page.reload();
    await expect(page.getByText(/Viewer accounts are strictly read-only/)).toBeVisible();
    await expect(page.getByLabel("Decision reason")).toHaveCount(0);
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "06-viewer-readonly.png"), fullPage: true });

    // 8. Employee observation link
    activeMe = { ...ME_EMPLOYEE };
    await page.goto(`/#/decisions/${SNK_004_ID}`);
    await page.reload();
    await expect(page.getByRole("link", { name: /Submit observation in My Submissions/ })).toBeVisible();
    await page.screenshot({ path: path.join(SCREENSHOT_DIR, "07-employee-view.png"), fullPage: true });
  });
});
