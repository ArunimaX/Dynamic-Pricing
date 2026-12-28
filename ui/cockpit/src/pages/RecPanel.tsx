import { useState } from "react";
import { api, ApiError, REASON_GUIDANCE, type Impact, type Product, type RecDetail } from "../api";
import { CountUp, ErrorBox, EstimateTag, Skeleton, StatusTag, toast, useMounted } from "../components";
import {
  Competitor, ago, competitor, count, gapStrengthWords, horizonWords, money, optionLabel, packSize, pct, price,
  ruleSentence, suggestionHeadline,
} from "../format";
import {
  deriveWritePermissions,
  FAIL_CLOSED_IDENTITY_STATE,
  type IdentityState,
} from "../lib/identityState";
import { useApi, useNow } from "../useApi";

export function RecPanel({
  id,
  productsBySku,
  onDecided,
  identityState = FAIL_CLOSED_IDENTITY_STATE,
  onIdentityInvalidated,
}: {
  id: string;
  productsBySku: Record<string, Product>;
  onDecided: (id: string) => void;
  identityState?: IdentityState;
  onIdentityInvalidated?: () => void;
}) {
  const { data: r, error, loading, reload } = useApi(() => api.recommendation(id), [id]);

  if (loading && !r) return <div className="panel"><Skeleton h={130} /><Skeleton h={160} /><Skeleton h={220} /></div>;
  if (error || !r) return <ErrorBox message={error ?? "Not found"} onRetry={() => reload()} />;

  const unit = productsBySku[r.scope.sku]?.unit;
  const expired = r.status === "EXPIRED" || !!r.is_expired;
  const isLegacy = !r.proposal.proposal_schema_version;
  return (
    <div className="panel">
      <div className="panel-head">
        <div>
          <h1>{r.scope.name || r.scope.sku || r.id.slice(0, 8)}</h1>
          <div className="muted small">
            {(r.scope.category ?? "category unavailable").replace("_", " ")} · {r.scope.sku}
            {r.scope.is_kvi && <> · <span className="tag soft" title="Shoppers remember the price of this item, so they compare it more">Price-sensitive item</span></>}
            {isLegacy && <> · <span className="tag soft" title="Created before Phase 1E schema additions">Legacy record (v1.0)</span></>}
          </div>
        </div>
        <StatusTag status={expired ? "EXPIRED" : r.status} />
      </div>

      {r.revision_conflict && (
        <div className="err" role="alert">
          <strong>Revision conflict detected.</strong> Same-day evidence or policy changed ({r.revision_conflict.conflict_reason}).
          Approval is blocked until recomputed and freshly reviewed.
        </div>
      )}

      {r.status === "PENDING" && !expired && r.approvable === false && !r.revision_conflict && (
        <div className="err" role="alert">
          <strong>Approval blocked.</strong> {r.blocked_reason || "Hard policy or freshness check failed."}
          {" "}You may still record a rejection with a reason.
        </div>
      )}

      <Suggestion r={r} />
      <WhatsHappening r={r} unit={unit} />
      <Options r={r} />
      {r.proposal.halo_sensitivity && <HaloBreakdown r={r} />}

      <section className="box">
        <div className="box-head">
          <h2>In short</h2>
          <span className="tiny muted">
            {r.proposal.template_narrative
              ? "Authoritative deterministic template from engine figures"
              : r.narrative_source === "llm"
                ? "Written by AI, numbers checked against our calculations"
                : "Written automatically from the numbers above"}
          </span>
        </div>
        <p className="summary">{r.proposal.template_narrative ?? r.narrative}</p>
        {r.proposal.template_narrative && r.narrative_source === "llm" && r.narrative && r.narrative !== r.proposal.template_narrative && (
          <p className="tiny muted" style={{ marginTop: 8 }}>
            Supplementary note (non-authoritative; deterministic template above governs): {r.narrative}
          </p>
        )}
      </section>

      <Details r={r} />
      {r.status === "PENDING" || expired
        ? <DecisionBar
            r={r}
            expired={expired}
            identityState={identityState}
            onIdentityInvalidated={onIdentityInvalidated}
            onDone={() => { reload(true); onDecided(r.id); }}
            onReload={() => reload(true)}
          />
        : <Decided r={r} />}
    </div>
  );
}

