import { useState } from "react";
import { api, ApiError, type Impact, type Product, type RecDetail } from "../api";
import { CountUp, ErrorBox, EstimateTag, Skeleton, StatusTag, toast, useMounted } from "../components";
import {
  Competitor, ago, competitor, count, horizonWords, money, optionLabel, packSize, pct, price,
  ruleSentence, suggestionHeadline, sureWords,
} from "../format";
import { useApi, useNow } from "../useApi";

export function RecPanel({ id, productsBySku, onDecided }: {
  id: string; productsBySku: Record<string, Product>; onDecided: (id: string) => void;
}) {
  const { data: r, error, loading, reload } = useApi(() => api.recommendation(id), [id]);

  if (loading && !r) return <div className="panel"><Skeleton h={130} /><Skeleton h={160} /><Skeleton h={220} /></div>;
  if (error || !r) return <ErrorBox message={error ?? "Not found"} onRetry={() => reload()} />;

  const unit = productsBySku[r.scope.sku]?.unit;
  const expired = r.status === "EXPIRED" || !!r.is_expired;
  return (
    <div className="panel">
      <div className="panel-head">
        <div>
          <h1>{r.scope.name}</h1>
          <div className="muted small">
            {r.scope.category.replace("_", " ")} · {r.scope.sku}
            {r.scope.is_kvi && <> · <span className="tag soft" title="Shoppers remember the price of this item, so they compare it more">Price-sensitive item</span></>}
          </div>
        </div>
        <StatusTag status={expired ? "EXPIRED" : r.status} />
      </div>

      <Suggestion r={r} />
      <WhatsHappening r={r} unit={unit} />
      <Options r={r} />

      <section className="box">
        <div className="box-head"><h2>In short</h2>
          <span className="tiny muted">{r.narrative_source === "llm"
            ? "Written by AI, every number checked against our calculations"
            : "Written automatically from the numbers above"}</span>
        </div>
        <p className="summary">{r.narrative}</p>
      </section>

      <Details r={r} />
      {r.status === "PENDING" || expired
        ? <DecisionBar r={r} expired={expired} onDone={() => { reload(true); onDecided(r.id); }}
                       onReload={() => reload(true)} />
        : <Decided r={r} />}
    </div>
  );
}

function marginOf(r: RecDetail, option: string): Impact | undefined {
  return r.impacts.find((i) => i.option_name === option && i.metric === "gross_margin");
}

function Suggestion({ r }: { r: RecDetail }) {
  const p = r.proposal;
  const conf = Number(r.confidence);
  const others = p.options.filter((o) => o.name !== p.recommended_option);
  const because = p.recommended_option === "HOLD"
    ? others.some((o) => o.passes_guardrails)
      ? "Cutting the price is expected to earn less profit than keeping it."
      : "A lower price would break one of our pricing rules."
    : `${p.recommended_option === "MATCH" ? "Matching" : "Going below"} ${competitor(r.scope.competitor_id)} is expected to earn more profit than keeping our price.`;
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
      <div className="sure" title={`Confidence score ${Math.round(conf * 100)}%: based on how big the gap is and how long it has lasted`}>
        <div className="tiny" style={{ opacity: .7 }}>How sure are we?</div>
        <div className="meter">{[0.6, 0.7, 0.8, 0.9, 0.95].map((t) => <i key={t} className={conf >= t ? "on" : ""} />)}</div>
        <div className="strong">{sureWords(conf)}</div>
      </div>
    </section>
  );
}

