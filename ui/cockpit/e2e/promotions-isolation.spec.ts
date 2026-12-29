import { expect, test } from "@playwright/test";

test("R06: switching promotion recommendations resets review controls", async ({ page }) => {
  const recA = {
    recommendation_id: "11111111-1111-1111-1111-111111111111",
    campaign_ref: "CAMP-A",
    campaign_revision: 1,
    sku: "SKU-A",
    category: "snacks",
    store_scope: "ALL",
    window_start: "2026-12-01",
    window_end: "2026-12-08",
    action: "PROPOSE_PROMOTION",
    recommended_discount_pct: "10.00",
    recommended_promo_price: "9.00",
    regular_price: "10.00",
    currency: "GBP",
    net_contribution: "400.00",
    delta_vs_baseline: "80.00",
    conservative_delta: "40.00",
    upside_delta: "120.00",
    break_even_units: 100,
    available_stock_units: 500,
    fulfilled_units: 150,
    unmet_demand_units: 0,
    funding_applied: "0.00",
    incremental_fixed_cost: "20.00",
    requires_escalation: false,
    status: "PENDING",
    explanation: "Campaign A rationale",
    policy_version: "1.0.0",
    content_checksum: "a".repeat(64),
    impact_classification: "ESTIMATE",
    execution_status: "DISABLED_NO_PROMOTION_EXECUTED",
  };
  const recB = {
    ...recA,
    recommendation_id: "22222222-2222-2222-2222-222222222222",
    campaign_ref: "CAMP-B",
    sku: "SKU-B",
    delta_vs_baseline: "35.00",
    explanation: "Campaign B rationale",
    content_checksum: "b".repeat(64),
  };

  await page.route("**/api/me", (route) =>
    route.fulfill({
      json: {
        actor_id: "mgr-1",
        role: "pricing_manager",
        allowed_categories: ["snacks"],
        simulated: true,
        auth_mode: "demo",
      },
    }),
  );
  await page.route("**/api/promotion/summary*", (route) =>
    route.fulfill({ json: { counts_by_status: { PENDING: 2, APPROVED: 0, REJECTED: 0 }, pending_escalations: 0 } }),
  );
  await page.route("**/api/promotion/recommendations?*", (route) =>
    route.fulfill({ json: { items: [recA, recB], total: 2, limit: 50, offset: 0 } }),
  );
  await page.route("**/api/promotion/draft-plans*", (route) =>
    route.fulfill({ json: { draft_items: [], total_reserved_budget: "0.00" } }),
  );
  await page.route("**/api/promotion/portfolios*", (route) =>
    route.fulfill({ json: { items: [], total: 0, limit: 20, offset: 0 } }),
  );
  await page.route(`**/api/promotion/recommendations/${recA.recommendation_id}`, (route) =>
    route.fulfill({ json: recA }),
  );
  await page.route(`**/api/promotion/recommendations/${recB.recommendation_id}`, (route) =>
    route.fulfill({ json: recB }),
  );
  await page.route("**/api/promotion/recommendations/*/sensitivity", (route) =>
    route.fulfill({ json: { scenarios: [] } }),
  );

  await page.goto("/#/promotions");
  await page.getByText("SKU-A").click();
  await expect(page.getByText("SKU-A — CAMP-A")).toBeVisible();

  await page.getByLabel("Promotion decision reason").fill("Approved Campaign A after review");
  const checkboxes = page.locator('input[type="checkbox"]');
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await expect(page.getByRole("button", { name: "Approve proposal" })).toBeEnabled();

  await page.getByText("SKU-B").click();
  await expect(page.getByText("SKU-B — CAMP-B")).toBeVisible();
  await expect(page.getByLabel("Promotion decision reason")).toHaveValue("");
  await expect(checkboxes.nth(0)).not.toBeChecked();
  await expect(checkboxes.nth(1)).not.toBeChecked();
  await expect(page.getByRole("button", { name: "Approve proposal" })).toBeDisabled();
});

