import { useState } from "react";
import { api, ApiError, type PrincipalInfo } from "../api";
import { toast } from "../components";
import { useApi } from "../useApi";

function formatTs(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function statusBadge(status: string): string {
  switch (status) {
    case "SUBMITTED":
    case "UNDER_REVIEW":
      return "bg-[#e9edff] text-[#293d9e]";
    case "INFORMATION_REQUESTED":
      return "bg-[#fff2da] text-[#805118]";
    case "ACCEPTED":
    case "CONVERTED_TO_RECOMMENDATION":
      return "bg-[#e7f5ef] text-[#18766f]";
    case "DECLINED":
      return "bg-[#fdf2f4] text-[#a13447]";
    default:
      return "bg-[#edf1f6] text-[#536075]";
  }
}

export function ReviewQueue({ principal }: { principal?: PrincipalInfo | null }) {
  const perms = new Set(principal?.permissions ?? []);
  const canReview = perms.has("view_team_submissions");
  const [statusFilter, setStatusFilter] = useState<string>("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const list = useApi(
    () => (canReview ? api.submissions.listTeam({ status: statusFilter || undefined }) : Promise.resolve(null)),
    [principal?.actor_id ?? "", statusFilter, canReview],
  );
  const detail = useApi(
    () => (canReview && selectedId ? api.submissions.get(selectedId) : Promise.resolve(null)),
    [selectedId, canReview],
  );

  if (!canReview) {
    return (
      <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[24px]">
        <h1 className="text-[24px] font-semibold text-[#171e31]">Employee Review Queue</h1>
        <p className="mt-[6px] text-[14px] text-[#536075]">
          Only Pricing Managers and Category Directors can access the Employee Review Queue.
        </p>
      </div>
    );
  }

  async function runAction(label: string, fn: () => Promise<unknown>) {
    setBusy(true);
    setError(null);
    try {
      await fn();
      toast(label);
      setNote("");
      list.reload();
      detail.reload();
    } catch (e) {
      setError(e instanceof ApiError ? e.message : (e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const items = list.data?.items ?? [];
  const active = detail.data;
  const scopeLabel =
    principal?.allowed_categories && principal.allowed_categories.length > 0
      ? `Scope: ${principal.allowed_categories.join(", ")}`
      : "Scope: All categories";

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      <div className="flex flex-wrap items-end justify-between gap-[12px]">
        <div>
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31]">Employee Review Queue</h1>
          <p className="text-[15px] text-[#536075]">
            Review observations submitted by employees in your authorized categories.{" "}
            <span className="inline-flex rounded-full bg-[#edf1f6] px-[8px] py-[2px] text-[11px] font-semibold text-[#4c5568]">
              {scopeLabel}
            </span>
          </p>
        </div>
        <div className="flex items-center gap-[8px]">
          <button
            type="button"
            onClick={() => list.reload()}
            className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[7px] text-[12px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff]"
          >
            Refresh
          </button>
          <select
            aria-label="Filter submissions by status"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[7px] text-[12px]"
          >
            <option value="">All statuses</option>
            <option value="SUBMITTED">Submitted</option>
            <option value="UNDER_REVIEW">Under review</option>
            <option value="INFORMATION_REQUESTED">Info requested</option>
            <option value="ACCEPTED">Accepted</option>
            <option value="DECLINED">Declined</option>
            <option value="CONVERTED_TO_RECOMMENDATION">Converted</option>
          </select>
        </div>
      </div>

      {list.error && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[13px] text-[#a13447]">
          {list.error}
        </div>
      )}

      {error && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[13px] text-[#a13447]">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-[18px] lg:grid-cols-[400px_1fr]">
        <aside className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[14px]">
          <p className="mb-[8px] text-[11px] font-semibold tracking-[1px] text-[#68748a]">
            {items.length} SUBMISSIONS
          </p>
          {list.loading && items.length === 0 && (
            <p className="text-[13px] text-[#536075]">Loading review queue…</p>
          )}
          {!list.loading && !list.error && items.length === 0 && (
            <p className="text-[13px] text-[#536075]">No submissions in queue.</p>
          )}
          <div className="flex flex-col gap-[8px]">
            {items.map((s) => (
              <button
                key={s.submission_id}
                type="button"
                onClick={() => setSelectedId(s.submission_id)}
                className={`cursor-pointer rounded-[8px] border border-solid p-[12px] text-left ${
                  selectedId === s.submission_id ? "border-[#3b4db6] bg-[#f2f4ff]" : "border-[#e2e7f0] bg-white hover:bg-[#f9fafc]"
                }`}
              >
                <div className="flex items-start justify-between gap-[6px]">
                  <div className="text-[13px] font-semibold text-[#171e31]">{s.title}</div>
                  <span className="shrink-0 font-mono text-[10px] text-[#68748a]">{s.submission_id.slice(0, 8)}</span>
                </div>
                <div className="mt-[2px] text-[11px] text-[#4c5568]">
                  {s.author_id} · {s.category}{s.sku ? ` · ${s.sku}` : ""} · {s.priority}
                </div>
                <div className="mt-[2px] text-[11px] text-[#68748a]">
                  {s.submission_type.replace(/_/g, " ")} · Submitted {formatTs(s.submitted_at)}
                </div>
                <div className="mt-[4px] flex flex-wrap items-center justify-between gap-[6px]">
                  <span className={`inline-flex rounded-full px-[7px] py-[1px] text-[10px] font-semibold ${statusBadge(s.status)}`}>
                    {s.status.replace(/_/g, " ")}
                  </span>
                  <span className="text-[10px] text-[#68748a]">
                    Assigned: {s.assigned_manager_id ?? s.expected_manager_id ?? "Unassigned"}
                  </span>
                </div>
              </button>
            ))}
          </div>
        </aside>

        <section className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[20px]">
          {detail.error && (
            <div role="alert" className="mb-[10px] rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[10px] text-[12px] text-[#a13447]">
              {detail.error}
            </div>
          )}
          {!active ? (
            <p className="text-[14px] text-[#536075]">Select a submission to inspect its details and take review actions.</p>
          ) : (
            <div className="flex flex-col gap-[12px]">
              <div className="flex flex-wrap items-start justify-between gap-[8px]">
                <div>
                  <h2 className="text-[20px] font-semibold text-[#171e31]">{active.title}</h2>
                  <p className="text-[12px] text-[#68748a]">
                    ID: {active.submission_id.slice(0, 8)} · By {active.author_id} · {active.category}{active.sku ? ` · ${active.sku}` : ""}{active.store_id ? ` · ${active.store_id}` : ""} · v{active.version}
                  </p>
                  <p className="text-[11px] text-[#68748a]">
                    {active.submission_type.replace(/_/g, " ")} · Submitted {formatTs(active.submitted_at)} · Updated {formatTs(active.updated_at)}
                  </p>
                </div>
                <span className={`rounded-full px-[10px] py-[3px] text-[11px] font-semibold ${statusBadge(active.status)}`}>
                  {active.status.replace(/_/g, " ")}
                </span>
              </div>

              <div className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] p-[10px] text-[12px] text-[#4c5568]">
                <div>
                  <strong>Review assignment:</strong> {active.assigned_manager_id ?? active.expected_manager_id ?? "Unassigned"}
                </div>
                {active.authorizing_director_id && (
                  <div>
                    <strong>Escalation director:</strong> {active.authorizing_director_id}
                  </div>
                )}
                {active.reason_for_attention && (
                  <div>
                    <strong>Reason for attention:</strong> {active.reason_for_attention}
                  </div>
                )}
              </div>

              <p className="text-[14px] leading-[21px] text-[#4c5568]">{active.description}</p>
              {active.evidence_refs.length > 0 && (
                <div className="rounded-[8px] bg-[#f7f9fc] p-[10px] text-[12px]">
                  <strong>Evidence references:</strong> {active.evidence_refs.join(", ")}
                </div>
              )}
              {active.linked_recommendation_id && (
                <a href={`#/decisions/${active.linked_recommendation_id}`} className="text-[13px] font-semibold text-[#293d9e] hover:underline">
                  Open linked Commercial recommendation →
                </a>
              )}

              {(active.status === "SUBMITTED" || active.status === "UNDER_REVIEW" || active.status === "ACCEPTED") && (
                <textarea
                  value={note}
                  onChange={(e) => setNote(e.target.value)}
                  rows={2}
                  placeholder="Review comment, question (for Request Info), or mandatory Decline reason…"
                  className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] p-[10px] text-[13px]"
                />
              )}

              <div className="flex flex-wrap gap-[8px]">
                {active.status === "SUBMITTED" && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void runAction("Marked under review.", () => api.submissions.review(active.submission_id, note || undefined, active.version))}
                    className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[12px] py-[8px] text-[12px] font-semibold text-white"
                  >
                    Mark Under Review
                  </button>
                )}
                {active.status === "UNDER_REVIEW" && (
                  <>
                    <button
                      type="button"
                      disabled={busy || note.trim().length < 3}
                      onClick={() => void runAction("Information requested.", () => api.submissions.requestInfo(active.submission_id, note.trim(), active.version))}
                      className="cursor-pointer rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] px-[12px] py-[8px] text-[12px] font-semibold text-[#805118] disabled:opacity-45"
                    >
                      Request Info
                    </button>
                    <button
                      type="button"
                      disabled={busy}
                      onClick={() => void runAction("Submission accepted.", () => api.submissions.accept(active.submission_id, note || undefined, active.version))}
                      className="cursor-pointer rounded-[8px] border-0 bg-[#18766f] px-[12px] py-[8px] text-[12px] font-semibold text-white"
                    >
                      Accept
                    </button>
                    <button
                      type="button"
                      disabled={busy || note.trim().length < 3}
                      onClick={() => void runAction("Submission declined.", () => api.submissions.decline(active.submission_id, note.trim(), active.version))}
                      className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[12px] py-[8px] text-[12px] font-semibold text-[#a13447] disabled:opacity-45"
                    >
                      Decline
                    </button>
                  </>
                )}
                {active.status === "ACCEPTED" && (
                  <button
                    type="button"
                    disabled={busy}
                    onClick={() => void runAction("Converted to Commercial recommendation.", () => api.submissions.convert(active.submission_id, note || undefined, active.version))}
                    className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[14px] py-[8px] text-[12px] font-semibold text-white"
                  >
                    Convert to Commercial Recommendation
                  </button>
                )}
              </div>

              {(active.comments ?? []).length > 0 && (
                <div className="flex flex-col gap-[6px] border-0 border-t border-solid border-[#f1f4f9] pt-[10px]">
                  <h3 className="text-[12px] font-semibold text-[#536075]">Comments</h3>
                  {(active.comments ?? []).map((c) => (
                    <div key={c.comment_id} className="rounded-[8px] bg-[#f9fafc] p-[8px] text-[12px]">
                      <strong>{c.author_id}</strong> <span className="text-[#68748a]">({c.comment_kind} · {formatTs(c.created_at)})</span>: {c.body}
                    </div>
                  ))}
                </div>
              )}

              {(active.transitions ?? []).length > 0 && (
                <div className="flex flex-col gap-[4px] border-0 border-t border-solid border-[#f1f4f9] pt-[10px]">
                  <h3 className="text-[12px] font-semibold text-[#536075]">Workflow History</h3>
                  <ul className="m-0 flex list-none flex-col gap-[4px] p-0 text-[11px] text-[#536075]">
                    {(active.transitions ?? []).map((t) => (
                      <li key={t.transition_id}>
                        <strong>{formatTs(t.created_at)}</strong> — {t.from_status ? `${t.from_status} → ` : ""}{t.to_status} by {t.actor_id}
                        {t.reason ? `: ${t.reason}` : ""}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
