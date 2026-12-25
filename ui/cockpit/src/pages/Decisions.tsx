import { useEffect, useMemo, useState } from "react";
import {
  api,
  ApiError,
  REASON_GUIDANCE,
  type CommercialAlternative,
  type CommercialEvidence,
  type CommercialRecommendation,
  type CommercialSensitivity,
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

function snapNumber(snap: Record<string, unknown>, key: string): number | null {
  const v = snap[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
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

  const compRef = ev?.competitive_ref_id ?? r.competitive_ref_id;
  const invRef = ev?.inventory_ref_id ?? r.inventory_ref_id;
  const commRef = ev?.commodity_ref_id ?? r.commodity_ref_id;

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

      {/* 2–4. Upstream agent contributions (strictly from Commercial API & evidence_snapshot) */}
      <div className="grid grid-cols-1 gap-[14px] xl:grid-cols-3">
        {/* Competitive Agent contribution */}
        <AgentContributionCard
          name="Competitive Agent"
          linked={Boolean(compRef)}
          refId={compRef}
          refLabel="competitive_ref_id"
          refHref={compRef ? `#/rec/${compRef}` : undefined}
          fields={[
            ["Current price", formatDecimal(snapString(snap, "current_price"))],
            ["Match price", formatDecimal(snapString(snap, "match_price"))],
            ["Hold demand", snapNumber(snap, "hold_demand") !== null ? String(snapNumber(snap, "hold_demand")) : "–"],
            ["Match demand", snapNumber(snap, "match_demand") !== null ? String(snapNumber(snap, "match_demand")) : "–"],
            ["Price response basis", snapString(snap, "price_response_basis") ?? "–"],
          ]}
          missingNote="Competitor ID, pack-normalized gap %, persistent run days, and competitive rationale are not embedded in the Commercial API response."
        />

        {/* Inventory Agent contribution */}
        <AgentContributionCard
          name="Inventory Agent"
          linked={Boolean(invRef)}
          refId={invRef}
          refLabel="inventory_ref_id"
          fields={[
            ["Stock feasible", r.stock_feasible ? "Yes" : "No"],
            ["Available inventory", snapNumber(snap, "available_inventory") !== null ? String(snapNumber(snap, "available_inventory")) : "–"],
            ["Transfer qty", snapNumber(snap, "transfer_qty") !== null ? String(snapNumber(snap, "transfer_qty")) : "–"],
            ["Transfer cost (low–high)", `${formatDecimal(snapString(snap, "transfer_cost_low"))} – ${formatDecimal(snapString(snap, "transfer_cost_high"))}`],
            ["Demand basis", snapString(snap, "demand_basis") ?? "–"],
            ["Forecast run", snapString(snap, "forecast_run_id") ? `${snapString(snap, "forecast_run_id")!.slice(0, 8)}…` : "–"],
          ]}
          missingNote="Inventory agent action label, risk classification, residual shortage, and explanation are not embedded in the Commercial API response."
        />

        {/* Commodity Agent contribution */}
        <AgentContributionCard
          name="Commodity Agent"
          linked={Boolean(commRef)}
          refId={commRef}
          refLabel="commodity_ref_id (cost estimate)"
          fields={[
            ["Unit cost (current)", formatDecimal(snapString(snap, "unit_cost"))],
            ["Projected unit cost", formatDecimal(snapString(snap, "projected_unit_cost"))],
          ]}
          missingNote="commodity_id, cost_change_pct, pass-through rate, earliest applicable date, and linked commodity recommendation ID are not embedded in the Commercial API response."
        />
      </div>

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

function AgentContributionCard({
  name,
  linked,
  refId,
  refLabel,
  refHref,
  fields,
  missingNote,
}: {
  name: string;
  linked: boolean;
  refId: string | null;
  refLabel: string;
  refHref?: string;
  fields: [string, string][];
  missingNote: string;
}) {
  return (
    <div className="flex flex-col gap-[10px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[16px] py-[14px]">
      <div className="flex items-center justify-between gap-[8px]">
        <h3 className="text-[14px] font-semibold text-[#171e31]">{name}</h3>
        <span
          className={`inline-flex rounded-full px-[8px] py-[2px] text-[10px] font-semibold ${
            linked ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#edf1f6] text-[#536075]"
          }`}
        >
          {linked ? "Linked" : "Not linked"}
        </span>
      </div>

      <p className="break-all font-mono text-[10px] leading-[15px] text-[#68748a]">
        {refLabel}:{" "}
        {refId ? (
          refHref ? (
            <a href={refHref} className="text-[#293d9e] hover:underline">{refId}</a>
          ) : (
            refId
          )
        ) : (
          "none"
        )}
      </p>

      <dl className="flex flex-col gap-[4px] text-[12px]">
        {fields.map(([k, v]) => (
          <div key={k} className="flex items-baseline justify-between gap-[8px]">
            <dt className="text-[#536075]">{k}</dt>
            <dd className="m-0 text-right font-medium tabular-nums text-[#171e31]">{v}</dd>
          </div>
        ))}
      </dl>

      <p className="mt-auto border-0 border-t border-solid border-[#f1f4f9] pt-[8px] text-[11px] leading-[16px] text-[#68748a]">
        {missingNote}
      </p>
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
