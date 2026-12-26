/**
 * Pure validation, parsing, grouping, and state-classification helpers for
 * Phase 8D (UI-08: Forecast & Inventory-Risk Analytics).
 *
 * Zero framework/DOM imports so it runs directly under `node --test`.
 * Matches `api/main.py` read-only endpoints:
 *   - GET /api/forecast-runs
 *   - GET /api/forecasts
 *   - GET /api/forecast-performance
 *   - GET /api/inventory-risks
 *   - GET /api/replenishment-estimates
 */

export type AnalyticsSectionStatus =
  | "loading"
  | "available"
  | "empty"
  | "partial"
  | "unavailable";

export interface AnalyticsSectionState<T> {
  status: AnalyticsSectionStatus;
  isStale: boolean;
  items: T[];
  malformedCount: number;
  dataClassification: string | null;
  bannerMessage: string | null;
  errorMessage: string | null;
}

export interface ParsedForecastRun {
  run_id: string;
  world_version: string;
  scenario_id: string;
  origin_date: string;
  knowledge_cutoff: string | null;
  model_id: string;
  algorithm_version: string;
  target_type: string;
  horizon_days: number | null;
  row_count: number | null;
  policy_version: string | null;
  calculation_version: string | null;
  evidence_fingerprint: string | null;
  feature_fingerprint: string | null;
  status: string;
  created_at: string | null;
}

export interface ParsedForecastPoint {
  forecast_id: string;
  run_id: string;
  model_id: string;
  algorithm_version: string;
  sku: string;
  store_id: string;
  origin_date: string;
  horizon_step: number | null;
  target_date: string;
  point_forecast_raw: string;
  point_forecast: number;
  p10: number | null;
  p90: number | null;
  status: string;
  estimation_flag: string;
  reason_codes: string[];
}

export interface ParsedForecastPerformance {
  model_id: string;
  algorithm_version: string;
  lifecycle_state: string;
  training_world: string;
  metrics: Record<string, unknown>;
}

export interface ParsedInventoryRisk {
  risk_id: string;
  sku: string;
  location_id: string;
  origin_date: string;
  review_horizon_days: number | null;
  lead_time_days: number | null;
  opening_physical_stock: number | null;
  opening_active_reservations: number | null;
  opening_raw_atp: number | null;
  inbound_included_qty: number | null;
  inbound_excluded_delayed_qty: number | null;
  stockout_prob_before_replenishment: string | null;
  stockout_prob_in_horizon: string | null;
  shortage_prob_horizon_end: string | null;
  expected_lost_units: string | null;
  expected_shortage_days: string | null;
  earliest_stockout_date: string | null;
  expected_fill_rate: string | null;
  expected_ending_inventory: string | null;
  overstock_prob: string | null;
  expected_excess_units: string | null;
  days_of_supply: string | null;
  projected_carrying_cost: string | null;
  risk_classification: string;
  overstock_classification: string | null;
  policy_version: string | null;
  calculation_version: string | null;
  evidence_fingerprint: string | null;
  reason_codes: string[];
  created_at: string | null;
}

export interface ParsedReplenishmentEstimate {
  estimate_id: string;
  sku: string;
  location_id: string;
  origin_date: string;
  lead_time_days: number | null;
  review_period_days: number | null;
  target_cycle_service_level: string | null;
  expected_lead_time_demand: string | null;
  safety_stock_units: string | null;
  reorder_point_units: string | null;
  order_up_to_level: string | null;
  inventory_position: number | null;
  recommended_order_qty: number | null;
  remaining_shortage_qty: number | null;
  feasible: boolean | null;
  financial_status: string | null;
  policy_version: string | null;
  calculation_version: string | null;
  evidence_fingerprint: string | null;
  reason_codes: string[];
}

export interface DemandSeriesSlot {
  date: string;
  value: number | null;
  p10: number | null;
  p90: number | null;
  isMissingGap: boolean;
  pointCount: number;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return Boolean(v) && typeof v === "object" && !Array.isArray(v);
}

function asNonEmptyString(v: unknown): string | null {
  return typeof v === "string" && v.trim().length > 0 ? v.trim() : null;
}