function marginOf(r: RecDetail, option: string): Impact | undefined {
  return r.impacts.find((i) => i.option_name === option && i.metric === "gross_margin");
}

function Suggestion({ r }: { r: RecDetail }) {
  const p = r.proposal;
  const score = Number(r.confidence);
  const options = Array.isArray(p.options) ? p.options : [];
  const others = options.filter((o) => o.name !== p.recommended_option);
  const because = p.recommended_option === "HOLD"
    ? others.some((o) => o.passes_guardrails)
      ? "Cutting the price is expected to earn less profit than keeping it under the conditional model."
      : "A lower price would break one of our hard pricing rules."
    : `${p.recommended_option === "MATCH" ? "Matching" : "Going below"} ${competitor(r.scope.competitor_id)} has the highest conditional model gross margin among permitted options.`;
  return (
    <section className="box suggestion">
      <div>
        <div className="label">Our suggestion</div>
        <div className="headline">{suggestionHeadline(p.recommended_option, p.current_price, p.new_price)}</div>
        <div className="because">{because}</div>
        {p.depends_on_unvalidated_assumption && (
          <div style={{ marginTop: 8 }}>
            <span className="tag estimate"
                  title="Switching the assumed KVI basket halo margin to £0 changes the recommended option">
              Depends on an unvalidated assumption
            </span>
          </div>
        )}
      </div>
      <div className="sure" title={`Gap strength score ${Math.round(score * 100)}%: heuristic from gap size and persistence (NOT probability of profit)`}>
        <div className="tiny" style={{ opacity: .7 }}>Gap strength</div>
        <div className="meter">{[0.6, 0.7, 0.8, 0.9, 0.95].map((t) => <i key={t} className={score >= t ? "on" : ""} />)}</div>
        <div className="strong">{gapStrengthWords(score)}</div>
        <div className="tiny" style={{ opacity: .7 }}>Not probability of profit</div>
      </div>
    </section>
  );
}