test("Section 6: delayed success/failure for Campaign A after switching to B never overwrites B", async ({ page }) => {
  const recA = {
    recommendation_id: "11111111-1111-1111-1111-111111111111",
    campaign_ref: "CAMP-A",
    campaign_revision: 1,
    sku: "SKU-A",
    category: "snacks",
    store_scope: "ALL",
    window_start: "2026-12-01",
    window_end: "2026-12-08",
    action: "PROPOSE_PROMOTION",
    recommended_discount_pct: "10.00",
    recommended_promo_price: "9.00",
    regular_price: "10.00",
    currency: "GBP",
    net_contribution: "400.00",
    delta_vs_baseline: "80.00",
    conservative_delta: "40.00",
    upside_delta: "120.00",
    break_even_units: 100,
    available_stock_units: 500,
    fulfilled_units: 150,
    unmet_demand_units: 0,
    funding_applied: "0.00",
    incremental_fixed_cost: "20.00",
    requires_escalation: false,
    status: "PENDING",
    explanation: "Campaign A rationale",
    policy_version: "1.0.0",
    content_checksum: "a".repeat(64),
    impact_classification: "ESTIMATE",
    execution_status: "DISABLED_NO_PROMOTION_EXECUTED",
  };
  const recB = {
    ...recA,
    recommendation_id: "22222222-2222-2222-2222-222222222222",
    campaign_ref: "CAMP-B",
    sku: "SKU-B",
    explanation: "Campaign B rationale",
    content_checksum: "b".repeat(64),
  };

  let releaseApproveA!: () => void;
  const approveAGate = new Promise<void>((resolve) => {
    releaseApproveA = resolve;
  });

  await page.route("**/api/me", (route) =>
    route.fulfill({ json: { actor_id: "mgr-1", role: "pricing_manager", allowed_categories: ["snacks"], simulated: true, auth_mode: "demo" } }),
  );
  await page.route("**/api/promotion/summary*", (route) =>
    route.fulfill({ json: { counts_by_status: { PENDING: 2, APPROVED: 0, REJECTED: 0 }, pending_escalations: 0 } }),
  );
  await page.route("**/api/promotion/recommendations?*", (route) =>
    route.fulfill({ json: { items: [recA, recB], total: 2, limit: 50, offset: 0 } }),
  );
  await page.route("**/api/promotion/draft-plans*", (route) =>
    route.fulfill({ json: { draft_items: [], total_reserved_budget: "0.00" } }),
  );
  await page.route("**/api/promotion/portfolios*", (route) =>
    route.fulfill({ json: { items: [], total: 0, limit: 20, offset: 0 } }),
  );
  await page.route(`**/api/promotion/recommendations/${recA.recommendation_id}`, (route) => route.fulfill({ json: recA }));
  await page.route(`**/api/promotion/recommendations/${recB.recommendation_id}`, (route) => route.fulfill({ json: recB }));
  await page.route("**/api/promotion/recommendations/*/sensitivity", (route) => route.fulfill({ json: { scenarios: [] } }));
  await page.route(`**/api/promotion/recommendations/${recA.recommendation_id}/approve`, async (route) => {
    await approveAGate;
    await route.fulfill({ json: { status: "APPROVED", execution_status: "DISABLED_NO_PROMOTION_EXECUTED" } });
  });

  await page.goto("/#/promotions");
  await page.getByText("SKU-A").click();
  await expect(page.getByText("SKU-A — CAMP-A")).toBeVisible();
  await page.getByLabel("Promotion decision reason").fill("Approve A");
  const checkboxes = page.locator('input[type="checkbox"]');
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await page.getByRole("button", { name: "Approve proposal" }).click();

  // Switch immediately to B while A's approve request is still in-flight
  await page.getByText("SKU-B").click();
  await expect(page.getByText("SKU-B — CAMP-B")).toBeVisible();
  await page.getByLabel("Promotion decision reason").fill("Independent reason for B");
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await expect(page.getByRole("button", { name: "Approve proposal" })).toBeEnabled();

  // Resolve delayed success for A deterministically and assert B's state is completely untouched
  const respPromise = page.waitForResponse((r) => r.url().includes(`/recommendations/${recA.recommendation_id}/approve`));
  releaseApproveA();
  await respPromise;
  await expect(page.getByText("SKU-B — CAMP-B")).toBeVisible();
  await expect(page.getByLabel("Promotion decision reason")).toHaveValue("Independent reason for B");
  await expect(checkboxes.nth(0)).toBeChecked();
  await expect(checkboxes.nth(1)).toBeChecked();
  await expect(page.getByText("Recorded APPROVED")).toHaveCount(0);
});