function asOptionalString(v: unknown): string | null {
  return typeof v === "string" ? v : null;
}

function asFiniteInt(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && Number.isInteger(v) ? v : null;
}

export function parseFiniteDecimal(v: unknown): number | null {
  if (typeof v === "number") {
    return Number.isFinite(v) ? v : null;
  }
  if (typeof v === "string") {
    const trimmed = v.trim();
    if (!trimmed) return null;
    const n = Number(trimmed);
    return Number.isFinite(n) ? n : null;
  }
  return null;
}

function asStringArray(v: unknown): string[] {
  if (!Array.isArray(v)) return [];
  return v.filter((x): x is string => typeof x === "string");
}

function parseEnvelope(raw: unknown): {
  valid: boolean;
  items: unknown[];
  dataClassification: string | null;
} {
  if (!isPlainObject(raw) || !Array.isArray(raw.items)) {
    return { valid: false, items: [], dataClassification: null };
  }
  return {
    valid: true,
    items: raw.items,
    dataClassification: asNonEmptyString(raw.data_classification),
  };
}

function parseOneForecastRun(row: unknown): ParsedForecastRun | null {
  if (!isPlainObject(row)) return null;
  const runId = asNonEmptyString(row.run_id);
  const modelId = asNonEmptyString(row.model_id);
  const originDate = asNonEmptyString(row.origin_date);
  if (!runId || !modelId || !originDate) return null;
  return {
    run_id: runId,
    world_version: asNonEmptyString(row.world_version) ?? "—",
    scenario_id: asNonEmptyString(row.scenario_id) ?? "—",
    origin_date: originDate,
    knowledge_cutoff: asOptionalString(row.knowledge_cutoff),
    model_id: modelId,
    algorithm_version: asNonEmptyString(row.algorithm_version) ?? "—",
    target_type: asNonEmptyString(row.target_type) ?? "—",
    horizon_days: asFiniteInt(row.horizon_days),
    row_count: asFiniteInt(row.row_count),
    policy_version: asOptionalString(row.policy_version),
    calculation_version: asOptionalString(row.calculation_version),
    evidence_fingerprint: asOptionalString(row.evidence_fingerprint),
    feature_fingerprint: asOptionalString(row.feature_fingerprint),
    status: asNonEmptyString(row.status) ?? "UNKNOWN",
    created_at: asOptionalString(row.created_at),
  };
}

function parseOneForecastPoint(row: unknown): ParsedForecastPoint | null {
  if (!isPlainObject(row)) return null;
  const forecastId = asNonEmptyString(row.forecast_id);
  const runId = asNonEmptyString(row.run_id);
  const modelId = asNonEmptyString(row.model_id);
  const sku = asNonEmptyString(row.sku);
  const storeId = asNonEmptyString(row.store_id);
  const originDate = asNonEmptyString(row.origin_date);
  const targetDate = asNonEmptyString(row.target_date);
  const pointVal = parseFiniteDecimal(row.point_forecast);
  if (!forecastId || !runId || !modelId || !sku || !storeId || !originDate || !targetDate || pointVal === null) {
    return null;
  }
  return {
    forecast_id: forecastId,
    run_id: runId,
    model_id: modelId,
    algorithm_version: asNonEmptyString(row.algorithm_version) ?? "—",
    sku,
    store_id: storeId,
    origin_date: originDate,
    horizon_step: asFiniteInt(row.horizon_step),
    target_date: targetDate,
    point_forecast_raw: String(row.point_forecast),
    point_forecast: pointVal,
    p10: parseFiniteDecimal(row.p10),
    p90: parseFiniteDecimal(row.p90),
    status: asNonEmptyString(row.status) ?? "UNKNOWN",
    estimation_flag: asNonEmptyString(row.estimation_flag) ?? "ESTIMATE",
    reason_codes: asStringArray(row.reason_codes),
  };
}

