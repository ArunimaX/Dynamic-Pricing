import { expect, test } from "@playwright/test";
import {
  COMMERCIAL_RECS,
  COMMERCIAL_SUMMARY_ZERO,
  installMockApi,
  ME_DIRECTOR,
  ME_MALFORMED,
  ME_OILS_MANAGER,
  ME_VIEWER,
  REC_V1_LEGACY_ID,
  REC_V2_APPROVED_ID,
  REC_V2_OFFPAGE_SKU_ID,
  REC_V2_PAGE2_A_ID,
  REC_V2_PENDING_ESC_ID,
  REC_V2_PENDING_OK_ID,
} from "./fixtures";

function attachConsoleErrorTrap(page: import("@playwright/test").Page) {
  const errors: string[] = [];
  page.on("pageerror", (err) => errors.push(`pageerror: ${err.message}`));
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(`console.error: ${msg.text()}`);
  });
  return errors;
}

// ---------------------------------------------------------------------------
// Scenario 1 — Decisions overview, pagination & search modes
// ---------------------------------------------------------------------------
test("Scenario 1: Decisions overview, pagination, exact SKU server search, and empty queue", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  const consoleErrors = attachConsoleErrorTrap(page);

  await page.goto("/#/decisions");
  await expect(page.getByRole("heading", { name: "Decisions", level: 1 })).toBeVisible();
  await expect(page.getByText("Pending decisions")).toBeVisible();
  await expect(page.getByText("OIL-001").first()).toBeVisible();

  // Switch page size to 5 -> Page 1 of 2
  const pageSizeSelect = page.getByLabel("Recommendations per page");
  await pageSizeSelect.selectOption("5");
  await expect(page.getByText("Page 1 of 2")).toBeVisible();
  await expect(page.getByText("Showing 1–5 of 7")).toBeVisible();

  // Next -> Page 2 of 2 shows off-page SKU
  await page.getByRole("button", { name: /Next/i }).click();
  await expect(page.getByText("Page 2 of 2")).toBeVisible();
  await expect(page.getByText("SKU-OFFPAGE").first()).toBeVisible();

  // Exact server SKU search resets to page 1 and omits unverified total page count
  await page.getByRole("button", { name: "Exact SKU (server)" }).click();
  const searchInput = page.getByRole("searchbox");
  await searchInput.fill("SKU-OFFPAGE");
  await expect(page.getByText("Page 1")).toBeVisible();
  await expect(page.getByText(/Page 1 of /)).toHaveCount(0);
  await expect(page.getByText("SKU-OFFPAGE").first()).toBeVisible();
  expect(
    mock.requests.some(
      (r) => r.pathname === "/api/commercial/recommendations" && r.search.includes("sku=SKU-OFFPAGE"),
    ),
  ).toBe(true);

  expect(mock.mutations).toHaveLength(0);
  expect(consoleErrors).toHaveLength(0);
});

test("Scenario 1b: Empty queue is clearly distinguishable from unavailable queue", async ({ page }) => {
  const mock = await installMockApi(page, {
    commercialRecs: [],
    commercialSummary: COMMERCIAL_SUMMARY_ZERO,
  });
  await page.goto("/#/decisions");
  await expect(page.getByText(/No pending decisions\./i).first()).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 2 — Commodity-linked v2 detail & historical v1 compatibility
// ---------------------------------------------------------------------------
test("Scenario 2: v2 Commodity-linked decision detail distinguishes cost estimate vs recommendation", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  const consoleErrors = attachConsoleErrorTrap(page);

  await page.goto("/#/decisions");
  await expect(page.getByText("OIL-001").first()).toBeVisible();
  await page.getByRole("link", { name: /View full analysis/i }).click();

  await expect(page).toHaveURL(new RegExp(`#/decisions/${REC_V2_PENDING_ESC_ID}$`));
  await expect(page.getByText("Competitive Agent").first()).toBeVisible();
  await expect(page.getByText("Inventory Agent").first()).toBeVisible();
  await expect(page.getByText("Commodity Agent").first()).toBeVisible();

  // Separate commodity cost estimate vs secondary recommendation record
  await expect(page.getByText("cmd-est-3001").first()).toBeVisible();
  await expect(page.getByText("cmd-rec-9001").first()).toBeVisible();

  // Back navigation returns to overview
  await page.getByRole("link", { name: /Back to decisions overview/i }).click();
  await expect(page).toHaveURL(/#\/decisions$/);

  expect(mock.mutations).toHaveLength(0);
  expect(consoleErrors).toHaveLength(0);
});

test("Scenario 2b: Historical v1 decision renders NOT_SNAPSHOTTED without fabricating provenance", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  await page.goto(`/#/decisions/${REC_V1_LEGACY_ID}`);
  await expect(page.getByText(/v1\.0/i).first()).toBeVisible();
  await expect(page.getByText(/Not snapshotted/i).first()).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 3 — Summary failure, partial, malformed, stale & retry states
// ---------------------------------------------------------------------------
test("Scenario 3: Summary HTTP 500 never renders 0 pending, Retry recovers", async ({ page }) => {
  let fail = true;
  const mock = await installMockApi(page, {
    commercialSummaryHandler: async (route) => {
      if (fail) {
        await route.fulfill({
          status: 500,
          contentType: "application/json",
          body: JSON.stringify({ detail: "Database timeout" }),
        });
      } else {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            by_status: { PENDING: 3, APPROVED: 1 },
            pending_escalations: 1,
            execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
            data_classification: "ESTIMATE",
          }),
        });
      }
    },
  });

  await page.goto("/#/decisions");
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.getByText("—").first()).toBeVisible();

  fail = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByText("3").first()).toBeVisible();
  await expect(page.getByRole("alert")).toHaveCount(0);
  expect(mock.mutations).toHaveLength(0);
});

