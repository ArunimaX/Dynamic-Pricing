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
  type CommoditySecondarySourceRecord,
  type DataClassification,
  type PrincipalInfo,
} from "../api";
import { toast } from "../components";
import { formatDataClassification, formatDecimal } from "../format";
import { useApi } from "../useApi";

type StatusFilter = "all" | "pending" | "decided";

function sumCounts(byStatus: Record<string, number> | undefined): number {
  if (!byStatus) return 0;
  return Object.values(byStatus).reduce((acc, n) => acc + (Number.isFinite(n) ? n : 0), 0);
}

function statusPillClasses(status: string): string {
  switch (status) {
    case "PENDING":
      return "bg-[#fff2da] text-[#805118]";
    case "APPROVED":
      return "bg-[#e7f5ef] text-[#18766f]";
    case "REJECTED":
    case "BLOCKED":
      return "bg-[#fdf2f4] text-[#a13447]";
    default:
      return "bg-[#edf1f6] text-[#536075]";
  }
}

function formatStatusLabel(status: string): string {
  if (status === "PENDING") return "Pending decision";
  return status.charAt(0) + status.slice(1).toLowerCase().replace(/_/g, " ");
}

function formatActionLabel(action: string): string {
  return action
    .split("_")
    .map((w) => (w.length > 0 ? w[0] + w.slice(1).toLowerCase() : w))
    .join(" ");
}

function snapString(snap: Record<string, unknown>, key: string): string | null {
  const v = snap[key];
  if (v === null || v === undefined || v === "") return null;
  return typeof v === "string" ? v : String(v);
}

function snapStringArray(snap: Record<string, unknown>, key: string): string[] {
  const v = snap[key];
  if (!Array.isArray(v)) return [];
  return v.map((x) => String(x));
}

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

function ClassificationBadge({ value }: { value: DataClassification | null | undefined }) {
  return (
    <span className="inline-flex items-center rounded-full border border-dashed border-[#c7d0e0] bg-[#f7f9fc] px-[9px] py-[3px] text-[11px] font-semibold leading-[16px] text-[#536075] whitespace-nowrap">
      {formatDataClassification(value)}
    </span>
  );
}

function ExecutionBadge({ value }: { value: string | null | undefined }) {
  if (!value) return null;
  return (
    <span
      className="inline-flex items-center rounded-[6px] border border-solid border-[#e2e7f0] bg-[#f1f4f9] px-[8px] py-[3px] font-mono text-[10px] font-medium leading-[15px] text-[#4c5568]"
      title="Execution status returned by the backend"
    >
      {value}
    </span>
  );
}

export interface DecisionsProps {
  principal?: PrincipalInfo | null;
  selectedId?: string | null;
}

/**
 * Unified Commercial Decisions screen.
 * The Commercial Decision Agent is the single user-facing decision authority.
 * Upstream Competitive, Inventory, and Commodity contributions are shown strictly
 * from the Commercial API response and persisted evidence_snapshot.
 */
