import { useMemo, useState } from "react";
import {
  api,
  type CommercialRecommendation,
  type CommodityRecommendation,
  type InventoryRisk,
  type RevisionConflict,
} from "../api";
import { DataClassificationBadge } from "../components/DataClassificationBadge";
import { formatDecimal, when } from "../format";
import { useApi } from "../useApi";

type AlertCategory = "all" | "commercial" | "commodity" | "conflict" | "risk";

const ACTIVE_ESCALATION_STATUSES = new Set(["PENDING", "BLOCKED"]);

interface AlertItem {
  id: string;
  category: Exclude<AlertCategory, "all">;
  sourceLabel: string;
  badgeLabel: string;
  badgeClass: string;
  dotClass: string;
  title: string;
  detail: string;
  timestamp: string | null;
  classification: string | null;
  href?: string;
  linkLabel?: string;
}

export function Notifications() {
  const [filter, setFilter] = useState<AlertCategory>("all");

  const commEsc = useApi(() => api.commercial.escalations(), [], 20_000);
  const cmdEsc = useApi(() => api.commodity.escalations(), [], 20_000);
  const conflicts = useApi(() => api.conflicts("OPEN"), [], 20_000);
  const highRisks = useApi(
    () => api.inventory.risks({ risk_classification: "HIGH" }),
    [],
    20_000,
  );
  const critRisks = useApi(
    () => api.inventory.risks({ risk_classification: "CRITICAL" }),
    [],
    20_000,
  );

  const loading =
    (commEsc.loading && !commEsc.data) ||
    (cmdEsc.loading && !cmdEsc.data) ||
    (conflicts.loading && !conflicts.data) ||
    (highRisks.loading && !highRisks.data) ||
    (critRisks.loading && !critRisks.data);

  const errors = [
    commEsc.error ? `Commercial escalations: ${commEsc.error}` : null,
    cmdEsc.error ? `Commodity escalations: ${cmdEsc.error}` : null,
    conflicts.error ? `Revision conflicts: ${conflicts.error}` : null,
    highRisks.error ? `High inventory risks: ${highRisks.error}` : null,
    critRisks.error ? `Critical inventory risks: ${critRisks.error}` : null,
  ].filter((x): x is string => Boolean(x));

  const { allAlerts, inactiveEscalationCount } = useMemo<{
    allAlerts: AlertItem[];
    inactiveEscalationCount: number;
  }>(() => {
    const out: AlertItem[] = [];
    let inactive = 0;

    for (const r of (commEsc.data?.items ?? []) as CommercialRecommendation[]) {
      if (!ACTIVE_ESCALATION_STATUSES.has(r.status)) {
        inactive += 1;
        continue;
      }
      out.push({
        id: `comm-esc-${r.recommendation_id}`,
        category: "commercial",
        sourceLabel: "Commercial",
        badgeLabel: "Escalation",
        badgeClass: "bg-[#e9edff] text-[#293d9e]",
        dotClass: "bg-[#3b4db6]",
        title: `${r.sku} · ${r.selected_action.replace(/_/g, " ")}`,
        detail: `${r.category.replace(/_/g, " ")} · ${r.status} · Requires category_director authority to approve`,
        timestamp: r.created_at,
        classification: commEsc.data?.data_classification ?? null,
        href: `#/decisions/${r.recommendation_id}`,
        linkLabel: "Open decision",
      });
    }

    for (const r of (cmdEsc.data?.items ?? []) as CommodityRecommendation[]) {
      if (!ACTIVE_ESCALATION_STATUSES.has(r.status)) {
        inactive += 1;
        continue;
      }
      out.push({
        id: `cmd-esc-${r.recommendation_id}`,
        category: "commodity",
        sourceLabel: "Commodity",
        badgeLabel: "Escalation",
        badgeClass: "bg-[#fff2da] text-[#805118]",
        dotClass: "bg-[#c77d1e]",
        title: `${r.sku} · ${r.commodity_id} · ${r.recommended_action.replace(/_/g, " ")}`,
        detail: `${r.status} · Evidence quality: ${r.evidence_quality} · Director approval required`,
        timestamp: r.created_at,
        classification: cmdEsc.data?.data_classification ?? null,
        href: "#/todo",
        linkLabel: "View pending queue",
      });
    }

    for (const c of (conflicts.data ?? []) as RevisionConflict[]) {
      out.push({
        id: `conflict-${c.id}`,
        category: "conflict",
        sourceLabel: "Competitive",
        badgeLabel: "Conflict",
        badgeClass: "bg-[#fdf2f4] text-[#a13447]",
        dotClass: "bg-[#a13447]",
        title: `Open revision conflict (${c.existing_status})`,
        detail: c.conflict_reason,
        timestamp: c.detected_at,
        classification: null,
      });
    }

    const seenRiskIds = new Set<string>();
    for (const rk of [
      ...((critRisks.data?.items ?? []) as InventoryRisk[]),
      ...((highRisks.data?.items ?? []) as InventoryRisk[]),
    ]) {
      if (seenRiskIds.has(rk.risk_id)) continue;
      seenRiskIds.add(rk.risk_id);
      const isCrit = rk.risk_classification === "CRITICAL";
      out.push({
        id: `risk-${rk.risk_id}`,
        category: "risk",
        sourceLabel: "Inventory risk",
        badgeLabel: isCrit ? "Critical risk" : "High risk",
        badgeClass: isCrit ? "bg-[#fdf2f4] text-[#a13447]" : "bg-[#fff2da] text-[#805118]",
        dotClass: isCrit ? "bg-[#a13447]" : "bg-[#c77d1e]",
        title: `${rk.sku} at ${rk.location_id}`,
        detail: `Stockout prob (horizon): ${formatDecimal(rk.stockout_prob_in_horizon)} · Expected lost units: ${formatDecimal(rk.expected_lost_units)}${rk.earliest_stockout_date ? ` · Earliest stockout: ${rk.earliest_stockout_date}` : ""}`,
        timestamp: rk.created_at,
        classification: isCrit
          ? (critRisks.data?.data_classification ?? null)
          : (highRisks.data?.data_classification ?? null),
        href: "#/decisions",
        linkLabel: "Review in Decisions",
      });
    }

    out.sort((a, b) => {
      const ta = a.timestamp ? new Date(a.timestamp).getTime() : 0;
      const tb = b.timestamp ? new Date(b.timestamp).getTime() : 0;
      return tb - ta;
    });

    return { allAlerts: out, inactiveEscalationCount: inactive };
  }, [commEsc.data, cmdEsc.data, conflicts.data, highRisks.data, critRisks.data]);

  const counts = useMemo(
    () => ({
      all: allAlerts.length,
      commercial: allAlerts.filter((a) => a.category === "commercial").length,
      commodity: allAlerts.filter((a) => a.category === "commodity").length,
      conflict: allAlerts.filter((a) => a.category === "conflict").length,
      risk: allAlerts.filter((a) => a.category === "risk").length,
    }),
    [allAlerts],
  );

  const visible = filter === "all" ? allAlerts : allAlerts.filter((a) => a.category === filter);

  const reloadAll = () => {
    commEsc.reload();
    cmdEsc.reload();
    conflicts.reload();
    highRisks.reload();
    critRisks.reload();
  };

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      {/* Header matching Figma notifications-screenshot.png */}
      <div className="flex flex-wrap items-start justify-between gap-[12px]">
        <div className="flex flex-col gap-[5px]">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            Notifications
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Read-only alerts from escalations, open revision conflicts, and high/critical inventory risks.
          </p>
        </div>

        <button
          type="button"
          disabled
          title="Read-state persistence and 'Mark all as read' are not supported by the backend API"
          className="cursor-not-allowed rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[14px] py-[9px] text-[13px] font-semibold leading-[19px] text-[#68748a] opacity-70"
        >
          Mark all as read (unavailable)
        </button>
      </div>

      {/* Filter pills matching Figma layout */}
      <div className="flex flex-wrap items-center gap-[8px]" role="tablist" aria-label="Alert source filter">
        {(
          [
            ["all", `All · ${counts.all}`],
            ["commercial", `Commercial escalations · ${counts.commercial}`],
            ["commodity", `Commodity escalations · ${counts.commodity}`],
            ["conflict", `Conflicts · ${counts.conflict}`],
            ["risk", `Inventory risks · ${counts.risk}`],
          ] as [AlertCategory, string][]
        ).map(([key, label]) => {
          const active = filter === key;
          return (
            <button
              key={key}
              type="button"
              role="tab"
              aria-selected={active}
              onClick={() => setFilter(key)}
              className={`cursor-pointer rounded-[8px] border border-solid px-[12px] py-[6px] text-[12px] leading-[18px] whitespace-nowrap transition-colors ${
                active
                  ? "border-[#c7d0ff] bg-[#e9edff] font-semibold text-[#293d9e]"
                  : "border-[#e2e7f0] bg-white font-medium text-[#536075] hover:bg-[#f7f9fc]"
              }`}
            >
              {label}
            </button>
          );
        })}

        <button
          type="button"
          onClick={reloadAll}
          className="ml-auto cursor-pointer border-0 bg-transparent px-[6px] py-[4px] text-[12px] font-medium text-[#293d9e] hover:underline"
        >
          Refresh
        </button>
      </div>

      {errors.length > 0 && (
        <div
          className="flex flex-col gap-[4px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[14px] text-[12px] leading-[18px] text-[#a13447]"
          role="alert"
        >
          <strong>Some alert sources could not be loaded:</strong>
          {errors.map((err, i) => (
            <span key={i}>{err}</span>
          ))}
        </div>
      )}

      {/* White Inbox card matching Figma notifications-screenshot.png */}
      <section className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white">
        <div className="flex flex-wrap items-center justify-between gap-[8px] border-0 border-b border-solid border-[#e2e7f0] px-[22px] py-[16px]">
          <div className="flex flex-col gap-[2px]">
            <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">Inbox</h2>
            <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
              {visible.length} active {visible.length === 1 ? "alert" : "alerts"}
              {inactiveEscalationCount > 0 && ` · ${inactiveEscalationCount} completed/superseded escalations hidden`}
              {" · read-only (mentions & read receipts are not provided by the backend)"}
            </p>
          </div>
        </div>

        {loading && allAlerts.length === 0 && (
          <div className="px-[22px] py-[28px] text-[14px] text-[#536075]">
            Loading alerts from backend…
          </div>
        )}

        {!loading && visible.length === 0 && (
          <div className="px-[22px] py-[36px]">
            <p className="text-[16px] font-semibold text-[#171e31]">No active alerts</p>
            <p className="mt-[4px] text-[13px] leading-[19px] text-[#536075]">
              {filter === "all"
                ? "There are currently no escalations, open revision conflicts, or high/critical inventory risks returned by the backend."
                : "No alerts match the selected filter."}
            </p>
          </div>
        )}

        {visible.length > 0 && (
          <ul className="m-0 list-none p-0">
            {visible.map((item, idx) => (
              <li
                key={item.id}
                className={`flex flex-wrap items-start gap-[14px] px-[22px] py-[16px] ${
                  idx > 0 ? "border-0 border-t border-solid border-[#e2e7f0]" : ""
                } hover:bg-[#f7f9fc]`}
              >
                <span className={`mt-[7px] h-[8px] w-[8px] shrink-0 rounded-full ${item.dotClass}`} />
                <div className="flex min-w-0 flex-1 flex-col gap-[3px]">
                  <div className="flex flex-wrap items-center gap-[8px]">
                    <p className="text-[14px] font-semibold leading-[20px] text-[#171e31]">
                      {item.title}
                    </p>
                    <span className="text-[11px] font-medium text-[#68748a]">
                      {item.sourceLabel}
                    </span>
                  </div>
                  <p className="text-[13px] font-normal leading-[19px] text-[#536075]">
                    {item.detail}
                  </p>
                  <div className="mt-[2px] flex flex-wrap items-center gap-[8px]">
                    <DataClassificationBadge
                      compact
                      classification={item.classification}
                      sourceRef={item.sourceLabel}
                      timestamp={item.timestamp}
                    />
                    {item.href && item.linkLabel && (
                      <a
                        href={item.href}
                        className="text-[12px] font-semibold text-[#293d9e] no-underline hover:underline"
                      >
                        {item.linkLabel} →
                      </a>
                    )}
                  </div>
                </div>
                <div className="flex shrink-0 flex-col items-end gap-[4px] sm:flex-row sm:items-center sm:gap-[10px]">
                  <span className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold leading-[16px] ${item.badgeClass}`}>
                    {item.badgeLabel}
                  </span>
                  <span className="text-[12px] text-[#68748a] whitespace-nowrap">
                    {item.timestamp ? when(item.timestamp) : "–"}
                  </span>
                </div>
              </li>
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}