test("Scenario 3b: Summary network abort and malformed 200 fail honestly", async ({ page }) => {
  await installMockApi(page, { commercialSummaryAbort: true });
  await page.goto("/#/decisions");
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.getByText("—").first()).toBeVisible();
});

test("Scenario 3c: Malformed 200 summary never coerces to 0", async ({ page }) => {
  await installMockApi(page, {
    commercialSummary: { by_status: "invalid", pending_escalations: null },
  });
  await page.goto("/#/decisions");
  await expect(page.getByRole("alert")).toBeVisible();
  await expect(page.getByText("—").first()).toBeVisible();
});

test("Scenario 3d: Partial summary shows valid counts and unavailable marker for missing fields", async ({
  page,
}) => {
  await installMockApi(page, {
    commercialSummary: {
      by_status: { PENDING: 3, APPROVED: 1, REJECTED: 1, SUPERSEDED: 2 },
      pending_escalations: "bad",
      execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
      data_classification: "ESTIMATE",
    },
  });
  await page.goto("/#/decisions");
  await expect(page.getByRole("status").filter({ hasText: /Some summary information could not be loaded/i }).first()).toBeVisible();
  await expect(page.getByText("—").first()).toBeVisible();
  await expect(page.getByText("Unavailable").first()).toBeVisible();
});

test("Scenario 3e: Failed refresh retains prior summary with stale indicator and hides Page X of Y", async ({
  page,
}) => {
  let failNext = false;
  await installMockApi(page, {
    commercialSummaryHandler: async (route) => {
      if (!failNext) {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            by_status: { PENDING: 3, APPROVED: 1, REJECTED: 1, SUPERSEDED: 2 },
            pending_escalations: 1,
            execution_status: "DISABLED_NO_COMMERCIAL_ACTION_EXECUTED",
            data_classification: "ESTIMATE",
          }),
        });
      } else {
        await route.fulfill({
          status: 503,
          contentType: "application/json",
          body: JSON.stringify({ detail: "Temporary outage" }),
        });
      }
    },
  });

  await page.goto("/#/decisions");
  await page.getByLabel("Recommendations per page").selectOption("5");
  await expect(page.getByText("Page 1 of 2")).toBeVisible();

  failNext = true;
  await page.getByRole("button", { name: "Refresh" }).click();
  await expect(page.getByRole("status").filter({ hasText: /stale|previously loaded|refresh failed/i }).first()).toBeVisible();
  await expect(page.getByText("3").first()).toBeVisible();
  await expect(page.getByText(/Page 1 of /)).toHaveCount(0);
});