function WhatsHappening({ r, unit }: { r: RecDetail; unit?: string }) {
  const p = r.proposal;
  // Read threshold and dated history from typed fields ONLY — never parse prose.
  const threshold = p.gap_threshold_pct !== undefined ? Number(p.gap_threshold_pct) : NaN;
  const typedHistory = Array.isArray(p.gap_history) ? p.gap_history : null;
  const legacyHistory = Array.isArray(p.gap_history_pct) ? p.gap_history_pct : [];
  const barItems = typedHistory
    ? typedHistory.map((pt) => ({
        label: pt.date,
        gap: pt.gap_pct !== null ? Number(pt.gap_pct) : null,
        atOrAbove: pt.at_or_above_threshold === true,
        status: pt.status,
      }))
    : legacyHistory.map((g, i) => ({
        label: `Day ${i + 1}`,
        gap: g !== null ? Number(g) : null,
        atOrAbove: Number.isFinite(threshold) && g !== null ? Number(g) >= threshold : false,
        status: g !== null ? "OK" : "MISSING",
      }));
  const numericGaps = barItems.map((b) => b.gap).filter((g): g is number => g !== null && Number.isFinite(g));
  const top = Math.max(...numericGaps, Number.isFinite(threshold) ? threshold : 0, 1);
  const samePack = p.our_pack != null && p.competitor_pack != null && Number(p.our_pack) === Number(p.competitor_pack);
  const rivalDiscount = p.competitor_discount_pct !== undefined ? Number(p.competitor_discount_pct) : null;
  const directionTooltip = rivalDiscount !== null
    ? `Our unit price is ${pct(p.gap_pct)} above ${competitor(r.scope.competitor_id)}; rival is ${pct(rivalDiscount)} below our unit price.`
    : `Measure: 100 × (our unit price − rival unit price) / rival unit price.`;
  return (
    <section className="box">
      <div className="box-head"><h2>What's happening</h2></div>
      <div className="compare">
        <div className="price-tile">
          <div className="muted small">Our price</div>
          <div className="big num">{price(p.current_price)}</div>
          <div className="muted small">{p.our_pack != null ? `for ${packSize(p.our_pack, unit)}` : "Pack size unavailable"}</div>
        </div>
        <div className="vs" title={directionTooltip}>
          <div className="gap num">{p.gap_pct != null && Number(p.gap_pct) > 0 ? "+" : ""}{pct(p.gap_pct)}</div>
          <div className="tiny muted">
            {p.gap_pct != null ? <>our unit price above<br />{competitor(r.scope.competitor_id)}</> : "Price gap unavailable"}
            {rivalDiscount !== null && <><br />(rival {pct(rivalDiscount)} below us)</>}
            {p.our_pack != null && p.competitor_pack != null && !samePack && <><br />unit-normalised</>}
          </div>
        </div>
        <div className="price-tile them">
          <div className="muted small">{Competitor(r.scope.competitor_id)}</div>
          <div className="big num">{price(p.competitor_price)}</div>
          <div className="muted small">{p.competitor_pack != null ? `for ${packSize(p.competitor_pack, unit)}` : "Pack size unavailable"}</div>
        </div>
      </div>

      <div style={{ marginTop: 18 }} className="small">
        {p.persistent_days != null ? (
          <>
            Our unit price has met or exceeded{" "}
            {Number.isFinite(threshold) ? `${threshold}%` : "the policy threshold (legacy record)"}{" "}
            above {competitor(r.scope.competitor_id)} for{" "}
            <b>{p.persistent_days} consecutive days</b>
            {p.days_at_or_above_threshold !== undefined && (
              <> ({p.days_at_or_above_threshold} of {barItems.length} days in window)</>
            )}.
          </>
        ) : (
          <span className="muted">Persistence duration and daily gap history are unavailable for this record.</span>
        )}
      </div>
      {barItems.length > 0 && (
        <>
          <div className="days" role="img" aria-label="Our unit price premium above rival by calendar date">
            {barItems.map((b, i) => {
              const isMissing = b.gap === null;
              const height = isMissing ? 6 : Math.max(2, (Math.max(b.gap ?? 0, 0) / top) * 100);
              const title = isMissing
                ? `${b.label}: missing observation (${b.status})`
                : `${b.label}: our unit price ${pct(b.gap!)} above rival`;
              return (
                <div key={b.label} className={`d ${b.atOrAbove ? "over" : ""} ${isMissing ? "missing" : ""}`}
                     style={{ height: `${height}%`, animationDelay: `${i * 30}ms`, opacity: isMissing ? 0.25 : 1 }}
                     title={title} />
              );
            })}
            {Number.isFinite(threshold) && (
              <div className="line" style={{ bottom: `${(threshold / top) * 100}%` }}><span>{threshold}% threshold</span></div>
            )}
          </div>
          <div className="days-axis">
            <span>{barItems[0]?.label ?? ""}</span>
            <span>{barItems[barItems.length - 1]?.label ?? "Today"}</span>
          </div>
        </>
      )}
    </section>
  );
}

function HaloBreakdown({ r }: { r: RecDetail }) {
  const h = r.proposal.halo_sensitivity;
  if (!h) return null;
  return (
    <section className="box">
      <div className="box-head">
        <h2>Basket halo sensitivity</h2>
        <EstimateTag />
      </div>
      <div className="small" style={{ display: "grid", gap: 6 }}>
        <div>Selected option (<b>{optionLabel(h.selected_option)}</b>) conditional P50 total: <b>{money(h.selected_total_gross_margin_p50)}</b></div>
        <div className="muted">
          Breakdown: SKU gross profit <b>{money(h.selected_sku_gross_profit_p50)}</b> + assumed extra basket halo contribution <b>{money(h.selected_basket_halo_contribution_p50)}</b>
          {" "}(assumption: {price(h.halo_margin_per_extra_unit_gbp)}/extra unit)
        </div>
        <div>
          Zero-halo comparison: winner would be <b>{optionLabel(h.zero_halo_option)}</b> ({money(h.zero_halo_selected_gross_margin_p50)})
          {h.depends_on_halo && <> · <b>Recommendation flips without basket halo</b></>}
        </div>
      </div>
    </section>
  );
}

