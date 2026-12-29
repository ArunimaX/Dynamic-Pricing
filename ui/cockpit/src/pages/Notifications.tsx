import { useMemo, useRef, useState } from "react";
import {
  api,
  type CommercialRecommendation,
  type CommodityRecommendation,
  type InventoryRisk,
  type PrincipalInfo,
  type RevisionConflict,
  type WorkflowNotification,
} from "../api";
import { DataClassificationBadge } from "../components/DataClassificationBadge";
import { formatDecimal, when } from "../format";
import {
  computeUnreadWorkflowCount,
  formatWorkflowEventBadge,
  resolveWorkflowNotificationTarget,
} from "../lib/workflowNotifications";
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

export interface NotificationsProps {
  principal?: PrincipalInfo | null;
}

export function Notifications({ principal }: NotificationsProps) {
  const [filter, setFilter] = useState<AlertCategory>("all");
  const [workflowOnlyUnread, setWorkflowOnlyUnread] = useState(false);
  const [readOverrides, setReadOverrides] = useState<Record<string, string>>({});
  const [markError, setMarkError] = useState<string | null>(null);
  const [markingIds, setMarkingIds] = useState<Record<string, boolean>>({});
  const inFlightMark = useRef<Set<string>>(new Set());

  const workflowNotifs = useApi(() => api.workflowNotifications(50), [], 20_000);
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

  const workflowItems = useMemo<WorkflowNotification[]>(() => {
    const raw = (workflowNotifs.data?.items ?? []) as WorkflowNotification[];
    return raw.map((item) => {
      const override = readOverrides[item.notification_id];
      if (!item.read_at && override) {
        return { ...item, read_at: override };
      }
      return item;
    });
  }, [workflowNotifs.data, readOverrides]);

  const unreadWorkflowCount = useMemo(() => {
    const rawItems = (workflowNotifs.data?.items ?? []) as WorkflowNotification[];
    const newlyMarked = rawItems.reduce(
      (acc, item) => acc + (!item.read_at && readOverrides[item.notification_id] ? 1 : 0),
      0,
    );
    const base = computeUnreadWorkflowCount(rawItems, workflowNotifs.data?.unread_count);
    return Math.max(0, base - newlyMarked);
  }, [workflowNotifs.data, readOverrides]);

  const visibleWorkflow = useMemo(
    () => (workflowOnlyUnread ? workflowItems.filter((n) => !n.read_at) : workflowItems),
    [workflowItems, workflowOnlyUnread],
  );

  const loadingAlerts =
    (commEsc.loading && !commEsc.data) ||
    (cmdEsc.loading && !cmdEsc.data) ||
    (conflicts.loading && !conflicts.data) ||
    (highRisks.loading && !highRisks.data) ||
    (critRisks.loading && !critRisks.data);

  const errors = [
    workflowNotifs.error ? `Workflow notifications: ${workflowNotifs.error}` : null,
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
    setMarkError(null);
    workflowNotifs.reload();
    commEsc.reload();
    cmdEsc.reload();
    conflicts.reload();
    highRisks.reload();
    critRisks.reload();
  };

  const handleMarkAsRead = async (notificationId: string) => {
    if (inFlightMark.current.has(notificationId)) return;
    inFlightMark.current.add(notificationId);
    setMarkingIds((prev) => ({ ...prev, [notificationId]: true }));
    setMarkError(null);
    try {
      const updated = await api.markWorkflowNotificationRead(notificationId);
      if (updated.read_at) {
        setReadOverrides((prev) => ({ ...prev, [notificationId]: updated.read_at as string }));
      }
      await workflowNotifs.reload(true);
    } catch (err) {
      setMarkError(
        err instanceof Error
          ? `Could not mark notification as read: ${err.message}`
          : "Could not mark notification as read.",
      );
    } finally {
      inFlightMark.current.delete(notificationId);
      setMarkingIds((prev) => {
        const next = { ...prev };
        delete next[notificationId];
        return next;
      });
    }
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
            Your workflow inbox plus operational alerts from escalations, open revision conflicts, and inventory risks.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-[8px]">
          <span
            className={`inline-flex items-center rounded-full px-[12px] py-[6px] text-[12px] font-semibold leading-[18px] ${
              unreadWorkflowCount > 0
                ? "bg-[#e9edff] text-[#293d9e]"
                : "bg-[#f1f3f8] text-[#536075]"
            }`}
            data-testid="workflow-unread-badge"
          >
            {unreadWorkflowCount} unread
          </span>
          <button
            type="button"
            onClick={reloadAll}
            className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[14px] py-[8px] text-[13px] font-semibold leading-[19px] text-[#171e31] hover:bg-[#f7f9fc]"
          >
            Refresh
          </button>
        </div>
      </div>

      {markError && (
        <div
          className="rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[12px] leading-[18px] text-[#a13447]"
          role="alert"
        >
          {markError}
        </div>
      )}

      {errors.length > 0 && (
        <div
          className="flex flex-col gap-[4px] rounded-[12px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[14px] text-[12px] leading-[18px] text-[#a13447]"
          role="alert"
        >
          <strong>Some notification sources could not be loaded:</strong>
          {errors.map((err, i) => (
            <span key={i}>{err}</span>
          ))}
        </div>
      )}

      {/* Persistent recipient-scoped Workflow Notifications card */}
      <section
        aria-label="Workflow notifications"
        className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white"
      >
        <div className="flex flex-wrap items-center justify-between gap-[8px] border-0 border-b border-solid border-[#e2e7f0] px-[22px] py-[16px]">
          <div className="flex flex-col gap-[2px]">
            <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
              Workflow notifications
            </h2>
            <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
              {workflowItems.length} {workflowItems.length === 1 ? "item" : "items"} · {unreadWorkflowCount} unread · persisted in-app workflow inbox
            </p>
          </div>
          <div className="flex items-center gap-[8px]" role="tablist" aria-label="Workflow notification filter">
            <button
              type="button"
              role="tab"
              aria-selected={!workflowOnlyUnread}
              onClick={() => setWorkflowOnlyUnread(false)}
              className={`cursor-pointer rounded-[8px] border border-solid px-[10px] py-[5px] text-[12px] leading-[18px] transition-colors ${
                !workflowOnlyUnread
                  ? "border-[#c7d0ff] bg-[#e9edff] font-semibold text-[#293d9e]"
                  : "border-[#e2e7f0] bg-white font-medium text-[#536075] hover:bg-[#f7f9fc]"
              }`}
            >
              All · {workflowItems.length}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={workflowOnlyUnread}
              onClick={() => setWorkflowOnlyUnread(true)}
              className={`cursor-pointer rounded-[8px] border border-solid px-[10px] py-[5px] text-[12px] leading-[18px] transition-colors ${
                workflowOnlyUnread
                  ? "border-[#c7d0ff] bg-[#e9edff] font-semibold text-[#293d9e]"
                  : "border-[#e2e7f0] bg-white font-medium text-[#536075] hover:bg-[#f7f9fc]"
              }`}
            >
              Unread · {unreadWorkflowCount}
            </button>
          </div>
        </div>

        {workflowNotifs.loading && !workflowNotifs.data && (
          <div className="px-[22px] py-[24px] text-[14px] text-[#536075]">
            Loading workflow notifications…
          </div>
        )}

        {!workflowNotifs.loading && workflowNotifs.error && !workflowNotifs.data && (
          <div className="px-[22px] py-[24px] text-[13px] text-[#a13447]">
            Workflow notifications are currently unavailable. Use Refresh to retry.
          </div>
        )}

        {!workflowNotifs.loading && !workflowNotifs.error && visibleWorkflow.length === 0 && (
          <div className="px-[22px] py-[28px]">
            <p className="text-[15px] font-semibold text-[#171e31]">
              {workflowOnlyUnread ? "All caught up" : "No workflow notifications"}
            </p>
            <p className="mt-[4px] text-[13px] leading-[19px] text-[#536075]">
              {workflowOnlyUnread
                ? "You have no unread workflow notifications."
                : "Submission updates, information requests, escalations, and director decisions directed to you will appear here."}
            </p>
          </div>
        )}

        {visibleWorkflow.length > 0 && (
          <ul className="m-0 list-none p-0">
            {visibleWorkflow.map((item, idx) => {
              const style = formatWorkflowEventBadge(item.event_type);
              const isUnread = !item.read_at;
              const isMarking = Boolean(markingIds[item.notification_id]);
              const target = resolveWorkflowNotificationTarget(item, principal?.permissions);
              return (
                <li
                  key={item.notification_id}
                  data-notification-id={item.notification_id}
                  data-read-state={isUnread ? "unread" : "read"}
                  className={`flex flex-wrap items-start gap-[14px] px-[22px] py-[16px] ${
                    idx > 0 ? "border-0 border-t border-solid border-[#e2e7f0]" : ""
                  } ${isUnread ? "bg-[#f8f9ff]" : "bg-white"} hover:bg-[#f2f5fc]`}
                >
                  <span
                    className={`mt-[7px] h-[8px] w-[8px] shrink-0 rounded-full ${
                      isUnread ? style.dotClass : "bg-[#cbd3e1]"
                    }`}
                    aria-hidden="true"
                  />
                  <div className="flex min-w-0 flex-1 flex-col gap-[3px]">
                    <div className="flex flex-wrap items-center gap-[8px]">
                      <p
                        className={`text-[14px] leading-[20px] ${
                          isUnread ? "font-semibold text-[#171e31]" : "font-medium text-[#4c5568]"
                        }`}
                      >
                        {item.title}
                      </p>
                      <span
                        className={`inline-flex rounded-full px-[8px] py-[2px] text-[11px] font-semibold leading-[16px] ${
                          isUnread ? "bg-[#e9edff] text-[#293d9e]" : "bg-[#f1f3f8] text-[#68748a]"
                        }`}
                      >
                        {isUnread ? "Unread" : "Read"}
                      </span>
                      {item.category && (
                        <span className="text-[11px] font-medium text-[#68748a]">
                          {item.category.replace(/_/g, " ")}
                        </span>
                      )}
                    </div>
                    <p className="break-words text-[13px] font-normal leading-[19px] text-[#536075]">
                      {item.detail}
                    </p>
                    <div className="mt-[4px] flex flex-wrap items-center gap-[12px]">
                      {target && (
                        <a
                          href={target.href}
                          className="text-[12px] font-semibold text-[#293d9e] no-underline hover:underline"
                        >
                          {target.label} →
                        </a>
                      )}
                      {isUnread && (
                        <button
                          type="button"
                          disabled={isMarking}
                          onClick={() => {
                            void handleMarkAsRead(item.notification_id);
                          }}
                          className="cursor-pointer rounded-[6px] border border-solid border-[#c7d0ff] bg-white px-[10px] py-[4px] text-[12px] font-semibold leading-[16px] text-[#293d9e] hover:bg-[#e9edff] disabled:cursor-not-allowed disabled:opacity-60"
                        >
                          {isMarking ? "Marking…" : "Mark as read"}
                        </button>
                      )}
                      {!isUnread && item.read_at && (
                        <span className="text-[11px] text-[#68748a]">
                          Read {when(item.read_at)}
                        </span>
                      )}
                    </div>
                  </div>
                  <div className="flex shrink-0 flex-col items-end gap-[4px] sm:flex-row sm:items-center sm:gap-[10px]">
                    <span className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold leading-[16px] ${style.badgeClass}`}>
                      {style.label}
                    </span>
                    <span className="text-[12px] text-[#68748a] whitespace-nowrap">
                      {item.created_at ? when(item.created_at) : "–"}
                    </span>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>

      {/* Filter pills matching Figma layout for operational alerts */}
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
      </div>

      {/* White Operational Alerts Inbox card matching Figma notifications-screenshot.png */}
      <section className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white">
        <div className="flex flex-wrap items-center justify-between gap-[8px] border-0 border-b border-solid border-[#e2e7f0] px-[22px] py-[16px]">
          <div className="flex flex-col gap-[2px]">
            <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">Inbox</h2>
            <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
              {visible.length} active {visible.length === 1 ? "alert" : "alerts"}
              {inactiveEscalationCount > 0 && ` · ${inactiveEscalationCount} completed/superseded escalations hidden`}
              {" · read-only operational alerts"}
            </p>
          </div>
        </div>

        {loadingAlerts && allAlerts.length === 0 && (
          <div className="px-[22px] py-[28px] text-[14px] text-[#536075]">
            Loading alerts from backend…
          </div>
        )}

        {!loadingAlerts && visible.length === 0 && (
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
