import { useMemo, useState } from "react";
import {
  api,
  type CommercialRecommendation,
  type CommodityRecommendation,
  type InventoryRecommendation,
  type RecSummary,
} from "../api";
import { DataClassificationBadge } from "../components/DataClassificationBadge";
import { optionLabel, pct } from "../format";
import { resolveTodoDestination } from "../lib/todoNavigation";
import { useApi } from "../useApi";

type QueueFilter = "all" | "commercial" | "commodity" | "inventory" | "competitive";

interface PendingRow {
  id: string;
  module: Exclude<QueueFilter, "all">;
  title: string;
  subtitle: string;
  dateLabel: string;
  status: string;
  badgeText: string;
  badgeClass: string;
  href?: string;
  unavailableReason?: string | null;
  classification: string | null;
}

export function TodoList() {
  const [filter, setFilter] = useState<QueueFilter>("all");

  const commPending = useApi(
    () => api.commercial.recommendations({ status: "PENDING" }),
    [],
    20_000,
  );
  const cmdPending = useApi(
    () => api.commodity.recommendations({ status: "PENDING" }),
    [],
    20_000,
  );
  const invPending = useApi(
    () => api.inventory.recommendations({ status: "PENDING" }),
    [],
    20_000,
  );
  const compPending = useApi(() => api.recommendations("PENDING"), [], 20_000);

  const loading =
    (commPending.loading && !commPending.data) ||
    (cmdPending.loading && !cmdPending.data) ||
    (invPending.loading && !invPending.data) ||
    (compPending.loading && !compPending.data);

  const errors = [
    commPending.error ? `Commercial queue: ${commPending.error}` : null,
    cmdPending.error ? `Commodity queue: ${cmdPending.error}` : null,
    invPending.error ? `Inventory queue: ${invPending.error}` : null,
    compPending.error ? `Competitive queue: ${compPending.error}` : null,
  ].filter((x): x is string => Boolean(x));

  const groups = useMemo(() => {
    const commRows: PendingRow[] = ((commPending.data?.items ?? []) as CommercialRecommendation[]).map((r) => {
      const dest = resolveTodoDestination("commercial", r.recommendation_id);
      return {
        id: r.recommendation_id,
        module: "commercial",
        title: `${r.sku} · ${r.selected_action.replace(/_/g, " ")}`,
        subtitle: `${r.recommendation_id.slice(0, 8)} · ${r.category.replace(/_/g, " ")} · ${r.location_scope}`,
        dateLabel: r.origin_date,
        status: r.status,
        badgeText: r.escalation_required ? "Director required" : "Awaiting review",
        badgeClass: r.escalation_required ? "bg-[#fff2da] text-[#805118]" : "bg-[#e9edff] text-[#293d9e]",
        href: dest.href ?? undefined,
        unavailableReason: dest.unavailableReason,
        classification: commPending.data?.data_classification ?? null,
      };
    });

    const cmdRows: PendingRow[] = ((cmdPending.data?.items ?? []) as CommodityRecommendation[]).map((r) => {
      const dest = resolveTodoDestination("commodity", r.recommendation_id);
      return {
        id: r.recommendation_id,
        module: "commodity",
        title: `${r.sku} · ${r.commodity_id} · ${r.recommended_action.replace(/_/g, " ")}`,
        subtitle: `${r.recommendation_id.slice(0, 8)} · Evidence: ${r.evidence_quality}`,
        dateLabel: r.business_date,
        status: r.status,
        badgeText: r.escalation_required ? "Director required" : "Awaiting review",
        badgeClass: r.escalation_required ? "bg-[#fff2da] text-[#805118]" : "bg-[#e9edff] text-[#293d9e]",
        href: dest.href ?? undefined,
        unavailableReason: dest.unavailableReason,
        classification: cmdPending.data?.data_classification ?? null,
      };
    });

    const invRows: PendingRow[] = ((invPending.data?.items ?? []) as InventoryRecommendation[]).map((r) => {
      const dest = resolveTodoDestination("inventory", r.recommendation_id);
      return {
        id: r.recommendation_id,
        module: "inventory",
        title: `${r.sku} · ${r.action_type.replace(/_/g, " ")} (${r.proposed_qty})`,
        subtitle: `${r.recommendation_id.slice(0, 8)} · ${r.source_location_id ?? "External"} → ${r.destination_location_id}`,
        dateLabel: r.origin_date,
        status: r.status,
        badgeText: r.risk_classification === "HIGH" || r.risk_classification === "CRITICAL" ? `${r.risk_classification} risk` : "Awaiting review",
        badgeClass: r.risk_classification === "HIGH" || r.risk_classification === "CRITICAL" ? "bg-[#fff2da] text-[#805118]" : "bg-[#e9edff] text-[#293d9e]",
        href: dest.href ?? undefined,
        unavailableReason: dest.unavailableReason,
        classification: invPending.data?.data_classification ?? null,
      };
    });

    const compRows: PendingRow[] = ((compPending.data ?? []) as RecSummary[]).map((r) => {
      const displayName = r.scope.name || r.scope.sku || r.id.slice(0, 8);
      const subtitleParts = [r.id.slice(0, 8), r.scope.sku];
      if (r.gap_pct !== null && r.gap_pct !== undefined) {
        subtitleParts.push(
          r.persistent_days !== null && r.persistent_days !== undefined
            ? `+${pct(r.gap_pct)} (${r.persistent_days}d run)`
            : `+${pct(r.gap_pct)}`,
        );
      } else {
        subtitleParts.push("Price gap unavailable");
        if (r.persistent_days !== null && r.persistent_days !== undefined) {
          subtitleParts.push(`${r.persistent_days}d run`);
        }
      }
      const dest = resolveTodoDestination("competitive", r.id);
      return {
        id: r.id,
        module: "competitive",
        title: `${displayName} · ${optionLabel(r.recommended_option)}`,
        subtitle: subtitleParts.join(" · "),
        dateLabel: r.as_of_date,
        status: r.status,
        badgeText: r.has_revision_conflict ? "Conflict blocked" : r.depends_on_unvalidated_assumption ? "Assumption ack" : "Awaiting review",
        badgeClass: r.has_revision_conflict ? "bg-[#fdf2f4] text-[#a13447]" : "bg-[#fff2da] text-[#805118]",
        href: dest.href ?? undefined,
        unavailableReason: dest.unavailableReason,
        classification: r.margin_kind ?? null,
      };
    });

    return [
      { key: "commercial" as const, title: "Commercial decisions", description: "Consolidated commercial recommendations awaiting human decision.", rows: commRows },
      { key: "commodity" as const, title: "Commodity intelligence", description: "Market-linked procurement and margin review recommendations.", rows: cmdRows },
      { key: "inventory" as const, title: "Inventory allocation", description: "Stock transfer and replenishment proposals awaiting approval.", rows: invRows },
      { key: "competitive" as const, title: "Competitive pricing (legacy)", description: "Price-gap recommendations from recs.recommendation.", rows: compRows },
    ];
  }, [commPending.data, cmdPending.data, invPending.data, compPending.data]);

  const totalPending = groups.reduce((acc, g) => acc + g.rows.length, 0);
  const visibleGroups = filter === "all" ? groups : groups.filter((g) => g.key === filter);

  const reloadAll = () => {
    commPending.reload();
    cmdPending.reload();
    invPending.reload();
    compPending.reload();
  };

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      {/* Header matching Figma todo-screenshot.png */}
      <div className="flex flex-wrap items-start justify-between gap-[12px]">
        <div className="flex flex-col gap-[5px]">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            To do list
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Pending recommendations awaiting review across Commercial, Commodity, Inventory, and Competitive queues.
          </p>
        </div>

        <button
          type="button"
          disabled
          title="Freeform task creation is not supported by the backend API"
          className="cursor-not-allowed rounded-[8px] border-0 bg-[#3b4db6]/45 px-[14px] py-[9px] text-[13px] font-semibold leading-[19px] text-white"
        >
          Add task (unavailable)
        </button>
      </div>

      {/* Filter pills matching Figma layout */}
      <div className="flex flex-wrap items-center gap-[8px]" role="tablist" aria-label="Pending queue filter">
        {(
          [
            ["all", `All queues · ${totalPending}`],
            ...groups.map((g) => [g.key, `${g.title.split(" ")[0]} · ${g.rows.length}`]),
          ] as [QueueFilter, string][]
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
          <strong>Some recommendation queues could not be loaded:</strong>
          {errors.map((err, i) => (
            <span key={i}>{err}</span>
          ))}
        </div>
      )}

      {loading && totalPending === 0 && (
        <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[22px] py-[28px] text-[14px] text-[#536075]">
          Loading pending recommendations…
        </div>
      )}

      {!loading && totalPending === 0 && filter === "all" && (
        <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[22px] py-[36px]">
          <p className="text-[16px] font-semibold text-[#171e31]">All queues are caught up</p>
          <p className="mt-[4px] text-[13px] leading-[19px] text-[#536075]">
            No pending recommendations were returned across Commercial, Commodity, Inventory, or Competitive queues.
          </p>
        </div>
      )}

      <div className="flex flex-col gap-[16px]">
        {visibleGroups.map((group) => (
          <section
            key={group.key}
            className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white"
          >
            <div className="flex flex-wrap items-center justify-between gap-[10px] border-0 border-b border-solid border-[#e2e7f0] px-[22px] py-[16px]">
              <div className="flex flex-col gap-[2px]">
                <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
                  {group.title}
                </h2>
                <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
                  {group.description}
                </p>
              </div>
              <span className="inline-flex rounded-full bg-[#e9edff] px-[10px] py-[4px] text-[11px] font-semibold leading-[16px] text-[#293d9e] whitespace-nowrap">
                {group.rows.length} waiting
              </span>
            </div>

            {group.rows.length === 0 ? (
              <div className="px-[22px] py-[20px] text-[13px] text-[#536075]">
                No pending recommendations in this queue.
              </div>
            ) : (
              <ul className="m-0 list-none p-0">
                {group.rows.map((row, idx) => (
                  <li
                    key={row.id}
                    className={`flex flex-wrap items-center gap-[14px] px-[22px] py-[14px] ${
                      idx > 0 ? "border-0 border-t border-solid border-[#e2e7f0]" : ""
                    } hover:bg-[#f7f9fc]`}
                  >
                    {/* Read-only indicator — no fake completion checkbox mutation */}
                    <span
                      className="h-[16px] w-[16px] shrink-0 rounded-[4px] border border-solid border-[#cbd5e1] bg-[#f7f9fc]"
                      title="Read-only queue item — approve or reject inside the review screen"
                    />
                    <div className="flex min-w-0 flex-1 flex-col gap-[2px]">
                      {row.href ? (
                        <a
                          href={row.href}
                          className="text-[14px] font-semibold leading-[20px] text-[#171e31] no-underline hover:text-[#293d9e] hover:underline"
                        >
                          {row.title}
                        </a>
                      ) : (
                        <span className="text-[14px] font-semibold leading-[20px] text-[#171e31]">
                          {row.title}
                        </span>
                      )}
                      <div className="flex flex-wrap items-center gap-[8px]">
                        <span className="text-[12px] text-[#536075]">{row.subtitle}</span>
                        <DataClassificationBadge
                          compact
                          classification={row.classification}
                          sourceRef={row.module}
                          timestamp={row.dateLabel}
                        />
                        {!row.href && row.unavailableReason && (
                          <span className="text-[11px] text-[#68748a]">
                            {row.unavailableReason}
                          </span>
                        )}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-[10px]">
                      <span className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold leading-[16px] ${row.badgeClass}`}>
                        {row.badgeText}
                      </span>
                      <span className="text-[12px] text-[#68748a] whitespace-nowrap">
                        {row.dateLabel}
                      </span>
                    </div>
                  </li>
                ))}
              </ul>
            )}
          </section>
        ))}
      </div>

      <p className="text-[12px] leading-[18px] text-[#68748a]">
        Note: Freeform task creation, assignment, completion checkboxes, and deletion are intentionally disabled because the backend only exposes recommendation review queues.
      </p>
    </div>
  );
}
