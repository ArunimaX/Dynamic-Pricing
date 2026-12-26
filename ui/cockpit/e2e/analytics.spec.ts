import { expect, test } from "@playwright/test";
import { installMockApi } from "./fixtures";

const FORECAST_RUNS = [
  {
    run_id: "run-v2-0001",
    world_version: "w1-fixture",
    scenario_id: "analytics-e2e",
    origin_date: "2026-11-29",
    knowledge_cutoff: "2026-11-29T12:00:00Z",
    model_id: "demand_v2",
    algorithm_version: "ts@2.0.0",
    target_type: "OBSERVED_SALES",
    horizon_days: 4,
    row_count: 3,
    policy_version: "forecasting@1.0.0",
    calculation_version: "pipeline@1.0.0",
    evidence_fingerprint: "e".repeat(64),
    feature_fingerprint: "f".repeat(64),
    status: "ESTIMATE",
    created_at: "2026-11-29T12:00:00Z",
  },
];

// Intentional missing calendar date (2026-12-01) between Nov 30 and Dec 2
const FORECAST_POINTS = [
  {
    forecast_id: "fc-1",
    run_id: "run-v2-0001",
    model_id: "demand_v2",
    algorithm_version: "ts@2.0.0",
    sku: "SNK-004",
    store_id: "ST-M01",
    origin_date: "2026-11-29",
    horizon_step: 1,
    target_date: "2026-11-30",
    point_forecast: "18.0000",
    p10: "14.0000",
    p90: "22.0000",
    status: "ESTIMATE",
    estimation_flag: "ESTIMATE",
    reason_codes: [],
  },
  {
    forecast_id: "fc-2",
    run_id: "run-v2-0001",
    model_id: "demand_v2",
    algorithm_version: "ts@2.0.0",
    sku: "SNK-004",
    store_id: "ST-M01",
    origin_date: "2026-11-29",
    horizon_step: 3,
    target_date: "2026-12-02",
    point_forecast: "24.0000",
    p10: "19.0000",
    p90: "29.0000",
    status: "ESTIMATE",
    estimation_flag: "ESTIMATE",
    reason_codes: [],
  },
];

const INVENTORY_RISKS = [
  {
    risk_id: "risk-1",
    sku: "SNK-004",
    location_id: "ST-M01",
    origin_date: "2026-11-29",
    review_horizon_days: 7,
    lead_time_days: 3,
    opening_physical_stock: 42,
    opening_active_reservations: 10,
    opening_raw_atp: 32,
    inbound_included_qty: 20,
    inbound_excluded_delayed_qty: 5,
    stockout_prob_in_horizon: "0.6800",
    expected_lost_units: "12.50",
    expected_ending_inventory: "18.00",
    overstock_prob: "0.0200",
    expected_excess_units: "0.00",
    days_of_supply: "2.1",
    risk_classification: "HIGH",
    overstock_classification: "LOW",
    evidence_fingerprint: "a".repeat(64),
    reason_codes: ["LOW_DAYS_OF_SUPPLY"],
  },
  {
    risk_id: "risk-2",
    sku: "OIL-001",
    location_id: "WH-01",
    origin_date: "2026-11-29",
    review_horizon_days: 7,
    lead_time_days: 4,
    opening_physical_stock: 200,
    opening_active_reservations: 15,
    opening_raw_atp: 185,
    inbound_included_qty: 0,
    inbound_excluded_delayed_qty: 0,
    stockout_prob_in_horizon: "0.0400",
    expected_lost_units: "0.00",
    expected_ending_inventory: "140.00",
    overstock_prob: "0.1000",
    expected_excess_units: "0.00",
    days_of_supply: "16.5",
    risk_classification: "LOW",
    overstock_classification: "MODERATE",
    evidence_fingerprint: "b".repeat(64),
    reason_codes: [],
  },
];

const REPLENISHMENT_ESTIMATES = [
  {
    estimate_id: "rep-1",
    sku: "SNK-004",
    location_id: "ST-M01",
    origin_date: "2026-11-29",
    lead_time_days: 3,
    review_period_days: 7,
    inventory_position: 52,
    safety_stock_units: "15.00",
    reorder_point_units: "65.00",
    recommended_order_qty: 40,
    remaining_shortage_qty: 0,
    feasible: true,
    financial_status: "FINANCIALLY_BENEFICIAL",
    reason_codes: [],
  },
];