function Options({ r }: { r: RecDetail }) {
  const ready = useMounted();
  const p = r.proposal;
  const safeOptions = Array.isArray(p.options) ? p.options : [];
  const safeChecks = Array.isArray(r.constraints_checked) ? r.constraints_checked : [];
  const rows = safeOptions.map((o) => ({ o, m: marginOf(r, o.name)! })).filter((x) => x.m);
  const max = Math.max(...rows.map((x) => Number(x.m.p90 ?? x.m.p50)), 1);
  const w = (v: string | null, fallback: string) => `${(Number(v ?? fallback) / max) * 100}%`;
  return (
    <section className="box">
      <div className="box-head">
        <h2>
          {p.horizon_days != null
            ? `Conditional model scenarios over the next ${horizonWords(p.horizon_days)}`
            : "Conditional model scenarios"}
        </h2>
        <EstimateTag />
      </div>
      {rows.length === 0 ? (
        <p className="muted small">No scenario options or margin projections are available for this record.</p>
      ) : (
        <div className={`opts ${ready ? "ready" : ""}`}>
          {rows.map(({ o, m }, i) => {
            const chosen = o.name === p.recommended_option;
            const failed = safeChecks.filter((c) => typeof c?.rule_id === "string" && c.rule_id.startsWith(`${o.name}:`) && !c.passed);
          return (
            <div key={o.name} className={`opt ${chosen ? "chosen" : ""} ${o.passes_guardrails ? "" : "blocked"}`}
                 style={{ animationDelay: `${i * 80}ms` }}>
              <div>
                <div className="o-name">{optionLabel(o.name)} {chosen && <span className="tag fill">Suggested</span>}</div>
                <div className="o-sub num">Price {price(o.new_price)}</div>
                {o.sku_gross_profit_p50 != null && (
                  <div className="tiny muted num">
                    SKU profit {money(o.sku_gross_profit_p50)}
                    {o.halo_contribution_p50 && Number(o.halo_contribution_p50) !== 0
                      ? ` + halo ${money(o.halo_contribution_p50)}`
                      : ""}
                  </div>
                )}
                {failed.map((c) => <div key={c.rule_id} className="blocked-why">Not allowed: {ruleSentence(c.rule_id, c.detail, false)}</div>)}
              </div>
              <div className="track" title={`P50 scenario ${money(m.p50)}; P10–P90 conditional model scenarios ${money(m.p10)} to ${money(m.p90)}`}>
                <div className="bar" style={{ width: ready ? w(m.p50, m.p50) : 0, transitionDelay: `${i * 120}ms` }} />
                {m.p10 !== m.p90 && (
                  <div className="range" style={{ left: w(m.p10, m.p50), width: `calc(${w(m.p90, m.p50)} - ${w(m.p10, m.p50)})` }} />
                )}
              </div>
              <div className="o-val">
                <div className="v num">{ready ? <CountUp value={Number(m.p50)} format={money} /> : money(0)}</div>
                <div className="r num">{m.p10 === m.p90 ? "baseline scenario" : `${money(m.p10)} – ${money(m.p90)}`}</div>
              </div>
            </div>
          );
          })}
        </div>
      )}
      <div className="explain">
        <span className="legend"><i className="l-bar" /> P50 conditional scenario</span>
        <span className="legend"><i className="l-range" /> P10–P90 conditional model scenarios</span>
        <span>Deterministic seeded Monte Carlo simulations — estimates, not measured results or probabilities of profit.</span>
      </div>
    </section>
  );
}