test("R3A Section 7: delayed HTTP 500 failure on Campaign A after switching to B never shows error on B", async ({ page }) => {
  const recA = {
    recommendation_id: "11111111-1111-1111-1111-111111111111",
    campaign_ref: "CAMP-A",
    campaign_revision: 1,
    sku: "SKU-A",
    category: "snacks",
    store_scope: "ALL",
    window_start: "2026-12-01",
    window_end: "2026-12-08",
    action: "PROPOSE_PROMOTION",
    recommended_discount_pct: "10.00",
    recommended_promo_price: "9.00",
    regular_price: "10.00",
    currency: "GBP",
    net_contribution: "400.00",
    delta_vs_baseline: "80.00",
    conservative_delta: "40.00",
    upside_delta: "120.00",
    break_even_units: 100,
    available_stock_units: 500,
    fulfilled_units: 150,
    unmet_demand_units: 0,
    funding_applied: "0.00",
    incremental_fixed_cost: "20.00",
    requires_escalation: false,
    status: "PENDING",
    explanation: "Campaign A rationale",
    policy_version: "1.0.0",
    content_checksum: "a".repeat(64),
    impact_classification: "ESTIMATE",
    execution_status: "DISABLED_NO_PROMOTION_EXECUTED",
  };
  const recB = {
    ...recA,
    recommendation_id: "22222222-2222-2222-2222-222222222222",
    campaign_ref: "CAMP-B",
    sku: "SKU-B",
    explanation: "Campaign B rationale",
    content_checksum: "b".repeat(64),
  };

  let releaseFailA!: () => void;
  const failAGate = new Promise<void>((resolve) => { releaseFailA = resolve; });

  await page.route("**/api/me", (route) =>
    route.fulfill({ json: { actor_id: "mgr-1", role: "pricing_manager", allowed_categories: ["snacks"], simulated: true, auth_mode: "demo" } }),
  );
  await page.route("**/api/promotion/summary*", (route) =>
    route.fulfill({ json: { counts_by_status: { PENDING: 2, APPROVED: 0, REJECTED: 0 }, pending_escalations: 0 } }),
  );
  await page.route("**/api/promotion/recommendations?*", (route) =>
    route.fulfill({ json: { items: [recA, recB], total: 2, limit: 50, offset: 0 } }),
  );
  await page.route("**/api/promotion/draft-plans*", (route) =>
    route.fulfill({ json: { draft_items: [], total_reserved_budget: "0.00" } }),
  );
  await page.route("**/api/promotion/portfolios*", (route) =>
    route.fulfill({ json: { items: [], total: 0, limit: 20, offset: 0 } }),
  );
  await page.route(`**/api/promotion/recommendations/${recA.recommendation_id}`, (route) => route.fulfill({ json: recA }));
  await page.route(`**/api/promotion/recommendations/${recB.recommendation_id}`, (route) => route.fulfill({ json: recB }));
  await page.route("**/api/promotion/recommendations/*/sensitivity", (route) => route.fulfill({ json: { scenarios: [] } }));
  await page.route(`**/api/promotion/recommendations/${recA.recommendation_id}/approve`, async (route) => {
    await failAGate;
    await route.fulfill({ status: 500, json: { detail: "delayed A failure" } });
  });

  await page.goto("/#/promotions");
  await page.getByText("SKU-A").click();
  await expect(page.getByText("SKU-A — CAMP-A")).toBeVisible();
  await page.getByLabel("Promotion decision reason").fill("Approve A fail");
  const checkboxes = page.locator('input[type="checkbox"]');
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();
  await page.getByRole("button", { name: "Approve proposal" }).click();

  await page.getByText("SKU-B").click();
  await expect(page.getByText("SKU-B — CAMP-B")).toBeVisible();
  await page.getByLabel("Promotion decision reason").fill("Valid reason for B");
  await checkboxes.nth(0).check();
  await checkboxes.nth(1).check();

  const failPromise = page.waitForResponse((r) => r.url().includes(`/recommendations/${recA.recommendation_id}/approve`));
  releaseFailA();
  await failPromise;

  await expect(page.getByLabel("Promotion decision reason")).toHaveValue("Valid reason for B");
  await expect(checkboxes.nth(0)).toBeChecked();
  await expect(checkboxes.nth(1)).toBeChecked();
  await expect(page.getByRole("status")).toHaveCount(0);
});

