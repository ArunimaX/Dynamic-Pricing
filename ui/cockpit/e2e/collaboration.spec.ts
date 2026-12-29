import { expect, test, type Page, type Route } from "@playwright/test";
import {
  ME_DIRECTOR,
  ME_EMPLOYEE,
  ME_PRICING_MANAGER,
  ME_VIEWER,
  REC_V2_PENDING_OK_ID,
  installMockApi,
} from "./fixtures";

const CHECKSUM = "b".repeat(64);
const SUB_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const ESC_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

function makeSubmission(overrides: Record<string, unknown> = {}) {
  return {
    submission_id: SUB_ID,
    author_id: "simulated:demo.employee",
    author_role: "employee_contributor",
    title: "Local rival undercut on Sunflower Oil 1L",
    description: "Observed competitor selling Sunflower Oil 1L at 1.85 versus our 1.99 shelf price.",
    submission_type: "COMPETITOR_PRICE_OBSERVATION",
    sku: "OIL-001",
    category: "cooking_oils",
    store_id: "ST-M01",
    priority: "HIGH",
    reason_for_attention: "Five consecutive days below our price point",
    evidence_refs: ["shelf-photo-01"],
    status: "DRAFT",
    assigned_manager_id: null,
    linked_recommendation_id: null,
    decision_reason: null,
    version: 1,
    created_at: "2026-11-29T08:00:00Z",
    submitted_at: null,
    updated_at: "2026-11-29T08:00:00Z",
    comments: [],
    transitions: [],
    ...overrides,
  };
}

function makeEscalation(overrides: Record<string, unknown> = {}) {
  return {
    escalation_id: ESC_ID,
    recommendation_id: REC_V2_PENDING_OK_ID,
    source_submission_id: SUB_ID,
    submitting_manager_id: "simulated:demo.pricing.manager",
    submitting_manager_role: "pricing_manager",
    category: "cooking_oils",
    shown_checksum: CHECKSUM,
    escalation_reason: "Margin floor sensitive to spot oil cost change; requesting director sign-off.",
    status: "OPEN",
    resolved_by: null,
    resolved_role: null,
    resolution_reason: null,
    created_at: "2026-11-29T11:00:00Z",
    resolved_at: null,
    sku: "OIL-002",
    selected_action: "HOLD_CURRENT_PRICE",
    recommendation_status: "PENDING",
    content_checksum: CHECKSUM,
    escalation_required: true,
    assumption_sensitive: true,
    financial_status: "FINANCIALLY_BENEFICIAL",
    explanation: "Pending hold recommendation escalated for director review.",
    source_submission: {
      submission_id: SUB_ID,
      title: "Local rival undercut on Sunflower Oil 1L",
      author_id: "simulated:demo.employee",
      status: "CONVERTED_TO_RECOMMENDATION",
    },
    ...overrides,
  };
}

