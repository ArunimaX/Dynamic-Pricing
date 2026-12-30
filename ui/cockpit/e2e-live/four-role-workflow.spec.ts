import { expect, test, type Page } from "@playwright/test";

/**
 * Phase 8A-1 REAL browser-to-FastAPI-to-PostgreSQL Continuous Testing suite.
 *
 * ZERO `/api/**` mocking or route interception — every click executes real HTTP
 * requests against the running FastAPI backend and ephemeral PostgreSQL `uc4_ci` DB.
 *
 * Run in two stages so CI genuinely restarts FastAPI between draft save and recovery:
 *   CT_PHASE=part1 CT_RUN_TAG=<tag> npm run test:e2e:live
 *   (CI verifies draft row in PostgreSQL, kills & restarts FastAPI)
 *   CT_PHASE=part2 CT_RUN_TAG=<tag> npm run test:e2e:live
 */

const PHASE = process.env.CT_PHASE || "all";
const TAG = process.env.CT_RUN_TAG || "localct";
const API_BASE = process.env.LIVE_API_BASE || "http://127.0.0.1:8000";

const TITLE_V1 = `CT Draft Oil v1 #${TAG}`;
const TITLE_V2 = `CT Draft Oil v2 #${TAG}`;
const SNACKS_TITLE = `CT Snacks Isolation #${TAG}`;

async function switchDemoUser(page: Page, principal: string) {
  const select = page.getByLabel("Switch demo identity");
  await expect(select).toBeVisible({ timeout: 10_000 });
  if ((await select.inputValue()) !== principal) {
    await select.selectOption(principal);
  }
  await page.waitForFunction(
    (expected) => document.body.innerText.includes(`simulated:${expected}`),
    principal,
    { timeout: 10_000 },
  );
  await page.waitForTimeout(300);
}

