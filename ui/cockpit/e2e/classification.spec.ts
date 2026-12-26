import { expect, test } from "@playwright/test";
import { installMockApi } from "./fixtures";

test("UI-10 (Decisions & Identity): multi-dimensional classification tooltip, hidden demo selector, and simulated actor separation", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  await page.goto("/#/decisions");

  // Header shows simulated actor separately from dataset classifications; selector remains hidden
  await expect(page.getByText(/Simulated demo · simulated:demo\.pricing\.manager/)).toBeVisible();
  await expect(page.locator('select[aria-label="Switch demo identity"]')).toHaveCount(0);

  // Dataset classification badge exposes independent Origin / Nature / Freshness via accessible aria-label
  const badge = page.getByLabel(/Estimate\. Origin: Origin unknown · Nature: Estimated value/i).first();
  await expect(badge).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

test("UI-10 (Notifications & History): conflicts without backend classification show Origin unknown; audit shows historical snapshot", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    conflicts: [
      {
        id: "conflict-1",
        existing_recommendation_id: "comp-1",
        existing_status: "PENDING",
        conflict_reason: "Same-day evidence changed",
        existing_fingerprint: "a".repeat(64),
        incoming_fingerprint: "b".repeat(64),
        detected_at: "2026-11-29T10:00:00Z",
        status: "OPEN",
      },
    ],
  });

  await page.goto("/#/notifications");
  await expect(page.getByText("Origin unknown").first()).toBeVisible();

  await page.goto("/#/history");
  await expect(page.getByText(/Record intact/i)).toBeVisible();
  await expect(page.getByLabel(/Origin unknown.*Freshness: Historical snapshot/i)).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

test("UI-10 (Analytics): forecast points show Forecast (estimate) and derived counts show Derived badge", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    forecastRuns: [
      {
        run_id: "run-u10",
        world_version: "w1",
        scenario_id: "u10",
        origin_date: "2026-11-29",
        model_id: "m_u10",
        algorithm_version: "ts@1.0",
        target_type: "OBSERVED_SALES",
        horizon_days: 2,
        row_count: 1,
        status: "ESTIMATE",
      },
    ],
    forecasts: [
      {
        forecast_id: "f-u10",
        run_id: "run-u10",
        model_id: "m_u10",
        algorithm_version: "ts@1.0",
        sku: "OIL-001",
        store_id: "ST-1",
        origin_date: "2026-11-29",
        target_date: "2026-11-30",
        point_forecast: "12.0000",
        p10: null,
        p90: null,
        status: "ESTIMATE",
        estimation_flag: "ESTIMATE",
        reason_codes: [],
      },
    ],
    inventoryRisks: [
      {
        risk_id: "r-u10",
        sku: "OIL-001",
        location_id: "ST-1",
        origin_date: "2026-11-29",
        risk_classification: "HIGH",
        opening_physical_stock: 10,
        opening_active_reservations: 2,
        opening_raw_atp: 8,
        reason_codes: [],
      },
    ],
  });

  await page.goto("/#/analytics");
  await expect(page.getByText("Forecast (estimate)").first()).toBeVisible();
  await expect(page.getByText("Derived", { exact: true }).first()).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

test("UI-10 (Responsive): classification badges do not overflow on 1440x900 or 375x812", async ({
  page,
}) => {
  const mock = await installMockApi(page);
  for (const vp of [
    { width: 1440, height: 900 },
    { width: 375, height: 812 },
  ]) {
    await page.setViewportSize(vp);
    for (const route of ["/#/decisions", "/#/notifications", "/#/history", "/#/analytics"]) {
      await page.goto(route);
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth + 1,
      );
      expect(overflow, `Overflow on ${route} at ${vp.width}x${vp.height}`).toBe(false);
    }
  }
  expect(mock.mutations).toHaveLength(0);
});
