import { api, type AuditItem, type RecSummary } from "../api";
import { ErrorBox, Skeleton } from "../components";
import { ago, optionLabel, price, when } from "../format";
import { useApi, useNow } from "../useApi";

/** The audit log told as a story. Every row is linked to the one before it by a hash. */
export function History() {
  const audit = useApi(() => api.audit(), [], 10_000);
  const recs = useApi(() => api.recommendations(), []);
  const now = useNow(10_000);
  const byId = Object.fromEntries((recs.data ?? []).map((r) => [r.id, r])) as Record<string, RecSummary>;

  return (
    <main>
      <div className="history-head">
        <div>
          <h1>History</h1>
          <p className="muted" style={{ margin: "4px 0 0" }}>Every suggestion and every decision, in order. Entries can be added but never changed.</p>
        </div>
        {audit.data && (
          audit.data.chain.valid
            ? <div className="intact"><span className="ok">✓</span>Record intact · {audit.data.chain.rows} entries checked</div>
            : <div className="intact bad">✕ Record was altered at entry #{audit.data.chain.broken_at_seq}</div>
        )}
      </div>

      {audit.loading && !audit.data && <Skeleton h={56} n={6} />}
      {audit.error && !audit.data && <ErrorBox message={audit.error} onRetry={() => audit.reload()} />}
      {audit.data && audit.data.items.length === 0 && (
        <div className="empty"><div className="big">Nothing here yet</div>Run the assistant to create the first suggestions.</div>
      )}
      <ol className="timeline">
        {audit.data?.items.map((a, i) => <Event key={a.seq} a={a} rec={byId[recId(a) ?? ""]} now={now} delay={Math.min(i, 12) * 35} />)}
      </ol>
    </main>
  );
}

const recId = (a: AuditItem) => (a.subject.startsWith("recommendation:") ? a.subject.split(":")[1] : null);

function Event({ a, rec, now, delay }: { a: AuditItem; rec?: RecSummary; now: number; delay: number }) {
  const id = recId(a);
  const name = rec?.scope.name ?? String(a.payload.scope_key ?? a.subject);
  const option = optionLabel(String(a.payload.recommended_option ?? ""));
  const kind = a.action.endsWith("APPROVED")
    ? "approved"
    : a.action.endsWith("REJECTED") || a.action.includes("BLOCKED") || a.action.includes("CONFLICT")
      ? "rejected"
      : "created";
  const who = a.actor.startsWith("agent:") ? "The pricing assistant" : a.actor;
  const link = id ? <a href={`#/rec/${id}`}>{name}</a> : <b>{name}</b>;
  return (
    <li className={`ev ${kind}`} style={{ animationDelay: `${delay}ms` }}>
      <span className="dot" />
      <div className="when" title={when(a.ts)}>{ago(a.ts, now)} · {when(a.ts)}</div>
      <div className="what">
        {a.action === "RECOMMENDATION_CREATED" && <>{who} suggested <b>{option.toLowerCase()}</b> for {link}</>}
        {a.action === "RECOMMENDATION_APPROVED" && <><b>{who}</b> approved <b>{option.toLowerCase()}</b>{a.payload.new_price ? ` (${price(String(a.payload.new_price))})` : ""} for {link}</>}
        {a.action === "RECOMMENDATION_REJECTED" && <><b>{who}</b> rejected <b>{option.toLowerCase()}</b>{a.payload.new_price ? ` (${price(String(a.payload.new_price))})` : ""} for {link}</>}
        {a.action === "RECOMMENDATION_EXPIRED" && <>{link} expired ({String(a.payload.trigger ?? "business clock")})</>}
        {a.action === "RECOMMENDATION_BLOCKED_INFEASIBLE" && <>{link} blocked from approval (no permitted options)</>}
        {a.action === "REVISION_CONFLICT_DETECTED" && <>Revision conflict recorded on {link}: {String(a.payload.reason ?? "")}</>}
        {a.action === "RECOMMENDATION_INVALIDATED_STALE_EVIDENCE" && <>{link} invalidated due to stale evidence ({String(a.payload.reason_code ?? "")})</>}
        {a.action === "OBSERVATIONS_QUARANTINED" && <>{who} quarantined {String(a.payload.total ?? 0)} invalid input series</>}
      </div>
      {typeof a.payload.reason === "string" && <div className="quote">“{a.payload.reason}”</div>}
      <div className="hash mono" title={`this entry: ${a.hash}\nprevious: ${a.prev_hash}`}>#{a.seq} · fingerprint {a.hash.slice(0, 10)}</div>
    </li>
  );
}
