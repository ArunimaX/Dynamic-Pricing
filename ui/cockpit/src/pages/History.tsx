import { useMemo, useState } from "react";
import { api, type AuditItem, type RecSummary } from "../api";
import { ErrorBox, Skeleton } from "../components";
import { DataClassificationBadge } from "../components/DataClassificationBadge";
import { ago, optionLabel, price, when } from "../format";
import { useApi, useNow } from "../useApi";

type ActivityFilter = "all" | "decisions" | "suggestions" | "system";

function classifyAction(action: string): Exclude<ActivityFilter, "all"> {
  if (action.endsWith("APPROVED") || action.endsWith("REJECTED")) return "decisions";
  if (action.endsWith("CREATED")) return "suggestions";
  return "system";
}

function actionBadge(action: string): { label: string; badgeClass: string; dotClass: string } {
  if (action.endsWith("APPROVED")) {
    return { label: "Approved", badgeClass: "bg-[#e7f5ef] text-[#18766f]", dotClass: "bg-[#18766f]" };
  }
  if (action.endsWith("REJECTED")) {
    return { label: "Rejected", badgeClass: "bg-[#fdf2f4] text-[#a13447]", dotClass: "bg-[#a13447]" };
  }
  if (action.includes("BLOCKED") || action.includes("CONFLICT") || action.includes("INVALIDATED")) {
    return { label: "Blocked / Alert", badgeClass: "bg-[#fff2da] text-[#805118]", dotClass: "bg-[#c77d1e]" };
  }
  if (action.endsWith("EXPIRED")) {
    return { label: "Expired", badgeClass: "bg-[#edf1f6] text-[#536075]", dotClass: "bg-[#68748a]" };
  }
  if (action.endsWith("CREATED")) {
    return { label: "Suggestion", badgeClass: "bg-[#e9edff] text-[#293d9e]", dotClass: "bg-[#3b4db6]" };
  }
  return { label: "System", badgeClass: "bg-[#edf1f6] text-[#536075]", dotClass: "bg-[#68748a]" };
}

function formatDayHeading(iso: string): string {
  return new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric" });
}

function formatTimeOnly(iso: string): string {
  return new Date(iso).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
}

const recId = (a: AuditItem) =>
  a.subject.startsWith("recommendation:") ? a.subject.split(":")[1] : null;

const commRecId = (a: AuditItem) =>
  a.subject.startsWith("commercial_recommendation:") ? a.subject.split(":")[1] : null;

/** The audit log presented in the Figma date-grouped timeline layout.
 *  Every row remains hash-chained and verified against the backend. */
