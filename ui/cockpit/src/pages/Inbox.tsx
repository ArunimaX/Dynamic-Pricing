import { useState } from "react";
import { api, type Status } from "../api";
import { Empty, ErrorBox, KindChip, Loading, SourceBadge, StatusPill } from "../components";
import { COMPETITORS, gbp, pct } from "../format";
import { useApi } from "../useApi";

const FILTERS: (Status | "ALL")[] = ["PENDING", "APPROVED", "REJECTED", "ALL"];

export function Inbox() {
  const [filter, setFilter] = useState<Status | "ALL">("PENDING");
  const { data, error, loading, reload } = useApi(
    () => api.recommendations(filter === "ALL" ? undefined : filter), [filter]);

  return (
    <section>
      <header className="page-head">
        <div>
          <h1>Inbox</h1>
          <p className="muted">Competitive price-gap recommendations waiting for a decision.</p>
        </div>
        <div className="tabs" role="tablist">
          {FILTERS.map((f) => (
            <button key={f} role="tab" aria-selected={f === filter}
                    className={`tab ${f === filter ? "active" : ""}`} onClick={() => setFilter(f)}>
              {f.charAt(0) + f.slice(1).toLowerCase()}
            </button>
          ))}
        </div>
      </header>

      {loading && <Loading what="recommendations" />}
      {error && <ErrorBox message={error} onRetry={reload} />}
      {!loading && !error && data?.length === 0 && (
        <Empty>
          No {filter === "ALL" ? "" : filter.toLowerCase()} recommendations.
          {filter === "PENDING" && <> Run the agent: <code>python -m agents.competitive</code></>}
        </Empty>
      )}
      {!loading && !error && data && data.length > 0 && (
        <table className="grid">
          <thead>
            <tr>
              <th>Product</th><th>Competitor</th><th className="num">Gap</th><th>Proposal</th>
              <th className="num">Margin over horizon (P50)</th><th className="num">Confidence</th><th>Status</th>
            </tr>
          </thead>
          <tbody>
            {data.map((r) => (
              <tr key={r.id} className="row-link" tabIndex={0}
                  onClick={() => (location.hash = `#/rec/${r.id}`)}
                  onKeyDown={(e) => e.key === "Enter" && (location.hash = `#/rec/${r.id}`)}>
                <td>
                  <div className="strong">{r.scope.name}</div>
                  <div className="muted small">{r.scope.sku} · {r.scope.category}
                    {r.scope.is_kvi && <span className="kvi">KVI</span>}</div>
                </td>
                <td>{COMPETITORS[r.scope.competitor_id] ?? r.scope.competitor_id}
                  <div className="muted small">{gbp(r.competitor_price)}</div></td>
                <td className="num"><span className="gap">+{pct(r.gap_pct)}</span>
                  <div className="muted small">{r.persistent_days} days</div></td>
                <td>
                  <span className={`option option-${r.recommended_option.toLowerCase()}`}>{r.recommended_option}</span>
                  <span className="muted small"> {gbp(r.current_price)} → {gbp(r.new_price)}</span>
                </td>
                <td className="num">{gbp(r.margin_p50)} <KindChip kind={r.margin_kind} />
                  <div className="muted small">P10–P90 {gbp(r.margin_p10)} – {gbp(r.margin_p90)}</div></td>
                <td className="num">{Math.round(Number(r.confidence) * 100)}%</td>
                <td><StatusPill status={r.status} /> <SourceBadge source={r.narrative_source} /></td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
