import { useEffect, useMemo, useState } from "react";
import {
  api,
  ApiError,
  REASON_GUIDANCE,
  type AgentContribution,
  type CommercialAlternative,
  type CommercialEvidence,
  type CommercialRecommendation,
  type CommercialSensitivity,
  type DataClassification,
  type PrincipalInfo,
} from "../api";
import { toast } from "../components";
import {
  ClassificationBadge,
  ExecutionBadge,
  formatActionLabel,
  formatEnumLabel,
  formatEvidenceRefSummary,
  getAgentContribution,
  getCommoditySummary,
  getInventorySnapshotDetails,
  getSuggestedPrice,
  MetricTile,
  MultiAgentProvenanceSection,
  SecondaryCommodityRecordBox,
  shortInfluenceBadgeClass,
  shortInfluenceLabel,
  snapString,
  snapStringArray,
} from "../components/provenance";
import { formatDecimal } from "../format";
import {
  deriveDecisionActionEligibility,
  deriveDisplayStatus,
  deriveFinancialDisplay,
  type OpenEscalationSummary,
} from "../lib/decisionEligibility";
import {
  FAIL_CLOSED_IDENTITY_STATE,
  type IdentityState,
} from "../lib/identityState";
import {
  buildCommercialListQuery,
  computePaginationMeta,
  DEFAULT_PAGE_SIZE,
  filterLoadedPageItems,
  isClientPageFilteringActive,
  PAGE_SIZE_OPTIONS,
  type QueueCommodityFilter,
  type QueueSearchMode,
  type QueueStatusFilter,
} from "../lib/queuePagination";
import { deriveSummaryViewState } from "../lib/summaryState";
import { useApi } from "../useApi";

type StatusFilter = QueueStatusFilter;
type CommodityFilter = QueueCommodityFilter;

function formatError(err: unknown): string {
  if (err instanceof ApiError) {
    const guidance = err.reasonCodes.map((c) => REASON_GUIDANCE[c]).find(Boolean);
    const parts: string[] = [];
    if (guidance) parts.push(guidance);
    parts.push(err.message);
    if (err.reasonCodes.length > 0) parts.push(`Codes: ${err.reasonCodes.join(", ")}`);
    if (err.requiresRegeneration) parts.push("Regeneration required before approval.");
    return `HTTP ${err.status}: ${parts.join(" — ")}`;
  }
  return err instanceof Error ? err.message : String(err);
}

function getReconMetrics(
  recon: Record<string, Record<string, unknown>> | null,
  key: string,
): { fulfilled: number | null; lost: number | null; inTransit: number | null; physical: number | null; postStock: Record<string, number> } {
  const entry = recon?.[key] ?? null;
  if (!entry) {
    return { fulfilled: null, lost: null, inTransit: null, physical: null, postStock: {} };
  }
  const num = (k: string) => (typeof entry[k] === "number" && Number.isFinite(entry[k] as number) ? (entry[k] as number) : null);
  const rawPost = entry.post_transfer_stock;
  const postStock: Record<string, number> = {};
  if (rawPost && typeof rawPost === "object" && !Array.isArray(rawPost)) {
    for (const [loc, v] of Object.entries(rawPost)) {
      if (typeof v === "number" && Number.isFinite(v)) postStock[loc] = v;
    }
  }
  return {
    fulfilled: num("total_fulfilled"),
    lost: num("total_lost"),
    inTransit: num("in_transit_qty"),
    physical: num("total_physical_before_sales"),
    postStock,
  };
}

export interface DecisionsProps {
  principal?: PrincipalInfo | null;
  identityState?: IdentityState;
  onIdentityInvalidated?: () => void;
  selectedId?: string | null;
}

/**
 * Unified Commercial Decisions experience (Phase 7).
 * - `#/decisions`: Compact queue with SKU/commodity search + Brief Recommendation Overview.
 * - `#/decisions/<id>`: Comprehensive Stock, Commodity, Competitive, Provenance & Reasoning breakdown.
 * The Commercial Decision Agent remains the single user-facing decision authority.
 */