test("Analytics 1: Sidebar navigation, direct URL refresh, active state, and return to Decisions", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    products: [{ sku: "SNK-004", name: "Snack 4", category: "snacks", pack_size: "1", unit: "kg", current_price: "0.99", is_kvi: false }],
    forecastRuns: FORECAST_RUNS,
    forecasts: FORECAST_POINTS,
    inventoryRisks: INVENTORY_RISKS,
    replenishmentEstimates: REPLENISHMENT_ESTIMATES,
  });

  await page.goto("/#/decisions");
  await page.getByRole("link", { name: "Analytics" }).click();
  await expect(page).toHaveURL(/#\/analytics$/);
  await expect(page.getByRole("heading", { name: "Forecast & Inventory Analytics", level: 1 })).toBeVisible();
  await expect(page.getByRole("link", { name: "Analytics" })).toHaveAttribute("aria-current", "page");

  await page.reload();
  await expect(page).toHaveURL(/#\/analytics$/);
  await expect(page.getByRole("heading", { name: "Forecast & Inventory Analytics", level: 1 })).toBeVisible();

  await page.getByRole("link", { name: "Decisions", exact: true }).first().click();
  await expect(page).toHaveURL(/#\/decisions$/);
  expect(mock.mutations).toHaveLength(0);
});

test("Analytics 2: Valid forecast chart, missing-date gap warning, uncertainty band, and observed-demand disclosure", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    forecastRuns: FORECAST_RUNS,
    forecasts: FORECAST_POINTS,
    forecastPerformance: [
      {
        model_id: "demand_v2",
        algorithm_version: "ts@2.0.0",
        lifecycle_state: "CHAMPION",
        training_world: "w1-fixture",
        metrics: { wape: "0.142" },
      },
    ],
  });

  await page.goto("/#/analytics");
  await expect(page.getByRole("img", { name: /Forecasted demand by target date/i })).toBeVisible();
  await expect(page.getByText(/Uncertainty band \(p10–p90\)/i)).toBeVisible();
  await expect(page.getByText(/Observed historical demand: not exposed by backend/i)).toBeVisible();
  await expect(page.getByText("2026-12-01", { exact: true })).toBeVisible();
  await expect(page.getByText(/0\.142/)).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

test("Analytics 3: Empty, failed, and malformed forecast states never fabricate charts or zeros", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    forecastRuns: [],
    forecasts: [],
  });
  await page.goto("/#/analytics");
  await expect(page.getByText(/No forecast runs have been generated yet/i)).toBeVisible();
  await expect(page.getByText(/No forecast points match the current filters/i)).toBeVisible();
  await expect(page.getByRole("img", { name: /Forecasted demand/i })).toHaveCount(0);

  await page.unroute("**/api/**");
  await installMockApi(page, {
    forecastRunsStatus: 500,
    forecasts: { broken: true },
  });
  await page.reload();
  await expect(page.getByRole("alert").first()).toBeVisible();
  await expect(page.getByText("—").first()).toBeVisible();
  await expect(page.getByRole("img", { name: /Forecasted demand/i })).toHaveCount(0);
  expect(mock.mutations).toHaveLength(0);
});

test("Analytics 4: Inventory position, risk classifications, filtering, and partial section failure isolation", async ({
  page,
}) => {
  const mock = await installMockApi(page, {
    inventoryRisks: INVENTORY_RISKS,
    replenishmentEstimates: REPLENISHMENT_ESTIMATES,
  });

  await page.goto("/#/analytics");
  // Physical vs reservations vs raw ATP vs inbound clearly separated
  await expect(page.getByRole("columnheader", { name: "Physical stock" })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "Active reservations" })).toBeVisible();
  await expect(page.getByRole("columnheader", { name: "Raw ATP" })).toBeVisible();
  await expect(page.getByText("HIGH: 1")).toBeVisible();
  await expect(page.getByText("LOW: 1")).toBeVisible();

  // Filter by HIGH risk classification via server param
  await page.getByLabel("Filter inventory risk by classification").selectOption("HIGH");
  await expect(page.getByText("HIGH: 1")).toBeVisible();
  await expect(page.getByText("LOW: 1")).toHaveCount(0);

  // Partial failure: inventory-risks fails (500) while replenishment estimates still render!
  await page.unroute("**/api/**");
  await installMockApi(page, {
    inventoryRisksStatus: 500,
    replenishmentEstimates: REPLENISHMENT_ESTIMATES,
  });
  await page.reload();
  await expect(page.getByRole("alert").first()).toBeVisible();
  await expect(page.getByText("FINANCIALLY_BENEFICIAL")).toBeVisible();
  expect(mock.mutations).toHaveLength(0);
});

test("Analytics 5: Responsive desktop 1440x900 and mobile 375x812 with zero horizontal overflow", async ({
  page,
}) => {
  const consoleErrors: string[] = [];
  page.on("pageerror", (e) => consoleErrors.push(e.message));
  page.on("console", (m) => {
    if (m.type() === "error") consoleErrors.push(m.text());
  });

  const mock = await installMockApi(page, {
    forecastRuns: FORECAST_RUNS,
    forecasts: FORECAST_POINTS,
    inventoryRisks: INVENTORY_RISKS,
    replenishmentEstimates: REPLENISHMENT_ESTIMATES,
  });

  for (const vp of [
    { width: 1440, height: 900 },
    { width: 375, height: 812 },
  ]) {
    await page.setViewportSize(vp);
    await page.goto("/#/analytics");
    await expect(page.getByRole("heading", { name: "Forecast & Inventory Analytics", level: 1 })).toBeVisible();
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth > window.innerWidth + 1,
    );
    expect(overflow, `Horizontal overflow at ${vp.width}x${vp.height} on #/analytics`).toBe(false);
  }

  expect(mock.mutations).toHaveLength(0);
  expect(consoleErrors).toHaveLength(0);
});