function Details({ r }: { r: RecDetail }) {
  const p = r.proposal;
  const safeOptions = Array.isArray(p.options) ? p.options : [];
  const safeChecks = Array.isArray(r.constraints_checked) ? r.constraints_checked : [];
  const safeEvidence = Array.isArray(r.evidence) ? r.evidence : [];
  const safeModels = Array.isArray(r.model_versions) ? r.model_versions : [];
  const chosenRules = safeChecks.filter((c) => typeof c?.rule_id === "string" && c.rule_id.startsWith(`${p.recommended_option}:`));
  const metric = (o: string, m: Impact["metric"]) => r.impacts.find((i) => i.option_name === o && i.metric === m);
  return (
    <>
      <details className="more">
        <summary>Pricing rules this suggestion follows</summary>
        <div>
          <ul className="rules">
            {!Array.isArray(r.constraints_checked) && (
              <li className="muted small">Constraint checks are missing or malformed on this record.</li>
            )}
            {chosenRules.map((c) => (
              <li key={c.rule_id}><span className="ok">{c.passed ? "✓" : "✕"}</span>{ruleSentence(c.rule_id, c.detail, c.passed)}</li>
            ))}
            <li><span className="ok">✓</span>Decision recorded. Automatic price execution is disabled.</li>
          </ul>
        </div>
      </details>
      <details className="more">
        <summary>All conditional model scenarios (P10 / P50 / P90)</summary>
        <div>
          {safeOptions.length === 0 ? (
            <p className="muted small">No scenario options are available for this record.</p>
          ) : (
            <table className="t">
              <thead><tr><th>Option</th><th className="r">Units sold</th><th className="r">Sales</th><th className="r">Gross margin</th></tr></thead>
              <tbody>
                {safeOptions.map((o) => {
                  const u = metric(o.name, "units"), s = metric(o.name, "revenue"), g = metric(o.name, "gross_margin");
                  const span = (i: Impact | undefined, f: (v: string) => string) =>
                    i ? `${f(i.p10 ?? i.p50)} / ${f(i.p50)} / ${f(i.p90 ?? i.p50)}` : "–";
                  return (
                    <tr key={o.name}>
                      <td>{optionLabel(o.name)} <span className="muted">({price(o.new_price)}, {pct(o.margin_pct)} margin)</span></td>
                      <td className="r">{span(u, count)}</td><td className="r">{span(s, money)}</td><td className="r">{span(g, money)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
          <p className="tiny muted">P10 / P50 / P90 = conditional model scenarios from seeded simulation. Our cost per item: {price(p.unit_cost)}.</p>
        </div>
      </details>
      <details className="more">
        <summary>Where the numbers come from</summary>
        <div>
          <ul className="evidence">
            {!Array.isArray(r.evidence) && (
              <li className="muted small">Evidence list is missing or malformed on this record.</li>
            )}
            {safeEvidence.map((e, i) => <li key={i}><code>{e.ref}</code>{e.note && <span className="muted small"> · {e.note}</span>}</li>)}
          </ul>
          <p className="tiny muted">
            Calculated by {safeModels.length > 0 ? safeModels.join(", ") : "unavailable (malformed or missing model_versions)"} · data snapshot {r.data_snapshot_id}
            {p.seed !== undefined ? ` · seed ${p.seed}` : ""}
            {p.policy_sha256 ? ` · policy sha256 ${p.policy_sha256.slice(0, 12)}` : ""}
          </p>
        </div>
      </details>
    </>
  );
}

const APPROVE_REASONS = ["Gap has lasted too long", "Protects our price image", "Profit still healthy"];
const REJECT_REASONS = ["Their promotion will end soon", "Protect our profit", "Need more data first"];

function DecisionBar({
  r,
  expired = false,
  identityState = FAIL_CLOSED_IDENTITY_STATE,
  onIdentityInvalidated,
  onDone,
  onReload,
}: {
  r: RecDetail;
  expired?: boolean;
  identityState?: IdentityState;
  onIdentityInvalidated?: () => void;
  onDone: () => void;
  onReload: () => void;
}) {
  const [reason, setReason] = useState("");
  const [ackRisk, setAckRisk] = useState(false);
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const valid = reason.trim().length >= 3;
  const needsRiskAck = !!r.proposal.depends_on_unvalidated_assumption;
  const perms = deriveWritePermissions(identityState, {
    category: r.scope.category,
    status: r.status,
    expired,
    approvable: r.approvable !== false,
    requiresRiskAck: needsRiskAck,
    riskAcknowledged: ackRisk,
    reasonValid: valid,
    busy: !!busy,
  });
  const isIdentityBlocked =
    perms.identityStatus === "loading" ||
    perms.identityStatus === "error" ||
    perms.identityStatus === "insufficient_scope";
  const canApprove = perms.canApprove;
  const canReject = perms.canReject;

  async function submit(outcome: "approve" | "reject") {
    const allowed = outcome === "approve" ? perms.canApprove : perms.canReject;
    if (expired || !allowed) {
      if (isIdentityBlocked && perms.userMessage) setError(perms.userMessage);
      return;
    }
    setBusy(outcome);
    setError(null);
    try {
      const res = await api.decide(r.id, outcome, reason.trim(), r.shown_checksum, outcome === "approve" ? ackRisk : false);
      toast(`${outcome === "approve" ? "Approved" : "Rejected"} · ${res.message || "Decision recorded. No store price changed."}`);
      onDone();
    } catch (e) {
      let msg = e instanceof ApiError ? e.message : (e as Error).message;
      if (e instanceof ApiError) {
        const guidance = e.reasonCodes.map((c) => REASON_GUIDANCE[c]).find(Boolean);
        if (guidance) msg = `${guidance} (${e.message})`;
        else if (e.requiresRegeneration) msg = `${msg} — regenerate before approving.`;
      }
      setError(msg);
      setBusy(null);
      if (e instanceof ApiError && (e.status === 401 || e.status === 403)) {
        onIdentityInvalidated?.();
      } else if (e instanceof ApiError && (e.status === 409 || e.status === 422)) {
        toast(`Decision not saved (${e.status}): ${msg} — refreshed record.`);
        setAckRisk(false);
        onReload();
      }
    }
  }

  return (
    <section className="decide" aria-label="Your decision">
      {expired && (
        <div className="err" role="status" style={{ marginBottom: 10 }}>
          Expired — this recommendation can no longer be approved or rejected.
        </div>
      )}
      {!expired && isIdentityBlocked && perms.userMessage && (
        <div className="err" role={perms.identityStatus === "error" ? "alert" : "status"} style={{ marginBottom: 10 }}>
          {perms.userMessage}
        </div>
      )}
      {!expired && !isIdentityBlocked && needsRiskAck && r.approvable !== false && (
        <label className="small" style={{ display: "flex", gap: 8, alignItems: "center", marginBottom: 10 }}>
          <input type="checkbox" checked={ackRisk} onChange={(e) => setAckRisk(e.target.checked)} disabled={!perms.canAckRisk} />
          I acknowledge this approval depends on unvalidated policy assumptions (KVI basket halo).
        </label>
      )}
      <div className="decide-row">
        <label className="sr" htmlFor="reason">Reason (required)</label>
        <textarea id="reason" rows={1} value={reason} disabled={!perms.canEditReason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="Why? (required reason)" />
        <button className="btn primary" disabled={!canApprove} onClick={() => submit("approve")}>
          {busy === "approve" ? "Saving…" : "Approve"}
        </button>
        <button className="btn ghost" disabled={!canReject} onClick={() => submit("reject")}>
          {busy === "reject" ? "Saving…" : "Reject"}
        </button>
      </div>
      <div className="chips">
        {[...APPROVE_REASONS, ...REJECT_REASONS].map((t) => (
          <button key={t} className="chip" type="button" disabled={!perms.canEditReason} onClick={() => setReason(t)}>{t}</button>
        ))}
      </div>
      {error && <div className="err" role="alert">{error}</div>}
      <div className="hint">
        <span>{expired
          ? "Expired suggestions are kept for the audit trail only."
          : "Decision recorded. No store price changed. Automatic execution is disabled."}</span>
        {!expired && !isIdentityBlocked && !valid && <span>Write or pick a reason to enable the buttons</span>}
      </div>
    </section>
  );
}

function Decided({ r }: { r: RecDetail }) {
  const now = useNow(15_000);
  if (!r.decision) return null;
  const ok = r.decision.outcome === "APPROVED";
  return (
    <section className="box decided">
      <div className={`mark ${ok ? "ok" : "no"}`}>{ok ? "✓" : "✕"}</div>
      <div>
        <div className="strong">{ok ? "Approved" : "Rejected"} by {r.decision.actor} · <span className="muted" title={r.decision.decided_at}>{ago(r.decision.decided_at, now)}</span></div>
        <p className="quote">“{r.decision.reason}”</p>
        <div className="tiny muted">Decision recorded. No store price changed.</div>
        <a href="#/history" className="small">See it in the history →</a>
      </div>
    </section>
  );
}
