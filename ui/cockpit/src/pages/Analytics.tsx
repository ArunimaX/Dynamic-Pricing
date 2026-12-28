import { useEffect, useMemo, useState } from "react";
import { api } from "../api";
import { DataClassificationBadge } from "../components/DataClassificationBadge";
import { ClassificationBadge } from "../components/provenance";
import { formatDecimal } from "../format";
import {
  buildDemandForecastSeries,
  parseForecastPerformanceState,
  parseForecastRunsState,
  parseForecastsState,
  parseInventoryRisksState,
  parseReplenishmentState,
  summarizeRiskCounts,
  type AnalyticsSectionState,
  type DemandSeriesSlot,
} from "../lib/analyticsState";
import { useApi } from "../useApi";

const RISK_FILTER_OPTIONS = [
  "ALL",
  "CRITICAL",
  "HIGH",
  "MODERATE",
  "LOW",
  "INSUFFICIENT_EVIDENCE",
] as const;

function riskBadgeClasses(classification: string): string {
  switch (classification.toUpperCase()) {
    case "CRITICAL":
    case "HIGH":
      return "bg-[#fdf2f4] text-[#a13447]";
    case "MODERATE":
      return "bg-[#fff2da] text-[#805118]";
    case "LOW":
      return "bg-[#e7f5ef] text-[#18766f]";
    default:
      return "bg-[#edf1f6] text-[#536075]";
  }
}

function SectionBanner<T>({
  state,
  onRetry,
}: {
  state: AnalyticsSectionState<T>;
  onRetry: () => void;
}) {
  if (!state.bannerMessage && !state.errorMessage) return null;
  const isError = state.status === "unavailable";
  return (
    <div
      role={isError ? "alert" : "status"}
      className={`flex flex-wrap items-center justify-between gap-[10px] rounded-[8px] border border-solid px-[12px] py-[9px] text-[12px] leading-[18px] ${
        isError
          ? "border-[#ebcdd3] bg-[#fdf2f4] text-[#a13447]"
          : "border-[#f2d39c] bg-[#fff2da] text-[#805118]"
      }`}
    >
      <div className="flex flex-col gap-[2px]">
        <span className="font-semibold">{state.bannerMessage}</span>
        {state.errorMessage && <span className="text-[11px]">{state.errorMessage}</span>}
      </div>
      <button
        type="button"
        onClick={onRetry}
        className="cursor-pointer rounded-[6px] border border-solid border-current/30 bg-white px-[10px] py-[4px] text-[11px] font-semibold hover:bg-[#f7f9fc]"
      >
        Retry
      </button>
    </div>
  );
}

function AnalyticsKpiCard({
  label,
  value,
  sub,
}: {
  label: string;
  value: string;
  sub: string;
}) {
  return (
    <div className="flex flex-col gap-[5px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px]">
      <span className="text-[12px] font-medium leading-[18px] text-[#536075]">{label}</span>
      <span className="text-[26px] font-semibold leading-[32px] tabular-nums text-[#171e31]">
        {value}
      </span>
      <span className="text-[11px] leading-[16px] text-[#68748a]">{sub}</span>
    </div>
  );
}

/**
 * Accessible inline SVG line chart for forecasted demand.
 * Explicitly breaks the line on missing dates (never interpolates across gaps or treats missing as zero).
 * Renders uncertainty band ONLY when backend returns non-null p10 and p90 values.
 */
