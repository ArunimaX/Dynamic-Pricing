import { useState } from "react";
import { api, ApiError, type Impact, type RecDetail } from "../api";
import { ErrorBox, KindChip, Loading, RangeBar, SourceBadge, Sparkline, StatusPill } from "../components";
import { COMPETITORS, gbp, pct, when } from "../format";
import { useApi } from "../useApi";

const METRICS: { key: Impact["metric"]; label: string }[] = [
  { key: "gross_margin", label: "Gross margin" },
  { key: "revenue", label: "Revenue" },
  { key: "units", label: "Units" },
];

export function Detail({ id }: { id: string }) {
  const { data, error, loading, reload } = useApi(() => api.recommendation(id), [id]);

  if (loading) return <Loading what="recommendation" />;
  if (error) return <ErrorBox message={error} onRetry={reload} />;
  if (!data) return null;
  const r = data;
  const p = r.proposal;

  return (
    <section>
      <a href="#/" className="back">← Inbox</a>
      <header className="page-head">
        <div>
          <h1>{r.scope.name} <span className="muted">vs {COMPETITORS[r.scope.competitor_id] ?? r.scope.competitor_id}</span></h1>
          <p className="muted">{r.scope.sku} · {r.scope.category}{r.scope.is_kvi && " · Known-value item"} · data as of {r.as_of_date}</p>
        </div>
        <StatusPill status={r.status} />
      </header>

      <div className="cols">
        <div className="col-main">
          <div className="card">
            <div className="card-head"><h2>Why</h2><SourceBadge source={r.narrative_source} /></div>
            <p className="narrative">{r.narrative ?? "No narrative."}</p>
            <div className="facts">
              <Fact label="Our price" value={`${gbp(p.current_price)} / ${p.our_pack}`} />
              <Fact label="Their price" value={`${gbp(p.competitor_price)} / ${p.competitor_pack}`} />
              <Fact label="Gap (per unit)" value={`+${pct(p.gap_pct)}`} accent />
              <Fact label="Persisted" value={`${p.persistent_days} days`} />
              <Fact label="Unit cost" value={gbp(p.unit_cost)} />
              <Fact label="Confidence" value={`${Math.round(Number(r.confidence) * 100)}%`} />
            </div>
            <div className="spark-wrap">
              <span className="muted small">Daily gap, last {p.gap_history_pct.length} days (line = 6% trigger)</span>
              <Sparkline values={p.gap_history_pct.map(Number)} threshold={6} />
            </div>
          </div>

          <ImpactTable r={r} />

          <div className="card">
            <h2>Guardrails checked</h2>
            <ul className="checks">
              {r.constraints_checked.map((c) => (
                <li key={c.rule_id} className={c.passed ? "pass" : "fail"}>
                  <span className="tick">{c.passed ? "✓" : "✕"}</span>
                  <code>{c.rule_id}</code> <span className="muted">{c.detail}</span>
                </li>
              ))}
            </ul>
          </div>

          <div className="card">
            <h2>Evidence</h2>
            <ul className="evidence">
              {r.evidence.map((e, i) => (
                <li key={i}><span className="ev-kind">{e.kind}</span> <code>{e.ref}</code>
                  {e.note && <div className="muted small">{e.note}</div>}</li>
              ))}
            </ul>
            <p className="muted small">Models: {r.model_versions.join(", ")} · snapshot {r.data_snapshot_id}</p>
          </div>
        </div>

        <aside className="col-side">
          <DecisionPanel r={r} onDone={reload} />
        </aside>
      </div>
    </section>
  );
}

function Fact({ label, value, accent }: { label: string; value: string; accent?: boolean }) {
  return <div className="fact"><div className="muted small">{label}</div><div className={accent ? "gap" : "strong"}>{value}</div></div>;
}