async function fulfillJson(route: Route, body: unknown, status = 200) {
  await route.fulfill({
    status,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

async function installCollabRoutes(
  page: Page,
  state: {
    me: Record<string, unknown>;
    submissions: Record<string, unknown>[];
    escalations: Record<string, unknown>[];
  },
) {
  await installMockApi(page, { me: state.me });

  // Override collaboration endpoints on top of installMockApi (Playwright runs newest handler first).
  await page.route("**/api/submissions/**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const p = url.pathname;
    const method = req.method().toUpperCase();

    if (p === "/api/submissions/mine" && method === "GET") {
      await fulfillJson(route, { items: state.submissions, count: state.submissions.length });
      return;
    }
    if (p === "/api/submissions/drafts" && method === "POST") {
      const payload = req.postDataJSON() as Record<string, unknown>;
      const created = makeSubmission({
        ...payload,
        submission_id: SUB_ID,
        status: "DRAFT",
        version: 1,
      });
      state.submissions.unshift(created);
      await fulfillJson(route, created, 201);
      return;
    }
    if (p === `/api/submissions/${SUB_ID}` && method === "GET") {
      await fulfillJson(route, state.submissions[0] ?? makeSubmission());
      return;
    }
    if (p === `/api/submissions/${SUB_ID}/submit` && method === "POST") {
      state.submissions[0] = { ...state.submissions[0], status: "SUBMITTED", version: 2 };
      await fulfillJson(route, state.submissions[0]);
      return;
    }
    if (p === `/api/submissions/${SUB_ID}/review` && method === "POST") {
      state.submissions[0] = { ...state.submissions[0], status: "UNDER_REVIEW", version: 3 };
      await fulfillJson(route, state.submissions[0]);
      return;
    }
    if (p === `/api/submissions/${SUB_ID}/accept` && method === "POST") {
      state.submissions[0] = { ...state.submissions[0], status: "ACCEPTED", version: 4 };
      await fulfillJson(route, state.submissions[0]);
      return;
    }
    if (p === `/api/submissions/${SUB_ID}/convert` && method === "POST") {
      state.submissions[0] = {
        ...state.submissions[0],
        status: "CONVERTED_TO_RECOMMENDATION",
        linked_recommendation_id: REC_V2_PENDING_OK_ID,
        version: 5,
      };
      await fulfillJson(route, {
        submission: state.submissions[0],
        recommendation_id: REC_V2_PENDING_OK_ID,
      });
      return;
    }
    await route.fallback();
  });

  await page.route("**/api/submissions", async (route) => {
    if (route.request().method().toUpperCase() === "GET") {
      await fulfillJson(route, { items: state.submissions, count: state.submissions.length });
      return;
    }
    await route.fallback();
  });

  await page.route(`**/api/commercial/recommendations/${REC_V2_PENDING_OK_ID}/escalate`, async (route) => {
    const esc = makeEscalation();
    state.escalations.unshift(esc);
    await fulfillJson(route, esc, 201);
  });

  await page.route("**/api/team-review**", async (route) => {
    const req = route.request();
    const url = new URL(req.url());
    const p = url.pathname;
    const method = req.method().toUpperCase();

    if (p === "/api/team-review" && method === "GET") {
      await fulfillJson(route, { items: state.escalations, count: state.escalations.length });
      return;
    }
    if (p === `/api/team-review/${ESC_ID}` && method === "GET") {
      await fulfillJson(route, state.escalations[0] ?? makeEscalation());
      return;
    }
    if (p === `/api/team-review/${ESC_ID}/approve` && method === "POST") {
      const payload = req.postDataJSON() as Record<string, unknown>;
      state.escalations[0] = {
        ...state.escalations[0],
        status: "APPROVED",
        resolution_reason: payload.reason,
        resolved_by: "simulated:demo.category.director",
        resolved_role: "category_director",
      };
      await fulfillJson(route, state.escalations[0]);
      return;
    }
    await route.fallback();
  });
}

test.describe("Phase 7B-3 role-based collaboration workflows", () => {
  test("Scenario A: Employee sees My Submissions nav, not Review Queue or Team Review, and submits draft", async ({
    page,
  }) => {
    const state = {
      me: { ...ME_EMPLOYEE },
      submissions: [makeSubmission()],
      escalations: [],
    };
    await installCollabRoutes(page, state);
    await page.goto("/#/submissions");

    const nav = page.getByLabel("Workspace navigation");
    await expect(nav.getByRole("link", { name: "My Submissions" })).toBeVisible();
    await expect(nav.getByRole("link", { name: "Review Queue" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: "Team Review" })).toHaveCount(0);

    await expect(page.getByText("Local rival undercut on Sunflower Oil 1L")).toBeVisible();
  });

  test("Scenario B: Pricing Manager sees Review Queue & Team Review and can open Escalate control", async ({
    page,
  }) => {
    const state = {
      me: {
        ...ME_PRICING_MANAGER,
        auth_mode: "demo",
        available_demo_principals: [
          "demo.category.director",
          "demo.employee",
          "demo.oils.manager",
          "demo.pricing.manager",
          "demo.viewer",
        ],
      },
      submissions: [makeSubmission({ status: "SUBMITTED" })],
      escalations: [],
    };
    await installCollabRoutes(page, state);
    await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);

    const nav = page.getByLabel("Workspace navigation");
    await expect(nav.getByRole("link", { name: "Review Queue" })).toBeVisible();
    await expect(nav.getByRole("link", { name: "Team Review" })).toBeVisible();

    const escalateBtn = page.getByRole("button", { name: "Send for team review" });
    await expect(escalateBtn).toBeVisible();
    await escalateBtn.click();
    await page
      .getByPlaceholder("Explain why this recommendation needs Category Director review…")
      .fill("Spot oil volatility warrants director confirmation.");
    await page.getByRole("button", { name: "Confirm escalation" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Escalated for team review/ })).toBeVisible();
  });

  test("Scenario C: Category Director reviews escalated recommendation in Team Review", async ({
    page,
  }) => {
    const state = {
      me: { ...ME_DIRECTOR },
      submissions: [makeSubmission({ status: "CONVERTED_TO_RECOMMENDATION" })],
      escalations: [makeEscalation()],
    };
    await installCollabRoutes(page, state);
    await page.goto("/#/team-review");

    const nav = page.getByLabel("Workspace navigation");
    await expect(nav.getByRole("link", { name: "Team Review" })).toBeVisible();
    await page.getByRole("button", { name: /OIL-002/ }).click();
    await expect(page.getByText("Margin floor sensitive to spot oil cost change")).toBeVisible();
    await expect(page.getByText("Local rival undercut on Sunflower Oil 1L")).toBeVisible();
  });

  test("Scenario D: Viewer is strictly read-only and sees no collaboration workflow nav links", async ({
    page,
  }) => {
    const state = {
      me: { ...ME_VIEWER },
      submissions: [],
      escalations: [],
    };
    await installCollabRoutes(page, state);
    await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);

    const nav = page.getByLabel("Workspace navigation");
    await expect(nav.getByRole("link", { name: "My Submissions" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: "Review Queue" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: "Team Review" })).toHaveCount(0);

    await expect(page.getByRole("button", { name: "Approve suggestion" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Reject" })).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Send for team review" })).toHaveCount(0);
  });
});