function parseOnePerformance(row: unknown): ParsedForecastPerformance | null {
  if (!isPlainObject(row)) return null;
  const modelId = asNonEmptyString(row.model_id);
  if (!modelId) return null;
  return {
    model_id: modelId,
    algorithm_version: asNonEmptyString(row.algorithm_version) ?? "—",
    lifecycle_state: asNonEmptyString(row.lifecycle_state) ?? "—",
    training_world: asNonEmptyString(row.training_world) ?? "—",
    metrics: isPlainObject(row.metrics) ? row.metrics : {},
  };
}

function parseOneInventoryRisk(row: unknown): ParsedInventoryRisk | null {
  if (!isPlainObject(row)) return null;
  const riskId = asNonEmptyString(row.risk_id);
  const sku = asNonEmptyString(row.sku);
  const locationId = asNonEmptyString(row.location_id);
  const originDate = asNonEmptyString(row.origin_date);
  if (!riskId || !sku || !locationId || !originDate) return null;
  return {
    risk_id: riskId,
    sku,
    location_id: locationId,
    origin_date: originDate,
    review_horizon_days: asFiniteInt(row.review_horizon_days),
    lead_time_days: asFiniteInt(row.lead_time_days),
    opening_physical_stock: asFiniteInt(row.opening_physical_stock),
    opening_active_reservations: asFiniteInt(row.opening_active_reservations),
    opening_raw_atp: asFiniteInt(row.opening_raw_atp),
    inbound_included_qty: asFiniteInt(row.inbound_included_qty),
    inbound_excluded_delayed_qty: asFiniteInt(row.inbound_excluded_delayed_qty),
    stockout_prob_before_replenishment: asOptionalString(row.stockout_prob_before_replenishment),
    stockout_prob_in_horizon: asOptionalString(row.stockout_prob_in_horizon),
    shortage_prob_horizon_end: asOptionalString(row.shortage_prob_horizon_end),
    expected_lost_units: asOptionalString(row.expected_lost_units),
    expected_shortage_days: asOptionalString(row.expected_shortage_days),
    earliest_stockout_date: asOptionalString(row.earliest_stockout_date),
    expected_fill_rate: asOptionalString(row.expected_fill_rate),
    expected_ending_inventory: asOptionalString(row.expected_ending_inventory),
    overstock_prob: asOptionalString(row.overstock_prob),
    expected_excess_units: asOptionalString(row.expected_excess_units),
    days_of_supply: asOptionalString(row.days_of_supply),
    projected_carrying_cost: asOptionalString(row.projected_carrying_cost),
    risk_classification: asNonEmptyString(row.risk_classification) ?? "UNSPECIFIED",
    overstock_classification: asOptionalString(row.overstock_classification),
    policy_version: asOptionalString(row.policy_version),
    calculation_version: asOptionalString(row.calculation_version),
    evidence_fingerprint: asOptionalString(row.evidence_fingerprint),
    reason_codes: asStringArray(row.reason_codes),
    created_at: asOptionalString(row.created_at),
  };
}

function parseOneReplenishment(row: unknown): ParsedReplenishmentEstimate | null {
  if (!isPlainObject(row)) return null;
  const estimateId = asNonEmptyString(row.estimate_id);
  const sku = asNonEmptyString(row.sku);
  const locationId = asNonEmptyString(row.location_id);
  const originDate = asNonEmptyString(row.origin_date);
  if (!estimateId || !sku || !locationId || !originDate) return null;
  return {
    estimate_id: estimateId,
    sku,
    location_id: locationId,
    origin_date: originDate,
    lead_time_days: asFiniteInt(row.lead_time_days),
    review_period_days: asFiniteInt(row.review_period_days),
    target_cycle_service_level: asOptionalString(row.target_cycle_service_level),
    expected_lead_time_demand: asOptionalString(row.expected_lead_time_demand),
    safety_stock_units: asOptionalString(row.safety_stock_units),
    reorder_point_units: asOptionalString(row.reorder_point_units),
    order_up_to_level: asOptionalString(row.order_up_to_level),
    inventory_position: asFiniteInt(row.inventory_position),
    recommended_order_qty: asFiniteInt(row.recommended_order_qty),
    remaining_shortage_qty: asFiniteInt(row.remaining_shortage_qty),
    feasible: typeof row.feasible === "boolean" ? row.feasible : null,
    financial_status: asOptionalString(row.financial_status),
    policy_version: asOptionalString(row.policy_version),
    calculation_version: asOptionalString(row.calculation_version),
    evidence_fingerprint: asOptionalString(row.evidence_fingerprint),
    reason_codes: asStringArray(row.reason_codes),
  };
}