function WhatsHappening({ r, unit }: { r: RecDetail; unit?: string }) {
  const p = r.proposal;
  const gaps = p.gap_history_pct.map(Number);
  const note = r.evidence.find((e) => e.note?.includes("gap >="))?.note ?? "";
  const threshold = Number(note.match(/gap >= ([\d.]+)%/)?.[1] ?? NaN);
  const top = Math.max(...gaps, Number.isFinite(threshold) ? threshold : 0, 1);
  const samePack = Number(p.our_pack) === Number(p.competitor_pack);
  return (
    <section className="box">
      <div className="box-head"><h2>What's happening</h2></div>
      <div className="compare">
        <div className="price-tile">
          <div className="muted small">Our price</div>
          <div className="big num">{price(p.current_price)}</div>
          <div className="muted small">for {packSize(p.our_pack, unit)}</div>
        </div>
        <div className="vs">
          <div className="gap num">{pct(p.gap_pct)}</div>
          <div className="tiny muted">{samePack ? "cheaper at" : "cheaper, comparing the"}<br />{samePack ? competitor(r.scope.competitor_id) : "same amount"}</div>
        </div>
        <div className="price-tile them">
          <div className="muted small">{Competitor(r.scope.competitor_id)}</div>
          <div className="big num">{price(p.competitor_price)}</div>
          <div className="muted small">for {packSize(p.competitor_pack, unit)}</div>
        </div>
      </div>

      <div style={{ marginTop: 18 }} className="small">
        They have been cheaper by more than {Number.isFinite(threshold) ? `${threshold}%` : "our limit"} for{" "}
        <b>{p.persistent_days} days in a row</b>, so this is not a one-day promotion.
      </div>
      <div className="days" role="img" aria-label="How much cheaper they were each day">
        {gaps.map((g, i) => (
          <div key={i} className={`d ${Number.isFinite(threshold) && g >= threshold ? "over" : ""}`}
               style={{ height: `${Math.max(2, (Math.max(g, 0) / top) * 100)}%`, animationDelay: `${i * 30}ms` }}
               title={`Day ${i + 1}: ${pct(g)} cheaper`} />
        ))}
        {Number.isFinite(threshold) && (
          <div className="line" style={{ bottom: `${(threshold / top) * 100}%` }}><span>{threshold}% limit</span></div>
        )}
      </div>
      <div className="days-axis"><span>{gaps.length} days ago</span><span>Today</span></div>
    </section>
  );
}

function Options({ r }: { r: RecDetail }) {
  const ready = useMounted();
  const p = r.proposal;
  const rows = p.options.map((o) => ({ o, m: marginOf(r, o.name)! })).filter((x) => x.m);
  const max = Math.max(...rows.map((x) => Number(x.m.p90 ?? x.m.p50)), 1);
  const w = (v: string | null, fallback: string) => `${(Number(v ?? fallback) / max) * 100}%`;
  return (
    <section className="box">
      <div className="box-head">
        <h2>Expected profit over the next {horizonWords(p.horizon_days)}</h2>
        <EstimateTag />
      </div>
      <div className={`opts ${ready ? "ready" : ""}`}>
        {rows.map(({ o, m }, i) => {
          const chosen = o.name === p.recommended_option;
          const failed = r.constraints_checked.filter((c) => c.rule_id.startsWith(`${o.name}:`) && !c.passed);
          return (
            <div key={o.name} className={`opt ${chosen ? "chosen" : ""} ${o.passes_guardrails ? "" : "blocked"}`}
                 style={{ animationDelay: `${i * 80}ms` }}>
              <div>
                <div className="o-name">{optionLabel(o.name)} {chosen && <span className="tag fill">Suggested</span>}</div>
                <div className="o-sub num">Price {price(o.new_price)}</div>
                {failed.map((c) => <div key={c.rule_id} className="blocked-why">Not allowed: {ruleSentence(c.rule_id, c.detail, false)}</div>)}
              </div>
              <div className="track" title={`Likely ${money(m.p50)}; 8 in 10 outcomes between ${money(m.p10)} and ${money(m.p90)}`}>
                <div className="bar" style={{ width: ready ? w(m.p50, m.p50) : 0, transitionDelay: `${i * 120}ms` }} />
                {m.p10 !== m.p90 && (
                  <div className="range" style={{ left: w(m.p10, m.p50), width: `calc(${w(m.p90, m.p50)} - ${w(m.p10, m.p50)})` }} />
                )}
              </div>
              <div className="o-val">
                <div className="v num">{ready ? <CountUp value={Number(m.p50)} format={money} /> : money(0)}</div>
                <div className="r num">{m.p10 === m.p90 ? "if sales stay as now" : `${money(m.p10)} – ${money(m.p90)}`}</div>
              </div>
            </div>
          );
        })}
      </div>
      <div className="explain">
        <span className="legend"><i className="l-bar" /> most likely profit</span>
        <span className="legend"><i className="l-range" /> where 8 in 10 outcomes land</span>
        <span>We simulated 1,000 ways shoppers might react to each price. These are forecasts, not results.</span>
      </div>
    </section>
  );
}