export function History() {
  const [filter, setFilter] = useState<ActivityFilter>("all");
  const audit = useApi(() => api.audit(), [], 10_000);
  const recs = useApi(() => api.recommendations(), []);
  const now = useNow(10_000);

  const byId = useMemo(
    () => Object.fromEntries((recs.data ?? []).map((r) => [r.id, r])) as Record<string, RecSummary>,
    [recs.data],
  );

  const allItems = audit.data?.items ?? [];

  const counts = useMemo(
    () => ({
      all: allItems.length,
      decisions: allItems.filter((a) => classifyAction(a.action) === "decisions").length,
      suggestions: allItems.filter((a) => classifyAction(a.action) === "suggestions").length,
      system: allItems.filter((a) => classifyAction(a.action) === "system").length,
    }),
    [allItems],
  );

  const visibleItems = useMemo(
    () => (filter === "all" ? allItems : allItems.filter((a) => classifyAction(a.action) === filter)),
    [allItems, filter],
  );

  const dayGroups = useMemo(() => {
    const groups: { dayKey: string; heading: string; items: AuditItem[] }[] = [];
    const byKey = new Map<string, { dayKey: string; heading: string; items: AuditItem[] }>();
    for (const item of visibleItems) {
      const d = new Date(item.ts);
      const key = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
      let g = byKey.get(key);
      if (!g) {
        g = { dayKey: key, heading: formatDayHeading(item.ts), items: [] };
        byKey.set(key, g);
        groups.push(g);
      }
      g.items.push(item);
    }
    return groups;
  }, [visibleItems]);

  return (
    <main className="flex w-full min-w-0 flex-col gap-[20px]">
      {/* Page header matching Figma history-screenshot.png */}
      <div className="flex flex-col gap-[12px] sm:flex-row sm:items-start sm:justify-between sm:gap-[14px]">
        <div className="flex min-w-0 flex-col gap-[5px] sm:flex-1">
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31] sm:text-[36px] sm:leading-[44px]">
            History
          </h1>
          <p className="text-[15px] font-normal leading-[21px] text-[#536075]">
            Every suggestion and every decision, in order. Entries can be added but never changed.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-[8px]">
          <DataClassificationBadge
            classification={null}
            isHistoricalSnapshot
            sourceRef="GET /api/audit"
          />
          {audit.data &&
            (audit.data.chain.valid ? (
              <div
                className="inline-flex items-center gap-[8px] rounded-full border border-solid border-[#b7e2d3] bg-[#e7f5ef] py-[6px] pr-[14px] pl-[7px] text-[13px] font-semibold text-[#18766f]"
                role="status"
              >
                <span className="inline-grid h-[22px] w-[22px] place-items-center rounded-full bg-[#18766f] text-[12px] text-white">
                  ✓
                </span>
                Record intact · {audit.data.chain.rows} entries checked
              </div>
            ) : (
              <div
                className="inline-flex items-center gap-[8px] rounded-full border border-solid border-[#ebcdd3] bg-[#fdf2f4] py-[6px] pr-[14px] pl-[7px] text-[13px] font-semibold text-[#a13447]"
                role="alert"
              >
                <span className="inline-grid h-[22px] w-[22px] place-items-center rounded-full bg-[#a13447] text-[12px] text-white">
                  ✕
                </span>
                Record was altered at entry #{audit.data.chain.broken_at_seq}
              </div>
            ))}
        </div>
      </div>

      {/* Filter pills matching Figma history-screenshot.png (real audit categories only) */}
      <div className="flex flex-wrap items-center gap-[8px]" role="tablist" aria-label="Audit activity filter">
        {(
          [
            ["all", `All activity · ${counts.all}`],
            ["decisions", `Decisions · ${counts.decisions}`],
            ["suggestions", `Suggestions · ${counts.suggestions}`],
            ["system", `Alerts & system · ${counts.system}`],
          ] as [ActivityFilter, string][]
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
          onClick={() => audit.reload()}
          className="ml-auto cursor-pointer border-0 bg-transparent px-[6px] py-[4px] text-[12px] font-medium text-[#293d9e] hover:underline"
        >
          Refresh
        </button>
      </div>

      {audit.loading && !audit.data && <Skeleton h={72} n={4} />}
      {audit.error && !audit.data && <ErrorBox message={audit.error} onRetry={() => audit.reload()} />}

      {audit.data && visibleItems.length === 0 && (
        <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[22px] py-[36px]">
          <p className="text-[16px] font-semibold text-[#171e31]">
            {allItems.length === 0 ? "Nothing here yet" : "No events match this filter"}
          </p>
          <p className="mt-[4px] text-[13px] text-[#536075]">
            {allItems.length === 0
              ? "Run the assistant to create the first suggestions."
              : "Switch to All activity to view the complete append-only audit chain."}
          </p>
        </div>
      )}

      {/* Date-grouped white cards matching Figma history-screenshot.png */}
      <div className="flex flex-col gap-[16px]">
        {dayGroups.map((group) => (
          <section
            key={group.dayKey}
            className="overflow-hidden rounded-[12px] border border-solid border-[#e2e7f0] bg-white"
          >
            <div className="flex flex-wrap items-center justify-between gap-[8px] border-0 border-b border-solid border-[#e2e7f0] px-[22px] py-[15px]">
              <div className="flex flex-col gap-[2px]">
                <h2 className="text-[18px] font-semibold leading-[24px] text-[#171e31]">
                  {group.heading}
                </h2>
                <p className="text-[12px] font-normal leading-[18px] text-[#536075]">
                  {group.items.length} {group.items.length === 1 ? "event" : "events"}
                </p>
              </div>
            </div>

            <ol className="m-0 list-none p-0">
              {group.items.map((a, idx) => (
                <EventRow
                  key={a.seq}
                  a={a}
                  rec={byId[recId(a) ?? ""]}
                  now={now}
                  showDivider={idx > 0}
                />
              ))}
            </ol>
          </section>
        ))}
      </div>
    </main>
  );
}

function EventRow({
  a,
  rec,
  now,
  showDivider,
}: {
  a: AuditItem;
  rec?: RecSummary;
  now: number;
  showDivider: boolean;
}) {
  const cId = commRecId(a);
  const name = rec?.scope.name ?? String(a.payload.scope_key ?? a.subject);
  const option = optionLabel(String(a.payload.recommended_option ?? ""));
  const who = a.actor.startsWith("agent:") ? "The pricing assistant" : a.actor;
  const link = cId ? (
    <a href={`#/decisions/${cId}`} className="font-semibold text-[#293d9e] no-underline hover:underline">
      {name}
    </a>
  ) : (
    <strong className="font-semibold text-[#171e31]">{name}</strong>
  );
  const meta = actionBadge(a.action);

  return (
    <li
      className={`flex flex-wrap items-start gap-[14px] px-[22px] py-[15px] hover:bg-[#f7f9fc] ${
        showDivider ? "border-0 border-t border-solid border-[#e2e7f0]" : ""
      }`}
    >
      <span className={`mt-[7px] h-[8px] w-[8px] shrink-0 rounded-full ${meta.dotClass}`} />

      <div className="flex min-w-0 flex-1 flex-col gap-[3px]">
        <div className="text-[14px] font-medium leading-[20px] text-[#171e31]">
          {a.action === "RECOMMENDATION_CREATED" && (
            <>
              {who} suggested <strong className="font-semibold">{option.toLowerCase()}</strong> for {link}
            </>
          )}
          {a.action === "RECOMMENDATION_APPROVED" && (
            <>
              <strong className="font-semibold">{who}</strong> approved{" "}
              <strong className="font-semibold">{option.toLowerCase()}</strong>
              {a.payload.new_price ? ` (${price(String(a.payload.new_price))})` : ""} for {link}
            </>
          )}
          {a.action === "RECOMMENDATION_REJECTED" && (
            <>
              <strong className="font-semibold">{who}</strong> rejected{" "}
              <strong className="font-semibold">{option.toLowerCase()}</strong>
              {a.payload.new_price ? ` (${price(String(a.payload.new_price))})` : ""} for {link}
            </>
          )}
          {a.action === "RECOMMENDATION_EXPIRED" && (
            <>
              {link} expired ({String(a.payload.trigger ?? "business clock")})
            </>
          )}
          {a.action === "RECOMMENDATION_BLOCKED_INFEASIBLE" && (
            <>{link} blocked from approval (no permitted options)</>
          )}
          {a.action === "REVISION_CONFLICT_DETECTED" && (
            <>
              Revision conflict recorded on {link}: {String(a.payload.reason ?? "")}
            </>
          )}
          {a.action === "RECOMMENDATION_INVALIDATED_STALE_EVIDENCE" && (
            <>
              {link} invalidated due to stale evidence ({String(a.payload.reason_code ?? "")})
            </>
          )}
          {a.action === "OBSERVATIONS_QUARANTINED" && (
            <>
              {who} quarantined {String(a.payload.total ?? 0)} invalid input series
            </>
          )}
          {![
            "RECOMMENDATION_CREATED",
            "RECOMMENDATION_APPROVED",
            "RECOMMENDATION_REJECTED",
            "RECOMMENDATION_EXPIRED",
            "RECOMMENDATION_BLOCKED_INFEASIBLE",
            "REVISION_CONFLICT_DETECTED",
            "RECOMMENDATION_INVALIDATED_STALE_EVIDENCE",
            "OBSERVATIONS_QUARANTINED",
          ].includes(a.action) && (
            <>
              <strong className="font-semibold">{who}</strong> · {a.action} · {link}
            </>
          )}
        </div>

        {typeof a.payload.reason === "string" && (
          <p className="text-[13px] italic leading-[19px] text-[#536075]">“{a.payload.reason}”</p>
        )}

        <div
          className="flex flex-wrap items-center gap-[8px] font-mono text-[11px] leading-[16px] text-[#68748a]"
          title={`this entry: ${a.hash}\nprevious: ${a.prev_hash}`}
        >
          <span>#{a.seq}</span>
          <span>·</span>
          <span>fingerprint {a.hash.slice(0, 10)}</span>
          <span>·</span>
          <span title={a.prev_hash}>prev {a.prev_hash.slice(0, 8)}</span>
        </div>
      </div>

      <div className="flex shrink-0 flex-row items-center gap-[10px]">
        <span
          className={`inline-flex rounded-full px-[9px] py-[3px] text-[11px] font-semibold leading-[16px] whitespace-nowrap ${meta.badgeClass}`}
        >
          {meta.label}
        </span>
        <span
          className="text-[12px] text-[#68748a] whitespace-nowrap"
          title={`${ago(a.ts, now)} · ${when(a.ts)}`}
        >
          {formatTimeOnly(a.ts)}
        </span>
      </div>
    </li>
  );
}
