import assert from "node:assert/strict";
import { test } from "node:test";

import {
  buildDemandForecastSeries,
  parseFiniteDecimal,
  parseForecastPerformanceState,
  parseForecastRunsState,
  parseForecastsState,
  parseInventoryRisksState,
  parseReplenishmentState,
  summarizeRiskCounts,
} from "../src/lib/analyticsState.ts";

test("analytics: parseFiniteDecimal rejects null, empty, NaN, and malformed strings", () => {
  assert.equal(parseFiniteDecimal(null), null);
  assert.equal(parseFiniteDecimal(undefined), null);
  assert.equal(parseFiniteDecimal(""), null);
  assert.equal(parseFiniteDecimal("   "), null);
  assert.equal(parseFiniteDecimal("not-a-number"), null);
  assert.equal(parseFiniteDecimal(Number.NaN), null);
  assert.equal(parseFiniteDecimal("12.5000"), 12.5);
  assert.equal(parseFiniteDecimal(0), 0);
});

test("analytics: buildDemandForecastSeries refuses to sum competing forecast runs", () => {
  const parsed = parseForecastsState({
    loading: false,
    error: null,
    rawData: {
      items: [
        {
          forecast_id: "f1",
          run_id: "run-v1",
          model_id: "m_v1",
          sku: "SNK-004",
          store_id: "ST-M01",
          origin_date: "2026-11-29",
          target_date: "2026-11-30",
          point_forecast: "10.0000",
          p10: null,
          p90: null,
        },
        {
          forecast_id: "f2",
          run_id: "run-v2",
          model_id: "m_v2",
          sku: "SNK-004",
          store_id: "ST-M01",
          origin_date: "2026-11-29",
          target_date: "2026-11-30",
          point_forecast: "18.0000",
          p10: null,
          p90: null,
        },
      ],
      data_classification: "ESTIMATE",
    },
  });
  assert.equal(parsed.status, "available");

  // Unscoped across two runs -> MUST refuse to sum!
  const mixed = buildDemandForecastSeries(parsed.items, null, null);
  assert.equal(mixed.mixedRunsBlocked, true);
  assert.equal(mixed.totalPredictedUnits, null);
  assert.deepEqual(mixed.slots, []);

  // Scoped to single run -> exact value
  const single = buildDemandForecastSeries(parsed.items, "run-v2", "ST-M01");
  assert.equal(single.mixedRunsBlocked, false);
  assert.equal(single.totalPredictedUnits, 18);
  assert.equal(single.hasUncertaintyBands, false);
});

test("analytics: missing calendar dates become explicit null gaps, never zero", () => {
  const parsed = parseForecastsState({
    loading: false,
    error: null,
    rawData: {
      items: [
        {
          forecast_id: "f1",
          run_id: "run-1",
          model_id: "m1",
          sku: "OIL-001",
          store_id: "ST-1",
          origin_date: "2026-11-29",
          target_date: "2026-11-30",
          point_forecast: "10",
          p10: "8",
          p90: "12",
        },
        {
          forecast_id: "f2",
          run_id: "run-1",
          model_id: "m1",
          sku: "OIL-001",
          store_id: "ST-1",
          origin_date: "2026-11-29",
          target_date: "2026-12-02",
          point_forecast: "14",
          p10: "11",
          p90: "17",
        },
      ],
      data_classification: "ESTIMATE",
    },
  });
  const series = buildDemandForecastSeries(parsed.items, "run-1", "ST-1");
  assert.deepEqual(series.missingGapDates, ["2026-12-01"]);
  assert.equal(series.slots.length, 3);
  assert.equal(series.slots[1].value, null);
  assert.equal(series.slots[1].isMissingGap, true);
  assert.equal(series.hasUncertaintyBands, true);
  assert.equal(series.totalPredictedUnits, 24);
});

test("analytics: failed and malformed responses stay unavailable, never empty or zero", () => {
  const failed = parseInventoryRisksState({
    loading: false,
    rawData: null,
    error: "HTTP 500: Internal error",
    errorKind: "http",
  });
  assert.equal(failed.status, "unavailable");
  assert.equal(failed.items.length, 0);

  const malformedRoot = parseForecastRunsState({
    loading: false,
    rawData: { wrong_key: [] },
    error: null,
  });
  assert.equal(malformedRoot.status, "unavailable");
  assert.equal(malformedRoot.malformedCount, 1);

  const allBadRows = parseForecastsState({
    loading: false,
    rawData: { items: [{ forecast_id: "x" /* missing required fields */ }] },
    error: null,
  });
  assert.equal(allBadRows.status, "unavailable");
  assert.equal(allBadRows.malformedCount, 1);
});

test("analytics: partial malformed rows preserve valid records and surface warning", () => {
  const partial = parseInventoryRisksState({
    loading: false,
    error: null,
    rawData: {
      items: [
        {
          risk_id: "r1",
          sku: "OIL-001",
          location_id: "WH-01",
          origin_date: "2026-11-29",
          risk_classification: "HIGH",
          opening_physical_stock: 100,
          opening_active_reservations: 20,
          opening_raw_atp: 80,
          reason_codes: ["LOW_ATP"],
        },
        { bad: true },
      ],
      data_classification: "ESTIMATE",
    },
  });
  assert.equal(partial.status, "partial");
  assert.equal(partial.items.length, 1);
  assert.equal(partial.malformedCount, 1);
  assert.deepEqual(summarizeRiskCounts(partial.items), { HIGH: 1 });
});

test("analytics: refresh failure retains previously loaded items as stale", () => {
  const stale = parseReplenishmentState({
    loading: false,
    error: "HTTP 503: Unavailable",
    errorKind: "http",
    rawData: {
      items: [
        {
          estimate_id: "e1",
          sku: "OIL-001",
          location_id: "ST-1",
          origin_date: "2026-11-29",
          inventory_position: 50,
          recommended_order_qty: 25,
          feasible: true,
        },
      ],
      data_classification: "ESTIMATE",
    },
  });
  assert.equal(stale.isStale, true);
  assert.equal(stale.items.length, 1);
  assert.match(stale.bannerMessage ?? "", /previously loaded/i);
});

test("analytics: empty valid performance payload reports empty, not unavailable", () => {
  const empty = parseForecastPerformanceState({
    loading: false,
    error: null,
    rawData: { items: [], limit: 50, data_classification: "ESTIMATE" },
  });
  assert.equal(empty.status, "empty");
  assert.equal(empty.items.length, 0);
});