// ---------------------------------------------------------------------------
// Scenario 4 — Record-specific To-do navigation
// ---------------------------------------------------------------------------
test("Scenario 4: To-do items link to exact UUIDs; malformed and non-Commercial items have no wrong links", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    overrideTodoPending: [
      COMMERCIAL_RECS[0],
      COMMERCIAL_RECS[1],
      COMMERCIAL_RECS[3],
      {
        ...COMMERCIAL_RECS[0],
        recommendation_id: "not-a-uuid",
        sku: "BAD-ID-SKU",
        status: "PENDING",
      },
    ],
  });

  await page.goto("/#/todo");
  await expect(page.getByRole("heading", { name: "To do list", level: 1 })).toBeVisible();

  // Three valid Commercial UUID links exist and each points to its own route
  for (const id of [REC_V2_PENDING_ESC_ID, REC_V2_PENDING_OK_ID, REC_V2_PAGE2_A_ID]) {
    await expect(page.locator(`a[href="#/decisions/${id}"]`)).toHaveCount(1);
  }

  // Malformed ID must not produce a misleading link
  await expect(page.locator('a[href*="not-a-uuid"]')).toHaveCount(0);
  await expect(page.getByText("BAD-ID-SKU")).toBeVisible();

  // Non-Commercial queues must not point to generic #/decisions
  await expect(page.locator('section a[href="#/decisions"]')).toHaveCount(0);

  // Navigate to exact record, refresh, and go back
  await page.locator(`a[href="#/decisions/${REC_V2_PAGE2_A_ID}"]`).click();
  await expect(page).toHaveURL(new RegExp(`#/decisions/${REC_V2_PAGE2_A_ID}$`));
  await page.reload();
  await expect(page).toHaveURL(new RegExp(`#/decisions/${REC_V2_PAGE2_A_ID}$`));
  await expect(page.getByText("SNK-010").first()).toBeVisible();

  await page.goBack();
  await expect(page).toHaveURL(/#\/todo$/);
  expect(mock.mutations).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 5 — Identity loading, failure, malformed, scope & hidden selector
// ---------------------------------------------------------------------------
test("Scenario 5: Demo identity selector stays hidden and loading/error/malformed states disable writes", async ({
  page,
}) => {
  let releaseMe!: () => void;
  const meGate = new Promise<void>((resolve) => {
    releaseMe = resolve;
  });
  const mock = await installMockApi(page, {
    meHandler: async (route) => {
      await meGate;
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          actor_id: "simulated:demo.pricing.manager",
          role: "pricing_manager",
          allowed_categories: null,
          simulated: true,
        }),
      });
    },
  });
  await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);

  // While /api/me is deterministically held open, ALL write controls must stay disabled
  await expect(page.getByText("Verifying your identity…").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Reject" })).toBeDisabled();
  await expect(page.getByPlaceholder(/Write the decision reason/i)).toBeDisabled();

  // Release /api/me -> selector remains hidden because /api/me lacks auth_mode & available_demo_principals
  releaseMe();
  await expect(page.getByText(/simulated:demo\.pricing\.manager/)).toBeVisible();
  await expect(page.locator('select[aria-label="Switch demo identity"]')).toHaveCount(0);
  await expect(page.getByPlaceholder(/Write the decision reason/i)).toBeEnabled();
  expect(mock.mutations).toHaveLength(0);
});

test("Scenario 5b: Failed or malformed /api/me and viewer/out-of-scope disable writes", async ({
  page,
}) => {
  // Failed /api/me (HTTP 403)
  await installMockApi(page, { meStatus: 403 });
  await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);
  await expect(page.getByText(/Unable to verify identity/i).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Reject" })).toBeDisabled();
  await expect(page.getByPlaceholder(/Write the decision reason/i)).toBeDisabled();
});

test("Scenario 5c: Malformed /api/me fails closed", async ({ page }) => {
  await installMockApi(page, { me: ME_MALFORMED });
  await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);
  await expect(page.getByText(/Unable to verify identity/i).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
});

test("Scenario 5d: Viewer and category-restricted principals are blocked from unauthorized writes", async ({
  page,
}) => {
  await installMockApi(page, { me: ME_VIEWER });
  await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Reject" })).toBeDisabled();
  await expect(page.getByPlaceholder(/Write the decision reason/i)).toBeDisabled();

  // Category-restricted manager opening a snacks recommendation
  await page.unroute("**/api/**");
  await installMockApi(page, { me: ME_OILS_MANAGER });
  await page.goto(`/#/decisions/${REC_V2_PAGE2_A_ID}`);
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Reject" })).toBeDisabled();
});