test("U09 (MOCKED): same-recommendation checksum revision resets dirty review controls", async ({ page }) => {
  const checksumA = "a".repeat(64);
  const checksumB = "c".repeat(64);
  let rev = 1;
  const baseRec = {
    recommendation_id: "99999999-9999-9999-9999-999999999999",
    campaign_ref: "CAMP-U09",
    campaign_revision: 1,
    sku: "SKU-U09",
    category: "snacks",
    store_scope: "ALL",
    window_start: "2026-12-01",
    window_end: "2026-12-08",
    action: "PROPOSE_PROMOTION",
    recommended_discount_pct: "10.00",
    recommended_promo_price: "9.0000",
    regular_price: "10.0000",
    currency: "GBP",
    net_contribution: "400.0000",
    delta_vs_baseline: "80.0000",
    conservative_delta: "40.0000",
    upside_delta: "120.0000",
    break_even_units: 100,
    available_stock_units: 500,
    fulfilled_units: 150,
    unmet_demand_units: 0,
    funding_applied: "0.0000",
    incremental_fixed_cost: "20.0000",
    requires_escalation: false,
    status: "PENDING",
    explanation: "Campaign U09 initial revision",
    policy_version: "1.0.0",
    content_checksum: checksumA,
    impact_classification: "ESTIMATE",
    execution_status: "DISABLED_NO_PROMOTION_EXECUTED",
  };
  await page.route("**/api/me", (route) =>
    route.fulfill({ json: { actor_id: "mgr-1", role: "pricing_manager", allowed_categories: ["snacks"], simulated: true, auth_mode: "demo" } }),
  );
  await page.route("**/api/promotion/summary*", (route) =>
    route.fulfill({ json: { counts_by_status: { PENDING: 1 }, pending_escalations: 0 } }),
  );
  await page.route("**/api/promotion/recommendations?*", (route) =>
    route.fulfill({ json: { items: [{ ...baseRec, content_checksum: rev === 1 ? checksumA : checksumB }], total: 1, limit: 50, offset: 0 } }),
  );
  await page.route("**/api/promotion/draft-plans*", (route) =>
    route.fulfill({ json: { draft_items: [], total_reserved_budget: "0.00" } }),
  );
  await page.route("**/api/promotion/portfolios*", (route) =>
    route.fulfill({ json: { items: [], total: 0, limit: 20, offset: 0 } }),
  );
  await page.route(`**/api/promotion/recommendations/${baseRec.recommendation_id}`, (route) =>
    route.fulfill({ json: { ...baseRec, content_checksum: rev === 1 ? checksumA : checksumB, campaign_revision: rev, explanation: rev === 1 ? "Initial" : "Revised checksum B" } }),
  );
  await page.route("**/api/promotion/recommendations/*/sensitivity", (route) =>
    route.fulfill({ json: { scenarios: [] } }),
  );

  await page.goto("/#/promotions");
  await page.getByRole("cell", { name: "SKU-U09", exact: true }).click();
  await expect(page.getByText("rev 1")).toBeVisible();
  await page.getByLabel("Promotion decision reason").fill("Dirty draft for checksum A");
  await page.locator('input[type="checkbox"]').nth(0).check();
  await page.locator('input[type="checkbox"]').nth(1).check();
  await expect(page.getByRole("button", { name: "Approve proposal" })).toBeEnabled();

  // CF02: Refresh the EXACT SAME mounted recommendation ID, actor, role, and category with changed checksumB
  rev = 2;
  expect(checksumB).not.toBe(checksumA);
  const refreshResp = page.waitForResponse((r) => r.url().includes(`/api/promotion/recommendations/${baseRec.recommendation_id}`) && r.request().method() === "GET");
  await page.getByRole("button", { name: "Refresh recommendation detail" }).click();
  const rBody = (await (await refreshResp).json()) as { content_checksum: string };
  expect(rBody.content_checksum).toBe(checksumB);
  await expect(page.getByText("rev 2")).toBeVisible();
  await expect(page.getByLabel("Promotion decision reason")).toHaveValue("");
  await expect(page.locator('input[type="checkbox"]').nth(0)).not.toBeChecked();
  await expect(page.locator('input[type="checkbox"]').nth(1)).not.toBeChecked();
  await expect(page.getByRole("button", { name: "Approve proposal" })).toBeDisabled();
});
