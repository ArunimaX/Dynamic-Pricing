import { useEffect, useMemo } from "react";
import { api, type Product, type RecSummary } from "../api";
import { ErrorBox, Skeleton, StatusTag } from "../components";
import { Competitor, optionLabel, pct, price } from "../format";
import { useApi } from "../useApi";
import { RecPanel } from "./RecPanel";

type Tab = "review" | "decided";

/** List on the left, the selected item on the right. Refreshes itself every 10 s. */
export function Review({ tabHint, selectedId }: { tabHint: Tab; selectedId: string | null }) {
  const list = useApi(() => api.recommendations(), [], 10_000);
  const products = useApi(() => api.products(), []);
  const all = list.data ?? [];

  const selected = all.find((r) => r.id === selectedId);
  const tab: Tab = selected ? (selected.status === "PENDING" ? "review" : "decided") : tabHint;
  const items = all.filter((r) => (tab === "review" ? r.status === "PENDING" : r.status !== "PENDING"));
  const current = selectedId ?? items[0]?.id ?? null;
  const decidedCount = all.filter((r) => r.status !== "PENDING").length;
  const productsBySku = useMemo(
    () => Object.fromEntries((products.data ?? []).map((p) => [p.sku, p])) as Record<string, Product>,
    [products.data]);

  // ↑ / ↓ (or k / j) moves through the list
  useEffect(() => {
    const on = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement).closest("textarea, input")) return;
      const step = e.key === "ArrowDown" || e.key === "j" ? 1 : e.key === "ArrowUp" || e.key === "k" ? -1 : 0;
      if (!step || !items.length) return;
      e.preventDefault();
      const i = items.findIndex((r) => r.id === current);
      const next = items[Math.min(items.length - 1, Math.max(0, i + step))];
      if (next) location.hash = `#/rec/${next.id}`;
    };
    addEventListener("keydown", on);
    return () => removeEventListener("keydown", on);
  }, [items, current]);

  function afterDecision(id: string) {
    // move on to the next item that still needs a decision
    const pending = all.filter((r) => r.status === "PENDING" && r.id !== id);
    const i = all.findIndex((r) => r.id === id);
    const next = pending.find((r) => all.indexOf(r) > i) ?? pending[0];
    list.reload(true);
    setTimeout(() => { location.hash = next ? `#/rec/${next.id}` : "#/review"; }, 900);
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
      <div
        role="note"
        style={{
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: 10,
          padding: "10px 14px",
          borderRadius: 12,
          border: "1px solid #c7d0ff",
          background: "#f2f4ff",
          fontSize: 13,
          color: "#536075",
        }}
      >
        <span>
          <strong style={{ color: "#293d9e" }}>Legacy Competitive workflow</strong> · Single-agent price-gap decisions (<code>recs.recommendation</code>) — distinct from unified multi-agent Commercial decisions.
        </span>
        <a href="#/decisions" style={{ color: "#293d9e", fontWeight: 600, textDecoration: "none" }}>
          Go to unified Decisions →
        </a>
      </div>
      <div className="split">
      <aside className="list-col">
        <div className="list-head">
          <h2>{tab === "review" ? "Needs your decision" : "Already decided"}</h2>
          {list.data && <span className="muted small num">{decidedCount} of {all.length} reviewed</span>}
        </div>
        {list.data && all.length > 0 && (
          <div className="progress" aria-label={`${decidedCount} of ${all.length} reviewed`}>
            <div style={{ width: `${(decidedCount / all.length) * 100}%` }} />
          </div>
        )}
        <nav className="seg">
          <a href="#/review" className={tab === "review" ? "active" : ""}>To review ({all.length - decidedCount})</a>
          <a href="#/decided" className={tab === "decided" ? "active" : ""}>Decided ({decidedCount})</a>
        </nav>

        {list.loading && !list.data && <Skeleton h={92} n={4} />}
        {list.error && !list.data && <ErrorBox message={list.error} onRetry={() => list.reload()} />}
        {list.data && items.length === 0 && (
          <div className="empty">
            <div className="big">{tab === "review" ? "All caught up" : "Nothing decided yet"}</div>
            {tab === "review"
              ? <>No price alerts need a decision right now.<br />New ones appear here automatically.</>
              : "Approved and rejected suggestions will show up here."}
          </div>
        )}
        <div className="cards">
          {items.map((r, i) => <ItemCard key={r.id} r={r} selected={r.id === current} delay={i * 40} />)}
        </div>
        {items.length > 1 && <div className="tiny muted">Tip: use <kbd className="kbd">↑</kbd> <kbd className="kbd">↓</kbd> to move between items</div>}
      </aside>

      <main>
        {current
          ? <RecPanel key={current} id={current} productsBySku={productsBySku} onDecided={afterDecision} />
          : list.data && <div className="empty"><div className="big">Pick an item on the left</div>Its details will appear here.</div>}
      </main>
    </div>
    </div>
  );
}

function ItemCard({ r, selected, delay }: { r: RecSummary; selected: boolean; delay: number }) {
  const title = r.scope.name || r.scope.sku || r.id.slice(0, 8);
  const hasGap = r.gap_pct !== null && r.gap_pct !== undefined;
  const hasDays = r.persistent_days !== null && r.persistent_days !== undefined;
  const rivalLabel = Competitor(r.scope.competitor_id);
  return (
    <a href={`#/rec/${r.id}`} className={`card-item ${selected ? "selected" : ""}`} style={{ animationDelay: `${delay}ms` }}
       aria-current={selected ? "true" : undefined}>
      <div className="row">
        <span className="name">{title}</span>
        {(r.status !== "PENDING" || r.is_expired) && (
          <StatusTag status={r.is_expired ? "EXPIRED" : r.status} />
        )}
      </div>
      <div className="why">
        {hasGap
          ? <>Our unit price <b>+{pct(r.gap_pct)}</b> above {rivalLabel}</>
          : <>Price gap unavailable</>}
        {hasDays ? <> · {r.persistent_days}d run</> : null}
      </div>
      <div className="sugg">
        <span className={`tag ${r.recommended_option === "HOLD" ? "soft" : "fill"}`}>{optionLabel(r.recommended_option)}</span>
        <span className="muted num">
          {r.recommended_option === "HOLD"
            ? (r.current_price != null ? price(r.current_price) : "Price unavailable")
            : r.current_price != null && r.new_price != null
              ? <>{price(r.current_price)} → {price(r.new_price)}</>
              : r.new_price != null
                ? <>→ {price(r.new_price)}</>
                : "Price unavailable"}
        </span>
        {r.depends_on_unvalidated_assumption && (
          <span className="tag estimate" title="Depends on an unvalidated assumption">Assumption</span>
        )}
        {(r.has_revision_conflict || r.has_feasible_option === false) && (
          <span className="tag done-rej" title="Blocked for approval">Blocked</span>
        )}
      </div>
    </a>
  );
}