function DemandForecastSvgChart({
  slots,
  hasUncertaintyBands,
  missingGapDates,
  modelLabel,
  storeLabel,
}: {
  slots: DemandSeriesSlot[];
  hasUncertaintyBands: boolean;
  missingGapDates: string[];
  modelLabel: string;
  storeLabel: string;
}) {
  const width = 760;
  const height = 240;
  const padLeft = 52;
  const padRight = 24;
  const padTop = 20;
  const padBottom = 42;
  const innerW = width - padLeft - padRight;
  const innerH = height - padTop - padBottom;

  const numericValues: number[] = [];
  for (const s of slots) {
    if (s.value !== null) numericValues.push(s.value);
    if (hasUncertaintyBands && s.p10 !== null) numericValues.push(s.p10);
    if (hasUncertaintyBands && s.p90 !== null) numericValues.push(s.p90);
  }
  const maxVal = Math.max(1, ...numericValues);
  const yMax = Math.ceil(maxVal * 1.15);

  const xFor = (idx: number) =>
    slots.length <= 1 ? padLeft + innerW / 2 : padLeft + (idx / (slots.length - 1)) * innerW;
  const yFor = (val: number) => padTop + innerH - (val / yMax) * innerH;

  // Build disconnected SVG path segments so missing calendar days show visible breaks.
  const lineSegments: string[] = [];
  let currentPath: string[] = [];
  slots.forEach((slot, idx) => {
    if (slot.value === null) {
      if (currentPath.length > 0) {
        lineSegments.push(currentPath.join(" "));
        currentPath = [];
      }
      return;
    }
    const cmd = currentPath.length === 0 ? "M" : "L";
    currentPath.push(`${cmd} ${xFor(idx).toFixed(1)} ${yFor(slot.value).toFixed(1)}`);
  });
  if (currentPath.length > 0) lineSegments.push(currentPath.join(" "));

  // Build disconnected p10–p90 band polygons when supplied.
  const bandPolygons: string[] = [];
  if (hasUncertaintyBands) {
    let seg: { idx: number; p10: number; p90: number }[] = [];
    const flush = () => {
      if (seg.length >= 2) {
        const upper = seg.map((p) => `${xFor(p.idx).toFixed(1)},${yFor(p.p90).toFixed(1)}`);
        const lower = [...seg]
          .reverse()
          .map((p) => `${xFor(p.idx).toFixed(1)},${yFor(p.p10).toFixed(1)}`);
        bandPolygons.push([...upper, ...lower].join(" "));
      }
      seg = [];
    };
    slots.forEach((slot, idx) => {
      if (slot.p10 !== null && slot.p90 !== null) {
        seg.push({ idx, p10: slot.p10, p90: slot.p90 });
      } else {
        flush();
      }
    });
    flush();
  }

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((f) => Math.round(yMax * f));

  return (
    <div className="flex flex-col gap-[8px]">
      <div className="flex flex-wrap items-center justify-between gap-[8px] text-[11px] text-[#536075]">
        <div className="flex flex-wrap items-center gap-[12px]">
          <span className="inline-flex items-center gap-[6px]">
            <span className="inline-block h-[2px] w-[16px] bg-[#3b4db6]" />
            <span>Forecast point estimate (units) · {modelLabel}</span>
          </span>
          {hasUncertaintyBands && (
            <span className="inline-flex items-center gap-[6px]">
              <span className="inline-block h-[10px] w-[14px] rounded-[2px] bg-[#e9edff] border border-solid border-[#c7d0ff]" />
              <span>Uncertainty band (p10–p90)</span>
            </span>
          )}
          <span className="inline-flex items-center gap-[6px] text-[#68748a]">
            <span className="inline-block h-[2px] w-[12px] border-0 border-t border-dashed border-[#a13447]" />
            <span>Observed historical demand: not exposed by backend</span>
          </span>
        </div>
        <span className="font-medium text-[#68748a]">Scope: {storeLabel}</span>
      </div>

      <div className="w-full overflow-x-auto rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] p-[8px]">
        <svg
          role="img"
          aria-labelledby="forecast-chart-title forecast-chart-desc"
          viewBox={`0 0 ${width} ${height}`}
          className="h-auto w-full min-w-[420px] max-w-[920px]"
        >
          <title id="forecast-chart-title">Forecasted demand by target date ({modelLabel})</title>
          <desc id="forecast-chart-desc">
            Line chart displaying predicted demand in units for {storeLabel} from {slots[0]?.date} to{" "}
            {slots[slots.length - 1]?.date}. Observed historical demand is unavailable from the backend.
            {missingGapDates.length > 0
              ? ` Missing forecast dates: ${missingGapDates.join(", ")}.`
              : ""}
          </desc>

          {/* Horizontal gridlines & Y-axis labels */}
          {yTicks.map((tick) => {
            const y = yFor(tick);
            return (
              <g key={tick}>
                <line
                  x1={padLeft}
                  y1={y}
                  x2={width - padRight}
                  y2={y}
                  stroke="#e2e7f0"
                  strokeWidth="1"
                />
                <text
                  x={padLeft - 8}
                  y={y + 4}
                  textAnchor="end"
                  fontSize="11"
                  fill="#68748a"
                >
                  {tick}
                </text>
              </g>
            );
          })}

          {/* Y-axis unit label */}
          <text
            x={14}
            y={padTop + innerH / 2}
            textAnchor="middle"
            fontSize="10"
            fill="#68748a"
            transform={`rotate(-90 14 ${padTop + innerH / 2})`}
          >
            Units
          </text>

          {/* Optional p10–p90 uncertainty band */}
          {bandPolygons.map((pts, i) => (
            <polygon key={`band-${i}`} points={pts} fill="#e9edff" opacity="0.85" />
          ))}

          {/* Forecast line segments (broken on missing calendar dates) */}
          {lineSegments.map((d, i) => (
            <path
              key={`seg-${i}`}
              d={d}
              fill="none"
              stroke="#3b4db6"
              strokeWidth="2.5"
              strokeDasharray="6 3"
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          ))}

          {/* Data points & X-axis labels */}
          {slots.map((slot, idx) => {
            const x = xFor(idx);
            const showLabel =
              slots.length <= 10 || idx === 0 || idx === slots.length - 1 || idx % Math.ceil(slots.length / 8) === 0;
            return (
              <g key={slot.date}>
                {slot.value !== null ? (
                  <circle cx={x} cy={yFor(slot.value)} r="4" fill="#3b4db6" stroke="#ffffff" strokeWidth="1.5">
                    <title>{`${slot.date}: ${slot.value.toFixed(2)} forecast units (ESTIMATE)`}</title>
                  </circle>
                ) : (
                  <g>
                    <line
                      x1={x}
                      y1={padTop}
                      x2={x}
                      y2={padTop + innerH}
                      stroke="#ebcdd3"
                      strokeDasharray="3 3"
                      strokeWidth="1"
                    />
                    <text x={x} y={padTop + 12} textAnchor="middle" fontSize="9" fill="#a13447">
                      missing
                    </text>
                  </g>
                )}
                {showLabel && (
                  <text
                    x={x}
                    y={height - 14}
                    textAnchor="middle"
                    fontSize="10"
                    fill="#536075"
                  >
                    {slot.date.slice(5)}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
      </div>

      {missingGapDates.length > 0 && (
        <p className="text-[11px] text-[#805118]">
          Missing period{missingGapDates.length === 1 ? "" : "s"} detected (not treated as zero demand):{" "}
          <strong>{missingGapDates.join(", ")}</strong>
        </p>
      )}
    </div>
  );
}

/**
 * Dedicated read-only Forecast & Inventory-Risk Analytics page (`#/analytics`, Phase 8D / UI-08).
 * Strictly informational: the Commercial Decision Agent remains the sole user-facing decision authority.
 */
export function Analytics() {
  const [selectedSku, setSelectedSku] = useState<string>("");
  const [selectedStore, setSelectedStore] = useState<string>("");
  const [selectedRunId, setSelectedRunId] = useState<string>("");
  const [riskLocation, setRiskLocation] = useState<string>("");
  const [riskFilter, setRiskFilter] = useState<string>("ALL");

  const products = useApi(() => api.products(), []);
  const forecastRuns = useApi(() => api.forecasting.runs({ limit: 50 }), []);
  const forecastPerf = useApi(() => api.forecasting.performance({ limit: 50 }), []);
  const forecasts = useApi(
    () =>
      api.forecasting.forecasts({
        sku: selectedSku || undefined,
        store_id: selectedStore || undefined,
        limit: 500,
      }),
    [selectedSku, selectedStore],
  );
  const invSummary = useApi(() => api.inventory.summary(), []);
  const invRisks = useApi(
    () =>
      api.inventory.risks({
        sku: selectedSku || undefined,
        location_id: riskLocation || undefined,
        risk_classification: riskFilter === "ALL" ? undefined : riskFilter,
        limit: 200,
      }),
    [selectedSku, riskLocation, riskFilter],
  );
  const replenishment = useApi(
    () =>
      api.inventory.replenishmentEstimates({
        sku: selectedSku || undefined,
        location_id: riskLocation || undefined,
        limit: 200,
      }),
    [selectedSku, riskLocation],
  );

  const runsState = useMemo(
    () =>
      parseForecastRunsState({
        loading: forecastRuns.loading,
        rawData: forecastRuns.data,
        error: forecastRuns.error,
        errorKind: forecastRuns.errorKind,
      }),
    [forecastRuns.loading, forecastRuns.data, forecastRuns.error, forecastRuns.errorKind],
  );

  const perfState = useMemo(
    () =>
      parseForecastPerformanceState({
        loading: forecastPerf.loading,
        rawData: forecastPerf.data,
        error: forecastPerf.error,
        errorKind: forecastPerf.errorKind,
      }),
    [forecastPerf.loading, forecastPerf.data, forecastPerf.error, forecastPerf.errorKind],
  );

  const fcState = useMemo(
    () =>
      parseForecastsState({
        loading: forecasts.loading,
        rawData: forecasts.data,
        error: forecasts.error,
        errorKind: forecasts.errorKind,
      }),
    [forecasts.loading, forecasts.data, forecasts.error, forecasts.errorKind],
  );

  const riskState = useMemo(
    () =>
      parseInventoryRisksState({
        loading: invRisks.loading,
        rawData: invRisks.data,
        error: invRisks.error,
        errorKind: invRisks.errorKind,
      }),
    [invRisks.loading, invRisks.data, invRisks.error, invRisks.errorKind],
  );

  const replState = useMemo(
    () =>
      parseReplenishmentState({
        loading: replenishment.loading,
        rawData: replenishment.data,
        error: replenishment.error,
        errorKind: replenishment.errorKind,
      }),
    [replenishment.loading, replenishment.data, replenishment.error, replenishment.errorKind],
  );

  // Distinct runs appearing in loaded forecasts (plus runs list).
  const availableRunIds = useMemo(() => {
    const ids = new Set<string>();
    for (const r of runsState.items) ids.add(r.run_id);
    for (const f of fcState.items) ids.add(f.run_id);
    return Array.from(ids);
  }, [runsState.items, fcState.items]);

  const runById = useMemo(
    () => Object.fromEntries(runsState.items.map((r) => [r.run_id, r])),
    [runsState.items],
  );

  // Automatically pick the first available run so competing model runs are NEVER summed.
  useEffect(() => {
    if (availableRunIds.length === 0) {
      if (selectedRunId) setSelectedRunId("");
      return;
    }
    if (!selectedRunId || !availableRunIds.includes(selectedRunId)) {
      setSelectedRunId(availableRunIds[0]);
    }
  }, [availableRunIds, selectedRunId]);

  const availableSkus = useMemo(() => {
    const set = new Set<string>();
    for (const p of products.data ?? []) if (p.sku) set.add(p.sku);
    for (const f of fcState.items) set.add(f.sku);
    for (const r of riskState.items) set.add(r.sku);
    for (const rep of replState.items) set.add(rep.sku);
    return Array.from(set).sort();
  }, [products.data, fcState.items, riskState.items, replState.items]);

  const availableStores = useMemo(() => {
    const set = new Set<string>();
    for (const f of fcState.items) set.add(f.store_id);
    return Array.from(set).sort();
  }, [fcState.items]);

  const availableLocations = useMemo(() => {
    const set = new Set<string>();
    for (const r of riskState.items) set.add(r.location_id);
    for (const rep of replState.items) set.add(rep.location_id);
    return Array.from(set).sort();
  }, [riskState.items, replState.items]);

  const series = useMemo(
    () => buildDemandForecastSeries(fcState.items, selectedRunId || null, selectedStore || null),
    [fcState.items, selectedRunId, selectedStore],
  );

  const distinctForecastSkus = useMemo(
    () => new Set(fcState.items.map((f) => f.sku)).size,
    [fcState.items],
  );
  const distinctForecastStores = useMemo(
    () => new Set(fcState.items.map((f) => f.store_id)).size,
    [fcState.items],
  );
  const latestRun = runsState.items[0] ?? null;
  const activeRunMeta = selectedRunId ? runById[selectedRunId] ?? null : latestRun;

  const riskCounts = useMemo(() => summarizeRiskCounts(riskState.items), [riskState.items]);

  const invCommittedUnits =
    invSummary.data && !invSummary.error && typeof invSummary.data.active_committed_units === "number"
      ? invSummary.data.active_committed_units
      : null;

  const formatCountKpi = (status: string, value: number | null) => {
    if (status === "loading") return "…";
    if (value === null || status === "unavailable") return "—";
    return String(value);
  };

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      {/* Page Header */}
      <div className="flex flex-col gap-[12px] sm:flex-row sm:items-end sm:justify-between">
        <div className="flex min-w-0 flex-col gap-[5px] sm:flex-1">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            Forecast &amp; Inventory Analytics
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Read-only demand forecasts, location-level stock positions, and backend-assessed inventory risks. Informational only — decisions remain inside{" "}
            <a href="#/decisions" className="font-semibold text-[#293d9e] no-underline hover:underline">
              Decisions
            </a>
            .
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-[8px]">
          <ClassificationBadge
            value={fcState.dataClassification ?? runsState.dataClassification ?? null}
            isStale={fcState.isStale || runsState.isStale}
            sourceRef={activeRunMeta ? `run ${activeRunMeta.model_id}` : null}
            timestamp={activeRunMeta?.origin_date ?? null}
          />
          <span className="inline-flex rounded-full bg-[#edf1f6] px-[10px] py-[4px] text-[11px] font-semibold text-[#536075]">
            Read-only
          </span>
        </div>
      </div>

      {/* Shared SKU filter */}
      <div className="flex flex-wrap items-end gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[12px]">
        <label className="flex flex-col gap-[4px] text-[11px] font-semibold text-[#536075]">
          <span>SKU filter (server query)</span>
          <select
            aria-label="Filter analytics by SKU"
            value={selectedSku}
            onChange={(e) => setSelectedSku(e.target.value)}
            className="min-w-[160px] rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[6px] font-sans text-[12px] font-medium text-[#171e31]"
          >
            <option value="">All SKUs</option>
            {availableSkus.map((sku) => (
              <option key={sku} value={sku}>
                {sku}
              </option>
            ))}
          </select>
        </label>
        <p className="text-[11px] leading-[16px] text-[#68748a]">
          Applies exact backend <code className="font-mono text-[11px]">?sku=</code> filtering to forecasts, inventory risks, and replenishment estimates. Category filtering is not supported by these backend endpoints.
        </p>
      </div>

      {/* ================================================================= */}
      {/* 1. FORECAST OVERVIEW                                              */}
      {/* ================================================================= */}
      <section aria-labelledby="section-forecast-overview" className="flex flex-col gap-[12px]">
        <div className="flex flex-wrap items-center justify-between gap-[8px]">
          <h2 id="section-forecast-overview" className="text-[20px] font-semibold leading-[26px] text-[#171e31]">
            Forecast Overview
          </h2>
          <span className="text-[12px] text-[#68748a]">
            {latestRun ? `Latest origin: ${latestRun.origin_date}` : "No forecast origin loaded"}
          </span>
        </div>

        <SectionBanner state={runsState} onRetry={() => forecastRuns.reload()} />

        <div className="grid grid-cols-1 gap-[12px] sm:grid-cols-2 xl:grid-cols-4">
          <AnalyticsKpiCard
            label="Forecast runs loaded"
            value={formatCountKpi(runsState.status, runsState.status === "unavailable" ? null : runsState.items.length)}
            sub={runsState.status === "empty" ? "No forecast runs returned" : "GET /api/forecast-runs"}
          />
          <AnalyticsKpiCard
            label="SKUs in loaded forecasts"
            value={formatCountKpi(fcState.status, fcState.status === "unavailable" ? null : distinctForecastSkus)}
            sub={fcState.status === "empty" ? "No forecast rows returned" : "Distinct SKU count"}
          />
          <AnalyticsKpiCard
            label="Stores in loaded forecasts"
            value={formatCountKpi(fcState.status, fcState.status === "unavailable" ? null : distinctForecastStores)}
            sub="Distinct store_id count"
          />
          <AnalyticsKpiCard
            label="Forecast horizon"
            value={
              runsState.status === "loading"
                ? "…"
                : activeRunMeta?.horizon_days != null
                  ? `${activeRunMeta.horizon_days} days`
                  : "—"
            }
            sub={activeRunMeta ? `Target: ${activeRunMeta.target_type}` : "From selected run"}
          />
        </div>

        {/* Forecast Runs & Model Performance */}
        <div className="grid grid-cols-1 gap-[14px] xl:grid-cols-2">
          <div className="flex flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]">
            <h3 className="text-[15px] font-semibold text-[#171e31]">Forecast generation runs &amp; evidence</h3>
            {runsState.status === "loading" && (
              <p className="text-[13px] text-[#536075]">Loading forecast runs…</p>
            )}
            {runsState.status === "empty" && (
              <p className="text-[13px] text-[#536075]">No forecast runs have been generated yet.</p>
            )}
            {runsState.items.length > 0 && (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[520px] border-collapse text-left text-[12px]">
                  <thead>
                    <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                      <th className="px-[8px] py-[6px] font-semibold">Model</th>
                      <th className="px-[8px] py-[6px] font-semibold">Origin</th>
                      <th className="px-[8px] py-[6px] font-semibold">Horizon</th>
                      <th className="px-[8px] py-[6px] font-semibold">Rows</th>
                      <th className="px-[8px] py-[6px] font-semibold">Fingerprint</th>
                    </tr>
                  </thead>
                  <tbody>
                    {runsState.items.map((r) => (
                      <tr key={r.run_id} className="border-0 border-b border-solid border-[#f1f4f9] text-[#171e31]">
                        <td className="px-[8px] py-[7px]">
                          <div className="font-semibold">{r.model_id}</div>
                          <div className="font-mono text-[10px] text-[#68748a]">{r.run_id.slice(0, 8)}…</div>
                        </td>
                        <td className="px-[8px] py-[7px] whitespace-nowrap">{r.origin_date}</td>
                        <td className="px-[8px] py-[7px]">{r.horizon_days != null ? `${r.horizon_days}d` : "—"}</td>
                        <td className="px-[8px] py-[7px]">{r.row_count ?? "—"}</td>
                        <td className="px-[8px] py-[7px] font-mono text-[10px] text-[#536075]">
                          {r.evidence_fingerprint ? `${r.evidence_fingerprint.slice(0, 10)}…` : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="flex flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]">
            <h3 className="text-[15px] font-semibold text-[#171e31]">Model performance metrics</h3>
            <SectionBanner state={perfState} onRetry={() => forecastPerf.reload()} />
            {perfState.status === "loading" && (
              <p className="text-[13px] text-[#536075]">Loading forecast model metrics…</p>
            )}
            {perfState.status === "empty" && (
              <p className="text-[13px] text-[#536075]">
                No forecast accuracy or backtest metrics were returned by{" "}
                <code className="font-mono text-[12px]">GET /api/forecast-performance</code>. Accuracy is intentionally not fabricated.
              </p>
            )}
            {perfState.items.length > 0 && (
              <div className="flex flex-col gap-[8px]">
                {perfState.items.map((m) => (
                  <div
                    key={m.model_id}
                    className="rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] p-[10px] text-[12px]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-[6px]">
                      <span className="font-semibold text-[#171e31]">{m.model_id}</span>
                      <span className="rounded-full bg-[#e9edff] px-[8px] py-[1px] text-[10px] font-semibold text-[#293d9e]">
                        {m.lifecycle_state}
                      </span>
                    </div>
                    <p className="mt-[2px] text-[11px] text-[#68748a]">
                      {m.algorithm_version} · world {m.training_world}
                    </p>
                    {Object.keys(m.metrics).length > 0 ? (
                      <div className="mt-[6px] flex flex-wrap gap-[10px] text-[11px] text-[#4c5568]">
                        {Object.entries(m.metrics).map(([k, v]) => (
                          <span key={k}>
                            <strong>{k}:</strong> {String(v)}
                          </span>
                        ))}
                      </div>
                    ) : (
                      <p className="mt-[4px] text-[11px] text-[#68748a]">No metrics recorded for this model.</p>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </section>

      {/* ================================================================= */}
      {/* 2. DEMAND TRENDS                                                  */}
      {/* ================================================================= */}
      <section
        aria-labelledby="section-demand-trends"
        className="flex flex-col gap-[14px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]"
      >
        <div className="flex flex-col gap-[10px] sm:flex-row sm:items-end sm:justify-between">
          <div>
            <h2 id="section-demand-trends" className="text-[20px] font-semibold leading-[26px] text-[#171e31]">
              Demand Trends (Forecast Series)
            </h2>
            <p className="text-[12px] leading-[18px] text-[#536075]">
              Displays predicted demand for a single model run so competing runs are never double-counted. Historical observed sales are not exposed by the backend.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-[8px]">
            <label className="flex flex-col gap-[3px] text-[10px] font-semibold text-[#68748a]">
              <span>Forecast run / model</span>
              <select
                aria-label="Select forecast run"
                value={selectedRunId}
                onChange={(e) => setSelectedRunId(e.target.value)}
                disabled={availableRunIds.length === 0}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[5px] font-sans text-[12px] font-medium text-[#171e31]"
              >
                {availableRunIds.length === 0 && <option value="">No runs</option>}
                {availableRunIds.map((rid) => {
                  const meta = runById[rid];
                  return (
                    <option key={rid} value={rid}>
                      {meta ? `${meta.model_id} (${meta.origin_date})` : rid.slice(0, 8)}
                    </option>
                  );
                })}
              </select>
            </label>

            <label className="flex flex-col gap-[3px] text-[10px] font-semibold text-[#68748a]">
              <span>Store</span>
              <select
                aria-label="Filter forecasts by store"
                value={selectedStore}
                onChange={(e) => setSelectedStore(e.target.value)}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[5px] font-sans text-[12px] font-medium text-[#171e31]"
              >
                <option value="">All stores (sum within run)</option>
                {availableStores.map((st) => (
                  <option key={st} value={st}>
                    {st}
                  </option>
                ))}
              </select>
            </label>
          </div>
        </div>

        <SectionBanner state={fcState} onRetry={() => forecasts.reload()} />

        {fcState.status === "loading" && (
          <p className="text-[13px] text-[#536075]">Loading demand forecasts…</p>
        )}

        {fcState.status === "empty" && (
          <div className="rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] p-[16px] text-[13px] text-[#536075]">
            No forecast points match the current filters.
          </div>
        )}

        {series.mixedRunsBlocked && (
          <div className="rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[12px] text-[12px] text-[#805118]">
            Multiple forecast runs are present. Select a single run above to view the chart without double-counting.
          </div>
        )}

        {!series.mixedRunsBlocked && series.slots.length > 0 && (
          <>
            <DemandForecastSvgChart
              slots={series.slots}
              hasUncertaintyBands={series.hasUncertaintyBands}
              missingGapDates={series.missingGapDates}
              modelLabel={activeRunMeta?.model_id ?? selectedRunId.slice(0, 8)}
              storeLabel={selectedStore || "All stores in selected run"}
            />

            <div className="overflow-x-auto">
              <table className="w-full min-w-[600px] border-collapse text-left text-[12px]">
                <thead>
                  <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                    <th className="px-[8px] py-[6px] font-semibold">Target date</th>
                    <th className="px-[8px] py-[6px] font-semibold">SKU</th>
                    <th className="px-[8px] py-[6px] font-semibold">Store</th>
                    <th className="px-[8px] py-[6px] font-semibold">Model</th>
                    <th className="px-[8px] py-[6px] font-semibold">Forecast (units)</th>
                    <th className="px-[8px] py-[6px] font-semibold">p10–p90</th>
                    <th className="px-[8px] py-[6px] font-semibold">Flag</th>
                  </tr>
                </thead>
                <tbody>
                  {fcState.items
                    .filter((pt) => !selectedRunId || pt.run_id === selectedRunId)
                    .slice(0, 50)
                    .map((pt) => (
                      <tr key={pt.forecast_id} className="border-0 border-b border-solid border-[#f1f4f9] text-[#171e31]">
                        <td className="px-[8px] py-[6px] whitespace-nowrap">{pt.target_date}</td>
                        <td className="px-[8px] py-[6px] font-medium">{pt.sku}</td>
                        <td className="px-[8px] py-[6px]">{pt.store_id}</td>
                        <td className="px-[8px] py-[6px]">{pt.model_id}</td>
                        <td className="px-[8px] py-[6px] tabular-nums">{formatDecimal(pt.point_forecast_raw)}</td>
                        <td className="px-[8px] py-[6px] tabular-nums text-[#536075]">
                          {pt.p10 !== null && pt.p90 !== null ? `${pt.p10.toFixed(2)} – ${pt.p90.toFixed(2)}` : "—"}
                        </td>
                        <td className="px-[8px] py-[6px]">
                          <DataClassificationBadge
                            compact
                            classification={fcState.dataClassification}
                            estimationFlag={pt.estimation_flag}
                            explicitValueNature="forecast"
                            isStale={fcState.isStale}
                            sourceRef={`model ${pt.model_id}`}
                            timestamp={pt.target_date}
                          />
                        </td>
                      </tr>
                    ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </section>

      {/* ================================================================= */}
      {/* 3. INVENTORY POSITION                                             */}
      {/* ================================================================= */}
      <section
        aria-labelledby="section-inventory-position"
        className="flex flex-col gap-[14px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]"
      >
        <div className="flex flex-wrap items-start justify-between gap-[10px]">
          <div>
            <h2 id="section-inventory-position" className="text-[20px] font-semibold leading-[26px] text-[#171e31]">
              Inventory Position
            </h2>
            <p className="text-[12px] leading-[18px] text-[#536075]">
              Physical stock, active reservations, raw ATP, and inbound supply come from{" "}
              <code className="font-mono text-[11px]">GET /api/inventory-risks</code>; order proposals come from{" "}
              <code className="font-mono text-[11px]">GET /api/replenishment-estimates</code>. Distinct definitions are never summed together.
            </p>
          </div>
          {invCommittedUnits !== null && (
            <span className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[5px] text-[12px] font-medium text-[#4c5568]">
              Active committed units (summary): <strong>{invCommittedUnits}</strong>
            </span>
          )}
        </div>

        <SectionBanner state={riskState} onRetry={() => invRisks.reload()} />

        {riskState.status === "empty" && (
          <div className="rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] p-[14px] text-[13px] text-[#536075]">
            No location-level inventory risk / stock snapshot records were returned. Physical stock breakdown is not fabricated.
          </div>
        )}

        {riskState.items.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[680px] border-collapse text-left text-[12px]">
              <thead>
                <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                  <th className="px-[8px] py-[6px] font-semibold">SKU</th>
                  <th className="px-[8px] py-[6px] font-semibold">Location</th>
                  <th className="px-[8px] py-[6px] font-semibold">Physical stock</th>
                  <th className="px-[8px] py-[6px] font-semibold">Active reservations</th>
                  <th className="px-[8px] py-[6px] font-semibold">Raw ATP</th>
                  <th className="px-[8px] py-[6px] font-semibold">Inbound incl.</th>
                  <th className="px-[8px] py-[6px] font-semibold">Inbound excl. (delayed)</th>
                  <th className="px-[8px] py-[6px] font-semibold">Proj. ending inv.</th>
                </tr>
              </thead>
              <tbody>
                {riskState.items.map((r) => (
                  <tr key={r.risk_id} className="border-0 border-b border-solid border-[#f1f4f9] text-[#171e31]">
                    <td className="px-[8px] py-[6px] font-semibold">{r.sku}</td>
                    <td className="px-[8px] py-[6px]">{r.location_id}</td>
                    <td className="px-[8px] py-[6px] tabular-nums">{r.opening_physical_stock ?? "—"}</td>
                    <td className="px-[8px] py-[6px] tabular-nums">{r.opening_active_reservations ?? "—"}</td>
                    <td className="px-[8px] py-[6px] tabular-nums">{r.opening_raw_atp ?? "—"}</td>
                    <td className="px-[8px] py-[6px] tabular-nums">{r.inbound_included_qty ?? "—"}</td>
                    <td className="px-[8px] py-[6px] tabular-nums">{r.inbound_excluded_delayed_qty ?? "—"}</td>
                    <td className="px-[8px] py-[6px] tabular-nums">{r.expected_ending_inventory ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}

        {/* Replenishment estimates sub-section (independent failure handling) */}
        <div className="flex flex-col gap-[8px] border-0 border-t border-solid border-[#f1f4f9] pt-[12px]">
          <h3 className="text-[15px] font-semibold text-[#171e31]">Replenishment Estimates</h3>
          <SectionBanner state={replState} onRetry={() => replenishment.reload()} />
          {replState.status === "loading" && (
            <p className="text-[13px] text-[#536075]">Loading replenishment estimates…</p>
          )}
          {replState.status === "empty" && (
            <p className="text-[13px] text-[#536075]">No replenishment estimates returned for the current filters.</p>
          )}
          {replState.items.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full min-w-[680px] border-collapse text-left text-[12px]">
                <thead>
                  <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                    <th className="px-[8px] py-[6px] font-semibold">SKU / Location</th>
                    <th className="px-[8px] py-[6px] font-semibold">Inv. position</th>
                    <th className="px-[8px] py-[6px] font-semibold">Safety stock</th>
                    <th className="px-[8px] py-[6px] font-semibold">Reorder point</th>
                    <th className="px-[8px] py-[6px] font-semibold">Rec. order qty</th>
                    <th className="px-[8px] py-[6px] font-semibold">Shortage rem.</th>
                    <th className="px-[8px] py-[6px] font-semibold">Feasible</th>
                    <th className="px-[8px] py-[6px] font-semibold">Financial status</th>
                  </tr>
                </thead>
                <tbody>
                  {replState.items.map((rep) => (
                    <tr key={rep.estimate_id} className="border-0 border-b border-solid border-[#f1f4f9] text-[#171e31]">
                      <td className="px-[8px] py-[6px]">
                        <span className="font-semibold">{rep.sku}</span> · {rep.location_id}
                      </td>
                      <td className="px-[8px] py-[6px] tabular-nums">{rep.inventory_position ?? "—"}</td>
                      <td className="px-[8px] py-[6px] tabular-nums">{rep.safety_stock_units ?? "—"}</td>
                      <td className="px-[8px] py-[6px] tabular-nums">{rep.reorder_point_units ?? "—"}</td>
                      <td className="px-[8px] py-[6px] tabular-nums">{rep.recommended_order_qty ?? "—"}</td>
                      <td className="px-[8px] py-[6px] tabular-nums">{rep.remaining_shortage_qty ?? "—"}</td>
                      <td className="px-[8px] py-[6px]">
                        {rep.feasible === null ? "—" : rep.feasible ? "Yes" : "No"}
                      </td>
                      <td className="px-[8px] py-[6px] text-[11px]">{rep.financial_status ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>

      {/* ================================================================= */}
      {/* 4. INVENTORY RISK                                                 */}
      {/* ================================================================= */}
      <section
        aria-labelledby="section-inventory-risk"
        className="flex flex-col gap-[14px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]"
      >
        <div className="flex flex-col gap-[10px] sm:flex-row sm:items-end sm:justify-between">
          <div>
            <h2 id="section-inventory-risk" className="text-[20px] font-semibold leading-[26px] text-[#171e31]">
              Inventory Risk Assessments
            </h2>
            <p className="text-[12px] leading-[18px] text-[#536075]">
              Authoritative backend classifications and probabilities from{" "}
              <code className="font-mono text-[11px]">GET /api/inventory-risks</code>. No client-invented risk scores or thresholds.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-[8px]">
            <label className="flex flex-col gap-[3px] text-[10px] font-semibold text-[#68748a]">
              <span>Risk level</span>
              <select
                aria-label="Filter inventory risk by classification"
                value={riskFilter}
                onChange={(e) => setRiskFilter(e.target.value)}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[5px] font-sans text-[12px] font-medium text-[#171e31]"
              >
                {RISK_FILTER_OPTIONS.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt === "ALL" ? "All levels" : opt}
                  </option>
                ))}
              </select>
            </label>
            <label className="flex flex-col gap-[3px] text-[10px] font-semibold text-[#68748a]">
              <span>Location</span>
              <select
                aria-label="Filter inventory risk by location"
                value={riskLocation}
                onChange={(e) => setRiskLocation(e.target.value)}
                className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[8px] py-[5px] font-sans text-[12px] font-medium text-[#171e31]"
              >
                <option value="">All locations</option>
                {availableLocations.map((loc) => (
                  <option key={loc} value={loc}>
                    {loc}
                  </option>
                ))}
              </select>
            </label>
          </div>
        </div>

        <SectionBanner state={riskState} onRetry={() => invRisks.reload()} />

        {riskState.items.length > 0 && (
          <div className="flex flex-wrap items-center gap-[6px]">
            <span className="text-[11px] font-medium text-[#68748a]">Loaded rows by backend classification:</span>
            <DataClassificationBadge
              compact
              isDerived
              derivationNote="Client count of loaded rows grouped by backend risk_classification"
              sourceRef="GET /api/inventory-risks"
              isStale={riskState.isStale}
            />
            {Object.entries(riskCounts).map(([cls, count]) => (
              <span
                key={cls}
                className={`inline-flex rounded-full px-[8px] py-[2px] text-[11px] font-semibold ${riskBadgeClasses(cls)}`}
              >
                {cls}: {count}
              </span>
            ))}
          </div>
        )}

        {riskState.status === "loading" && (
          <p className="text-[13px] text-[#536075]">Loading inventory risk assessments…</p>
        )}

        {riskState.status === "empty" && (
          <div className="rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] p-[16px] text-[13px] text-[#536075]">
            No inventory risk assessments matched the current filters.
          </div>
        )}

        {riskState.items.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[780px] border-collapse text-left text-[12px]">
              <thead>
                <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                  <th className="px-[8px] py-[6px] font-semibold">SKU / Location</th>
                  <th className="px-[8px] py-[6px] font-semibold">Risk level</th>
                  <th className="px-[8px] py-[6px] font-semibold">Overstock</th>
                  <th className="px-[8px] py-[6px] font-semibold">Stockout prob.</th>
                  <th className="px-[8px] py-[6px] font-semibold">Exp. lost units</th>
                  <th className="px-[8px] py-[6px] font-semibold">Earliest stockout</th>
                  <th className="px-[8px] py-[6px] font-semibold">Days supply</th>
                  <th className="px-[8px] py-[6px] font-semibold">Evidence / Reasons</th>
                </tr>
              </thead>
              <tbody>
                {riskState.items.map((r) => (
                  <tr key={r.risk_id} className="border-0 border-b border-solid border-[#f1f4f9] align-top text-[#171e31]">
                    <td className="px-[8px] py-[7px]">
                      <div className="font-semibold">{r.sku}</div>
                      <div className="text-[11px] text-[#68748a]">
                        {r.location_id} · {r.origin_date}
                      </div>
                    </td>
                    <td className="px-[8px] py-[7px]">
                      <span className={`inline-flex rounded-full px-[8px] py-[2px] text-[10px] font-semibold ${riskBadgeClasses(r.risk_classification)}`}>
                        {r.risk_classification}
                      </span>
                    </td>
                    <td className="px-[8px] py-[7px] text-[11px]">{r.overstock_classification ?? "—"}</td>
                    <td className="px-[8px] py-[7px] tabular-nums">{r.stockout_prob_in_horizon ?? "—"}</td>
                    <td className="px-[8px] py-[7px] tabular-nums">{r.expected_lost_units ?? "—"}</td>
                    <td className="px-[8px] py-[7px] whitespace-nowrap">{r.earliest_stockout_date ?? "—"}</td>
                    <td className="px-[8px] py-[7px] tabular-nums">{r.days_of_supply ?? "—"}</td>
                    <td className="px-[8px] py-[7px]">
                      <div className="text-[11px] text-[#4c5568]">
                        {r.reason_codes.length > 0 ? r.reason_codes.join(", ") : "No reason codes"}
                      </div>
                      <div className="font-mono text-[10px] text-[#68748a]">
                        fp: {r.evidence_fingerprint ? `${r.evidence_fingerprint.slice(0, 10)}…` : "—"} · h:{r.review_horizon_days ?? "—"}d · lt:{r.lead_time_days ?? "—"}d
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* Explicit backend contract dependency disclosure */}
      <footer className="rounded-[12px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[16px] py-[12px] text-[12px] leading-[18px] text-[#536075]">
        <strong className="text-[#171e31]">Data scope &amp; backend contract notes:</strong> Observed historical sales time-series, standalone physical inventory snapshots (outside{" "}
        <code className="font-mono text-[11px]">/api/inventory-risks</code>), server-side category filtering, and total-row pagination counts are not currently exposed by the backend API. These values are omitted rather than fabricated.
      </footer>
    </div>
  );
}