function classifyErrorMessage(error: string, errorKind?: string | null): string {
  switch (errorKind) {
    case "network":
      return "Unable to reach the API. Check that the backend server is running.";
    case "timeout":
      return "The request timed out before the server responded.";
    case "malformed":
      return "The server returned an invalid JSON payload.";
    default:
      return error;
  }
}

export function deriveSectionState<T>(
  input: {
    loading: boolean;
    rawData: unknown;
    error: string | null;
    errorKind?: string | null;
    label: string;
  },
  parseOne: (row: unknown) => T | null,
): AnalyticsSectionState<T> {
  const hasRaw = input.rawData !== null && input.rawData !== undefined;
  const friendlyErr = input.error ? classifyErrorMessage(input.error, input.errorKind) : null;

  if (input.loading && !hasRaw) {
    return {
      status: "loading",
      isStale: false,
      items: [],
      malformedCount: 0,
      dataClassification: null,
      bannerMessage: null,
      errorMessage: null,
    };
  }

  if (!hasRaw) {
    return {
      status: "unavailable",
      isStale: false,
      items: [],
      malformedCount: 0,
      dataClassification: null,
      bannerMessage: `${input.label} unavailable.`,
      errorMessage: friendlyErr,
    };
  }

  const envelope = parseEnvelope(input.rawData);
  if (!envelope.valid) {
    return {
      status: "unavailable",
      isStale: false,
      items: [],
      malformedCount: 1,
      dataClassification: null,
      bannerMessage: `${input.label} response could not be validated.`,
      errorMessage: friendlyErr ?? "Expected a response object containing an items array.",
    };
  }

  const items: T[] = [];
  let malformedCount = 0;
  for (const row of envelope.items) {
    const parsed = parseOne(row);
    if (parsed !== null) items.push(parsed);
    else malformedCount += 1;
  }

  if (envelope.items.length > 0 && items.length === 0) {
    return {
      status: "unavailable",
      isStale: Boolean(input.error),
      items: [],
      malformedCount,
      dataClassification: envelope.dataClassification,
      bannerMessage: `${input.label} records were malformed and could not be displayed.`,
      errorMessage: friendlyErr,
    };
  }

  if (input.error) {
    return {
      status: malformedCount > 0 ? "partial" : items.length === 0 ? "empty" : "available",
      isStale: true,
      items,
      malformedCount,
      dataClassification: envelope.dataClassification,
      bannerMessage: `Showing previously loaded ${input.label.toLowerCase()}. Refresh failed.`,
      errorMessage: friendlyErr,
    };
  }

  if (malformedCount > 0) {
    return {
      status: "partial",
      isStale: false,
      items,
      malformedCount,
      dataClassification: envelope.dataClassification,
      bannerMessage: `${malformedCount} malformed ${input.label.toLowerCase()} record${malformedCount === 1 ? "" : "s"} omitted.`,
      errorMessage: null,
    };
  }

  if (items.length === 0) {
    return {
      status: "empty",
      isStale: false,
      items: [],
      malformedCount: 0,
      dataClassification: envelope.dataClassification,
      bannerMessage: null,
      errorMessage: null,
    };
  }

  return {
    status: "available",
    isStale: false,
    items,
    malformedCount: 0,
    dataClassification: envelope.dataClassification,
    bannerMessage: null,
    errorMessage: null,
  };
}

export const parseForecastRunsState = (input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
}) => deriveSectionState({ ...input, label: "Forecast runs" }, parseOneForecastRun);

export const parseForecastsState = (input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
}) => deriveSectionState({ ...input, label: "Demand forecasts" }, parseOneForecastPoint);

export const parseForecastPerformanceState = (input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
}) => deriveSectionState({ ...input, label: "Model performance" }, parseOnePerformance);

