import { api } from "../api";
import { Empty, ErrorBox, Loading } from "../components";
import { shortHash, when } from "../format";
import { useApi } from "../useApi";

export function Audit() {
  const { data, error, loading, reload } = useApi(() => api.audit(), []);

  return (
    <section>
      <header className="page-head">
        <div>
          <h1>Audit trail</h1>
          <p className="muted">Append-only. Each row stores the hash of the row before it, so any edit breaks the chain.</p>
        </div>
        {data && (
          <div className={`chain ${data.chain.valid ? "chain-ok" : "chain-bad"}`}>
            {data.chain.valid ? `✓ Chain valid · ${data.chain.rows} rows`
                              : `✕ Chain broken at row ${data.chain.broken_at_seq}`}
          </div>
        )}
      </header>

      {loading && <Loading what="audit trail" />}
      {error && <ErrorBox message={error} onRetry={reload} />}
      {!loading && !error && data?.items.length === 0 && <Empty>No audit entries yet.</Empty>}
      {!loading && !error && data && data.items.length > 0 && (
        <table className="grid">
          <thead><tr><th className="num">#</th><th>When</th><th>Actor</th><th>Action</th><th>Subject / details</th><th>Hash</th></tr></thead>
          <tbody>
            {data.items.map((a) => {
              const recId = a.subject.startsWith("recommendation:") ? a.subject.split(":")[1] : null;
              const reason = typeof a.payload.reason === "string" ? a.payload.reason : null;
              return (
                <tr key={a.seq}>
                  <td className="num muted">{a.seq}</td>
                  <td className="small">{when(a.ts)}</td>
                  <td>{a.actor}</td>
                  <td><span className={`action action-${a.action.split("_").pop()?.toLowerCase()}`}>{a.action}</span></td>
                  <td className="small">
                    {recId ? <a className="link" href={`#/rec/${recId}`}>{String(a.payload.scope_key ?? recId)}</a> : a.subject}
                    {reason && <div className="quote">“{reason}”</div>}
                  </td>
                  <td><code className="tiny" title={`prev ${a.prev_hash}\nthis ${a.hash}`}>{shortHash(a.hash)}</code></td>
                </tr>
              );
            })}
          </tbody>
        </table>
      )}
    </section>
  );
}