function Details({ r }: { r: RecDetail }) {
  const p = r.proposal;
  const chosenRules = r.constraints_checked.filter((c) => c.rule_id.startsWith(`${p.recommended_option}:`));
  const metric = (o: string, m: Impact["metric"]) => r.impacts.find((i) => i.option_name === o && i.metric === m);
  return (
    <>
      <details className="more">
        <summary>Pricing rules this suggestion follows</summary>
        <div>
          <ul className="rules">
            {chosenRules.map((c) => (
              <li key={c.rule_id}><span className="ok">✓</span>{ruleSentence(c.rule_id, c.detail, c.passed)}</li>
            ))}
            <li><span className="ok">✓</span>Nothing changes in store until a person approves it</li>
          </ul>
        </div>
      </details>
      <details className="more">
        <summary>All the numbers (low / likely / high)</summary>
        <div>
          <table className="t">
            <thead><tr><th>Option</th><th className="r">Units sold</th><th className="r">Sales</th><th className="r">Profit</th></tr></thead>
            <tbody>
              {p.options.map((o) => {
                const u = metric(o.name, "units"), s = metric(o.name, "revenue"), g = metric(o.name, "gross_margin");
                const span = (i: Impact | undefined, f: (v: string) => string) =>
                  i ? `${f(i.p10 ?? i.p50)} / ${f(i.p50)} / ${f(i.p90 ?? i.p50)}` : "–";
                return (
                  <tr key={o.name}>
                    <td>{optionLabel(o.name)} <span className="muted">({price(o.new_price)}, {pct(o.margin_pct)} profit per sale)</span></td>
                    <td className="r">{span(u, count)}</td><td className="r">{span(s, money)}</td><td className="r">{span(g, money)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
          <p className="tiny muted">Low / likely / high = 10th, 50th and 90th percentile of the simulation. Our cost per item: {price(p.unit_cost)}.</p>
        </div>
      </details>
      <details className="more">
        <summary>Where the numbers come from</summary>
        <div>
          <ul className="evidence">
            {r.evidence.map((e, i) => <li key={i}><code>{e.ref}</code>{e.note && <span className="muted small"> · {e.note}</span>}</li>)}
          </ul>
          <p className="tiny muted">Calculated by {r.model_versions.join(", ")} · data snapshot {r.data_snapshot_id}</p>
        </div>
      </details>
    </>
  );
}

const APPROVE_REASONS = ["Gap has lasted too long", "Protects our price image", "Profit still healthy"];
const REJECT_REASONS = ["Their promotion will end soon", "Protect our profit", "Need more data first"];

function DecisionBar({ r, expired = false, onDone, onReload }: {
  r: RecDetail; expired?: boolean; onDone: () => void; onReload: () => void;
}) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const valid = reason.trim().length >= 3;

  async function submit(outcome: "approve" | "reject") {
    if (expired) return;
    setBusy(outcome);
    setError(null);
    try {
      await api.decide(r.id, outcome, reason.trim(), r.shown_checksum);
      toast(`${outcome === "approve" ? "Approved" : "Rejected"} · ${r.scope.name} · saved to history`);
      onDone();
    } catch (e) {
      setError(e instanceof ApiError && e.status === 409 ? `${e.message}` : (e as Error).message);
      setBusy(null);
      if (e instanceof ApiError && e.status === 409) onReload();
    }
  }

  return (
    <section className="decide" aria-label="Your decision">
      {expired && (
        <div className="err" role="status" style={{ marginBottom: 10 }}>
          Expired — this recommendation can no longer be approved or rejected.
        </div>
      )}
      <div className="decide-row">
        <label className="sr" htmlFor="reason">Reason (required)</label>
        <textarea id="reason" rows={1} value={reason} disabled={expired}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="Why? (required, so the team can see your thinking later)" />
        <button className="btn primary" disabled={expired || !valid || !!busy} onClick={() => submit("approve")}>
          {busy === "approve" ? "Saving…" : "Approve"}
        </button>
        <button className="btn ghost" disabled={expired || !valid || !!busy} onClick={() => submit("reject")}>
          {busy === "reject" ? "Saving…" : "Reject"}
        </button>
      </div>
      <div className="chips">
        {[...APPROVE_REASONS, ...REJECT_REASONS].map((t) => (
          <button key={t} className="chip" type="button" disabled={expired} onClick={() => setReason(t)}>{t}</button>
        ))}
      </div>
      {error && <div className="err" role="alert">{error}</div>}
      <div className="hint">
        <span>{expired
          ? "Expired suggestions are kept for the audit trail only."
          : "Approving records the decision; nothing changes in store automatically."}</span>
        {!expired && !valid && <span>Write or pick a reason to enable the buttons</span>}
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
        <a href="#/history" className="small">See it in the history →</a>
      </div>
    </section>
  );
}
