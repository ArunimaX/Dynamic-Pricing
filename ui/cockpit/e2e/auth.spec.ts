import { expect, test } from "@playwright/test";
import { installMockApi } from "./fixtures";

test("Phase 7B-2: Demo mode bootstraps from /api/auth/config and allows controlled principal switching", async ({
  page,
}) => {
  const seenPrincipals: string[] = [];
  const mock = await installMockApi(page);
  // Register /api/me override AFTER installMockApi so Playwright matches the newest route first.
  await page.route("**/api/me", async (route) => {
    const hdr = route.request().headers()["x-uc4-demo-principal"] ?? "";
    seenPrincipals.push(hdr);
    const isDir = hdr === "demo.category.director";
    await route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        actor_id: isDir ? "simulated:demo.category.director" : "simulated:demo.pricing.manager",
        role: isDir ? "category_director" : "pricing_manager",
        allowed_categories: null,
        simulated: true,
        auth_mode: "demo",
        available_demo_principals: [
          "demo.category.director",
          "demo.oils.manager",
          "demo.pricing.manager",
          "demo.viewer",
        ],
      }),
    });
  });

  await page.goto("/#/decisions");
  const selector = page.getByLabel("Switch demo identity");
  await expect(selector).toBeVisible();
  await expect(page.locator("header").getByText(/simulated:demo\.pricing\.manager/)).toBeVisible();

  await selector.selectOption("demo.category.director");
  await expect(page.locator("header").getByText(/simulated:demo\.category\.director/)).toBeVisible();
  expect(seenPrincipals).toContain("demo.category.director");
  expect(mock.mutations).toHaveLength(0);
});

test("Phase 7B-2: Deny mode blocks access and issues zero business API calls", async ({ page }) => {
  const mock = await installMockApi(page, { authConfig: { auth_mode: "deny" } });
  await page.goto("/#/decisions");
  await expect(page.getByRole("heading", { name: "Access restricted" })).toBeVisible();
  await expect(page.locator('select[aria-label="Switch demo identity"]')).toHaveCount(0);

  const businessCalls = mock.requests.filter(
    (r) => r.pathname !== "/api/auth/config" && r.pathname !== "/api/health",
  );
  expect(businessCalls).toHaveLength(0);
  expect(mock.mutations).toHaveLength(0);
});

test("Phase 7B-2: OIDC backend without frontend Entra config fails closed with zero demo selector", async ({
  page,
}) => {
  const mock = await installMockApi(page, { authConfig: { auth_mode: "oidc" } });
  await page.goto("/#/decisions");
  await expect(page.getByRole("heading", { name: "Authentication unavailable" })).toBeVisible();
  await expect(page.getByText(/VITE_ENTRA_CLIENT_ID/)).toBeVisible();
  await expect(page.locator('select[aria-label="Switch demo identity"]')).toHaveCount(0);

  const businessCalls = mock.requests.filter(
    (r) => r.pathname !== "/api/auth/config" && r.pathname !== "/api/health",
  );
  expect(businessCalls).toHaveLength(0);
  expect(mock.mutations).toHaveLength(0);
});

test("Batch 3: Rate-limited HTTP 429 with CORS headers surfaces readable error cleanly in browser", async ({
  page,
}) => {
  await installMockApi(page, { authConfig: { auth_mode: "demo", available_demo_principals: ["demo.pricing.manager"] } });
  await page.route("**/api/commercial/summary", async (route) => {
    await route.fulfill({
      status: 429,
      headers: {
        "access-control-allow-origin": "http://127.0.0.1:5174",
        "access-control-expose-headers": "Retry-After",
        "retry-after": "30",
      },
      contentType: "application/json",
      body: JSON.stringify({
        detail: {
          message: "Too many requests. Please wait before retrying.",
          reason_codes: ["RATE_LIMIT_EXCEEDED"],
          requires_regeneration: false,
        },
      }),
    });
  });

  await page.goto("/#/decisions");
  await expect(page.getByText(/Too many requests\. Please wait before retrying\./)).toBeVisible();
});