function ImpactTable({ r }: { r: RecDetail }) {
  const options = r.proposal.options;
  return (
    <div className="card">
      <div className="card-head">
        <h2>Expected impact over {r.proposal.horizon_days} days</h2>
        <KindChip kind="ESTIMATE" />
      </div>
      <p className="muted small">
        Dashed band = P10 to P90 range from {r.impacts[0]?.method ?? "simulation"}. Solid tick = P50. These are forecasts, not results.
      </p>
      {METRICS.map(({ key, label }) => {
        const rows = r.impacts.filter((i) => i.metric === key);
        const lo = Math.min(...rows.map((i) => Number(i.p10 ?? i.p50)));
        const hi = Math.max(...rows.map((i) => Number(i.p90 ?? i.p50)));
        const fmt = (v: string | null) => (key === "units" ? (v === null ? "–" : Math.round(Number(v)).toLocaleString("en-GB")) : gbp(v));
        return (
          <div key={key} className="impact-block">
            <h3>{label}</h3>
            <table className="grid compact">
              <thead><tr><th>Option</th><th className="num">P10</th><th className="num">P50</th><th className="num">P90</th><th className="bar-col">Range</th></tr></thead>
              <tbody>
                {options.map((o) => {
                  const i = rows.find((x) => x.option_name === o.name);
                  if (!i) return null;
                  const chosen = o.name === r.proposal.recommended_option;
                  return (
                    <tr key={o.name} className={chosen ? "chosen" : ""}>
                      <td>
                        <span className={`option option-${o.name.toLowerCase()}`}>{o.name}</span>{" "}
                        <span className="muted small">{gbp(o.new_price)} · {pct(o.margin_pct)} margin</span>
                        {!o.passes_guardrails && <span className="blocked">blocked</span>}
                        {chosen && <span className="rec-tag">recommended</span>}
                      </td>
                      <td className="num muted">{fmt(i.p10)}</td>
                      <td className="num strong">{fmt(i.p50)}</td>
                      <td className="num muted">{fmt(i.p90)}</td>
                      <td className="bar-col">
                        <RangeBar p10={Number(i.p10 ?? i.p50)} p50={Number(i.p50)} p90={Number(i.p90 ?? i.p50)}
                                  min={lo} max={hi} estimate={i.kind === "ESTIMATE"} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        );
      })}
    </div>
  );
}

function DecisionPanel({ r, onDone }: { r: RecDetail; onDone: () => void }) {
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<string | null>(null);
  const valid = reason.trim().length >= 3;

  if (r.decision) {
    return (
      <div className="card decision-done">
        <h2>Decision</h2>
        <StatusPill status={r.decision.outcome} />
        <p className="quote">“{r.decision.reason}”</p>
        <p className="muted small">{r.decision.actor} · {when(r.decision.decided_at)}</p>
        <a href="#/audit" className="link">See it in the audit trail →</a>
      </div>
    );
  }
  if (r.status !== "PENDING") {
    return <div className="card"><h2>Decision</h2><p className="muted">This recommendation is {r.status.toLowerCase()}.</p></div>;
  }

  const submit = async (outcome: "approve" | "reject") => {
    setBusy(outcome);
    setError(null);
    try {
      const res = await api.decide(r.id, outcome, reason.trim(), r.shown_checksum);
      setResult(`${res.status} · audit ${res.audit_hash.slice(0, 12)}…`);
      onDone();
    } catch (e) {
      setError(e instanceof ApiError && e.status === 409 ? `${e.message}` : (e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="card decision">
      <h2>Your decision</h2>
      <p className="muted small">
        Proposal: <strong>{r.proposal.recommended_option}</strong> {gbp(r.proposal.current_price)} → {gbp(r.proposal.new_price)}.
        Nothing changes in the store until a human approves.
      </p>
      <label htmlFor="reason" className="label">Reason <span className="req">(required)</span></label>
      <textarea id="reason" rows={4} value={reason} onChange={(e) => setReason(e.target.value)}
                placeholder="e.g. Gap is persistent and margin stays above floor" />
      {!valid && reason.length > 0 && <div className="hint">At least 3 characters.</div>}
      <div className="actions">
        <button className="btn btn-approve" disabled={!valid || busy !== null} onClick={() => submit("approve")}>
          {busy === "approve" ? "Approving…" : "Approve"}
        </button>
        <button className="btn btn-reject" disabled={!valid || busy !== null} onClick={() => submit("reject")}>
          {busy === "reject" ? "Rejecting…" : "Reject"}
        </button>
      </div>
      {error && <div className="state-error small" role="alert">{error}</div>}
      {result && <div className="ok small">{result}</div>}
      <p className="muted tiny">Checksum of what you are viewing: <code>{r.shown_checksum.slice(0, 16)}…</code></p>
    </div>
  );
}