export const parseInventoryRisksState = (input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
}) => deriveSectionState({ ...input, label: "Inventory risks" }, parseOneInventoryRisk);

export const parseReplenishmentState = (input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
}) => deriveSectionState({ ...input, label: "Replenishment estimates" }, parseOneReplenishment);

function addUtcDays(isoDate: string, days: number): string {
  const [y, m, d] = isoDate.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d + days));
  return dt.toISOString().slice(0, 10);
}

/**
 * Build a chronologically ordered demand forecast series for a SINGLE `run_id`.
 * Never sums across competing forecast runs/models!
 * Missing calendar dates inside `[minDate, maxDate]` are preserved as `value: null, isMissingGap: true`
 * rather than silently filled with zero.
 */
export function buildDemandForecastSeries(
  points: ParsedForecastPoint[],
  selectedRunId: string | null,
  selectedStoreId?: string | null,
): {
  slots: DemandSeriesSlot[];
  missingGapDates: string[];
  hasUncertaintyBands: boolean;
  totalPredictedUnits: number | null;
  mixedRunsBlocked: boolean;
} {
  const scoped = points.filter((pt) => {
    if (selectedRunId && pt.run_id !== selectedRunId) return false;
    if (selectedStoreId && pt.store_id !== selectedStoreId) return false;
    return true;
  });

  if (scoped.length === 0) {
    return {
      slots: [],
      missingGapDates: [],
      hasUncertaintyBands: false,
      totalPredictedUnits: null,
      mixedRunsBlocked: false,
    };
  }

  const runIds = new Set(scoped.map((pt) => pt.run_id));
  if (runIds.size > 1) {
    return {
      slots: [],
      missingGapDates: [],
      hasUncertaintyBands: false,
      totalPredictedUnits: null,
      mixedRunsBlocked: true,
    };
  }

  const byDate = new Map<string, { sum: number; p10Sum: number; p90Sum: number; allBands: boolean; count: number }>();
  for (const pt of scoped) {
    const existing = byDate.get(pt.target_date) ?? {
      sum: 0,
      p10Sum: 0,
      p90Sum: 0,
      allBands: true,
      count: 0,
    };
    existing.sum += pt.point_forecast;
    existing.count += 1;
    if (pt.p10 !== null && pt.p90 !== null) {
      existing.p10Sum += pt.p10;
      existing.p90Sum += pt.p90;
    } else {
      existing.allBands = false;
    }
    byDate.set(pt.target_date, existing);
  }

  const sortedDates = Array.from(byDate.keys()).sort();
  const minDate = sortedDates[0];
  const maxDate = sortedDates[sortedDates.length - 1];
  const slots: DemandSeriesSlot[] = [];
  const missingGapDates: string[] = [];

  let cursor = minDate;
  let guard = 0;
  let total = 0;
  let hasBands = true;

  while (cursor <= maxDate && guard < 366) {
    const bucket = byDate.get(cursor);
    if (!bucket) {
      slots.push({ date: cursor, value: null, p10: null, p90: null, isMissingGap: true, pointCount: 0 });
      missingGapDates.push(cursor);
    } else {
      total += bucket.sum;
      if (!bucket.allBands) hasBands = false;
      slots.push({
        date: cursor,
        value: bucket.sum,
        p10: bucket.allBands ? bucket.p10Sum : null,
        p90: bucket.allBands ? bucket.p90Sum : null,
        isMissingGap: false,
        pointCount: bucket.count,
      });
    }
    cursor = addUtcDays(cursor, 1);
    guard += 1;
  }

  return {
    slots,
    missingGapDates,
    hasUncertaintyBands: hasBands && slots.some((s) => s.p10 !== null && s.p90 !== null),
    totalPredictedUnits: total,
    mixedRunsBlocked: false,
  };
}

/**
 * Derive authoritative row counts grouped by the backend's `risk_classification`.
 * Never invents risk scores, probabilities, or thresholds.
 */
export function summarizeRiskCounts(rows: ParsedInventoryRisk[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const r of rows) {
    const key = r.risk_classification || "UNSPECIFIED";
    counts[key] = (counts[key] ?? 0) + 1;
  }
  return counts;
}