export function Decisions({
  principal,
  identityState = FAIL_CLOSED_IDENTITY_STATE,
  onIdentityInvalidated,
  selectedId: routeSelectedId = null,
}: DecisionsProps) {
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [commodityFilter, setCommodityFilter] = useState<CommodityFilter>("all");
  const [searchMode, setSearchMode] = useState<QueueSearchMode>("page");
  const [searchQuery, setSearchQuery] = useState("");
  const [debouncedSearch, setDebouncedSearch] = useState("");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState<number>(DEFAULT_PAGE_SIZE);
  const [selectedId, setSelectedId] = useState<string | null>(routeSelectedId);

  const isFullDetailMode = Boolean(routeSelectedId);

  // Debounce search input so rapid typing does not spam API requests.
  useEffect(() => {
    const t = setTimeout(() => {
      setDebouncedSearch(searchQuery);
    }, 250);
    return () => clearTimeout(t);
  }, [searchQuery]);

  // Reset pagination to page 1 whenever filters, search mode, debounced query, or page size change.
  const effectiveServerSearch = searchMode === "sku_server" ? debouncedSearch.trim() : "";
  useEffect(() => {
    setPage(1);
  }, [statusFilter, commodityFilter, searchMode, effectiveServerSearch, pageSize]);

  const listQuery = useMemo(
    () =>
      buildCommercialListQuery({
        page,
        pageSize,
        statusFilter,
        searchMode,
        searchQuery: debouncedSearch,
      }),
    [page, pageSize, statusFilter, searchMode, debouncedSearch],
  );

  const commSummary = useApi(() => api.commercial.summary(), [], 15_000);
  const commList = useApi(
    () => api.commercial.recommendations(listQuery),
    [listQuery.limit, listQuery.offset, listQuery.status ?? "", listQuery.sku ?? ""],
    15_000,
  );

  useEffect(() => {
    if (routeSelectedId) {
      setSelectedId(routeSelectedId);
    }
  }, [routeSelectedId]);

  const summaryState = useMemo(
    () =>
      deriveSummaryViewState({
        loading: commSummary.loading,
        rawData: commSummary.data,
        error: commSummary.error,
        errorKind: commSummary.errorKind,
        listError: commList.error,
      }),
    [commSummary.loading, commSummary.data, commSummary.error, commSummary.errorKind, commList.error],
  );

  const rawPageItems = commList.data?.items ?? [];

  // Only pass a known total when the backend summary validly and freshly covers the exact server filter.
  const knownTotal: number | null = useMemo(() => {
    if (summaryState.status === "loading" || summaryState.status === "unavailable" || summaryState.isStale) return null;
    if (effectiveServerSearch.length > 0) return null;
    if (statusFilter === "all") return summaryState.metrics.total;
    if (statusFilter === "pending") return summaryState.metrics.pending;
    return null;
  }, [summaryState, effectiveServerSearch, statusFilter]);

  const pagination = useMemo(
    () =>
      computePaginationMeta({
        page,
        pageSize,
        itemCount: rawPageItems.length,
        knownTotal,
      }),
    [page, pageSize, rawPageItems.length, knownTotal],
  );

  const clientFilteringActive = isClientPageFilteringActive({
    statusFilter,
    commodityFilter,
    searchMode,
    searchQuery: debouncedSearch,
  });

  const enrichedItems = useMemo(() => {
    return rawPageItems.map((rec) => {
      const commodity = getCommoditySummary(rec);
      return {
        rec,
        commodity,
        status: rec.status,
        hasCommodity: commodity.hasEstimate || commodity.hasSecondaryRec,
        searchText: [
          rec.sku,
          rec.category,
          rec.recommendation_id,
          rec.selected_action,
          commodity.commodityId ?? "",
          commodity.estimateId ?? "",
          commodity.secondaryRecId ?? "",
        ].join(" "),
      };
    });
  }, [rawPageItems]);

  const items = useMemo(() => {
    const filtered = filterLoadedPageItems(enrichedItems, {
      statusFilter,
      commodityFilter,
      searchMode,
      searchQuery: debouncedSearch,
    });
    return filtered.map((rec) => ({
      rec,
      commodity: getCommoditySummary(rec),
    }));
  }, [enrichedItems, statusFilter, commodityFilter, searchMode, debouncedSearch]);

  useEffect(() => {
    if (routeSelectedId) return;
    if (items.length === 0) {
      setSelectedId(null);
    } else if (!selectedId || !items.some(({ rec }) => rec.recommendation_id === selectedId)) {
      setSelectedId(items[0].rec.recommendation_id);
    }
  }, [items, selectedId, routeSelectedId]);

  const formatMetricValue = (v: number | null): string => {
    if (summaryState.status === "loading") return "…";
    if (v === null) return "—";
    return String(v);
  };

  const dataClass = commList.data?.data_classification ?? commSummary.data?.data_classification ?? null;
  const execStatus = commSummary.data?.execution_status;

  const reloadAll = () => {
    commList.reload();
    commSummary.reload(false);
  };

  const handlePrevPage = () => {
    if (commList.loading || !pagination.hasPrev) return;
    setPage((p) => Math.max(1, p - 1));
  };

  const handleNextPage = () => {
    if (commList.loading || !pagination.hasNext) return;
    setPage((p) => p + 1);
  };

  // Full decision breakdown mode: #/decisions/<recommendation-id>
  if (isFullDetailMode && routeSelectedId) {
    return (
      <div className="flex w-full min-w-0 flex-col gap-[18px]">
        <div className="flex flex-col gap-[10px] sm:flex-row sm:items-center sm:justify-between">
          <div className="flex flex-wrap items-center gap-[8px]">
            <a
              href="#/decisions"
              className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#293d9e] no-underline hover:bg-[#f2f4ff]"
            >
              ← Back to decisions overview
            </a>
            <a
              href="#/todo"
              className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#536075] no-underline hover:bg-[#f7f9fc]"
            >
              To do list
            </a>
            <span className="font-mono text-[11px] text-[#68748a]">
              {routeSelectedId}
            </span>
          </div>
          <div className="flex flex-wrap items-center gap-[8px]">
            <ClassificationBadge value={dataClass} />
          </div>
        </div>

        <FullCommercialAnalysis
          id={routeSelectedId}
          principal={principal}
          identityState={identityState}
          onIdentityInvalidated={onIdentityInvalidated}
          onChanged={reloadAll}
        />
      </div>
    );
  }

  // Overview mode: #/decisions
  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      <div className="flex flex-col gap-[12px] sm:flex-row sm:items-end sm:justify-between">
        <div className="flex min-w-0 flex-col gap-[5px] sm:flex-1">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            Decisions
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Select a consolidated Commercial recommendation for a concise overview, then open its full stock, commodity, and multi-agent analysis.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-[8px]">
          <ClassificationBadge value={dataClass} />
        </div>
      </div>

      {/* Explicit summary status banner (UI-03: never disguise failure/partial/stale as 0) */}
      {(summaryState.message || summaryState.isStale) && (
        <div
          role={summaryState.status === "unavailable" ? "alert" : "status"}
          className={`flex flex-wrap items-center justify-between gap-[10px] rounded-[10px] border border-solid px-[14px] py-[10px] text-[12px] leading-[18px] ${
            summaryState.status === "unavailable"
              ? "border-[#ebcdd3] bg-[#fdf2f4] text-[#a13447]"
              : summaryState.status === "partial" || summaryState.isStale
                ? "border-[#f2d39c] bg-[#fff2da] text-[#805118]"
                : summaryState.status === "empty_zero"
                  ? "border-[#e2e7f0] bg-[#f7f9fc] text-[#536075]"
                  : "border-[#e2e7f0] bg-white text-[#536075]"
          }`}
        >
          <div className="flex flex-col gap-[2px]">
            <span className="font-semibold">{summaryState.message}</span>
            {summaryState.errorMessage && (
              <span className="text-[11px]">{summaryState.errorMessage}</span>
            )}
          </div>
          {(summaryState.status === "unavailable" || summaryState.status === "partial" || summaryState.isStale) && (
            <button
              type="button"
              onClick={reloadAll}
              className="cursor-pointer rounded-[6px] border border-solid border-current/30 bg-white px-[10px] py-[4px] text-[11px] font-semibold hover:bg-[#f7f9fc]"
            >
              Retry
            </button>
          )}
        </div>
      )}

      {/* Commercial KPI strip — distinct, non-double-counted Phase 7C-3 counters */}
      <div className="grid grid-cols-1 gap-[12px] sm:grid-cols-2 xl:grid-cols-4">
        <SummaryCard
          label="Awaiting Pricing Manager"
          value={
            typeof commSummary.data?.awaiting_manager === "number"
              ? String(commSummary.data.awaiting_manager)
              : formatMetricValue(summaryState.metrics.pending)
          }
          sub={
            summaryState.status === "loading"
              ? "Loading decision summary…"
              : summaryState.metrics.pending === 0
                ? "No pending decisions."
                : summaryState.isStale
                  ? "Previously loaded · refresh failed"
                  : typeof commSummary.data?.awaiting_manager === "number"
                    ? "Non-escalated pending reviews"
                    : "Awaiting human review"
          }
          classification={commSummary.data?.data_classification}
          isStale={summaryState.isStale}
        />
        <SummaryCard
          label="Awaiting Category Director"
          value={formatMetricValue(summaryState.metrics.escalated)}
          sub={
            summaryState.metrics.escalated === null
              ? summaryState.status === "loading" ? "Loading…" : "Unavailable"
              : summaryState.isStale
                ? "Previously loaded · refresh failed"
                : commSummary.data?.team_review_schema_available === false
                  ? "Team Review schema not applied"
                  : (commSummary.data?.legacy_escalations_needing_reconciliation ?? 0) > 0
                    ? `Persisted open escalations (${commSummary.data?.legacy_escalations_needing_reconciliation} legacy pending reconciliation)`
                    : "Persisted open Team Review rows"
          }
          classification={commSummary.data?.data_classification}
          isStale={summaryState.isStale}
        />
        <SummaryCard
          label="Approved"
          value={formatMetricValue(summaryState.metrics.approved)}
          sub={
            summaryState.metrics.approved === null
              ? summaryState.status === "loading" ? "Loading…" : "Unavailable"
              : summaryState.isStale
                ? "Previously loaded · refresh failed"
                : "Execution disabled (human-only)"
          }
          classification={commSummary.data?.data_classification}
          isStale={summaryState.isStale}
        />
        <SummaryCard
          label="Total consolidated"
          value={
            typeof commSummary.data?.total_recommendations === "number"
              ? String(commSummary.data.total_recommendations)
              : formatMetricValue(summaryState.metrics.total)
          }
          sub={
            summaryState.metrics.total === null
              ? summaryState.status === "loading" ? "Loading…" : "Unavailable"
              : summaryState.isStale
                ? "Previously loaded · refresh failed"
                : "Distinct Commercial recommendations"
          }
          classification={commSummary.data?.data_classification}
          isStale={summaryState.isStale}
        />
      </div>

      {/* Main two-column layout */}
      <div className="flex w-full min-w-0 flex-col gap-[18px] lg:flex-row lg:items-start">
        {/* Left queue sidebar with SKU/commodity search & server-side pagination */}
        <aside className="flex w-full shrink-0 flex-col overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white lg:w-[292px]">
          <div className="flex flex-col gap-[10px] border-0 border-b border-solid border-[#e2e7f0] px-[14px] py-[15px]">
            <div className="flex flex-col gap-[2px]">
              <h2 className="text-[17px] font-semibold leading-[23px] text-[#171e31]">
                Commercial decisions
              </h2>
              <p className="text-[12px] font-normal leading-[17px] text-[#536075]">
                Single consolidated review queue.
              </p>
            </div>

            <div className="flex flex-col gap-[6px]">
              <div className="flex gap-[4px]" role="group" aria-label="Search mode">
                <button
                  type="button"
                  onClick={() => setSearchMode("page")}
                  className={`flex-1 cursor-pointer rounded-[6px] border border-solid px-[6px] py-[3px] text-[10px] leading-[14px] transition-colors ${
                    searchMode === "page"
                      ? "border-[#3b4db6]/40 bg-[#e9edff] font-semibold text-[#293d9e]"
                      : "border-[#e2e7f0] bg-white font-medium text-[#68748a] hover:bg-[#f7f9fc]"
                  }`}
                >
                  Filter current page
                </button>
                <button
                  type="button"
                  onClick={() => setSearchMode("sku_server")}
                  className={`flex-1 cursor-pointer rounded-[6px] border border-solid px-[6px] py-[3px] text-[10px] leading-[14px] transition-colors ${
                    searchMode === "sku_server"
                      ? "border-[#3b4db6]/40 bg-[#e9edff] font-semibold text-[#293d9e]"
                      : "border-[#e2e7f0] bg-white font-medium text-[#68748a] hover:bg-[#f7f9fc]"
                  }`}
                >
                  Exact SKU (server)
                </button>
              </div>
              <input
                type="search"
                value={searchQuery}
                onChange={(e) => setSearchQuery(e.target.value)}
                placeholder={
                  searchMode === "sku_server"
                    ? "Exact SKU across all pages (e.g. BEV-001)"
                    : "Filter loaded page by SKU, commodity, ID…"
                }
                aria-label={
                  searchMode === "sku_server"
                    ? "Search recommendations by exact SKU across all pages"
                    : "Filter loaded page by SKU, commodity, or ID"
                }
                className="w-full rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[7px] font-sans text-[12px] text-[#171e31] placeholder:text-[#68748a] focus:border-[#3b4db6] focus:outline-none"
              />
              <p className="text-[10px] leading-[14px] text-[#68748a]">
                {searchMode === "sku_server"
                  ? "Queries /api/commercial/recommendations?sku= across all pages (exact, case-sensitive)."
                  : "Filters only the currently loaded server page. Backend does not support full-dataset substring or commodity search."}
              </p>
            </div>

            <div className="flex flex-wrap gap-[4px]" role="tablist" aria-label="Decision status filter">
              {(["all", "pending", "decided"] as StatusFilter[]).map((st) => {
                const isSelected = statusFilter === st;
                return (
                  <button
                    key={st}
                    type="button"
                    role="tab"
                    aria-selected={isSelected}
                    onClick={() => setStatusFilter(st)}
                    className={`cursor-pointer rounded-[6px] border-0 px-[9px] py-[4px] text-[11px] leading-[17px] whitespace-nowrap transition-colors ${
                      isSelected
                        ? "bg-[#e9edff] font-semibold text-[#293d9e]"
                        : "bg-[#f7f9fc] font-medium text-[#536075] hover:bg-[#eef1f6]"
                    }`}
                  >
                    {st === "all" ? "All" : st === "pending" ? "Pending" : "Decided"}
                  </button>
                );
              })}
            </div>

            <div className="flex flex-wrap gap-[4px]" role="group" aria-label="Commodity linkage filter">
              {(
                [
                  ["all", "All items"],
                  ["linked", "Commodity linked"],
                  ["none", "No commodity"],
                ] as [CommodityFilter, string][]
              ).map(([cf, label]) => {
                const active = commodityFilter === cf;
                return (
                  <button
                    key={cf}
                    type="button"
                    onClick={() => setCommodityFilter(cf)}
                    className={`cursor-pointer rounded-[6px] border border-solid px-[7px] py-[3px] text-[10px] leading-[15px] whitespace-nowrap transition-colors ${
                      active
                        ? "border-[#3b4db6]/40 bg-[#f2f4ff] font-semibold text-[#293d9e]"
                        : "border-[#e2e7f0] bg-white font-medium text-[#68748a] hover:bg-[#f7f9fc]"
                    }`}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex flex-col gap-[7px] px-[10px] py-[12px]">
            <div className="flex items-center justify-between px-[6px]">
              <p className="text-[11px] font-semibold leading-[17px] tracking-[1.1px] text-[#68748a]">
                {items.length} {clientFilteringActive ? `OF ${rawPageItems.length} ON PAGE` : items.length === 1 ? "ITEM" : "ITEMS"}
              </p>
              <button
                type="button"
                onClick={reloadAll}
                className="cursor-pointer border-0 bg-transparent p-0 text-[11px] font-medium text-[#293d9e] hover:underline"
              >
                Refresh
              </button>
            </div>

            {clientFilteringActive && (
              <p className="mx-[4px] rounded-[6px] border border-solid border-[#f2d39c] bg-[#fff2da]/70 px-[8px] py-[5px] text-[10px] leading-[14px] text-[#805118]">
                Narrowing currently loaded page ({pagination.label}). Backend does not support server-side commodity, text, or multi-status filters.
              </p>
            )}

            {commList.loading && !commList.data && (
              <div className="flex flex-col gap-[6px] p-[4px]">
                <div className="h-[64px] animate-pulse rounded-[8px] bg-[#f1f4f9]" />
                <div className="h-[64px] animate-pulse rounded-[8px] bg-[#f1f4f9]" />
              </div>
            )}

            {commList.error && (
              <div
                className="flex flex-col gap-[6px] rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[10px] text-[12px] leading-[17px] text-[#a13447]"
                role="alert"
              >
                <span><strong>Could not load commercial queue.</strong> {commList.error}</span>
                {commList.data && (
                  <span className="text-[11px]">Showing previously loaded page. Refresh failed.</span>
                )}
                <button
                  type="button"
                  onClick={() => commList.reload()}
                  className="w-fit cursor-pointer rounded-[6px] border border-solid border-[#ebcdd3] bg-white px-[8px] py-[3px] text-[11px] font-semibold text-[#a13447]"
                >
                  Retry
                </button>
              </div>
            )}

            {!commList.loading && !commList.error && pagination.isEmptyFinalPage && (
              <div className="flex flex-col gap-[8px] rounded-[8px] border border-dashed border-[#d5dceb] bg-[#f7f9fc] p-[12px] text-[12px] leading-[18px] text-[#536075]">
                <span>No recommendations on page {pagination.page}.</span>
                <button
                  type="button"
                  onClick={handlePrevPage}
                  className="w-fit cursor-pointer rounded-[6px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[4px] text-[11px] font-semibold text-[#293d9e]"
                >
                  ← Return to previous page
                </button>
              </div>
            )}

            {!commList.loading && !commList.error && !pagination.isEmptyFinalPage && items.length === 0 && (
              <div className="rounded-[8px] border border-dashed border-[#d5dceb] bg-[#f7f9fc] p-[12px] text-[12px] leading-[18px] text-[#536075]">
                No commercial recommendations match the current filter.
              </div>
            )}

            {!commList.error && items.length > 0 && (
              <div className="flex max-h-[580px] flex-col gap-[6px] overflow-y-auto">
                {items.map(({ rec: r, commodity }) => {
                  const selected = selectedId === r.recommendation_id;
                  const agentTags = [
                    r.competitive_ref_id ? "Comp" : null,
                    r.inventory_ref_id ? "Inv" : null,
                    commodity.hasEstimate ? "Comm est." : null,
                    commodity.hasSecondaryRec ? "Comm rec." : null,
                  ].filter((x): x is string => Boolean(x));

                  return (
                    <button
                      key={r.recommendation_id}
                      type="button"
                      onClick={() => setSelectedId(r.recommendation_id)}
                      className={`flex w-full cursor-pointer flex-col items-start gap-[3px] rounded-[8px] border-0 px-[10px] py-[9px] text-left transition-colors ${
                        selected ? "bg-[#e9edff]" : "bg-transparent hover:bg-[#f7f9fc]"
                      }`}
                    >
                      <div className="flex w-full items-center gap-[6px]">
                        <span
                          className={`min-w-0 flex-1 truncate text-[13px] font-semibold leading-[19px] ${
                            selected ? "text-[#293d9e]" : "text-[#171e31]"
                          }`}
                        >
                          {r.sku}
                        </span>
                        <span className="shrink-0 text-[10px] font-medium leading-[15px] text-[#536075]">
                          {r.category.replace(/_/g, " ")}
                        </span>
                      </div>

                      {commodity.commodityId ? (
                        <span className="inline-flex rounded-[4px] bg-[#edf1f6] px-[5px] py-[1px] font-mono text-[10px] font-medium text-[#374151]">
                          {commodity.commodityId}
                        </span>
                      ) : (
                        <span className="text-[10px] text-[#68748a]">
                          {commodity.hasEstimate ? "Commodity linked (ID not recorded)" : "No commodity linked"}
                        </span>
                      )}

                      <span className="w-full truncate text-[12px] font-normal leading-[17px] text-[#536075]">
                        {formatActionLabel(r.selected_action)} · {deriveDisplayStatus(r).label}
                      </span>

                      <div className="flex flex-wrap items-center gap-[4px] pt-[1px]">
                        {agentTags.map((tag) => (
                          <span
                            key={tag}
                            className="rounded-full bg-white/80 px-[6px] py-[1px] text-[10px] font-semibold text-[#293d9e]"
                          >
                            {tag}
                          </span>
                        ))}
                        {r.escalation_required && (
                          <span className="rounded-full bg-[#fff2da] px-[6px] py-[1px] text-[10px] font-semibold text-[#805118]">
                            Escalated
                          </span>
                        )}
                      </div>
                    </button>
                  );
                })}
              </div>
            )}

            {/* Server-side pagination footer (UI-02) */}
            <div className="mt-[4px] flex flex-col gap-[8px] border-0 border-t border-solid border-[#e2e7f0] px-[4px] pt-[10px]">
              <div className="flex items-center justify-between gap-[6px] text-[11px] text-[#536075]">
                <span className="font-semibold text-[#171e31]">{pagination.label}</span>
                {pagination.rangeLabel && (
                  <span className="text-[10px] tabular-nums">{pagination.rangeLabel}</span>
                )}
              </div>

              <div className="flex items-center justify-between gap-[6px]">
                <button
                  type="button"
                  onClick={handlePrevPage}
                  disabled={commList.loading || !pagination.hasPrev}
                  className="cursor-pointer rounded-[6px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[5px] text-[11px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff] disabled:cursor-not-allowed disabled:opacity-45"
                >
                  ← Previous
                </button>
                <label className="flex items-center gap-[4px] text-[10px] text-[#68748a]">
                  <span>Size</span>
                  <select
                    aria-label="Recommendations per page"
                    value={pageSize}
                    disabled={commList.loading}
                    onChange={(e) => setPageSize(Number(e.target.value))}
                    className="rounded-[6px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[4px] py-[3px] text-[11px] text-[#171e31]"
                  >
                    {PAGE_SIZE_OPTIONS.map((sz) => (
                      <option key={sz} value={sz}>{sz}</option>
                    ))}
                  </select>
                </label>
                <button
                  type="button"
                  onClick={handleNextPage}
                  disabled={commList.loading || !pagination.hasNext}
                  className="cursor-pointer rounded-[6px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[5px] text-[11px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff] disabled:cursor-not-allowed disabled:opacity-45"
                >
                  Next →
                </button>
              </div>
            </div>
          </div>
        </aside>

        {/* Right brief overview panel */}
        <section className="flex min-w-0 flex-1 flex-col gap-[16px]">
          {commList.loading && !commList.data && (
            <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[28px]">
              <p className="text-[14px] text-[#536075]">Loading consolidated commercial decisions…</p>
            </div>
          )}

          {!commList.loading && !commList.error && !selectedId && (
            <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[24px] py-[32px]">
              <div className="mb-[10px] flex flex-wrap items-center gap-[8px]">
                <span className="inline-flex items-center rounded-full bg-[#edf1f6] px-[10px] py-[4px] text-[11px] font-semibold leading-[16px] text-[#536075]">
                  0 matching records
                </span>
                <ClassificationBadge value={dataClass} />
                <ExecutionBadge value={execStatus} />
              </div>
              <h2 className="text-[20px] font-semibold leading-[28px] text-[#171e31]">
                No commercial recommendations match
              </h2>
              <p className="mt-[6px] max-w-[680px] text-[14px] leading-[21px] text-[#536075]">
                Adjust the search query or commodity/status filters to view available consolidated Commercial recommendations.
              </p>
              <div className="mt-[16px] flex flex-wrap items-center gap-[10px]">
                {(searchQuery || statusFilter !== "all" || commodityFilter !== "all") && (
                  <button
                    type="button"
                    onClick={() => {
                      setSearchQuery("");
                      setStatusFilter("all");
                      setCommodityFilter("all");
                    }}
                    className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[14px] py-[8px] text-[13px] font-semibold text-white hover:bg-[#3141a0]"
                  >
                    Clear filters
                  </button>
                )}
              </div>
            </div>
          )}

          {selectedId && (
            <BriefCommercialOverview
              id={selectedId}
              principal={principal}
              identityState={identityState}
              onIdentityInvalidated={onIdentityInvalidated}
              onChanged={reloadAll}
            />
          )}

          {/* Bottom handoff note */}
          <div className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-[#f2f4ff] px-[16px] py-[12px] sm:flex-row sm:items-center sm:justify-between sm:gap-[16px]">
            <div className="flex min-w-0 flex-col gap-[3px] sm:flex-1">
              <p className="text-[14px] font-semibold leading-[20px] text-[#171e31]">
                Need the team to weigh in?
              </p>
              <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
                Review escalated decisions in Team Review or inspect all pending items in To do list.
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-[8px]">
              <a
                href="#/todo"
                className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] no-underline hover:bg-[#f7f9fc]"
              >
                View To do list
              </a>
              <a
                href="#/team-review"
                className="inline-flex items-center rounded-[8px] border border-solid border-[#dbe2f4] bg-[#f2f4ff] px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] no-underline hover:bg-[#e6ebff]"
              >
                Open Team Review
              </a>
            </div>
          </div>
        </section>
      </div>
    </div>
  );
}

function SummaryCard({
  label,
  value,
  sub,
  classification,
  isStale,
}: {
  label: string;
  value: string;
  sub: string;
  classification?: DataClassification;
  isStale?: boolean;
}) {
  return (
    <div className="flex flex-col items-start gap-[6px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px]">
      <div className="flex w-full items-center justify-between gap-[8px]">
        <span className="text-[12px] font-medium leading-[18px] text-[#536075]">{label}</span>
        {classification && <ClassificationBadge value={classification} isStale={isStale} />}
      </div>
      <span className="text-[28px] font-semibold leading-[32px] tabular-nums text-[#171e31]">
        {value}
      </span>
      <span className="text-[12px] font-normal leading-[17px] text-[#68748a]">{sub}</span>
    </div>
  );
}

/** Compact, readable brief overview shown on `#/decisions` with CTA to `#/decisions/<id>`. */
function BriefCommercialOverview({
  id,
  principal,
  identityState,
  onIdentityInvalidated,
  onChanged,
}: {
  id: string;
  principal?: PrincipalInfo | null;
  identityState: IdentityState;
  onIdentityInvalidated?: () => void;
  onChanged: () => void;
}) {
  const detail = useApi(() => api.commercial.recommendation(id), [id]);

  if (detail.loading && !detail.data) {
    return (
      <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[24px]">
        <p className="text-[14px] text-[#536075]">Loading recommendation overview…</p>
      </div>
    );
  }
  if (detail.error || !detail.data) {
    return (
      <div
        className="flex flex-wrap items-center justify-between gap-[12px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[20px]"
        role="alert"
      >
        <p className="text-[13px] text-[#a13447]">
          <strong>Could not load recommendation overview.</strong> {detail.error ?? "Not found"}
        </p>
        <button
          type="button"
          onClick={() => detail.reload()}
          className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#a13447]"
        >
          Try again
        </button>
      </div>
    );
  }

  const r = detail.data;
  const snap = r.evidence_snapshot ?? {};
  const contribs = Array.isArray(r.agent_contributions) ? r.agent_contributions : null;
  const commodity = getCommoditySummary(r);
  const inv = getInventorySnapshotDetails(snap);
  const holdRecon = getReconMetrics(inv.reconciliation, "hold");
  const curPrice = snapString(snap, "current_price");
  const suggestedPrice = getSuggestedPrice(r);
  const schemaVer = r.provenance_schema_version ?? snapString(snap, "snapshot_schema_version");
  const isV1 = schemaVer !== null && schemaVer.startsWith("1.");
  const hasShortage = !r.stock_feasible || r.reason_codes.includes("INVENTORY_SHORTAGE") || (holdRecon.lost !== null && holdRecon.lost > 0);

  const comp = getAgentContribution(contribs, "competitive");
  const invAgent = getAgentContribution(contribs, "inventory");
  const commAgent = getAgentContribution(contribs, "commodity");

  return (
    <div className="flex flex-col gap-[16px]">
      {/* Overview Card */}
      <div className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white">
        <div className="flex flex-col gap-[12px] border-0 border-b border-solid border-[#e2e7f0] px-[20px] py-[16px] sm:flex-row sm:items-start sm:justify-between">
          <div className="flex min-w-0 flex-1 flex-col gap-[4px]">
            <div className="flex flex-wrap items-center gap-[8px]">
              <h2 className="text-[20px] font-semibold leading-[26px] text-[#171e31]">
                {r.sku} · {formatActionLabel(r.selected_action)}
              </h2>
              <span className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold ${deriveDisplayStatus(r).pillClasses}`}>
                {deriveDisplayStatus(r).label}
              </span>
              {schemaVer && (
                <span
                  className={`inline-flex rounded-full px-[8px] py-[2px] text-[10px] font-semibold ${
                    schemaVer === "2.0"
                      ? "bg-[#e9edff] text-[#293d9e]"
                      : isV1
                        ? "bg-[#fff2da] text-[#805118]"
                        : "bg-[#edf1f6] text-[#536075]"
                  }`}
                >
                  Provenance v{schemaVer}
                </span>
              )}
            </div>
            <p className="text-[12px] text-[#536075]">
              {r.category.replace(/_/g, " ")} · {r.location_scope} · origin {r.origin_date} ·{" "}
              <span className="font-mono text-[11px]">{r.recommendation_id}</span>
            </p>
            <p className="text-[12px] text-[#536075]">
              <strong className="text-[#171e31]">Commodity:</strong>{" "}
              {commodity.commodityId ? (
                <span className="font-mono text-[#171e31]">{commodity.commodityId}</span>
              ) : commodity.hasEstimate ? (
                <span>Linked cost estimate (instrument ID not recorded)</span>
              ) : (
                <span className="text-[#68748a]">Not linked</span>
              )}
              {commodity.hasEstimate && (
                <span className="text-[#68748a]"> · cost estimate</span>
              )}
              {commodity.hasSecondaryRec ? (
                <span className="text-[#293d9e]"> · separate Commodity recommendation linked</span>
              ) : commodity.hasEstimate ? (
                <span className="text-[#68748a]"> · no Commodity recommendation linked</span>
              ) : null}
            </p>
          </div>

          <a
            href={`#/decisions/${r.recommendation_id}`}
            className="inline-flex shrink-0 items-center justify-center rounded-[8px] border-0 bg-[#3b4db6] px-[14px] py-[9px] text-[13px] font-semibold leading-[19px] text-white no-underline hover:bg-[#3141a0]"
          >
            View full analysis →
          </a>
        </div>

        {/* Commercial suggestion strip */}
        <div className="flex flex-col gap-[14px] px-[20px] py-[16px]">
          <div className="grid grid-cols-2 gap-[10px] sm:grid-cols-3 xl:grid-cols-6">
            <MetricTile label="Current price" value={formatDecimal(curPrice)} />
            <MetricTile label="Suggested price" value={formatDecimal(suggestedPrice)} />
            <MetricTile label="Unit cost" value={formatDecimal(snapString(snap, "unit_cost"))} />
            <MetricTile
              label="Projected cost"
              value={commodity.projectedUnitCost ? formatDecimal(commodity.projectedUnitCost) : "–"}
            />
            <MetricTile label="Margin Δ vs hold" value={formatDecimal(r.gross_margin_impact_vs_hold)} />
            <MetricTile
              label="Authority"
              value={r.escalation_required ? "Director" : "Manager"}
              sub={r.escalation_required ? "Escalated" : "Standard"}
            />
          </div>

          {/* Inventory preview */}
          <div className="rounded-[10px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[14px] py-[12px]">
            <div className="mb-[8px] flex flex-wrap items-center justify-between gap-[8px]">
              <h3 className="text-[13px] font-semibold text-[#171e31]">Inventory preview</h3>
              <div className="flex flex-wrap items-center gap-[6px]">
                <span
                  className={`inline-flex rounded-full px-[8px] py-[2px] text-[10px] font-semibold ${
                    r.stock_feasible ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#fdf2f4] text-[#a13447]"
                  }`}
                >
                  {r.stock_feasible ? "Stock feasible" : "Stock shortage"}
                </span>
                {inv.transferQty !== null && inv.transferQty > 0 && (
                  <span className="inline-flex rounded-full bg-[#e9edff] px-[8px] py-[2px] text-[10px] font-semibold text-[#293d9e]">
                    Transfer proposed: {inv.transferQty} units
                  </span>
                )}
              </div>
            </div>
            <div className="grid grid-cols-2 gap-[10px] text-[12px] sm:grid-cols-4">
              <div>
                <span className="block text-[10px] font-medium uppercase tracking-[0.4px] text-[#68748a]">
                  Available inventory
                </span>
                <span className="font-semibold tabular-nums text-[#171e31]">
                  {inv.availableInventory !== null ? inv.availableInventory : "–"}
                </span>
              </div>
              <div>
                <span className="block text-[10px] font-medium uppercase tracking-[0.4px] text-[#68748a]">
                  Expected demand
                </span>
                <span className="font-semibold tabular-nums text-[#171e31]">
                  {inv.holdDemand !== null ? inv.holdDemand : "–"}
                </span>
              </div>
              <div>
                <span className="block text-[10px] font-medium uppercase tracking-[0.4px] text-[#68748a]">
                  Transfer route
                </span>
                <span className="font-semibold text-[#171e31]">
                  {inv.transferLines.length > 0
                    ? `${inv.transferLines[0].source ?? "?"} → ${inv.transferLines[0].destination ?? "?"}`
                    : "None"}
                </span>
              </div>
              <div>
                <span className="block text-[10px] font-medium uppercase tracking-[0.4px] text-[#68748a]">
                  Forecast lost units
                </span>
                <span className={`font-semibold tabular-nums ${hasShortage ? "text-[#a13447]" : "text-[#171e31]"}`}>
                  {holdRecon.lost !== null ? holdRecon.lost : "–"}
                </span>
              </div>
            </div>
            {hasShortage && (
              <p className="mt-[8px] rounded-[6px] border border-solid border-[#f2d39c] bg-[#fff2da] px-[10px] py-[6px] text-[11px] text-[#805118]">
                Inventory warning: stock does not fully cover projected demand
                {holdRecon.lost !== null ? ` (${holdRecon.lost} units short in HOLD scenario)` : ""}.
                Open <strong>View full analysis</strong> for location-level stock and transfer checks.
              </p>
            )}
          </div>

          {/* Compact agent contribution preview */}
          <div className="flex flex-col gap-[8px]">
            <div className="flex items-center justify-between gap-[8px]">
              <h3 className="text-[13px] font-semibold text-[#171e31]">Agent contribution preview</h3>
              <a
                href={`#/decisions/${r.recommendation_id}`}
                className="text-[12px] font-semibold text-[#293d9e] no-underline hover:underline"
              >
                Inspect full provenance →
              </a>
            </div>
            <div className="grid grid-cols-1 gap-[8px] xl:grid-cols-3">
              <OverviewAgentRow name="Competitive Agent" contrib={comp} />
              <OverviewAgentRow name="Inventory Agent" contrib={invAgent} />
              <OverviewAgentRow
                name="Commodity Agent"
                contrib={commAgent}
                extraNote={
                  commodity.hasSecondaryRec
                    ? `Cost estimate + separate recommendation (${commodity.secondaryRecId?.slice(0, 8)}…)`
                    : commodity.hasEstimate
                      ? "Cost estimate only (no separate recommendation)"
                      : undefined
                }
              />
            </div>
          </div>
        </div>
      </div>

      {/* Preserved quick Suggestion / Approve / Reject / Reason workflow */}
      <DecisionActionCard
        rec={r}
        principal={principal}
        identityState={identityState}
        onIdentityInvalidated={onIdentityInvalidated}
        onDecided={() => {
          detail.reload(true);
          onChanged();
        }}
      />
    </div>
  );
}

function OverviewAgentRow({
  name,
  contrib,
  extraNote,
}: {
  name: string;
  contrib: AgentContribution | null;
  extraNote?: string;
}) {
  return (
    <div className="flex flex-col gap-[5px] rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[10px]">
      <div className="flex flex-wrap items-center justify-between gap-[6px]">
        <span className="text-[12px] font-semibold text-[#171e31]">{name}</span>
        <span className={`inline-flex rounded-full px-[7px] py-[1px] text-[10px] font-semibold ${shortInfluenceBadgeClass(contrib)}`}>
          {shortInfluenceLabel(contrib)}
        </span>
      </div>
      <p className="text-[11px] leading-[16px] text-[#536075]">
        {contrib?.decision_usage?.summary ?? "No structured contribution summary returned."}
      </p>
      {extraNote && <p className="text-[10px] font-medium text-[#68748a]">{extraNote}</p>}
    </div>
  );
}

/** Comprehensive deep-link breakdown view shown on `#/decisions/<recommendation-id>`. */
function FullCommercialAnalysis({
  id,
  principal,
  identityState,
  onIdentityInvalidated,
  onChanged,
}: {
  id: string;
  principal?: PrincipalInfo | null;
  identityState: IdentityState;
  onIdentityInvalidated?: () => void;
  onChanged: () => void;
}) {
  const detail = useApi(() => api.commercial.recommendation(id), [id]);
  const alternatives = useApi(() => api.commercial.alternatives(id), [id]);
  const evidence = useApi(() => api.commercial.evidence(id), [id]);
  const sensitivity = useApi(() => api.commercial.sensitivity(id), [id]);

  if (detail.loading && !detail.data) {
    return (
      <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[28px]">
        <p className="text-[14px] text-[#536075]">Loading full commercial decision analysis…</p>
      </div>
    );
  }
  if (detail.error || !detail.data) {
    return (
      <div
        className="flex flex-wrap items-center justify-between gap-[12px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[20px]"
        role="alert"
      >
        <p className="text-[13px] text-[#a13447]">
          <strong>Could not load analysis.</strong> {detail.error ?? "Not found"}
        </p>
        <button
          type="button"
          onClick={() => detail.reload()}
          className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#a13447]"
        >
          Try again
        </button>
      </div>
    );
  }

  const r = detail.data;
  const ev: CommercialEvidence | null = evidence.data;
  const sens: CommercialSensitivity | null = sensitivity.data;
  const alts: CommercialAlternative[] = alternatives.data?.alternatives ?? r.alternatives ?? [];
  const snap: Record<string, unknown> = ev?.evidence_snapshot ?? r.evidence_snapshot ?? {};
  const contribs = ev?.agent_contributions ?? r.agent_contributions ?? null;
  const schemaVer = ev?.provenance_schema_version ?? r.provenance_schema_version ?? null;

  const comp = getAgentContribution(contribs, "competitive");
  const invAgent = getAgentContribution(contribs, "inventory");
  const commAgent = getAgentContribution(contribs, "commodity");
  const commodity = getCommoditySummary({
    commodity_ref_id: ev?.commodity_ref_id ?? r.commodity_ref_id,
    evidence_snapshot: snap,
    agent_contributions: contribs,
  });
  const inv = getInventorySnapshotDetails(snap);
  const curPrice = snapString(snap, "current_price");
  const suggestedPrice = getSuggestedPrice({ ...r, alternatives: alts, evidence_snapshot: snap });
  const holdRecon = getReconMetrics(inv.reconciliation, "hold");
  const htRecon = getReconMetrics(inv.reconciliation, "hold_with_transfer");
  const allLocations = Array.from(
    new Set([
      ...Object.keys(inv.locationStock),
      ...Object.keys(inv.locationDemand),
      ...Object.keys(inv.forecastCoverage),
    ]),
  ).sort();
  const evidenceIssues = snapStringArray(snap, "evidence_issues");
  const invFindings = invAgent?.findings ?? {};
  const compFindings = comp?.findings ?? {};
  const compEvalAlts = Array.isArray(comp?.decision_usage?.evaluated_alternatives)
    ? comp!.decision_usage.evaluated_alternatives
    : [];

  return (
    <div className="flex flex-col gap-[18px]">
      {/* Section A — Final Commercial Recommendation */}
      <section className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white">
        <div className="flex flex-wrap items-start justify-between gap-[12px] border-0 border-b border-solid border-[#e2e7f0] px-[20px] py-[16px]">
          <div className="flex min-w-0 flex-1 flex-col gap-[3px]">
            <span className="text-[11px] font-semibold uppercase tracking-[0.6px] text-[#293d9e]">
              A. Final Commercial Recommendation (Sole Decision Authority)
            </span>
            <h1 className="text-[24px] font-semibold leading-[30px] text-[#171e31]">
              {r.sku} · {formatActionLabel(r.selected_action)}
            </h1>
            <p className="text-[13px] text-[#536075]">
              {r.category.replace(/_/g, " ")} · {r.location_scope} · origin {r.origin_date} · scenario {r.scenario_id}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-[6px]">
            <ClassificationBadge value={r.data_classification} />
            <ExecutionBadge value={r.execution_status} />
            <span className={`inline-flex rounded-full px-[9px] py-[4px] text-[11px] font-semibold ${deriveDisplayStatus(r).pillClasses}`}>
              {deriveDisplayStatus(r).label}
            </span>
          </div>
        </div>

        <div className="flex flex-col gap-[14px] px-[20px] py-[16px]">
          <div className="grid grid-cols-2 gap-[10px] sm:grid-cols-4 xl:grid-cols-8">
            <MetricTile label="Current price" value={formatDecimal(curPrice)} />
            <MetricTile label="Proposed price" value={formatDecimal(suggestedPrice)} />
            <MetricTile label="Unit cost" value={formatDecimal(snapString(snap, "unit_cost"))} />
            <MetricTile label="Projected cost" value={formatDecimal(commodity.projectedUnitCost)} />
            <MetricTile label="Revenue Δ" value={formatDecimal(r.revenue_impact_vs_hold)} />
            <MetricTile label="Gross margin Δ" value={formatDecimal(r.gross_margin_impact_vs_hold)} />
            <MetricTile
              label="Net impact"
              value={`${formatDecimal(r.net_contribution_low)} – ${formatDecimal(r.net_contribution_high)}`}
            />
            <MetricTile
              label="Approval authority"
              value={r.escalation_required ? "Director" : "Manager"}
              sub={r.escalation_required ? "Escalated" : "Standard"}
            />
          </div>

          {alts.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-[12px]">
                <thead>
                  <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                    <th className="py-[8px] pr-[10px] font-semibold">Alternative</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Price</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Unit cost</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Fulfilled / Demand</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Net impact (low–high)</th>
                    <th className="py-[8px] pr-[10px] font-semibold">Feasible</th>
                    <th className="py-[8px] font-semibold">Status / Codes</th>
                  </tr>
                </thead>
                <tbody>
                  {alts.map((a) => {
                    const isSelected = a.action_type === r.selected_action;
                    return (
                      <tr
                        key={a.action_type}
                        className={`border-0 border-b border-solid border-[#f1f4f9] ${isSelected ? "bg-[#f2f4ff]/70" : ""}`}
                      >
                        <td className="py-[8px] pr-[10px] font-medium text-[#171e31]">
                          {formatActionLabel(a.action_type)}
                          {isSelected && (
                            <span className="ml-[6px] inline-flex rounded-full bg-[#e9edff] px-[6px] py-[1px] text-[10px] font-semibold text-[#293d9e]">
                              Selected
                            </span>
                          )}
                        </td>
                        <td className="py-[8px] pr-[10px] text-right tabular-nums">{formatDecimal(a.price)}</td>
                        <td className="py-[8px] pr-[10px] text-right tabular-nums">{formatDecimal(a.unit_cost)}</td>
                        <td className="py-[8px] pr-[10px] text-right tabular-nums">
                          {a.expected_fulfilled_units} / {a.expected_demand_units}
                        </td>
                        <td className="py-[8px] pr-[10px] text-right tabular-nums">
                          {formatDecimal(a.net_incremental_impact_low)} – {formatDecimal(a.net_incremental_impact_high)}
                        </td>
                        <td className="py-[8px] pr-[10px]">{a.stock_feasible && a.admissible ? "Yes" : "No"}</td>
                        <td className="py-[8px] text-[11px] text-[#536075]">
                          {(() => {
                            const fin = deriveFinancialDisplay({
                              financial_status: a.financial_status,
                              net_contribution_low: a.net_incremental_impact_low,
                              net_contribution_high: a.net_incremental_impact_high,
                              selected_action: a.action_type,
                            });
                            return (
                              <span
                                title={fin.note ?? undefined}
                                className={`inline-flex rounded-full px-[7px] py-[1px] text-[10px] font-semibold ${fin.badgeClasses}`}
                              >
                                {fin.label}
                              </span>
                            );
                          })()}
                          {a.reason_codes.length > 0 && (
                            <span className="block font-mono text-[10px] text-[#68748a]">
                              {a.reason_codes.join(", ")}
                            </span>
                          )}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </section>

      {/* Section B — Stock & Inventory Overview */}
      <section className="flex flex-col gap-[14px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[18px]">
        <div className="flex flex-wrap items-center justify-between gap-[8px]">
          <div>
            <span className="text-[11px] font-semibold uppercase tracking-[0.6px] text-[#293d9e]">
              B. Stock & Inventory Overview
            </span>
            <h2 className="text-[18px] font-semibold text-[#171e31]">
              Physical Stock, Demand Forecast, Transfers & Feasibility
            </h2>
          </div>
          <span
            className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold ${
              r.stock_feasible ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#fdf2f4] text-[#a13447]"
            }`}
          >
            {r.stock_feasible ? "Commercial feasibility: Feasible" : "Commercial feasibility: Infeasible / Short"}
          </span>
        </div>

        {/* 1. Physical stock vs Forecast summary */}
        <div className="grid grid-cols-2 gap-[10px] sm:grid-cols-3 xl:grid-cols-6">
          <MetricTile
            label="Available inventory"
            value={inv.availableInventory !== null ? String(inv.availableInventory) : "–"}
            sub="Physical stock (snapshot)"
          />
          <MetricTile
            label="Physical before sales"
            value={holdRecon.physical !== null ? String(holdRecon.physical) : "–"}
            sub="Incl. donor warehouses"
          />
          <MetricTile
            label="Expected demand"
            value={inv.holdDemand !== null ? String(inv.holdDemand) : "–"}
            sub="Forecast (NOT stock)"
          />
          <MetricTile
            label="Fulfilled / Lost (HOLD)"
            value={holdRecon.fulfilled !== null && holdRecon.lost !== null ? `${holdRecon.fulfilled} / ${holdRecon.lost}` : "–"}
            sub="Commercial calculation"
          />
          <MetricTile
            label="Transfer qty"
            value={inv.transferQty !== null ? String(inv.transferQty) : "–"}
            sub={inv.transferCostLow && inv.transferCostHigh ? `Cost ${formatDecimal(inv.transferCostLow)}–${formatDecimal(inv.transferCostHigh)}` : "No transfer cost"}
          />
          <MetricTile
            label="Demand deadline"
            value={inv.demandDeadline ?? "–"}
            sub={inv.forecastSource ? formatEnumLabel(inv.forecastSource) : "No forecast source"}
          />
        </div>

        {/* 2. Per-location stock & demand table */}
        {allLocations.length > 0 ? (
          <div className="overflow-x-auto">
            <h3 className="mb-[6px] text-[13px] font-semibold text-[#171e31]">
              Location-level physical stock vs. forecast demand
            </h3>
            <table className="w-full border-collapse text-left text-[12px]">
              <thead>
                <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                  <th className="py-[7px] pr-[10px] font-semibold">Location</th>
                  <th className="py-[7px] pr-[10px] text-right font-semibold">Physical stock</th>
                  <th className="py-[7px] pr-[10px] text-right font-semibold">Post-transfer stock</th>
                  <th className="py-[7px] pr-[10px] text-right font-semibold">Forecast demand</th>
                  <th className="py-[7px] pr-[10px] font-semibold">Forecast source</th>
                  <th className="py-[7px] font-semibold">Coverage (days)</th>
                </tr>
              </thead>
              <tbody>
                {allLocations.map((loc) => {
                  const st = inv.locationStock[loc];
                  const post = htRecon.postStock[loc];
                  const dm = inv.locationDemand[loc];
                  const cov = inv.forecastCoverage[loc];
                  return (
                    <tr key={loc} className="border-0 border-b border-solid border-[#f1f4f9]">
                      <td className="py-[7px] pr-[10px] font-mono text-[11px] font-medium text-[#171e31]">{loc}</td>
                      <td className="py-[7px] pr-[10px] text-right tabular-nums">{st !== undefined ? st : "–"}</td>
                      <td className="py-[7px] pr-[10px] text-right tabular-nums">{post !== undefined ? post : "–"}</td>
                      <td className="py-[7px] pr-[10px] text-right tabular-nums">{dm !== undefined ? dm : "–"}</td>
                      <td className="py-[7px] pr-[10px] text-[11px] text-[#536075]">
                        {cov ? formatEnumLabel(cov.source) : "–"}
                      </td>
                      <td className="py-[7px] text-[11px] text-[#536075]">
                        {cov ? `${cov.covered_days} covered / ${cov.missing_days} missing${cov.duplicate_target_dates ? " (dup dates)" : ""}` : "–"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="rounded-[8px] border border-dashed border-[#d5dceb] bg-[#f7f9fc] px-[12px] py-[10px] text-[12px] text-[#68748a]">
            Per-location stock and demand breakdown is not recorded in this snapshot.
          </p>
        )}

        {/* Demand assumptions & forecast metadata */}
        <div className="flex flex-wrap gap-x-[16px] gap-y-[4px] rounded-[8px] bg-[#f7f9fc] px-[12px] py-[9px] text-[12px] text-[#536075]">
          <span><strong className="text-[#171e31]">Demand basis:</strong> {inv.demandBasis ?? "Not recorded"}</span>
          <span><strong className="text-[#171e31]">Forecast run:</strong> <span className="font-mono text-[11px]">{inv.forecastRunId ?? "Not recorded"}</span></span>
          <span><strong className="text-[#171e31]">Fallback stores:</strong> {inv.fallbackStores.length > 0 ? inv.fallbackStores.join(", ") : "None"}</span>
          <span><strong className="text-[#171e31]">In-transit qty:</strong> {holdRecon.inTransit !== null ? holdRecon.inTransit : "–"}</span>
        </div>

        {/* Donor checks & Validated transfer lines */}
        {(inv.donorChecks.length > 0 || inv.transferLines.length > 0) && (
          <div className="grid grid-cols-1 gap-[12px] xl:grid-cols-2">
            {inv.donorChecks.length > 0 && (
              <div className="rounded-[8px] border border-solid border-[#e2e7f0] p-[12px]">
                <h3 className="mb-[6px] text-[13px] font-semibold text-[#171e31]">Donor stock checks</h3>
                {inv.donorChecks.map((dc, idx) => (
                  <dl key={idx} className="grid grid-cols-2 gap-x-[10px] gap-y-[3px] text-[11px] text-[#536075]">
                    <div><strong className="text-[#171e31]">Location:</strong> <span className="font-mono">{dc.location_id ?? "–"}</span></div>
                    <div><strong className="text-[#171e31]">Source:</strong> {dc.source ?? "–"}</div>
                    <div><strong className="text-[#171e31]">Physical:</strong> {dc.physical_stock ?? "–"}</div>
                    <div><strong className="text-[#171e31]">Usable donor:</strong> {dc.usable_donor_stock ?? "–"}</div>
                    <div><strong className="text-[#171e31]">Reserved:</strong> {dc.active_reserved ?? "–"}</div>
                    <div><strong className="text-[#171e31]">Committed out:</strong> {dc.active_committed_out ?? "–"}</div>
                  </dl>
                ))}
              </div>
            )}

            {inv.transferLines.length > 0 && (
              <div className="rounded-[8px] border border-solid border-[#e2e7f0] p-[12px]">
                <h3 className="mb-[6px] text-[13px] font-semibold text-[#171e31]">Validated transfer lines & ETA</h3>
                {inv.transferLines.map((tl, idx) => (
                  <dl key={idx} className="grid grid-cols-2 gap-x-[10px] gap-y-[3px] text-[11px] text-[#536075]">
                    <div><strong className="text-[#171e31]">Route:</strong> <span className="font-mono">{tl.source ?? "?"} → {tl.destination ?? "?"}</span></div>
                    <div><strong className="text-[#171e31]">Qty:</strong> {tl.qty ?? "–"} (pack {tl.case_pack_units ?? "–"}, cap {tl.max_capacity_units ?? "–"})</div>
                    <div><strong className="text-[#171e31]">Lane:</strong> <span className="font-mono">{tl.lane_id ?? "–"}</span></div>
                    <div><strong className="text-[#171e31]">Lead time:</strong> {tl.lead_time_days !== null ? `${tl.lead_time_days} days` : "–"}</div>
                    <div><strong className="text-[#171e31]">Cost:</strong> {formatDecimal(tl.cost_low)} – {formatDecimal(tl.cost_high)} ({formatDecimal(tl.unit_transfer_cost)}/u)</div>
                    <div><strong className="text-[#171e31]">ETA:</strong> {tl.eta_date ?? "–"} ({tl.arrives_in_time === true ? "In time" : tl.arrives_in_time === false ? "Late" : "Unknown"})</div>
                    <div><strong className="text-[#171e31]">ETA source:</strong> {tl.eta_source ?? "–"}</div>
                    <div><strong className="text-[#171e31]">Deadline:</strong> {tl.demand_deadline ?? "–"}</div>
                  </dl>
                ))}
              </div>
            )}
          </div>
        )}

        {/* Inventory Agent Recommendation vs Commercial calculation */}
        <div className="grid grid-cols-1 gap-[12px] xl:grid-cols-2">
          <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f9fafc] p-[12px] text-[12px]">
            <h3 className="mb-[4px] text-[13px] font-semibold text-[#171e31]">
              Inventory Agent Recommendation (Upstream)
            </h3>
            {invAgent?.link_status === "LINKED" ? (
              <div className="flex flex-col gap-[3px] text-[#536075]">
                <div><strong className="text-[#171e31]">Action type:</strong> {snapString(invFindings, "action_type") ?? "Not snapshotted"}</div>
                <div><strong className="text-[#171e31]">Risk classification:</strong> {snapString(invFindings, "risk_classification") ?? "Not snapshotted"}</div>
                <div><strong className="text-[#171e31]">Proposed qty / Residual shortage:</strong> {typeof invFindings.proposed_qty === "number" ? invFindings.proposed_qty : "–"} / {typeof invFindings.residual_shortage_qty === "number" ? invFindings.residual_shortage_qty : "–"}</div>
                {invAgent.rationale && <p className="mt-[4px] text-[#4c5568]">{invAgent.rationale}</p>}
              </div>
            ) : (
              <p className="text-[#68748a]">No Inventory Agent recommendation is linked to this Commercial decision.</p>
            )}
          </div>

          <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f9fafc] p-[12px] text-[12px]">
            <h3 className="mb-[4px] text-[13px] font-semibold text-[#171e31]">
              Commercial Feasibility Calculation
            </h3>
            <p className="leading-[18px] text-[#536075]">
              {invAgent?.decision_usage?.summary ?? "Commercial feasibility computed from persisted stock and demand maps."}
              {htRecon.fulfilled !== null && holdRecon.fulfilled !== null && (
                <span>
                  {" "}Reconciliation: HOLD fulfills {holdRecon.fulfilled} units ({holdRecon.lost ?? 0} lost); HOLD_WITH_TRANSFER fulfills {htRecon.fulfilled} units ({htRecon.lost ?? 0} lost).
                </span>
              )}
            </p>
          </div>
        </div>
      </section>

      {/* Section C — Commodity & Cost Overview */}
      <section className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[18px]">
        <div>
          <span className="text-[11px] font-semibold uppercase tracking-[0.6px] text-[#293d9e]">
            C. Commodity & Cost Overview
          </span>
          <h2 className="text-[18px] font-semibold text-[#171e31]">
            Cost Estimate vs. Linked Commodity Recommendation
          </h2>
        </div>

        <div className="grid grid-cols-1 gap-[12px] xl:grid-cols-2">
          <div className="flex flex-col gap-[8px] rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f9fafc] p-[14px]">
            <div className="flex items-center justify-between gap-[8px]">
              <h3 className="text-[13px] font-semibold text-[#171e31]">
                Primary · commodity.cost_estimate
              </h3>
              <span className={`inline-flex rounded-full px-[7px] py-[2px] text-[10px] font-semibold ${commodity.hasEstimate ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#edf1f6] text-[#536075]"}`}>
                {commodity.hasEstimate ? (commodity.costStatus ?? "Linked") : "Not linked"}
              </span>
            </div>
            <dl className="grid grid-cols-2 gap-x-[12px] gap-y-[4px] text-[12px] text-[#536075]">
              <div><strong className="text-[#171e31]">Instrument:</strong> <span className="font-mono">{commodity.commodityId ?? "Not recorded"}</span></div>
              <div><strong className="text-[#171e31]">Estimate ID:</strong> <span className="break-all font-mono text-[10px]">{commodity.estimateId ?? "none"}</span></div>
              <div><strong className="text-[#171e31]">Baseline unit cost:</strong> {formatDecimal(commodity.previousUnitCost)}</div>
              <div><strong className="text-[#171e31]">Projected unit cost:</strong> {formatDecimal(commodity.projectedUnitCost)}</div>
              <div><strong className="text-[#171e31]">Cost change %:</strong> {commodity.costChangePct ? `${commodity.costChangePct}%` : "Not recorded"}</div>
              <div><strong className="text-[#171e31]">Supplier pass-through:</strong> {commodity.supplierPassThrough ?? "Not recorded"}</div>
              <div><strong className="text-[#171e31]">Effective date:</strong> {commodity.effectiveDate ?? "Not recorded"}</div>
              <div><strong className="text-[#171e31]">Effective saving/unit:</strong> {formatDecimal(commodity.effectiveSavingPerUnit)}</div>
            </dl>
            <p className="border-0 border-t border-solid border-[#e2e7f0] pt-[8px] text-[11px] leading-[16px] text-[#4c5568]">
              {commAgent?.decision_usage?.summary ?? "No commodity cost estimate consumed."}
            </p>
          </div>

          <div className="flex flex-col justify-between gap-[8px]">
            <SecondaryCommodityRecordBox record={commAgent?.secondary_source_record ?? null} />
            {commAgent && commAgent.evidence_refs.length > 0 && (
              <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-white p-[10px] text-[11px] text-[#536075]">
                <strong className="block text-[#171e31]">Commodity quote / evidence references</strong>
                <ul className="mt-[4px] list-disc pl-[16px] font-mono text-[10px]">
                  {commAgent.evidence_refs.map((ref, idx) => (
                    <li key={idx} className="break-all">{formatEvidenceRefSummary(ref)}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </div>
      </section>

      {/* Section D — Competitive Pricing Overview */}
      <section className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[18px]">
        <div>
          <span className="text-[11px] font-semibold uppercase tracking-[0.6px] text-[#293d9e]">
            D. Competitive Pricing Overview
          </span>
          <h2 className="text-[18px] font-semibold text-[#171e31]">
            Competitor Positioning & Evaluated Matching Options
          </h2>
        </div>

        <div className="grid grid-cols-2 gap-[10px] sm:grid-cols-3 xl:grid-cols-6">
          <MetricTile label="Current price" value={formatDecimal(curPrice)} />
          <MetricTile label="Match / proposed" value={formatDecimal(snapString(snap, "match_price"))} />
          <MetricTile label="Competitor ID" value={snapString(compFindings, "competitor_id") ?? "Not recorded"} />
          <MetricTile label="Competitor price" value={formatDecimal(snapString(compFindings, "competitor_price"))} />
          <MetricTile label="Price gap %" value={snapString(compFindings, "gap_pct") ? `${snapString(compFindings, "gap_pct")}%` : "Not recorded"} />
          <MetricTile
            label="Persistence"
            value={typeof compFindings.persistent_days === "number" ? `${compFindings.persistent_days} days` : "Not recorded"}
          />
        </div>

        <div className="grid grid-cols-1 gap-[12px] xl:grid-cols-2">
          <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f9fafc] p-[12px] text-[12px] text-[#536075]">
            <div>
              <strong className="text-[#171e31]">Competitive ref:</strong>{" "}
              {comp?.source_record_id ? (
                <span className="font-mono text-[11px] text-[#171e31]">
                  {comp.source_record_id}
                </span>
              ) : (
                "Not linked"
              )}
            </div>
            <div><strong className="text-[#171e31]">Recommended option:</strong> {snapString(compFindings, "recommended_option") ?? "Not recorded"}</div>
            <div><strong className="text-[#171e31]">Pack sizes:</strong> {snapString(compFindings, "our_pack") ?? "–"} vs. {snapString(compFindings, "competitor_pack") ?? "–"}</div>
            {comp?.rationale && (
              <p className="mt-[6px] rounded-[6px] bg-white px-[8px] py-[6px] text-[#4c5568]">
                {comp.rationale}
              </p>
            )}
          </div>

          <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f9fafc] p-[12px] text-[12px] text-[#536075]">
            <h3 className="mb-[4px] text-[13px] font-semibold text-[#171e31]">
              Evaluated Alternatives vs. Final Selected Action
            </h3>
            <p className="leading-[18px]">
              <strong>Evaluated from Competitive input:</strong>{" "}
              {compEvalAlts.length > 0 ? compEvalAlts.map((a) => formatActionLabel(a)).join(", ") : "None"}.
            </p>
            <p className="mt-[4px] leading-[18px]">
              <strong>Final Commercial action:</strong> {formatActionLabel(r.selected_action)}
              {comp?.decision_usage?.selected_from_agent_option
                ? " (selected a Competitive matching option)."
                : " (did not select a Competitive matching option)."}
            </p>
          </div>
        </div>
      </section>

      {/* Section E — Multi-Agent Contributions & Provenance */}
      <MultiAgentProvenanceSection
        schemaVersion={schemaVer}
        contributions={contribs}
        recommendationId={r.recommendation_id}
      />

      {/* Section F — How the Commercial Decision Was Made */}
      <DecisionExplanationSection
        rec={r}
        alts={alts}
        snap={snap}
        inv={inv}
        commodity={commodity}
        comp={comp}
        invAgent={invAgent}
        commAgent={commAgent}
        evidenceIssues={evidenceIssues}
      />

      {/* Decision Action & Reason (all safeguards preserved) */}
      <DecisionActionCard
        rec={r}
        principal={principal}
        identityState={identityState}
        onIdentityInvalidated={onIdentityInvalidated}
        onDecided={() => {
          detail.reload(true);
          alternatives.reload(true);
          evidence.reload(true);
          sensitivity.reload(true);
          onChanged();
        }}
      />

      {/* Expandable Technical Evidence & Conflicts */}
      <details className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[14px]">
        <summary className="cursor-pointer text-[14px] font-semibold text-[#171e31]">
          Technical Evidence, Policy Metadata & Conflicts
        </summary>
        <div className="mt-[12px] grid grid-cols-1 gap-[14px] border-0 border-t border-solid border-[#f1f4f9] pt-[12px] xl:grid-cols-2">
          <div className="flex flex-col gap-[6px] text-[12px] text-[#536075]">
            <div><strong className="text-[#171e31]">Evidence origin:</strong> {snapString(snap, "evidence_origin") ?? "–"}</div>
            <div><strong className="text-[#171e31]">Policy / Calculation:</strong> {ev?.policy_version ?? r.policy_version} · {ev?.calculation_version ?? r.calculation_version}</div>
            <div className="break-all font-mono text-[11px]">
              <strong className="font-sans text-[#171e31]">Evidence fingerprint:</strong> {ev?.evidence_fingerprint ?? r.evidence_fingerprint}
            </div>
            <div className="break-all font-mono text-[11px]">
              <strong className="font-sans text-[#171e31]">Content checksum:</strong> {ev?.content_checksum ?? r.content_checksum}
            </div>
            {(sens?.assumptions ?? r.assumptions).length > 0 && (
              <ul className="mt-[4px] list-disc pl-[18px] leading-[18px]">
                {(sens?.assumptions ?? r.assumptions).map((a, i) => <li key={i}>{a}</li>)}
              </ul>
            )}
          </div>
          <div className="flex flex-col gap-[6px] text-[12px] text-[#536075]">
            {(() => {
              const fin = deriveFinancialDisplay({
                financial_status: sens?.financial_status ?? r.financial_status,
                net_contribution_low: sens?.net_contribution_low ?? r.net_contribution_low,
                net_contribution_high: sens?.net_contribution_high ?? r.net_contribution_high,
                selected_action: r.selected_action,
              });
              return (
                <div>
                  <strong className="text-[#171e31]">Financial classification:</strong> {fin.label}
                  {fin.rawBackendStatus && (
                    <span className="ml-[4px] font-mono text-[10px] text-[#68748a]">
                      (backend: {fin.rawBackendStatus})
                    </span>
                  )}
                </div>
              );
            })()}
            <div><strong className="text-[#171e31]">Risk classification:</strong> {r.risk_classification}</div>
            <div><strong className="text-[#171e31]">Assumption sensitive:</strong> {(sens?.assumption_sensitive ?? r.assumption_sensitive) ? "Yes" : "No"}</div>
            <div><strong className="text-[#171e31]">Escalation required:</strong> {r.escalation_required ? "Yes (category_director authority)" : "No"}</div>
            {r.reason_codes.length > 0 && (
              <div><strong className="text-[#171e31]">Reason codes:</strong> <span className="font-mono text-[11px]">{r.reason_codes.join(", ")}</span></div>
            )}
            {evidenceIssues.length > 0 && (
              <div className="rounded-[6px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[8px] text-[#805118]">
                <strong>Evidence issues:</strong> {evidenceIssues.join("; ")}
              </div>
            )}
          </div>
        </div>
      </details>
    </div>
  );
}

type StepTag = "Recorded fact" | "Computed outcome" | "Unresolved assumption";

function tagBadgeClass(tag: StepTag): string {
  if (tag === "Recorded fact") return "bg-[#e7f5ef] text-[#18766f]";
  if (tag === "Computed outcome") return "bg-[#e9edff] text-[#293d9e]";
  return "bg-[#fff2da] text-[#805118]";
}

function DecisionExplanationSection({
  rec,
  alts,
  snap,
  inv,
  commodity,
  comp,
  invAgent,
  commAgent,
  evidenceIssues,
}: {
  rec: CommercialRecommendation;
  alts: CommercialAlternative[];
  snap: Record<string, unknown>;
  inv: ReturnType<typeof getInventorySnapshotDetails>;
  commodity: ReturnType<typeof getCommoditySummary>;
  comp: AgentContribution | null;
  invAgent: AgentContribution | null;
  commAgent: AgentContribution | null;
  evidenceIssues: string[];
}) {
  const curPrice = snapString(snap, "current_price");
  const matchPrice = snapString(snap, "match_price");
  const baseCost = snapString(snap, "unit_cost");
  const holdRecon = getReconMetrics(inv.reconciliation, "hold");
  const marginFloorCodes = alts.flatMap((a) => a.reason_codes).filter((c) => c === "BELOW_MARGIN_FLOOR");
  const unfavCodes = alts.filter((a) => a.financial_status === "FINANCIALLY_UNFAVORABLE").map((a) => formatActionLabel(a.action_type));

  const steps: { title: string; tag: StepTag; body: string }[] = [
    {
      title: "1. Initial commercial baseline",
      tag: "Recorded fact",
      body: `SKU ${rec.sku} (${rec.location_scope}, origin ${rec.origin_date}) starts from current price ${formatDecimal(curPrice)}, baseline unit cost ${formatDecimal(baseCost)}, expected demand ${inv.holdDemand ?? "unavailable"} units, and available inventory ${inv.availableInventory ?? "unavailable"} units.`,
    },
    {
      title: "2. Competitive pricing alternatives",
      tag: "Computed outcome",
      body:
        comp?.link_status === "LINKED"
          ? comp.decision_usage?.summary ?? `Match price ${formatDecimal(matchPrice)} evaluated against current price ${formatDecimal(curPrice)}.`
          : "No Competitive recommendation record is linked; match price comparison was supplied outside a Competitive Agent link.",
    },
    {
      title: "3. Inventory feasibility & demand constraints",
      tag: "Computed outcome",
      body:
        `HOLD fulfillment is ${holdRecon.fulfilled !== null ? holdRecon.fulfilled : "unavailable"} units (${holdRecon.lost !== null ? `${holdRecon.lost} lost` : "lost units unavailable"}). ` +
        (invAgent?.decision_usage?.summary ?? "No Inventory Agent transfer plan was consumed."),
    },
    {
      title: "4. Commodity cost adjustment",
      tag: "Computed outcome",
      body:
        commodity.hasEstimate
          ? commAgent?.decision_usage?.summary ?? `Projected unit cost ${formatDecimal(commodity.projectedUnitCost)} compared against baseline ${formatDecimal(baseCost)}.`
          : "No Commodity cost estimate is linked; baseline unit cost was used.",
    },
    {
      title: "5. Margin & business constraints",
      tag: "Computed outcome",
      body:
        marginFloorCodes.length > 0 || unfavCodes.length > 0 || evidenceIssues.length > 0
          ? [
              marginFloorCodes.length > 0 ? "Margin floor constraint triggered (BELOW_MARGIN_FLOOR)." : "",
              unfavCodes.length > 0 ? `Financially unfavorable alternative(s): ${unfavCodes.join(", ")}.` : "",
              evidenceIssues.length > 0 ? `Evidence issues flagged: ${evidenceIssues.join("; ")}.` : "",
            ]
              .filter(Boolean)
              .join(" ")
          : "No margin-floor violations, unfavorable alternative rejections, or evidence-issue blocks were recorded.",
    },
    {
      title: "6. Alternatives considered",
      tag: "Computed outcome",
      body:
        alts.length > 0
          ? alts
              .map(
                (a) =>
                  `${formatActionLabel(a.action_type)} (net ${formatDecimal(a.net_incremental_impact_low)}–${formatDecimal(a.net_incremental_impact_high)}, ${a.stock_feasible ? "feasible" : "infeasible"})`,
              )
              .join(" · ")
          : "No evaluated alternatives recorded.",
    },
    {
      title: "7. Why the final action was selected",
      tag: "Computed outcome",
      body: `${rec.explanation || `Selected ${formatActionLabel(rec.selected_action)}.`}${
        rec.reason_codes.length > 0 ? ` Reason codes: ${rec.reason_codes.join(", ")}.` : ""
      }`,
    },
    {
      title: "8. Remaining risks, assumptions & escalation",
      tag: "Unresolved assumption",
      body: `Risk classification: ${rec.risk_classification}. Assumption sensitive: ${rec.assumption_sensitive ? "Yes" : "No"}. Escalation required: ${rec.escalation_required ? "Yes (category_director authority required to approve)" : "No"}.${
        rec.assumptions.length > 0 ? ` ${rec.assumptions.join(" ")}` : ""
      }`,
    },
  ];

  return (
    <section className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[18px]">
      <div>
        <span className="text-[11px] font-semibold uppercase tracking-[0.6px] text-[#293d9e]">
          F. How the Commercial Decision Was Made
        </span>
        <h2 className="text-[18px] font-semibold text-[#171e31]">
          Traceable Decision Sequence (Grounded in Persisted Snapshot)
        </h2>
      </div>

      <ol className="m-0 flex list-none flex-col gap-[8px] p-0">
        {steps.map((st) => (
          <li
            key={st.title}
            className="flex flex-col gap-[3px] rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] px-[12px] py-[9px]"
          >
            <div className="flex flex-wrap items-center justify-between gap-[6px]">
              <span className="text-[13px] font-semibold text-[#171e31]">{st.title}</span>
              <span className={`inline-flex rounded-full px-[7px] py-[1px] text-[10px] font-semibold ${tagBadgeClass(st.tag)}`}>
                {st.tag}
              </span>
            </div>
            <p className="text-[12px] leading-[18px] text-[#4c5568]">{st.body}</p>
          </li>
        ))}
      </ol>
    </section>
  );
}

/** Shared Suggestion / Approve / Reject / Team Review / Decision Reason card (Phase 7C-1). */
function DecisionActionCard({
  rec: r,
  principal,
  identityState = FAIL_CLOSED_IDENTITY_STATE,
  onIdentityInvalidated,
  onDecided,
}: {
  rec: CommercialRecommendation & { data_classification?: DataClassification };
  principal?: PrincipalInfo | null;
  identityState?: IdentityState;
  onIdentityInvalidated?: () => void;
  onDecided: () => void;
}) {
  const [reason, setReason] = useState("");
  const [ackRisk, setAckRisk] = useState(false);
  const [busy, setBusy] = useState<"approve" | "reject" | "escalate" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [receiptMessage, setReceiptMessage] = useState<string | null>(null);
  const [showEscalate, setShowEscalate] = useState(false);
  const [escalateReason, setEscalateReason] = useState("");
  const [openEscalation, setOpenEscalation] = useState<OpenEscalationSummary | null>(null);

  useEffect(() => {
    setReason("");
    setAckRisk(false);
    setBusy(null);
    setError(null);
    setReceiptMessage(null);
    setShowEscalate(false);
    setEscalateReason("");
  }, [r.recommendation_id, r.content_checksum, r.status]);

  const activePrincipal = identityState.principal ?? principal ?? null;
  const canLookupTeamReview = Boolean(
    activePrincipal?.permissions?.includes("review_escalated") ||
      activePrincipal?.permissions?.includes("escalate_recommendation"),
  );

  // Best-effort lookup of any open Team Review escalation linked to this recommendation.
  // Gracefully ignores 403/404/500/501 (e.g., databases without migration 024).
  useEffect(() => {
    let cancelled = false;
    if (!canLookupTeamReview || r.status !== "PENDING") {
      setOpenEscalation(null);
      return;
    }
    api.teamReview
      .list({ status: "OPEN" })
      .then((res) => {
        if (cancelled) return;
        const match = (res?.items ?? []).find(
          (e) => e.recommendation_id === r.recommendation_id && e.status === "OPEN",
        );
        setOpenEscalation(
          match
            ? {
                escalation_id: match.escalation_id,
                status: match.status,
                submitting_manager_id: match.submitting_manager_id,
                escalation_reason: match.escalation_reason,
                created_at: match.created_at,
              }
            : null,
        );
      })
      .catch(() => {
        if (!cancelled) setOpenEscalation(null);
      });
    return () => {
      cancelled = true;
    };
  }, [canLookupTeamReview, r.recommendation_id, r.status, activePrincipal?.actor_id]);

  const isPending = r.status === "PENDING";
  const trimmedLen = reason.trim().length;
  const reasonValid = trimmedLen >= 3 && trimmedLen <= 500;
  const escalateReasonValid =
    escalateReason.trim().length >= 3 && escalateReason.trim().length <= 500;

  const eligibility = deriveDecisionActionEligibility({
    rec: r,
    identityState:
      identityState.principal || identityState.status !== "error"
        ? identityState
        : {
            ...identityState,
            principal: null,
          },
    openEscalation,
    riskAcknowledged: ackRisk,
    reasonValid,
    busy: Boolean(busy),
  });

  async function submitEscalation() {
    if (!eligibility.canEscalate || !escalateReasonValid || busy) {
      return;
    }
    setBusy("escalate");
    setError(null);
    setReceiptMessage(null);
    try {
      const sourceSubmissionId =
        r.evidence_snapshot && typeof r.evidence_snapshot.source_submission_id === "string"
          ? r.evidence_snapshot.source_submission_id
          : null;
      const esc = await api.commercial.escalate(r.recommendation_id, {
        reason: escalateReason.trim(),
        shown_checksum: r.content_checksum,
        source_submission_id: sourceSubmissionId,
      });
      const msg = `Escalated for team review · ${esc.escalation_id} · status ${esc.status}`;
      setReceiptMessage(msg);
      setOpenEscalation({
        escalation_id: esc.escalation_id,
        status: esc.status,
        submitting_manager_id: activePrincipal?.actor_id ?? null,
        escalation_reason: escalateReason.trim(),
      });
      setShowEscalate(false);
      setEscalateReason("");
      toast(msg);
      onDecided();
    } catch (e) {
      setError(formatError(e));
      if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
        onIdentityInvalidated?.();
      } else if (e instanceof ApiError && e.status === 409) {
        onDecided();
      }
    } finally {
      setBusy(null);
    }
  }

  async function submitDecision(outcome: "approve" | "reject") {
    const allowed = outcome === "approve" ? eligibility.canApprove : eligibility.canReject;
    if (!allowed || !reasonValid || busy) {
      if (eligibility.blockingReasons.length > 0) {
        setError(eligibility.blockingReasons[0]);
      }
      return;
    }
    setBusy(outcome);
    setError(null);
    setReceiptMessage(null);
    try {
      const receipt = await api.commercial.decide(r.recommendation_id, outcome, {
        reason: reason.trim(),
        shown_checksum: r.content_checksum,
        acknowledge_unvalidated_assumptions: outcome === "approve" ? ackRisk : false,
      });
      const msg = `${receipt.outcome} · approval ${receipt.approval_id} · ${receipt.execution_status}`;
      setReceiptMessage(msg);
      toast(msg);
      onDecided();
    } catch (e) {
      setError(formatError(e));
      if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
        // Re-verify identity/scope immediately; never auto-switch principals or retry writes.
        onIdentityInvalidated?.();
      } else if (e instanceof ApiError && e.status === 409) {
        setAckRisk(false);
        onDecided();
      }
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="grid grid-cols-1 gap-[16px] xl:grid-cols-2">
      <div className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]">
        <div className="flex flex-wrap items-center justify-between gap-[8px]">
          <h3 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">Suggestion &amp; Next Action</h3>
          <span className={`inline-flex rounded-full px-[9px] py-[4px] text-[11px] font-semibold ${eligibility.displayStatus.pillClasses}`}>
            {eligibility.displayStatus.label}
          </span>
        </div>

        <div className="flex flex-col gap-[4px]">
          <p className="text-[15px] font-semibold leading-[21px] text-[#171e31]">
            {formatActionLabel(r.selected_action)}
          </p>
          <p className="text-[13px] font-normal leading-[19px] text-[#536075]">
            {r.explanation || "No narrative explanation returned by the backend."}
          </p>
          <p className="text-[11px] font-medium text-[#68748a]">
            Approval authority: <strong>{eligibility.approvalAuthority}</strong> · Explanation source: {r.explanation_source} · checksum: {r.content_checksum.slice(0, 12)}…
          </p>
        </div>

        {/* Distinct financial classification vs. operational feasibility badges */}
        <div className="flex flex-wrap items-center gap-[6px]">
          <span
            title={eligibility.financial.note ?? undefined}
            className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold ${eligibility.financial.badgeClasses}`}
          >
            {eligibility.financial.label}
          </span>
          <span
            className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold ${eligibility.feasibility.badgeClasses}`}
          >
            {eligibility.feasibility.label}
          </span>
          <ClassificationBadge value={r.data_classification} />
          <ExecutionBadge value={r.execution_status} />
        </div>

        {eligibility.feasibility.reasonCodes.length > 0 && (
          <p className="font-mono text-[11px] text-[#68748a]">
            Reason codes: {eligibility.feasibility.reasonCodes.join(", ")}
          </p>
        )}

        {/* Linked Team Review escalation context */}
        {openEscalation && (
          <div className="rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[10px] text-[12px] text-[#805118]">
            <div className="flex flex-wrap items-center justify-between gap-[6px]">
              <strong>Open Team Review Escalation ({openEscalation.status})</strong>
              <a href="#/team-review" className="font-semibold text-[#293d9e] hover:underline">
                {activePrincipal?.role === "pricing_manager" ? "Track Team Review →" : "Open Team Review →"}
              </a>
            </div>
            {openEscalation.submitting_manager_id && (
              <p className="mt-[2px]">Submitted by: {openEscalation.submitting_manager_id}</p>
            )}
            {openEscalation.created_at && (
              <p className="mt-[2px]">Submitted at: {openEscalation.created_at}</p>
            )}
            {openEscalation.escalation_reason && (
              <p className="mt-[2px]">Reason: {openEscalation.escalation_reason}</p>
            )}
          </div>
        )}

        {/* Clear next-action guidance + exact blocking reasons (never unexplained disabled buttons) */}
        <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] p-[10px] text-[12px] text-[#4c5568]">
          <p className="font-semibold text-[#171e31]">Permitted next action: {eligibility.nextActionLabel}</p>
          {eligibility.blockingReasons.length > 0 && (
            <ul className="mt-[4px] list-disc pl-[18px] text-[11px] leading-[17px] text-[#536075]">
              {eligibility.blockingReasons.map((msg) => (
                <li key={msg}>{msg}</li>
              ))}
            </ul>
          )}
        </div>

        {isPending && eligibility.requiresRiskAck && eligibility.canAckRisk && (
          <label className="flex items-start gap-[8px] text-[12px] leading-[18px] text-[#4c5568]">
            <input
              type="checkbox"
              checked={ackRisk}
              onChange={(e) => setAckRisk(e.target.checked)}
              disabled={!eligibility.canAckRisk}
              className="mt-[2px]"
            />
            <span>
              I acknowledge this commercial approval depends on sensitive assumptions or incomplete financial evidence.
            </span>
          </label>
        )}

        {receiptMessage && (
          <div className="rounded-[8px] border border-solid border-[#b7e2d3] bg-[#e7f5ef] p-[10px] text-[12px] text-[#18766f]" role="status">
            {receiptMessage}
          </div>
        )}

        {error && (
          <div className="rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[10px] text-[12px] leading-[18px] text-[#a13447]" role="alert">
            {error}
          </div>
        )}

        <div className="mt-auto flex flex-wrap items-center gap-[8px] pt-[4px]">
          {eligibility.showDecisionControls && (
            <>
              <button
                type="button"
                disabled={!eligibility.canApprove}
                title={!eligibility.canApprove ? eligibility.blockingReasons.join(" · ") : undefined}
                onClick={() => submitDecision("approve")}
                className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-white hover:bg-[#3141a0] disabled:cursor-not-allowed disabled:opacity-45"
              >
                {busy === "approve" ? "Submitting…" : "Approve suggestion"}
              </button>
              <button
                type="button"
                disabled={!eligibility.canReject}
                title={!eligibility.canReject ? eligibility.blockingReasons.join(" · ") : undefined}
                onClick={() => submitDecision("reject")}
                className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#a13447] hover:bg-[#fdf2f4] disabled:cursor-not-allowed disabled:opacity-45"
              >
                {busy === "reject" ? "Submitting…" : "Reject"}
              </button>
            </>
          )}
          {eligibility.showEscalate && (
            <button
              type="button"
              disabled={!eligibility.canEscalate}
              onClick={() => setShowEscalate((prev) => !prev)}
              className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] hover:bg-[#f2f4ff] disabled:cursor-not-allowed disabled:opacity-45"
            >
              Send for team review
            </button>
          )}
          {eligibility.showTeamReviewLink && !openEscalation && (
            <a
              href="#/team-review"
              className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] no-underline hover:bg-[#f2f4ff]"
            >
              {activePrincipal?.role === "pricing_manager" ? "Track Team Review →" : "Open Team Review →"}
            </a>
          )}
          {eligibility.showSubmissionsLink && (
            <a
              href="#/submissions"
              className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] no-underline hover:bg-[#f2f4ff]"
            >
              Submit observation in My Submissions →
            </a>
          )}
        </div>

        {eligibility.showEscalate && showEscalate && (
          <div className="flex flex-col gap-[8px] rounded-[8px] border border-solid border-[#dbe2f4] bg-[#f7f9fc] p-[12px]">
            <label className="text-[12px] font-semibold text-[#171e31]">
              Team Review Escalation Reason (persisted with escalation record)
            </label>
            <textarea
              value={escalateReason}
              onChange={(e) => setEscalateReason(e.target.value)}
              maxLength={500}
              placeholder="Explain why this recommendation needs Category Director review…"
              className="min-h-[64px] w-full resize-y rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[8px] font-sans text-[12px] text-[#171e31] focus:border-[#3b4db6] focus:outline-none"
            />
            <div className="flex flex-wrap items-center gap-[8px]">
              <button
                type="button"
                disabled={!escalateReasonValid || Boolean(busy)}
                onClick={() => submitEscalation()}
                className="cursor-pointer rounded-[8px] border-0 bg-[#293d9e] px-[12px] py-[7px] text-[12px] font-semibold text-white hover:bg-[#1f3080] disabled:cursor-not-allowed disabled:opacity-45"
              >
                {busy === "escalate" ? "Escalating…" : "Confirm escalation"}
              </button>
              <button
                type="button"
                onClick={() => {
                  setShowEscalate(false);
                  setEscalateReason("");
                }}
                className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[7px] text-[12px] font-semibold text-[#4c5568]"
              >
                Cancel
              </button>
              <span className="text-[11px] text-[#536075]">
                {escalateReason.trim().length}/500 characters
              </span>
            </div>
          </div>
        )}
      </div>

      {eligibility.showDecisionReasonForm && (
        <div className="flex flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]">
          <div className="flex flex-col gap-[3px]">
            <h3 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">Decision Reason</h3>
            <p className="text-[13px] font-normal leading-[19px] text-[#536075]">
              Required (3–500 chars) and persisted atomically with Approve or Reject in the approval and audit records.
            </p>
          </div>
          <textarea
            aria-label="Decision reason"
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            disabled={!eligibility.canEditReason}
            maxLength={500}
            placeholder="Enter the mandatory decision reason to enable Approve or Reject…"
            className="min-h-[96px] w-full resize-y rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[12px] py-[10px] font-sans text-[13px] leading-[19px] text-[#171e31] placeholder:text-[#68748a] focus:border-[#3b4db6] focus:outline-none disabled:opacity-60"
          />
          <div className="flex items-center justify-between gap-[8px]">
            <p className="text-[11px] text-[#536075]">
              {trimmedLen}/500 characters{!reasonValid && isPending && eligibility.canEditReason && " · minimum 3 characters required"}
            </p>
            <span className="text-[11px] font-medium text-[#68748a]">Persisted with decision</span>
          </div>
          <div className="mt-auto rounded-[8px] border border-solid border-[#edf1f6] bg-[#f9fafc] p-[10px] text-[11px] leading-[16px] text-[#536075]">
            <strong className="text-[#171e31]">Need to record an observation or note instead?</strong>{" "}
            Persistent field notes, photos, and follow-up comments belong in{" "}
            <a href="#/submissions" className="font-semibold text-[#293d9e] hover:underline">
              My Submissions
            </a>
            . Escalation context for directors is persisted inside the{" "}
            <strong>Team Review Escalation Reason</strong> above.
          </div>
        </div>
      )}
    </div>
  );
}
