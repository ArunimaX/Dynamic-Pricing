import { useState } from "react";
import { api, ApiError, type PrincipalInfo } from "../api";
import { toast } from "../components";
import { useApi } from "../useApi";

export function TeamReview({ principal }: { principal?: PrincipalInfo | null }) {
  const perms = new Set(principal?.permissions ?? []);
  const canView = perms.has("review_escalated") || perms.has("escalate_recommendation");
  const canDecide = perms.has("review_escalated");

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [ackRisk, setAckRisk] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const list = useApi(
    () => (canView ? api.teamReview.list() : Promise.resolve(null)),
    [principal?.actor_id ?? "", canView],
  );
  const detail = useApi(
    () => (canView && selectedId ? api.teamReview.get(selectedId) : Promise.resolve(null)),
    [selectedId, canView],
  );

  if (!canView) {
    return (
      <div className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[24px]">
        <h1 className="text-[24px] font-semibold text-[#171e31]">Team Review Queue</h1>
        <p className="mt-[6px] text-[14px] text-[#536075]">
          Only Pricing Managers and Category Directors can view escalated team reviews.
        </p>
      </div>
    );
  }

  async function decide(outcome: "approve" | "reject") {
    const active = detail.data;
    if (!active || !active.content_checksum || reason.trim().length < 3) return;
    setBusy(true);
    setError(null);
    try {
      await api.teamReview.decide(active.escalation_id, outcome, {
        shown_checksum: active.content_checksum,
        reason: reason.trim(),
        acknowledge_unvalidated_assumptions: outcome === "approve" ? ackRisk : false,
      });
      toast(`Escalated recommendation ${outcome === "approve" ? "approved" : "rejected"}.`);
      setReason("");
      setAckRisk(false);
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
  const schemaMissing = Boolean(list.error && /migration 024|TEAM_REVIEW_SCHEMA_MISSING/i.test(list.error));
  const scopeLabel =
    principal?.allowed_categories && principal.allowed_categories.length > 0
      ? `Scope: ${principal.allowed_categories.join(", ")}`
      : "Scope: All categories";

  const formatTs = (iso: string | null | undefined) => {
    if (!iso) return "—";
    const d = new Date(iso);
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
  };

  return (
    <div className="flex w-full min-w-0 flex-col gap-[20px]">
      <div className="flex flex-wrap items-end justify-between gap-[12px]">
        <div>
          <h1 className="text-[32px] font-semibold leading-[40px] text-[#171e31]">Team Review Queue</h1>
          <p className="text-[15px] text-[#536075]">
            Authoritative Category Director decision workspace for recommendations with persisted open escalation records.{" "}
            <span className="inline-flex rounded-full bg-[#edf1f6] px-[8px] py-[2px] text-[11px] font-semibold text-[#4c5568]">
              {scopeLabel}
            </span>
          </p>
        </div>
        <button
          type="button"
          onClick={() => {
            list.reload();
            if (selectedId) detail.reload();
          }}
          className="cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[10px] py-[7px] text-[12px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff]"
        >
          Refresh
        </button>
      </div>

      {schemaMissing && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[14px] text-[13px] text-[#805118]">
          <strong>Team Review schema not applied on this database.</strong> Migration <code>024_employee_submissions_and_team_review.sql</code> (<code>collaboration.team_escalation</code>) is required before escalated Team Review records can be stored or decided.
        </div>
      )}

      {list.error && !schemaMissing && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[13px] text-[#a13447]">
          {list.error}
        </div>
      )}

      {error && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[13px] text-[#a13447]">
          {error}
        </div>
      )}

      <div className="grid grid-cols-1 gap-[18px] lg:grid-cols-[360px_1fr]">
        <aside className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[14px]">
          <p className="mb-[8px] text-[11px] font-semibold tracking-[1px] text-[#68748a]">
            {items.length} ESCALATIONS
          </p>
          {list.loading && items.length === 0 && <p className="text-[13px] text-[#536075]">Loading escalations…</p>}
          {!list.loading && !list.error && items.length === 0 && <p className="text-[13px] text-[#536075]">No escalated recommendations awaiting team review.</p>}
          <div className="flex flex-col gap-[8px]">
            {items.map((e) => (
              <button
                key={e.escalation_id}
                type="button"
                onClick={() => setSelectedId(e.escalation_id)}
                className={`cursor-pointer rounded-[8px] border border-solid p-[12px] text-left ${
                  selectedId === e.escalation_id ? "border-[#3b4db6] bg-[#f2f4ff]" : "border-[#e2e7f0] bg-white hover:bg-[#f9fafc]"
                }`}
              >
                <div className="flex items-start justify-between gap-[6px]">
                  <div className="text-[13px] font-semibold text-[#171e31]">{e.sku ?? e.recommendation_id.slice(0, 8)}</div>
                  <span className="font-mono text-[10px] text-[#68748a]">{e.escalation_id.slice(0, 8)}</span>
                </div>
                <div className="text-[11px] text-[#68748a]">
                  Escalated by {e.submitting_manager_id} · {e.category}
                </div>
                <div className="mt-[2px] text-[10px] text-[#68748a]">
                  {formatTs(e.created_at)}
                </div>
                <span className={`mt-[4px] inline-flex rounded-full px-[7px] py-[1px] text-[10px] font-semibold ${
                  e.status === "OPEN" ? "bg-[#fff2da] text-[#805118]" : e.status === "APPROVED" ? "bg-[#e7f5ef] text-[#18766f]" : "bg-[#fdf2f4] text-[#a13447]"
                }`}>
                  {e.status}
                </span>
              </button>
            ))}
          </div>
        </aside>

        <section className="rounded-[12px] border border-solid border-[#e2e7f0] bg-white p-[20px]">
          {!active ? (
            <p className="text-[14px] text-[#536075]">Select an escalation to inspect the recommendation, reason, and linked submission.</p>
          ) : (
            <div className="flex flex-col gap-[12px]">
              <h2 className="text-[20px] font-semibold text-[#171e31]">
                {active.sku ?? active.recommendation_id.slice(0, 8)} · {active.selected_action ?? "Recommendation"}
              </h2>
              <p className="text-[12px] text-[#68748a]">
                Submitted by {active.submitting_manager_id} · {active.category} · Status: <strong>{active.status}</strong>
              </p>
              <div className="rounded-[8px] border border-solid border-[#f2d39c] bg-[#fff2da] p-[12px] text-[13px] text-[#805118]">
                <strong>Escalation reason:</strong> {active.escalation_reason}
              </div>
              {active.source_submission && (
                <div className="rounded-[8px] bg-[#f7f9fc] p-[12px] text-[12px] text-[#4c5568]">
                  <strong>Originating employee submission:</strong> {active.source_submission.title} (by {active.source_submission.author_id})
                </div>
              )}
              <a href={`#/decisions/${active.recommendation_id}`} className="text-[13px] font-semibold text-[#293d9e] hover:underline">
                Inspect full recommendation analysis &amp; evidence →
              </a>

              {active.status === "OPEN" && canDecide && (
                <div className="flex flex-col gap-[10px] border-0 border-t border-solid border-[#f1f4f9] pt-[12px]">
                  {(active.assumption_sensitive || active.financial_status === "INSUFFICIENT_FINANCIAL_EVIDENCE") && (
                    <label className="flex items-start gap-[8px] text-[12px] text-[#4c5568]">
                      <input type="checkbox" checked={ackRisk} onChange={(e) => setAckRisk(e.target.checked)} />
                      <span>I acknowledge this approval depends on sensitive assumptions or incomplete financial evidence.</span>
                    </label>
                  )}
                  <textarea
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                    rows={2}
                    placeholder="Director decision reason (min 3 chars)…"
                    className="rounded-[8px] border border-solid border-[#e2e7f0] bg-[#f7f9fc] p-[10px] text-[13px]"
                  />
                  <div className="flex gap-[8px]">
                    <button
                      type="button"
                      disabled={busy || reason.trim().length < 3 || ((active.assumption_sensitive || active.financial_status === "INSUFFICIENT_FINANCIAL_EVIDENCE") && !ackRisk)}
                      onClick={() => void decide("approve")}
                      className="cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[14px] py-[8px] text-[13px] font-semibold text-white disabled:opacity-45"
                    >
                      Approve Escalated Recommendation
                    </button>
                    <button
                      type="button"
                      disabled={busy || reason.trim().length < 3}
                      onClick={() => void decide("reject")}
                      className="cursor-pointer rounded-[8px] border border-solid border-[#ebcdd3] bg-white px-[14px] py-[8px] text-[13px] font-semibold text-[#a13447] disabled:opacity-45"
                    >
                      Reject
                    </button>
                  </div>
                </div>
              )}

              {active.status === "OPEN" && !canDecide && (
                <p className="text-[12px] text-[#805118]">
                  Awaiting Category Director decision. Pricing Managers cannot approve escalated team reviews.
                </p>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
