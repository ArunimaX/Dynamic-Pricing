import { useEffect, useRef, useState } from "react";
import { api, type PromotionRecommendationRow } from "../api";
import type { IdentityState } from "../lib/identityState";
import { useApi } from "../useApi";

export interface PromotionsProps {
  identityState: IdentityState;
}

function moneyOrDash(val: string | number | null | undefined, currency = "GBP"): string {
  if (val === null || val === undefined || val === "") return "–";
  const prefix = currency === "GBP" ? "£" : `${currency} `;
  return `${prefix}${val}`;
}

export function Promotions({ identityState }: PromotionsProps) {
  const [statusFilter, setStatusFilter] = useState<string>("PENDING");
  const [categoryFilter, setCategoryFilter] = useState<string>("");
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [reason, setReason] = useState("");
  const [ackEstimate, setAckEstimate] = useState(false);
  const [ackRisks, setAckRisks] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const submittingRef = useRef(false);
  const [decisionMessage, setDecisionMessage] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  const cat = categoryFilter.trim() || undefined;
  const summary = useApi(() => api.promotion.summary({ category: cat }), [cat]);
  const list = useApi(
    () => api.promotion.recommendations({ status: statusFilter || undefined, category: cat, limit: 50, offset: 0 }),
    [statusFilter, cat],
  );
  const drafts = useApi(() => api.promotion.draftPlans({ category: cat }), [cat]);
  const portfolios = useApi(() => api.promotion.portfolios({ category: cat, limit: 20, offset: 0 }), [cat]);
  const detail = useApi(
    () => (selectedId ? api.promotion.detail(selectedId) : Promise.resolve(null)),
    [selectedId],
  );
  const sensitivity = useApi(
    () => (selectedId ? api.promotion.sensitivity(selectedId) : Promise.resolve(null)),
    [selectedId],
  );

  const rec: PromotionRecommendationRow | null =
    detail.data && detail.data.recommendation_id === selectedId ? detail.data : null;
  const principal = identityState.principal;
  const reviewKey = rec
    ? `${rec.recommendation_id}|${rec.content_checksum}|${principal?.actor_id ?? ""}|${principal?.role ?? ""}|${categoryFilter.trim()}`
    : "";

  // Section 6: Mutable ref + monotonic generation token to defeat stale React closures
  // across rapid switches (A -> B, A -> B -> A), actor/category/checksum changes, and delayed responses.
  const contextRef = useRef<{ key: string; gen: number }>({ key: "", gen: 0 });
  if (contextRef.current.key !== reviewKey) {
    contextRef.current = { key: reviewKey, gen: contextRef.current.gen + 1 };
  }

  // R06 / Section 6: Reset review controls and in-flight UI flag whenever context changes.
  useEffect(() => {
    setReason("");
    setAckEstimate(false);
    setAckRisks(false);
    setDecisionMessage(null);
    setSubmitting(false);
    submittingRef.current = false;
  }, [reviewKey]);

  const roleAllowed = Boolean(principal && (principal.role === "pricing_manager" || principal.role === "category_director"));
  const canApproveSelected = Boolean(
    rec &&
      !detail.loading &&
      rec.status === "PENDING" &&
      roleAllowed &&
      (!rec.requires_escalation || principal?.role === "category_director") &&
      reason.trim().length >= 3 &&
      ackEstimate &&
      ackRisks &&
      !submitting,
  );
  const canRejectSelected = Boolean(
    rec && !detail.loading && rec.status === "PENDING" && roleAllowed && reason.trim().length >= 3 && ackEstimate && !submitting,
  );

  async function handleDecide(outcome: "APPROVED" | "REJECTED") {
    if (!rec || submitting || submittingRef.current || detail.loading) return;
    submittingRef.current = true;
    const submittedId = rec.recommendation_id;
    const submittedChecksum = rec.content_checksum;
    const submittedGen = contextRef.current.gen;
    const isStillCurrent = () => contextRef.current.gen === submittedGen;
    setSubmitting(true);
    setDecisionMessage(null);
    try {
      const res = await api.promotion.decide(submittedId, outcome, {
        decision: outcome,
        reason: reason.trim(),
        shown_checksum: submittedChecksum,
        acknowledged_estimate: ackEstimate,
        acknowledged_risks: ackRisks,
      });
      if (isStillCurrent()) {
        setDecisionMessage({
          kind: "ok",
          text: `Recorded ${res.status} (${res.execution_status}).`,
        });
        setReason("");
        setAckEstimate(false);
        setAckRisks(false);
        await Promise.all([summary.reload(), list.reload(), drafts.reload(), detail.reload()]);
      }
    } catch (err) {
      if (isStillCurrent()) {
        setDecisionMessage({
          kind: "err",
          text: err instanceof Error ? err.message : "Decision failed. Refresh and verify evidence.",
        });
      }
    } finally {
      if (isStillCurrent()) {
        submittingRef.current = false;
        setSubmitting(false);
      }
    }
  }

  const counts = summary.data && !summary.error ? summary.data.counts_by_status : null;

  return (
    <div className="flex flex-col gap-[20px]">
      <div className="flex flex-wrap items-center justify-between gap-[12px]">
        <div>
          <h1 className="text-[20px] font-semibold leading-[28px] text-[#171e31]">Promotions</h1>
          <p className="text-[13px] text-[#536075]">
            Estimated campaign proposals and cycle-aware portfolio plans. Physical execution is{" "}
            <strong className="font-semibold text-[#171e31]">disabled</strong>.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-[8px]">
          <select
            aria-label="Filter promotion status"
            value={statusFilter}
            onChange={(e) => setStatusFilter(e.target.value)}
            className="rounded-[8px] border border-solid border-[#d5dceb] bg-white px-[10px] py-[6px] text-[13px] text-[#171e31]"
          >
            <option value="PENDING">Pending</option>
            <option value="APPROVED">Approved</option>
            <option value="REJECTED">Rejected</option>
            <option value="SUPERSEDED">Superseded</option>
            <option value="">All statuses</option>
          </select>
          <input
            aria-label="Filter promotion category"
            value={categoryFilter}
            onChange={(e) => setCategoryFilter(e.target.value)}
            placeholder="Category filter"
            className="w-[160px] rounded-[8px] border border-solid border-[#d5dceb] bg-white px-[10px] py-[6px] text-[13px] text-[#171e31]"
          />
        </div>
      </div>

      {/* Overview summary cards (never coerce failed/unavailable data to 0) */}
      <div className="grid grid-cols-2 gap-[12px] md:grid-cols-5">
        {[
          { label: "Pending", value: counts ? String(counts.PENDING ?? 0) : "–" },
          { label: "Approved", value: counts ? String(counts.APPROVED ?? 0) : "–" },
          { label: "Rejected", value: counts ? String(counts.REJECTED ?? 0) : "–" },
          { label: "Escalations", value: summary.data && !summary.error ? String(summary.data.pending_escalations) : "–" },
          {
            label: "Active reserved",
            value:
              drafts.data && !drafts.error && drafts.data.total_reserved_budget !== null
                ? moneyOrDash(drafts.data.total_reserved_budget)
                : "–",
          },
        ].map((card) => (
          <div key={card.label} className="rounded-[12px] border border-solid border-[#e3e6ed] bg-white p-[14px]">
            <p className="text-[11px] font-semibold uppercase tracking-[0.8px] text-[#596275]">{card.label}</p>
            <p className="mt-[4px] text-[20px] font-semibold text-[#171e31]">{card.value}</p>
          </div>
        ))}
      </div>

      {(summary.error || list.error) && (
        <div role="alert" className="rounded-[10px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] px-[14px] py-[10px] text-[13px] text-[#a13447]">
          Unable to load promotion data: {list.error || summary.error}
        </div>
      )}

      {/* Main split: Queue + Detail */}
      <div className="grid grid-cols-1 gap-[16px] xl:grid-cols-12">
        <section className="xl:col-span-6 rounded-[12px] border border-solid border-[#e3e6ed] bg-white p-[16px]">
          <h2 className="mb-[12px] text-[15px] font-semibold text-[#171e31]">Campaign Recommendations</h2>
          {list.loading ? (
            <p className="text-[13px] text-[#536075]">Loading recommendations…</p>
          ) : (list.data?.items ?? []).length === 0 ? (
            <p className="text-[13px] text-[#536075]">No promotion recommendations match the current scope.</p>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-[11px]">
                <thead>
                  <tr className="border-b border-[#e3e6ed] text-[#596275]">
                    <th className="py-[8px] pr-[6px]">SKU</th>
                    <th className="py-[8px] pr-[6px]">Category</th>
                    <th className="py-[8px] pr-[6px]">Window</th>
                    <th className="py-[8px] pr-[6px]">Action</th>
                    <th className="py-[8px] pr-[6px]">Est. Delta</th>
                    <th className="py-[8px]">Status</th>
                  </tr>
                </thead>
                <tbody>
                  {(list.data?.items ?? []).map((row) => (
                    <tr
                      key={row.recommendation_id}
                      tabIndex={0}
                      aria-label={`Select promotion ${row.sku}`}
                      onClick={() => {
                        setSelectedId(row.recommendation_id);
                        setReason("");
                        setAckEstimate(false);
                        setAckRisks(false);
                        setDecisionMessage(null);
                      }}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" || e.key === " ") {
                          e.preventDefault();
                          setSelectedId(row.recommendation_id);
                          setReason("");
                          setAckEstimate(false);
                          setAckRisks(false);
                          setDecisionMessage(null);
                        }
                      }}
                      className={`cursor-pointer border-b border-[#eef1f6] transition-colors hover:bg-[#f7f9fc] focus:outline-2 focus:outline-[#293d9e] ${
                        selectedId === row.recommendation_id ? "bg-[#e9edff]/60" : ""
                      }`}
                    >
                      <td className="py-[8px] pr-[8px] font-semibold text-[#171e31]">{row.sku}</td>
                      <td className="py-[8px] pr-[8px] text-[#4c5568]">{row.category}</td>
                      <td className="py-[8px] pr-[8px] text-[#4c5568]">
                        {row.window_start} → {row.window_end}
                      </td>
                      <td className="py-[8px] pr-[8px] text-[#4c5568]">{row.action}</td>
                      <td className="py-[8px] pr-[8px] font-medium text-[#171e31]">
                        {moneyOrDash(row.delta_vs_baseline, row.currency)}
                      </td>
                      <td className="py-[8px] text-[#4c5568]">{row.status}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>

        <section className="xl:col-span-6 rounded-[12px] border border-solid border-[#e3e6ed] bg-white p-[16px]">
          <div className="mb-[12px] flex items-center justify-between gap-[8px]">
            <h2 className="text-[15px] font-semibold text-[#171e31]">Recommendation Detail</h2>
            {rec && (
              <button
                type="button"
                aria-label="Refresh recommendation detail"
                onClick={() => {
                  detail.reload();
                  sensitivity.reload();
                }}
                className="cursor-pointer rounded-[6px] border border-solid border-[#d5dceb] bg-white px-[8px] py-[3px] text-[11px] font-medium text-[#4c5568] hover:bg-[#f7f9fc]"
              >
                Refresh detail
              </button>
            )}
          </div>
          {!rec ? (
            <p className="text-[13px] text-[#536075]">Select a promotion recommendation to inspect economics and review controls.</p>
          ) : (
            <div className="flex flex-col gap-[12px] text-[13px]">
              <div className="flex flex-wrap items-center justify-between gap-[8px]">
                <span className="font-semibold text-[#171e31]">
                  {rec.sku} — {rec.campaign_ref} (rev {rec.campaign_revision})
                </span>
                <span className="rounded-full bg-[#e9edff] px-[10px] py-[2px] text-[11px] font-semibold text-[#293d9e]">
                  {rec.impact_classification}
                </span>
              </div>
              <p className="text-[#4c5568]">{rec.explanation}</p>
              <dl className="grid grid-cols-2 gap-[8px] rounded-[8px] bg-[#f7f8fa] p-[12px] text-[12px]">
                <div><dt className="text-[#596275]">Recommendation ID</dt><dd data-testid="promo-detail-id" className="font-mono text-[#171e31]">{rec.recommendation_id}</dd></div>
                <div><dt className="text-[#596275]">Status / Action</dt><dd className="font-semibold text-[#171e31]"><span data-testid="promo-detail-status">{rec.status}</span> / <span data-testid="promo-detail-action">{rec.action}</span></dd></div>
                <div><dt className="text-[#596275]">Regular / Promo</dt><dd className="font-semibold text-[#171e31]"><span data-testid="promo-regular-price">{moneyOrDash(rec.regular_price, rec.currency)}</span> / <span data-testid="promo-price">{moneyOrDash(rec.recommended_promo_price, rec.currency)}</span></dd></div>
                <div><dt className="text-[#596275]">Net / Delta</dt><dd className="font-semibold text-[#171e31]"><span data-testid="promo-net-contribution">{moneyOrDash(rec.net_contribution, rec.currency)}</span> / <span data-testid="promo-delta-contribution">{moneyOrDash(rec.delta_vs_baseline, rec.currency)}</span></dd></div>
                <div><dt className="text-[#596275]">Fixed cost / Funding</dt><dd className="font-semibold text-[#171e31]"><span data-testid="promo-fixed-cost">{moneyOrDash(rec.incremental_fixed_cost, rec.currency)}</span> / <span data-testid="promo-funding">{moneyOrDash(rec.funding_applied, rec.currency)}</span></dd></div>
                <div><dt className="text-[#596275]">Fulfilled / Stock / Break-even</dt><dd className="font-semibold text-[#171e31]"><span data-testid="promo-fulfilled-units">{rec.fulfilled_units}</span> / <span data-testid="promo-stock-units">{rec.available_stock_units}</span> / <span data-testid="promo-break-even">{rec.break_even_units ?? "–"}</span></dd></div>
                <div><dt className="text-[#596275]">Policy</dt><dd className="font-mono text-[#171e31]">{rec.policy_version}</dd></div>
                <div><dt className="text-[#596275]">Execution</dt><dd data-testid="promo-execution-status" className="font-mono text-[#a13447]">{rec.execution_status}</dd></div>
              </dl>

              {sensitivity.data && sensitivity.data.scenarios.length > 0 && (
                <div>
                  <h3 className="mb-[6px] text-[12px] font-semibold text-[#596275]">Demand Sensitivity (ESTIMATE)</h3>
                  <div className="grid grid-cols-3 gap-[8px] text-[12px]">
                    {sensitivity.data.scenarios.map((sc) => (
                      <div key={sc.scenario} data-testid={`promo-sens-${sc.scenario}`} className="rounded-[8px] border border-[#e3e6ed] p-[8px]">
                        <div className="font-semibold text-[#171e31]">{sc.scenario}</div>
                        <div className="text-[#4c5568]">Net: <span data-testid={`promo-sens-${sc.scenario}-net`}>{moneyOrDash(sc.net_contribution, rec.currency)}</span></div>
                        <div className="text-[#4c5568]">Delta: <span data-testid={`promo-sens-${sc.scenario}-delta`}>{moneyOrDash(sc.delta_vs_baseline, rec.currency)}</span></div>
                      </div>
                    ))}
                  </div>
                </div>
              )}

              {rec.status === "PENDING" && (
                <div className="flex flex-col gap-[8px] rounded-[8px] border border-[#e3e6ed] p-[12px]">
                  <textarea
                    aria-label="Promotion decision reason"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                    placeholder="Decision rationale (required, min 3 chars)"
                    rows={2}
                    className="w-full rounded-[6px] border border-[#d5dceb] p-[8px] text-[12px]"
                  />
                  <label className="flex items-center gap-[6px] text-[12px] text-[#4c5568]">
                    <input type="checkbox" checked={ackEstimate} onChange={(e) => setAckEstimate(e.target.checked)} />
                    I acknowledge impacts are ESTIMATEs (not guaranteed actuals).
                  </label>
                  <label className="flex items-center gap-[6px] text-[12px] text-[#4c5568]">
                    <input type="checkbox" checked={ackRisks} onChange={(e) => setAckRisks(e.target.checked)} />
                    I acknowledge budget exposure and escalation requirements ({rec.requires_escalation ? "director required" : "standard"}).
                  </label>
                  <div className="flex flex-wrap gap-[8px]">
                    <button
                      type="button"
                      disabled={!canApproveSelected}
                      onClick={() => handleDecide("APPROVED")}
                      className="cursor-pointer rounded-[8px] bg-[#293d9e] px-[14px] py-[6px] text-[12px] font-semibold text-white disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      Approve proposal
                    </button>
                    <button
                      type="button"
                      disabled={!canRejectSelected}
                      onClick={() => handleDecide("REJECTED")}
                      className="cursor-pointer rounded-[8px] border border-[#a13447] bg-white px-[14px] py-[6px] text-[12px] font-semibold text-[#a13447] disabled:cursor-not-allowed disabled:opacity-40"
                    >
                      Reject proposal
                    </button>
                  </div>
                </div>
              )}

              {decisionMessage && (
                <div
                  role={decisionMessage.kind === "err" ? "alert" : "status"}
                  className={`rounded-[8px] px-[12px] py-[8px] text-[12px] ${
                    decisionMessage.kind === "ok"
                      ? "bg-[#e7f5ef] text-[#18766f]"
                      : "bg-[#fdf2f4] text-[#a13447]"
                  }`}
                >
                  {decisionMessage.text}
                </div>
              )}
            </div>
          )}
        </section>
      </div>

      {/* Portfolio plans */}
      <section className="rounded-[12px] border border-solid border-[#e3e6ed] bg-white p-[16px]">
        <h2 className="mb-[12px] text-[15px] font-semibold text-[#171e31]">Cycle-Aware Portfolio Plans</h2>
        {(portfolios.data?.items ?? []).length === 0 ? (
          <p className="text-[13px] text-[#536075]">No persisted promotion portfolio plans in the current scope.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-[12px]">
              <thead>
                <tr className="border-b border-[#e3e6ed] text-[#596275]">
                  <th className="py-[8px] pr-[8px]">Category</th>
                  <th className="py-[8px] pr-[8px]">Cycle</th>
                  <th className="py-[8px] pr-[8px]">Solver</th>
                  <th className="py-[8px] pr-[8px]">Selected / Evaluated</th>
                  <th className="py-[8px] pr-[8px]">Budget Used / Limit</th>
                  <th className="py-[8px]">Total Delta</th>
                </tr>
              </thead>
              <tbody>
                {(portfolios.data?.items ?? []).map((p) => (
                  <tr key={p.plan_id} className="border-b border-[#eef1f6]">
                    <td className="py-[8px] pr-[8px] font-semibold text-[#171e31]">{p.category}</td>
                    <td className="py-[8px] pr-[8px] text-[#4c5568]">{p.cycle_id ?? "LEGACY_UNASSIGNED"}</td>
                    <td className="py-[8px] pr-[8px] text-[#4c5568]">
                      {p.solver_used} ({p.is_optimal_proven ? "optimal" : "heuristic"})
                    </td>
                    <td className="py-[8px] pr-[8px] text-[#4c5568]">{p.selected_count} / {p.evaluated_count}</td>
                    <td className="py-[8px] pr-[8px] text-[#4c5568]">
                      {moneyOrDash(p.budget_used, p.currency)} / {moneyOrDash(p.budget_limit, p.currency)}
                    </td>
                    <td className="py-[8px] font-semibold text-[#171e31]">{moneyOrDash(p.total_delta_vs_baseline, p.currency)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