export function Decisions({ principal, selectedId: routeSelectedId = null }: DecisionsProps) {
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [selectedId, setSelectedId] = useState<string | null>(routeSelectedId);

  const commSummary = useApi(() => api.commercial.summary(), [], 15_000);
  const commList = useApi(() => api.commercial.recommendations(), [], 15_000);

  useEffect(() => {
    if (routeSelectedId) {
      setSelectedId(routeSelectedId);
    }
  }, [routeSelectedId]);

  const items = useMemo(() => {
    const all = commList.data?.items ?? [];
    if (statusFilter === "pending") return all.filter((r) => r.status === "PENDING");
    if (statusFilter === "decided") return all.filter((r) => r.status !== "PENDING");
    return all;
  }, [commList.data, statusFilter]);

  useEffect(() => {
    if (routeSelectedId) return;
    if (items.length === 0) {
      setSelectedId(null);
    } else if (!selectedId || !items.some((r) => r.recommendation_id === selectedId)) {
      setSelectedId(items[0].recommendation_id);
    }
  }, [items, selectedId, routeSelectedId]);

  const totalCount = sumCounts(commSummary.data?.by_status);
  const pendingCount = commSummary.data?.by_status?.PENDING ?? 0;
  const approvedCount = commSummary.data?.by_status?.APPROVED ?? 0;
  const escalatedCount = commSummary.data?.pending_escalations ?? 0;
  const dataClass = commList.data?.data_classification ?? commSummary.data?.data_classification ?? null;
  const execStatus = commSummary.data?.execution_status;

  const reloadAll = () => {
    commList.reload();
    commSummary.reload(true);
  };

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      {/* Page title — mirrors Figma Decisions node 14:3 / 14:12 */}
      <div className="flex flex-col gap-[12px] sm:flex-row sm:items-end sm:justify-between">
        <div className="flex min-w-0 flex-col gap-[5px] sm:flex-1">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            Decisions
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Consolidated recommendations from the Commercial Decision Agent, with traceable Competitive, Inventory, and Commodity evidence.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-[8px]">
          <ClassificationBadge value={dataClass} />
          <a
            href="#/review"
            className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[7px] text-[12px] font-semibold leading-[18px] text-[#293d9e] no-underline hover:bg-[#f2f4ff]"
          >
            Legacy Competitive workflow →
          </a>
        </div>
      </div>

      {/* Commercial authority KPI strip (single decision source, real API counts incl. 0) */}
      <div className="grid grid-cols-1 gap-[12px] sm:grid-cols-2 xl:grid-cols-4">
        <SummaryCard
          label="Pending decisions"
          value={commSummary.loading && !commSummary.data ? "…" : String(pendingCount)}
          sub={commSummary.error ? `Error: ${commSummary.error}` : "Awaiting human review"}
          classification={commSummary.data?.data_classification}
        />
        <SummaryCard
          label="Total consolidated"
          value={commSummary.loading && !commSummary.data ? "…" : String(totalCount)}
          sub="Commercial Decision Agent"
          classification={commSummary.data?.data_classification}
        />
        <SummaryCard
          label="Pending escalations"
          value={commSummary.loading && !commSummary.data ? "…" : String(escalatedCount)}
          sub="Requires category_director"
          classification={commSummary.data?.data_classification}
        />
        <SummaryCard
          label="Approved"
          value={commSummary.loading && !commSummary.data ? "…" : String(approvedCount)}
          sub="Execution disabled (human-only)"
          classification={commSummary.data?.data_classification}
        />
      </div>

      {/* Main two-column Figma layout — node 14:4 */}
      <div className="flex w-full min-w-0 flex-col gap-[18px] lg:flex-row lg:items-start">
        {/* Left queue navigation card — mirrors Figma node 14:5 */}
        <aside className="flex w-full shrink-0 flex-col overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white lg:w-[274px]">
          <div className="flex flex-col gap-[12px] border-0 border-b border-solid border-[#e2e7f0] px-[16px] py-[17px]">
            <div className="flex flex-col gap-[3px]">
              <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
                Commercial decisions
              </h2>
              <p className="text-[13px] font-normal leading-[19px] text-[#536075]">
                Single consolidated review queue.
              </p>
            </div>

            <button
              type="button"
              disabled
              title="Manual recommendation creation is not supported by the backend API"
              className="flex w-full cursor-not-allowed items-center justify-center rounded-[8px] border-0 bg-[#3b4db6]/45 px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-white"
            >
              + Add inventory (unavailable)
            </button>

            {/* Status filter pills — mirrors Figma node 14:23 */}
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
                    className={`cursor-pointer rounded-[6px] border-0 px-[9px] py-[5px] text-[11px] leading-[17px] whitespace-nowrap transition-colors ${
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
          </div>

          <div className="flex flex-col gap-[7px] px-[12px] py-[13px]">
            <div className="flex items-center justify-between px-[6px]">
              <p className="text-[11px] font-semibold leading-[17px] tracking-[1.1px] text-[#68748a]">
                {items.length} {items.length === 1 ? "ITEM" : "ITEMS"}
              </p>
              <button
                type="button"
                onClick={reloadAll}
                className="cursor-pointer border-0 bg-transparent p-0 text-[11px] font-medium text-[#293d9e] hover:underline"
              >
                Refresh
              </button>
            </div>

            {commList.loading && !commList.data && (
              <div className="flex flex-col gap-[6px] p-[4px]">
                <div className="h-[58px] animate-pulse rounded-[8px] bg-[#f1f4f9]" />
                <div className="h-[58px] animate-pulse rounded-[8px] bg-[#f1f4f9]" />
              </div>
            )}

            {commList.error && (
              <div className="rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[10px] text-[12px] leading-[17px] text-[#a13447]" role="alert">
                <strong>Could not load commercial queue.</strong> {commList.error}
              </div>
            )}

            {!commList.loading && !commList.error && items.length === 0 && (
              <div className="rounded-[8px] border border-dashed border-[#d5dceb] bg-[#f7f9fc] p-[12px] text-[12px] leading-[18px] text-[#536075]">
                No commercial recommendations returned for this filter.
              </div>
            )}

            {!commList.error && items.length > 0 && (
              <div className="flex max-h-[540px] flex-col gap-[6px] overflow-y-auto">
                {items.map((r) => {
                  const selected = selectedId === r.recommendation_id;
                  const agentTags = [
                    r.competitive_ref_id ? "Comp" : null,
                    r.inventory_ref_id ? "Inv" : null,
                    r.commodity_ref_id ? "Comm" : null,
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
                        <span className="shrink-0 text-[11px] font-medium leading-[17px] text-[#536075]">
                          {r.category.replace(/_/g, " ")}
                        </span>
                      </div>
                      <span className="w-full truncate text-[12px] font-normal leading-[18px] text-[#536075]">
                        {formatActionLabel(r.selected_action)} · {formatStatusLabel(r.status)}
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
          </div>
        </aside>

        {/* Right detail column — unified Commercial decision breakdown */}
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
                  0 records returned
                </span>
                <ClassificationBadge value={dataClass} />
                <ExecutionBadge value={execStatus} />
              </div>
              <h2 className="text-[20px] font-semibold leading-[28px] text-[#171e31]">
                No commercial recommendations available
              </h2>
              <p className="mt-[6px] max-w-[680px] text-[14px] leading-[21px] text-[#536075]">
                The Commercial Decision Agent (<code>/api/commercial/recommendations</code>) returned 0 consolidated recommendations. Each decision shown here will consolidate Competitive, Inventory, and Commodity agent contributions with full evidence provenance.
              </p>
              <p className="mt-[10px] max-w-[680px] text-[13px] leading-[19px] text-[#68748a]">
                Legacy single-agent Competitive price-gap records are kept strictly separate and are not presented as multi-agent Commercial decisions.
              </p>
              <div className="mt-[18px] flex flex-wrap items-center gap-[10px]">
                <a
                  href="#/review"
                  className="inline-flex items-center rounded-[8px] border-0 bg-[#3b4db6] px-[14px] py-[9px] text-[13px] font-semibold leading-[19px] text-white no-underline hover:bg-[#3141a0]"
                >
                  Open legacy Competitive review (#/review)
                </a>
                <a
                  href="#/history"
                  className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[14px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] no-underline hover:bg-[#f7f9fc]"
                >
                  View audit history
                </a>
              </div>
            </div>
          )}

          {selectedId && (
            <UnifiedCommercialDetail
              id={selectedId}
              principal={principal}
              onChanged={reloadAll}
            />
          )}

          {/* Bottom banner — faithful to Figma node 14:11 */}
          <div className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-[#f2f4ff] px-[16px] py-[12px] sm:flex-row sm:items-center sm:justify-between sm:gap-[16px]">
            <div className="flex min-w-0 flex-col gap-[3px] sm:flex-1">
              <p className="text-[14px] font-semibold leading-[20px] text-[#171e31]">
                Need the team to weigh in?
              </p>
              <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
                Team-review handoff is not supported by the backend API. Check all pending items in To do list or inspect legacy Competitive records separately.
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-[8px]">
              <a
                href="#/todo"
                className="inline-flex items-center rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#293d9e] no-underline hover:bg-[#f7f9fc]"
              >
                View To do list
              </a>
              <button
                type="button"
                disabled
                title="Not supported by the backend API"
                className="cursor-not-allowed rounded-[8px] border border-solid border-[#e2e7f0] bg-white/70 px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#68748a]"
              >
                Send to team review
              </button>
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
}: {
  label: string;
  value: string;
  sub: string;
  classification?: DataClassification;
}) {
  return (
    <div className="flex flex-col items-start gap-[6px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px]">
      <div className="flex w-full items-center justify-between gap-[8px]">
        <span className="text-[12px] font-medium leading-[18px] text-[#536075]">{label}</span>
        {classification && <ClassificationBadge value={classification} />}
      </div>
      <span className="text-[28px] font-semibold leading-[32px] tabular-nums text-[#171e31]">
        {value}
      </span>
      <span className="text-[12px] font-normal leading-[17px] text-[#68748a]">{sub}</span>
    </div>
  );
}

function UnifiedCommercialDetail({
  id,
  principal,
  onChanged,
}: {
  id: string;
  principal?: PrincipalInfo | null;
  onChanged: () => void;
}) {
  const detail = useApi(() => api.commercial.recommendation(id), [id]);
  const alternatives = useApi(() => api.commercial.alternatives(id), [id]);
  const evidence = useApi(() => api.commercial.evidence(id), [id]);
  const sensitivity = useApi(() => api.commercial.sensitivity(id), [id]);

  const [reason, setReason] = useState("");
  const [ackRisk, setAckRisk] = useState(false);
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [receiptMessage, setReceiptMessage] = useState<string | null>(null);

  useEffect(() => {
    setReason("");
    setAckRisk(false);
    setBusy(null);
    setError(null);
    setReceiptMessage(null);
  }, [id, detail.data?.content_checksum, detail.data?.status]);

  if (detail.loading && !detail.data) {
    return (
      <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[24px]">
        <p className="text-[14px] text-[#536075]">Loading consolidated commercial recommendation…</p>
      </div>
    );
  }
  if (detail.error || !detail.data) {
    return (
      <div className="flex flex-wrap items-center justify-between gap-[12px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[20px]" role="alert">
        <p className="text-[13px] text-[#a13447]"><strong>Could not load detail.</strong> {detail.error ?? "Not found"}</p>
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

  const r: CommercialRecommendation & { data_classification: DataClassification } = detail.data;
  const ev: CommercialEvidence | null = evidence.data;
  const sens: CommercialSensitivity | null = sensitivity.data;
  const alts: CommercialAlternative[] = alternatives.data?.alternatives ?? r.alternatives ?? [];
  const snap: Record<string, unknown> = ev?.evidence_snapshot ?? r.evidence_snapshot ?? {};

  const evidenceIssues = snapStringArray(snap, "evidence_issues");
  const fallbackStores = snapStringArray(snap, "forecast_fallback_stores");
  const requiresRiskAck =
    r.assumption_sensitive || r.financial_status === "INSUFFICIENT_FINANCIAL_EVIDENCE";
  const isPending = r.status === "PENDING";
  const isViewer = principal?.role === "viewer";
  const needsDirector = r.escalation_required && principal?.role !== "category_director";
  const trimmedLen = reason.trim().length;
  const reasonValid = trimmedLen >= 3 && trimmedLen <= 500;
  const canApprove =
    isPending && !isViewer && !needsDirector && reasonValid && !busy && (!requiresRiskAck || ackRisk);
  const canReject = isPending && !isViewer && reasonValid && !busy;

  async function submitDecision(outcome: "approve" | "reject") {
    if (!reasonValid || busy) return;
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
      detail.reload(true);
      alternatives.reload(true);
      evidence.reload(true);
      sensitivity.reload(true);
      onChanged();
    } catch (e) {
      setError(formatError(e));
      if (e instanceof ApiError && e.status === 409) {
        setAckRisk(false);
        detail.reload(true);
        evidence.reload(true);
        sensitivity.reload(true);
        onChanged();
      }
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="flex flex-col gap-[16px]">
      {/* 1. Final commercial proposal card */}
      <div className="flex flex-col overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white">
        <div className="flex flex-wrap items-center justify-between gap-[12px] border-0 border-b border-solid border-[#e2e7f0] px-[21px] py-[15px]">
          <div className="flex min-w-0 flex-1 flex-col gap-[3px]">
            <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
              {r.sku} · {formatActionLabel(r.selected_action)}
            </h2>
            <p className="text-[13px] text-[#536075]">
              {r.category.replace(/_/g, " ")} · {r.location_scope} · origin {r.origin_date}
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-[6px]">
            <ClassificationBadge value={r.data_classification} />
            <span className={`inline-flex rounded-full px-[9px] py-[4px] text-[11px] font-semibold ${statusPillClasses(r.status)}`}>
              {formatStatusLabel(r.status)}
            </span>
          </div>
        </div>

        <div className="flex flex-col gap-[14px] px-[21px] py-[16px]">
          <div className="grid grid-cols-1 gap-[10px] sm:grid-cols-4">
            <MetricTile label="Revenue vs hold" value={formatDecimal(r.revenue_impact_vs_hold)} />
            <MetricTile label="Gross margin vs hold" value={formatDecimal(r.gross_margin_impact_vs_hold)} />
            <MetricTile label="Net contribution (low)" value={formatDecimal(r.net_contribution_low)} />
            <MetricTile label="Net contribution (high)" value={formatDecimal(r.net_contribution_high)} />
          </div>

          {alts.length > 0 && (
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-[12px]">
                <thead>
                  <tr className="border-0 border-b border-solid border-[#e2e7f0] text-[#68748a]">
                    <th className="py-[8px] pr-[10px] font-semibold">Alternative</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Price</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Unit cost</th>
                    <th className="py-[8px] pr-[10px] text-right font-semibold">Net impact (low–high)</th>
                    <th className="py-[8px] font-semibold">Feasible</th>
                  </tr>
                </thead>
                <tbody>
                  {alts.map((a) => (
                    <tr key={a.action_type} className="border-0 border-b border-solid border-[#f1f4f9]">
                      <td className="py-[8px] pr-[10px] font-medium text-[#171e31]">
                        {formatActionLabel(a.action_type)}
                      </td>
                      <td className="py-[8px] pr-[10px] text-right tabular-nums">{formatDecimal(a.price)}</td>
                      <td className="py-[8px] pr-[10px] text-right tabular-nums">{formatDecimal(a.unit_cost)}</td>
                      <td className="py-[8px] pr-[10px] text-right tabular-nums">
                        {formatDecimal(a.net_incremental_impact_low)} – {formatDecimal(a.net_incremental_impact_high)}
                      </td>
                      <td className="py-[8px]">{a.stock_feasible && a.admissible ? "Yes" : "No"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>

      {/* 2–4. Upstream agent contributions (API-driven v2 & historical v1 provenance) */}
      <MultiAgentProvenanceSection
        schemaVersion={ev?.provenance_schema_version ?? r.provenance_schema_version ?? null}
        contributions={ev?.agent_contributions ?? r.agent_contributions ?? null}
        recommendationId={r.recommendation_id}
      />

      {/* 7. Explanation & Decision action + Reason card (Figma 14:9 + 14:10) */}
      <div className="grid grid-cols-1 gap-[16px] xl:grid-cols-2">
        <div className="flex flex-col gap-[12px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]">
          <div className="flex flex-wrap items-center justify-between gap-[8px]">
            <h3 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">Suggestion</h3>
            <span className={`inline-flex rounded-full px-[9px] py-[4px] text-[11px] font-semibold ${statusPillClasses(r.status)}`}>
              {formatStatusLabel(r.status)}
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
              Explanation source: {r.explanation_source} · content_checksum: {r.content_checksum.slice(0, 12)}…
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-[6px]">
            <ClassificationBadge value={r.data_classification} />
            <ExecutionBadge value={r.execution_status} />
          </div>

          {isViewer && isPending && (
            <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] p-[10px] text-[12px] text-[#536075]">
              Read-only viewer role ({principal?.actor_id}) cannot approve or reject decisions.
            </div>
          )}

          {!isViewer && needsDirector && isPending && (
            <div className="rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[10px] text-[12px] text-[#805118]">
              Escalated recommendation requires <strong>category_director</strong> authority to approve. Current principal ({principal?.actor_id}) is not switched automatically.
            </div>
          )}

          {isPending && requiresRiskAck && !isViewer && !needsDirector && (
            <label className="flex items-start gap-[8px] text-[12px] leading-[18px] text-[#4c5568]">
              <input
                type="checkbox"
                checked={ackRisk}
                onChange={(e) => setAckRisk(e.target.checked)}
                disabled={Boolean(busy)}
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
            <button
              type="button"
              disabled={!canApprove}
              onClick={() => submitDecision("approve")}
              className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-white hover:bg-[#3141a0] disabled:cursor-not-allowed disabled:opacity-45"
            >
              {busy === "approve" ? "Submitting…" : "Approve suggestion"}
            </button>
            <button
              type="button"
              disabled={!canReject}
              onClick={() => submitDecision("reject")}
              className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[12px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#a13447] hover:bg-[#fdf2f4] disabled:cursor-not-allowed disabled:opacity-45"
            >
              {busy === "reject" ? "Submitting…" : "Reject"}
            </button>
          </div>
        </div>

        <div className="flex flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[18px] py-[16px]">
          <div className="flex flex-col gap-[3px]">
            <h3 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">Notes & Reason</h3>
            <p className="text-[13px] font-normal leading-[19px] text-[#536075]">
              Required decision reason (3–500 chars) submitted with Approve or Reject. Standalone notes are not saved by the backend.
            </p>
          </div>
          <textarea
            value={reason}
            onChange={(e) => setReason(e.target.value)}
            disabled={!isPending || isViewer || Boolean(busy)}
            maxLength={500}
            placeholder="Write the decision reason before approving or rejecting…"
            className="min-h-[96px] w-full resize-y rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[12px] py-[10px] font-sans text-[13px] leading-[19px] text-[#171e31] placeholder:text-[#68748a] focus:border-[#3b4db6] focus:outline-none disabled:opacity-60"
          />
          <div className="flex items-center justify-between gap-[8px]">
            <p className="text-[11px] text-[#536075]">
              {trimmedLen}/500 characters{!reasonValid && isPending && " · minimum 3 characters"}
            </p>
            <span className="text-[11px] font-medium text-[#68748a]">Persisted on decision only</span>
          </div>
        </div>
      </div>

      {/* 5–6. Supporting evidence, assumptions, conflicts & limitations */}
      <div className="grid grid-cols-1 gap-[14px] xl:grid-cols-2">
        <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[16px]">
          <h3 className="mb-[10px] text-[15px] font-semibold text-[#171e31]">
            Supporting Evidence & Assumptions
          </h3>
          <dl className="grid grid-cols-1 gap-[6px] text-[12px] text-[#536075]">
            <div><strong className="text-[#171e31]">Origin:</strong> {snapString(snap, "evidence_origin") ?? "–"}</div>
            <div><strong className="text-[#171e31]">Policy / Calculation:</strong> {ev?.policy_version ?? r.policy_version} · {ev?.calculation_version ?? r.calculation_version}</div>
            <div className="break-all font-mono text-[11px]">
              <strong className="font-sans text-[#171e31]">Fingerprint:</strong> {ev?.evidence_fingerprint ?? r.evidence_fingerprint}
            </div>
          </dl>
          {(sens?.assumptions ?? r.assumptions).length > 0 ? (
            <ul className="mt-[10px] list-disc pl-[18px] text-[12px] leading-[18px] text-[#536075]">
              {(sens?.assumptions ?? r.assumptions).map((a, i) => <li key={i}>{a}</li>)}
            </ul>
          ) : (
            <p className="mt-[8px] text-[12px] text-[#68748a]">No assumptions listed on this record.</p>
          )}
        </div>

        <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[20px] py-[16px]">
          <h3 className="mb-[10px] text-[15px] font-semibold text-[#171e31]">
            Conflicts, Limitations & Missing Evidence
          </h3>
          <div className="flex flex-col gap-[6px] text-[12px] text-[#536075]">
            <div><strong className="text-[#171e31]">Financial status:</strong> {sens?.financial_status ?? r.financial_status}</div>
            <div><strong className="text-[#171e31]">Risk classification:</strong> {r.risk_classification}</div>
            <div><strong className="text-[#171e31]">Assumption sensitive:</strong> {(sens?.assumption_sensitive ?? r.assumption_sensitive) ? "Yes" : "No"}</div>
            <div><strong className="text-[#171e31]">Escalation required:</strong> {r.escalation_required ? "Yes (director authority)" : "No"}</div>
            {r.reason_codes.length > 0 && (
              <div><strong className="text-[#171e31]">Reason codes:</strong> {r.reason_codes.join(", ")}</div>
            )}
            {evidenceIssues.length > 0 && (
              <div className="rounded-[6px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[8px] text-[#805118]">
                <strong>Evidence issues:</strong> {evidenceIssues.join("; ")}
              </div>
            )}
            {fallbackStores.length > 0 && (
              <div><strong className="text-[#171e31]">Forecast fallback stores:</strong> {fallbackStores.join(", ")}</div>
            )}
            {evidenceIssues.length === 0 && r.reason_codes.length === 0 && fallbackStores.length === 0 && (
              <p className="text-[#68748a]">No conflicts or missing-evidence flags reported on this record.</p>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}

const AGENT_DISPLAY_ORDER = ["competitive", "inventory", "commodity"] as const;

const AGENT_DISPLAY_NAMES: Record<string, string> = {
  competitive: "Competitive Agent",
  inventory: "Inventory Agent",
  commodity: "Commodity Agent",
};

const DECIMAL_FINDING_KEYS = new Set([
  "current_price",
  "competitor_price",
  "proposed_price",
  "commercial_current_price",
  "commercial_match_price",
  "baseline_unit_cost",
  "previous_unit_cost",
  "projected_unit_cost",
  "effective_saving_per_unit",
  "transfer_cost_low",
  "transfer_cost_high",
]);

function formatEnumLabel(value: string | null | undefined): string {
  if (!value) return "–";
  const lower = value.toLowerCase().replace(/_/g, " ");
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}

function formatFindingLabel(key: string): string {
  return key
    .replace(/_/g, " ")
    .replace(/\bqty\b/gi, "qty")
    .replace(/\bpct\b/gi, "%")
    .replace(/^\w/, (c) => c.toUpperCase());
}

function formatFindingValue(key: string, raw: unknown): string {
  if (raw === null || raw === undefined || raw === "") return "–";
  if (typeof raw === "boolean") return raw ? "Yes" : "No";
  if (typeof raw === "number") return Number.isFinite(raw) ? String(raw) : "–";
  if (typeof raw === "string") {
    if (DECIMAL_FINDING_KEYS.has(key)) return formatDecimal(raw);
    if (key.endsWith("_at") && raw.includes("T")) {
      return raw.slice(0, 19).replace("T", " ") + " UTC";
    }
    if (key.endsWith("_id") && raw.length > 20 && raw.includes("-")) {
      return `${raw.slice(0, 8)}…`;
    }
    return raw;
  }
  if (Array.isArray(raw)) {
    return raw.length === 0 ? "none" : raw.map((x) => String(x)).join(", ");
  }
  return String(raw);
}

function dimensionBadgeClass(kind: "link" | "availability" | "consumption" | "influence", value: string): string {
  const v = value.toUpperCase();
  if (kind === "link") {
    return v === "LINKED" ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#edf1f6] text-[#536075]";
  }
  if (kind === "availability") {
    if (v === "AVAILABLE") return "bg-[#e7f5ef] text-[#18766f]";
    if (v === "STALE" || v === "UNKNOWN") return "bg-[#fff2da] text-[#805118]";
    if (v === "MALFORMED" || v === "MISSING") return "bg-[#fdf2f4] text-[#a13447]";
    return "bg-[#edf1f6] text-[#536075]";
  }
  if (kind === "consumption") {
    return v === "CONSUMED" ? "bg-[#e9edff] text-[#293d9e]" : "bg-[#edf1f6] text-[#536075]";
  }
  // influence
  if (v === "INFLUENTIAL") return "bg-[#e9edff] text-[#293d9e]";
  if (v === "INDETERMINATE") return "bg-[#fff2da] text-[#805118]";
  return "bg-[#edf1f6] text-[#536075]";
}

function formatEvidenceRefSummary(item: Record<string, unknown>): string {
  const parts: string[] = [];
  for (const key of ["kind", "source", "ref", "quote_id", "location_id", "qty", "eta_date"]) {
    const val = item[key];
    if (val !== null && val !== undefined && val !== "") {
      parts.push(`${key}: ${String(val)}`);
    }
  }
  if (parts.length > 0) return parts.join(" · ");
  try {
    return JSON.stringify(item);
  } catch {
    return "Unreadable evidence item";
  }
}

function MultiAgentProvenanceSection({
  schemaVersion,
  contributions,
  recommendationId,
}: {
  schemaVersion: string | null;
  contributions: AgentContribution[] | null;
  recommendationId: string;
}) {
  const list = Array.isArray(contributions) ? contributions : [];
  const byAgent = new Map<string, AgentContribution>();
  const unexpectedAgents: string[] = [];
  const diagnosticsSet = new Set<string>();

  for (const item of list) {
    if (!item || typeof item !== "object" || typeof item.agent !== "string") {
      diagnosticsSet.add("Received a malformed contribution entry from the API.");
      continue;
    }
    if ((AGENT_DISPLAY_ORDER as readonly string[]).includes(item.agent)) {
      if (!byAgent.has(item.agent)) {
        byAgent.set(item.agent, item);
      } else {
        diagnosticsSet.add(`Duplicate contribution entry received for ${item.agent}.`);
      }
    } else {
      unexpectedAgents.push(item.agent);
      diagnosticsSet.add(`Unknown agent contribution received: ${item.agent}.`);
    }
    const entryDiags = item.decision_usage?.provenance_diagnostics;
    if (Array.isArray(entryDiags)) {
      for (const d of entryDiags) {
        if (typeof d === "string" && d.trim()) diagnosticsSet.add(d);
      }
    }
  }

  const diagnostics = Array.from(diagnosticsSet);
  const isV1 = schemaVersion !== null && schemaVersion.startsWith("1.");
  const versionLabel =
    schemaVersion === "2.0"
      ? "Provenance v2.0"
      : isV1
        ? `Provenance v${schemaVersion} (historical)`
        : schemaVersion
          ? `Provenance v${schemaVersion}`
          : "Provenance unavailable";

  return (
    <div className="flex flex-col gap-[12px]" data-recommendation-id={recommendationId}>
      <div className="flex flex-wrap items-center justify-between gap-[8px]">
        <div className="flex flex-wrap items-center gap-[8px]">
          <h3 className="text-[15px] font-semibold leading-[22px] text-[#171e31]">
            Upstream Agent Contributions
          </h3>
          <span
            className={`inline-flex items-center rounded-full px-[9px] py-[2px] text-[11px] font-semibold leading-[16px] ${
              schemaVersion === "2.0"
                ? "bg-[#e9edff] text-[#293d9e]"
                : isV1
                  ? "bg-[#fff2da] text-[#805118]"
                  : "bg-[#edf1f6] text-[#536075]"
            }`}
          >
            {versionLabel}
          </span>
        </div>
        <span className="text-[11px] text-[#68748a]">
          Read strictly from persisted Commercial snapshot (no live upstream lookups)
        </span>
      </div>

      {isV1 && (
        <div className="rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] px-[12px] py-[8px] text-[12px] leading-[17px] text-[#805118]">
          Historical v{schemaVersion} snapshot: upstream source metadata was not captured at decision creation time. Linked sources without preserved metadata are marked <strong>Not snapshotted</strong>.
        </div>
      )}

      {diagnostics.length > 0 && (
        <div
          className="rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] px-[12px] py-[9px] text-[12px] leading-[18px] text-[#a13447]"
          role="alert"
        >
          <strong>Provenance integrity diagnostic{diagnostics.length > 1 ? "s" : ""}:</strong>
          <ul className="mt-[4px] list-disc pl-[18px]">
            {diagnostics.map((d, i) => (
              <li key={i}>{d}</li>
            ))}
          </ul>
          {unexpectedAgents.length > 0 && (
            <p className="mt-[4px] text-[11px]">
              Unexpected agent key(s): {unexpectedAgents.join(", ")}.
            </p>
          )}
        </div>
      )}

      {list.length === 0 ? (
        <div className="rounded-[12px] border border-dashed border-[#d5dceb] bg-[#f7f9fc] px-[16px] py-[14px] text-[12px] leading-[18px] text-[#536075]">
          No structured <code>agent_contributions</code> payload was returned by the API for this recommendation.
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-[14px] xl:grid-cols-3">
          {AGENT_DISPLAY_ORDER.map((agentKey) => {
            const contrib = byAgent.get(agentKey);
            if (!contrib) {
              return (
                <div
                  key={agentKey}
                  className="flex flex-col gap-[8px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4]/60 px-[16px] py-[14px]"
                >
                  <div className="flex items-center justify-between gap-[8px]">
                    <h4 className="text-[14px] font-semibold text-[#171e31]">
                      {AGENT_DISPLAY_NAMES[agentKey]}
                    </h4>
                    <span className="inline-flex rounded-full bg-[#fdf2f4] px-[8px] py-[2px] text-[10px] font-semibold text-[#a13447]">
                      Missing entry
                    </span>
                  </div>
                  <p className="text-[12px] leading-[17px] text-[#a13447]">
                    No contribution entry was returned for this agent.
                  </p>
                </div>
              );
            }
            return <AgentContributionCard key={agentKey} contrib={contrib} />;
          })}
        </div>
      )}
    </div>
  );
}

function SecondaryCommodityRecordBox({ record }: { record: CommoditySecondarySourceRecord | null }) {
  return (
    <div className="flex flex-col gap-[6px] rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[10px] py-[9px]">
      <div className="flex flex-wrap items-center justify-between gap-[6px]">
        <span className="text-[11px] font-semibold text-[#171e31]">
          Secondary record · commodity.recommendation
        </span>
        {record ? (
          <div className="flex flex-wrap items-center gap-[4px]">
            {record.source_availability && (
              <span
                className={`inline-flex rounded-full px-[6px] py-[1px] text-[10px] font-semibold ${dimensionBadgeClass(
                  "availability",
                  record.source_availability,
                )}`}
              >
                {formatEnumLabel(record.source_availability)}
              </span>
            )}
            <span
              className={`inline-flex rounded-full px-[6px] py-[1px] text-[10px] font-semibold ${dimensionBadgeClass(
                "consumption",
                record.consumption_status ?? "NOT_CONSUMED",
              )}`}
            >
              {formatEnumLabel(record.consumption_status ?? "NOT_CONSUMED")}
            </span>
          </div>
        ) : (
          <span className="inline-flex rounded-full bg-[#edf1f6] px-[6px] py-[1px] text-[10px] font-semibold text-[#536075]">
            Not linked
          </span>
        )}
      </div>

      {!record ? (
        <p className="text-[11px] leading-[16px] text-[#68748a]">
          No separate <code>commodity.recommendation</code> record is linked. Cost estimates are never displayed as Commodity recommendations.
        </p>
      ) : (
        <div className="flex flex-col gap-[4px] text-[11px] leading-[16px] text-[#536075]">
          <div className="break-all font-mono text-[10px] text-[#4c5568]">
            ID: {record.source_record_id ?? "–"}
          </div>
          <div className="flex flex-wrap gap-x-[10px] gap-y-[2px]">
            {record.source_status && <span><strong className="text-[#171e31]">Status:</strong> {record.source_status}</span>}
            {record.recommended_action && <span><strong className="text-[#171e31]">Action:</strong> {formatEnumLabel(record.recommended_action)}</span>}
            {record.evidence_quality && <span><strong className="text-[#171e31]">Quality:</strong> {record.evidence_quality}</span>}
            {record.source_observed_at && <span><strong className="text-[#171e31]">Observed:</strong> {record.source_observed_at}</span>}
          </div>
          {record.rationale && (
            <p className="rounded-[6px] bg-white px-[8px] py-[5px] text-[#4c5568]">
              {record.rationale}
            </p>
          )}
          {record.note && <p className="text-[10px] text-[#68748a]">{record.note}</p>}
        </div>
      )}
    </div>
  );
}

function AgentContributionCard({ contrib }: { contrib: AgentContribution }) {
  const name = AGENT_DISPLAY_NAMES[contrib.agent] ?? contrib.agent;
  const isCompetitive = contrib.agent === "competitive";
  const isCommodity = contrib.agent === "commodity";
  const scopes = Array.isArray(contrib.influence_scope) ? contrib.influence_scope : [];
  const findingsEntries = Object.entries(contrib.findings ?? {}).filter(
    ([, val]) => val !== null && val !== undefined && val !== "",
  );
  const usage = contrib.decision_usage ?? {};
  const consumedFields = Array.isArray(contrib.consumed_fields) ? contrib.consumed_fields : [];
  const evidenceRefs = Array.isArray(contrib.evidence_refs) ? contrib.evidence_refs : [];
  const missingFields = Array.isArray(contrib.missing_fields) ? contrib.missing_fields : [];
  const malformedFields = Array.isArray(usage.malformed_fields) ? usage.malformed_fields : [];
  const evalAlts = Array.isArray(usage.evaluated_alternatives) ? usage.evaluated_alternatives : [];
  const triggeredCodes = Array.isArray(usage.triggered_reason_codes) ? usage.triggered_reason_codes : [];
  const baselineMarginCodes = Array.isArray(usage.baseline_margin_floor_codes) ? usage.baseline_margin_floor_codes : [];
  const fp = contrib.source_checksum_or_fingerprint;

  return (
    <div className="flex min-w-0 flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px]">
      <div className="flex flex-wrap items-center justify-between gap-[6px]">
        <h4 className="text-[14px] font-semibold text-[#171e31]">{name}</h4>
        <span className="font-mono text-[10px] text-[#68748a]">{contrib.source_table}</span>
      </div>

      {/* Four independent provenance dimensions */}
      <div className="grid grid-cols-2 gap-[6px]">
        <DimensionCell label="Link status" value={contrib.link_status} kind="link" />
        <DimensionCell label="Availability" value={contrib.source_availability} kind="availability" />
        <DimensionCell label="Consumption" value={contrib.consumption_status} kind="consumption" />
        <DimensionCell label="Influence" value={contrib.influence_status} kind="influence" />
      </div>

      {/* Influence scope */}
      <div className="flex flex-col gap-[4px]">
        <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
          Influence scope
        </span>
        <div className="flex flex-wrap gap-[4px]">
          {scopes.length > 0 ? (
            scopes.map((sc) => (
              <span
                key={sc}
                className={`inline-flex rounded-full px-[7px] py-[2px] text-[10px] font-semibold ${
                  sc === "SELECTED_ACTION"
                    ? "bg-[#e9edff] text-[#293d9e]"
                    : sc === "CONSTRAINTS" || sc === "ESCALATION"
                      ? "bg-[#fff2da] text-[#805118]"
                      : "bg-[#edf1f6] text-[#536075]"
                }`}
              >
                {formatEnumLabel(sc)}
              </span>
            ))
          ) : (
            <span className="text-[11px] text-[#68748a]">Not scoped</span>
          )}
        </div>
      </div>

      {/* Source record metadata */}
      <dl className="flex flex-col gap-[3px] rounded-[8px] border border-solid border-[#f1f4f9] bg-[#f9fafc] px-[10px] py-[8px] text-[11px]">
        <div className="flex items-baseline justify-between gap-[8px]">
          <dt className="shrink-0 text-[#68748a]">
            {isCommodity ? "Cost estimate ID" : "Source ID"}
          </dt>
          <dd className="m-0 min-w-0 break-all text-right font-mono text-[10px] text-[#171e31]">
            {contrib.source_record_id ? (
              isCompetitive ? (
                <a href={`#/rec/${contrib.source_record_id}`} className="text-[#293d9e] hover:underline">
                  {contrib.source_record_id}
                </a>
              ) : (
                contrib.source_record_id
              )
            ) : (
              "none"
            )}
          </dd>
        </div>
        {contrib.source_status && (
          <div className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#68748a]">Status at creation</dt>
            <dd className="m-0 font-medium text-[#171e31]">{contrib.source_status}</dd>
          </div>
        )}
        {contrib.source_observed_at && (
          <div className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#68748a]">Observed</dt>
            <dd className="m-0 tabular-nums text-[#171e31]">{contrib.source_observed_at}</dd>
          </div>
        )}
        {fp && (
          <div className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#68748a]">Checksum / FP</dt>
            <dd className="m-0 font-mono text-[10px] text-[#4c5568]" title={fp}>
              {fp.slice(0, 12)}…
            </dd>
          </div>
        )}
      </dl>

      {/* Actual findings */}
      {findingsEntries.length > 0 && (
        <div className="flex flex-col gap-[4px]">
          <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Recorded findings
          </span>
          <dl className="flex flex-col gap-[3px] text-[12px]">
            {findingsEntries.map(([k, v]) => (
              <div key={k} className="flex items-baseline justify-between gap-[8px]">
                <dt className="text-[#536075]">{formatFindingLabel(k)}</dt>
                <dd
                  className="m-0 max-w-[60%] truncate text-right font-medium tabular-nums text-[#171e31]"
                  title={typeof v === "string" || typeof v === "number" ? String(v) : undefined}
                >
                  {formatFindingValue(k, v)}
                </dd>
              </div>
            ))}
          </dl>
        </div>
      )}

      {/* Consumed fields */}
      {consumedFields.length > 0 && (
        <div className="flex flex-wrap items-center gap-[4px]">
          <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Consumed:
          </span>
          {consumedFields.map((f) => (
            <span
              key={f}
              className="rounded-[5px] bg-[#e9edff] px-[6px] py-[1px] font-mono text-[10px] text-[#293d9e]"
            >
              {f}
            </span>
          ))}
        </div>
      )}

      {/* Decision usage */}
      <div className="flex flex-col gap-[4px] border-0 border-t border-solid border-[#f1f4f9] pt-[8px] text-[11px] leading-[16px] text-[#536075]">
        {usage.summary && <p className="text-[#4c5568]">{usage.summary}</p>}
        <div className="flex flex-wrap gap-x-[10px] gap-y-[2px]">
          <span>
            <strong className="text-[#171e31]">Agent-triggered escalation:</strong>{" "}
            {usage.agent_triggered_escalation ? "Yes" : "No"}
          </span>
          {typeof usage.fulfillment_delta_units === "number" && (
            <span>
              <strong className="text-[#171e31]">Fulfillment Δ:</strong>{" "}
              {usage.fulfillment_delta_units > 0 ? `+${usage.fulfillment_delta_units}` : String(usage.fulfillment_delta_units)} units
            </span>
          )}
          {typeof usage.unit_cost_delta === "string" && (
            <span>
              <strong className="text-[#171e31]">Unit cost Δ:</strong> {formatDecimal(usage.unit_cost_delta)}
            </span>
          )}
        </div>
        {evalAlts.length > 0 && (
          <p>
            <strong className="text-[#171e31]">Alternatives:</strong>{" "}
            {evalAlts.map((a) => formatActionLabel(a)).join(", ")}
          </p>
        )}
        {triggeredCodes.length > 0 && (
          <p>
            <strong className="text-[#171e31]">Reason codes:</strong>{" "}
            <span className="font-mono text-[10px]">{triggeredCodes.join(", ")}</span>
          </p>
        )}
        {baselineMarginCodes.length > 0 && (
          <p className="text-[#68748a]">
            <strong className="text-[#171e31]">Pre-existing baseline floor:</strong>{" "}
            <span className="font-mono text-[10px]">{baselineMarginCodes.join(", ")}</span>
          </p>
        )}
        {malformedFields.length > 0 && (
          <p className="rounded-[6px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] px-[8px] py-[4px] text-[#a13447]">
            <strong>Malformed field(s):</strong> {malformedFields.join(", ")}
          </p>
        )}
      </div>

      {/* Original rationale */}
      {contrib.rationale && (
        <div className="rounded-[8px] bg-[#f7f9fc] px-[10px] py-[7px] text-[11px] leading-[16px] text-[#4c5568]">
          <span className="mb-[2px] block text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Original rationale
          </span>
          {contrib.rationale}
        </div>
      )}

      {/* Evidence references */}
      {evidenceRefs.length > 0 && (
        <div className="flex flex-col gap-[3px]">
          <span className="text-[10px] font-semibold uppercase tracking-[0.5px] text-[#68748a]">
            Evidence references ({evidenceRefs.length})
          </span>
          <ul className="m-0 list-disc pl-[16px] text-[10px] leading-[15px] text-[#536075]">
            {evidenceRefs.slice(0, 5).map((item, idx) => (
              <li key={idx} className="break-all font-mono">
                {formatEvidenceRefSummary(item)}
              </li>
            ))}
          </ul>
          {evidenceRefs.length > 5 && (
            <span className="text-[10px] text-[#68748a]">
              +{evidenceRefs.length - 5} more in evidence snapshot
            </span>
          )}
        </div>
      )}

      {/* Distinct Commodity secondary recommendation record */}
      {isCommodity && <SecondaryCommodityRecordBox record={contrib.secondary_source_record} />}

      {/* Missing fields */}
      {missingFields.length > 0 && (
        <p className="mt-auto border-0 border-t border-solid border-[#f1f4f9] pt-[8px] text-[11px] leading-[16px] text-[#68748a]">
          <strong className="text-[#536075]">Missing fields:</strong> {missingFields.join(", ")}
        </p>
      )}
    </div>
  );
}

function DimensionCell({
  label,
  value,
  kind,
}: {
  label: string;
  value: string;
  kind: "link" | "availability" | "consumption" | "influence";
}) {
  return (
    <div className="flex flex-col items-start gap-[2px] rounded-[6px] border border-solid border-[#f1f4f9] bg-[#f9fafc] px-[8px] py-[6px]">
      <span className="text-[9px] font-semibold uppercase tracking-[0.4px] text-[#68748a]">
        {label}
      </span>
      <span className={`inline-flex rounded-full px-[6px] py-[1px] text-[10px] font-semibold ${dimensionBadgeClass(kind, value)}`}>
        {formatEnumLabel(value)}
      </span>
    </div>
  );
}

function MetricTile({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] px-[12px] py-[10px]">
      <p className="text-[11px] font-medium leading-[16px] text-[#68748a]">{label}</p>
      <p className="mt-[2px] text-[16px] font-semibold leading-[22px] tabular-nums text-[#171e31]">
        {value}
      </p>
    </div>
  );
}