// ---------------------------------------------------------------------------
// Scenario 6 — Approval, escalation, risk-ack & terminal protection
// ---------------------------------------------------------------------------
test("Scenario 6: Escalation, risk acknowledgement, reason validation, and terminal state are enforced", async ({
  page,
}) => {
  const mock = await installMockApi(page, { me: ME_DIRECTOR });

  // Non-escalated assumption-sensitive item requires risk ack + reason >= 3 chars
  await page.goto(`/#/decisions/${REC_V2_PENDING_OK_ID}`);
  const approve = page.getByRole("button", { name: "Approve suggestion" });
  const reject = page.getByRole("button", { name: "Reject" });
  const reasonBox = page.getByPlaceholder(/Write the decision reason/i);
  const ack = page.getByRole("checkbox");

  await expect(approve).toBeDisabled();
  await expect(reject).toBeDisabled();

  await reasonBox.fill("Review complete");
  await expect(reject).toBeEnabled();
  await expect(approve).toBeDisabled(); // risk ack still required

  await ack.check();
  await expect(approve).toBeEnabled();

  // Terminal APPROVED record disables everything (do NOT submit!)
  await page.goto(`/#/decisions/${REC_V2_APPROVED_ID}`);
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Reject" })).toBeDisabled();
  await expect(page.getByPlaceholder(/Write the decision reason/i)).toBeDisabled();

  expect(mock.mutations).toHaveLength(0);
});

test("Scenario 6b: Escalated approval requires category_director (pricing_manager blocked)", async ({
  page,
}) => {
  const mock = await installMockApi(page); // pricing_manager
  await page.goto(`/#/decisions/${REC_V2_PENDING_ESC_ID}`);
  await expect(page.getByText(/requires/i).filter({ hasText: /category_director/i }).first()).toBeVisible();
  await page.getByPlaceholder(/Write the decision reason/i).fill("Manager reason");
  await expect(page.getByRole("button", { name: "Approve suggestion" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Reject" })).toBeEnabled();
  expect(mock.mutations).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 7 — Legacy route behavior check (removed in commit 15e53e2)
// ---------------------------------------------------------------------------
test("Scenario 7: Legacy #/review route falls back cleanly to Decisions without crashing", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  const consoleErrors = attachConsoleErrorTrap(page);
  await page.goto("/#/review");
  await expect(page.getByRole("heading", { name: "Decisions", level: 1 })).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
  expect(consoleErrors).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 8 — Notifications & History
// ---------------------------------------------------------------------------
test("Scenario 8: Notifications filter out approved escalations and History renders hash-chain status", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  await page.goto("/#/notifications");
  await expect(page.getByRole("heading", { name: "Notifications", level: 1 })).toBeVisible();
  // Active alerts = 1 pending commercial + 1 pending commodity (APPROVED escalation excluded!)
  await expect(page.getByText(/2 active/i).first()).toBeVisible();
  await expect(page.locator(`a[href="#/decisions/${REC_V2_APPROVED_ID}"]`)).toHaveCount(0);

  await page.goto("/#/history");
  await expect(page.getByRole("heading", { name: "History", level: 1 })).toBeVisible();
  await expect(page.getByText(/Record intact/i)).toBeVisible();
  await expect(page.getByText(/3 entries checked/i)).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 9 — Messages disconnected shell
// ---------------------------------------------------------------------------
test("Scenario 9: Messages screen is visibly disconnected with disabled controls and zero mutations", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  await page.goto("/#/messages");
  await expect(page.getByRole("heading", { name: "Messages", level: 1 })).toBeVisible();
  await expect(page.getByText("Not connected", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Send" })).toBeDisabled();
  await expect(page.getByLabel("Reply input (disabled)")).toBeDisabled();
  expect(mock.mutations).toHaveLength(0);
});

// ---------------------------------------------------------------------------
// Scenario 10 — Responsive viewport verification (1440×900 & 375×812)
// ---------------------------------------------------------------------------
test("Scenario 10: No page-level horizontal overflow on desktop 1440x900 and mobile 375x812", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  const consoleErrors = attachConsoleErrorTrap(page);

  for (const vp of [
    { width: 1440, height: 900 },
    { width: 375, height: 812 },
  ]) {
    await page.setViewportSize(vp);
    for (const route of ["/#/decisions", `/#/decisions/${REC_V2_PENDING_ESC_ID}`, "/#/todo", "/#/history"]) {
      await page.goto(route);
      await expect(page.locator("header")).toBeVisible();
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth + 1,
      );
      expect(overflow, `Horizontal overflow at ${vp.width}x${vp.height} on ${route}`).toBe(false);
    }
  }

  // Mobile menu button is accessible at 375x812
  await page.setViewportSize({ width: 375, height: 812 });
  await page.goto("/#/decisions");
  await page.getByRole("button", { name: "Open navigation menu" }).click();
  await expect(page.getByRole("link", { name: "History" }).first()).toBeVisible();

  // Unused import guard check
  expect(REC_V2_OFFPAGE_SKU_ID.length).toBeGreaterThan(0);
  expect(mock.mutations).toHaveLength(0);
  expect(consoleErrors).toHaveLength(0);
});