test.describe("Phase 8A-1 real browser-to-PostgreSQL four-role CT", () => {
  test("Scenario A (pre-restart): Employee creates, reloads, edits, and saves draft v2", async ({ page }) => {
    test.skip(PHASE === "part2", "Runs in part1 before FastAPI restart");

    await page.goto("/#/submissions", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.employee");

    await page.getByLabel("Title").fill(TITLE_V1);
    await page
      .getByLabel("Observation / Description")
      .fill("Real CT observation verifying live PostgreSQL draft persistence before and after FastAPI restart.");
    await page.getByLabel("SKU (optional)").fill("OIL-001");
    await page.getByLabel("Store (optional)").fill("ST-M01");
    await page.getByLabel("Priority").selectOption("HIGH");
    await page.getByRole("button", { name: "Save Draft" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Saved draft \(v1\)/ })).toBeVisible();

    // Navigate away and back, then hard reload
    await page.goto("/#/decisions", { waitUntil: "networkidle" });
    await page.goto("/#/submissions", { waitUntil: "networkidle" });
    await expect(page.getByRole("button", { name: new RegExp(TITLE_V1) })).toBeVisible();
    await page.reload({ waitUntil: "networkidle" });
    await expect(page.getByRole("button", { name: new RegExp(TITLE_V1) })).toBeVisible();

    // Open saved draft, edit, and save v2
    await page.getByRole("button", { name: new RegExp(TITLE_V1) }).click();
    await expect(page.getByText(/Editing Draft \(.* · v1\)/)).toBeVisible();
    await page.getByLabel("Title").fill(TITLE_V2);
    await page.getByRole("button", { name: "Save Changes" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Saved draft \(v2\)/ })).toBeVisible();
  });

  test("Scenarios A–D (post-restart): Full 4-role workflow against real PostgreSQL", async ({ page, request }) => {
    test.skip(PHASE === "part1", "Runs in part2 after FastAPI restart");

    // --- Scenario A (post-restart): verify draft v2 survived real FastAPI restart ---
    await page.goto("/#/submissions", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.employee");
    await expect(page.getByRole("button", { name: new RegExp(TITLE_V2) })).toBeVisible();
    await page.getByRole("button", { name: new RegExp(TITLE_V2) }).click();
    await expect(page.getByText(/Editing Draft \(.* · v2\)/)).toBeVisible();

    // --- Scenario B: Employee submits -> Oils Manager reviews -> Info request -> Respond -> Accept -> Convert ---
    await page.getByRole("button", { name: "Submit for Pricing Review" }).first().click();
    await expect(page.getByRole("status").filter({ hasText: /Submission successful/ })).toBeVisible();

    // Submit a separate snacks observation to verify cross-category isolation
    await page.getByRole("button", { name: "+ New Draft" }).click();
    await page.getByLabel("Title").fill(SNACKS_TITLE);
    await page.getByLabel("Observation / Description").fill("Isolation check observation in snacks.");
    await page.getByRole("combobox", { name: /^Category/ }).selectOption("snacks");
    await page.getByRole("button", { name: "Submit for Pricing Review" }).first().click();
    await expect(page.getByRole("status").filter({ hasText: /Submission successful/ })).toBeVisible();

    // Oils Manager (Manager A) marks broadcast "New submission" read; Pricing Manager (Manager B) still sees it unread
    await page.goto("/#/notifications", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.oils.manager");
    const mgrANewRow = page
      .getByLabel("Workflow notifications")
      .locator("li", { hasText: TITLE_V2 })
      .filter({ hasText: "New submission" })
      .first();
    await expect(mgrANewRow).toBeVisible();
    await expect(mgrANewRow).toHaveAttribute("data-read-state", "unread");
    await mgrANewRow.getByRole("button", { name: "Mark as read" }).click();
    await expect(mgrANewRow).toHaveAttribute("data-read-state", "read");

    await switchDemoUser(page, "demo.pricing.manager");
    const mgrBNewRow = page
      .getByLabel("Workflow notifications")
      .locator("li", { hasText: TITLE_V2 })
      .filter({ hasText: "New submission" })
      .first();
    await expect(mgrBNewRow).toBeVisible();
    await expect(mgrBNewRow).toHaveAttribute("data-read-state", "unread");
    await mgrBNewRow.getByRole("button", { name: "Mark as read" }).click();
    await expect(mgrBNewRow).toHaveAttribute("data-read-state", "read");

    await page.reload({ waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.pricing.manager");
    await expect(
      page.getByLabel("Workflow notifications").locator("li", { hasText: TITLE_V2 }).filter({ hasText: "New submission" }).first(),
    ).toHaveAttribute("data-read-state", "read");
    await switchDemoUser(page, "demo.oils.manager");
    await expect(
      page.getByLabel("Workflow notifications").locator("li", { hasText: TITLE_V2 }).filter({ hasText: "New submission" }).first(),
    ).toHaveAttribute("data-read-state", "read");

    // Oils Manager sees cooking_oils submission, NOT snacks
    await page.goto("/#/review-queue", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.oils.manager");
    await expect(page.getByText("Scope: cooking_oils")).toBeVisible();
    await expect(page.getByRole("button", { name: new RegExp(TITLE_V2) })).toBeVisible();
    await expect(page.getByText(SNACKS_TITLE)).toHaveCount(0);

    await page.getByRole("button", { name: new RegExp(TITLE_V2) }).click();
    await page.getByRole("button", { name: "Mark Under Review" }).click();
    await expect(page.getByRole("button", { name: "Request Info" })).toBeVisible();
    await page.getByPlaceholder(/Review comment, question/).fill("Confirm exact pack size from shelf photo.");
    await page.getByRole("button", { name: "Request Info" }).click();
    await expect(page.getByText("Information requested.")).toBeVisible();

    // Employee sees info-request notification, marks it read, and verifies persistence across reload
    await page.goto("/#/notifications", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.employee");
    const empWf = page.getByLabel("Workflow notifications");
    const empInfoRow = empWf.locator("li", { hasText: TITLE_V2 }).filter({ hasText: "Info requested" }).first();
    await expect(empInfoRow).toBeVisible();
    await expect(empInfoRow).toHaveAttribute("data-read-state", "unread");
    await empInfoRow.getByRole("button", { name: "Mark as read" }).click();
    await expect(empInfoRow).toHaveAttribute("data-read-state", "read");
    await page.reload({ waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.employee");
    await expect(
      page.getByLabel("Workflow notifications").locator("li", { hasText: TITLE_V2 }).filter({ hasText: "Info requested" }).first(),
    ).toHaveAttribute("data-read-state", "read");

    // Employee responds
    await page.goto("/#/submissions", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.employee");
    await page.getByRole("button", { name: new RegExp(TITLE_V2) }).click();
    await expect(page.getByText("Manager requested additional information")).toBeVisible();
    await page.getByPlaceholder("Add your clarification or follow-up evidence…").fill("Confirmed 1L glass bottle.");
    await page.getByRole("button", { name: "Send Response" }).click();
    await expect(page.getByText("Response sent — returned to manager review.")).toBeVisible();

    // Oils Manager sees employee-replied notification and does NOT see snacks notification
    await page.goto("/#/notifications", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.oils.manager");
    const mgrWf = page.getByLabel("Workflow notifications");
    await expect(mgrWf.locator("li", { hasText: TITLE_V2 }).filter({ hasText: "Employee replied" }).first()).toBeVisible();
    await expect(mgrWf.getByText(SNACKS_TITLE)).toHaveCount(0);

    // Oils Manager accepts & converts
    await page.goto("/#/review-queue", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.oils.manager");
    await page.getByRole("button", { name: new RegExp(TITLE_V2) }).click();
    await page.getByRole("button", { name: "Accept", exact: true }).click();
    await expect(page.getByRole("button", { name: "Convert to Commercial Recommendation" })).toBeVisible();
    await page.getByRole("button", { name: "Convert to Commercial Recommendation" }).click();
    const linked = page.getByRole("link", { name: /Open linked Commercial recommendation/ });
    await expect(linked).toBeVisible();
    const recId = ((await linked.getAttribute("href")) || "").split("/").pop() || "";
    expect(recId).toMatch(/^[0-9a-f-]{36}$/);

    // --- Scenario C: Manager escalates -> Director reviews & approves atomically in Team Review ---
    await page.goto(`/#/decisions/${recId}`, { waitUntil: "networkidle" });
    await page.getByRole("button", { name: "Send for team review" }).click();
    await page
      .getByPlaceholder("Explain why this recommendation needs Category Director review…")
      .fill(`CT escalation #${TAG} for director sign-off.`);
    await page.getByRole("button", { name: "Confirm escalation" }).click();
    await expect(page.getByRole("status").filter({ hasText: /Escalated for team review/ })).toBeVisible();

    await page.goto("/#/team-review", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.category.director");
    await page.getByRole("button", { name: /OIL-001/ }).first().click();
    await expect(page.getByText(new RegExp(`CT escalation #${TAG}`))).toBeVisible();
    await expect(page.getByText(new RegExp(TITLE_V2))).toBeVisible();

    const approveBtn = page.getByRole("button", { name: "Approve Escalated Recommendation" });
    await expect(approveBtn).toBeDisabled();
    await page.getByRole("checkbox").check();
    await page.getByPlaceholder("Director decision reason (min 3 chars)…").fill(`CT director approved #${TAG}`);
    await approveBtn.click();
    await expect(page.getByText("Escalated recommendation approved.")).toBeVisible();

    // Oils Manager receives director decision notification referencing recId and marks it read
    await page.goto("/#/notifications", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.oils.manager");
    const outcomeRow = page.getByLabel("Workflow notifications").locator("li", { hasText: recId }).filter({ hasText: "Approved" }).first();
    await expect(outcomeRow).toBeVisible();
    await outcomeRow.getByRole("button", { name: "Mark as read" }).click();
    await expect(outcomeRow).toHaveAttribute("data-read-state", "read");

    // --- Scenario D: Viewer read-only + prohibited writes rejected (403) ---
    await page.goto("/#/notifications", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.viewer");
    await expect(page.getByTestId("workflow-unread-badge")).toHaveText("0 unread");
    await expect(page.getByLabel("Workflow notifications").getByText("No workflow notifications")).toBeVisible();
    await page.goto("/#/decisions", { waitUntil: "networkidle" });
    await switchDemoUser(page, "demo.viewer");
    const nav = page.getByLabel("Workspace navigation");
    await expect(nav.getByRole("link", { name: "My Submissions" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: "Review Queue" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: "Team Review" })).toHaveCount(0);

    const viewerMe = await request.get(`${API_BASE}/api/me`, {
      headers: { "X-UC4-Demo-Principal": "demo.viewer" },
    });
    expect(viewerMe.status()).toBe(200);

    const viewerWrite = await request.post(`${API_BASE}/api/submissions/drafts`, {
      headers: { "X-UC4-Demo-Principal": "demo.viewer", "Content-Type": "application/json" },
      data: {
        title: "Viewer blocked write",
        description: "Viewer must never be permitted to create submissions.",
        submission_type: "OTHER",
        category: "cooking_oils",
      },
    });
    expect(viewerWrite.status()).toBe(403);
  });
});
