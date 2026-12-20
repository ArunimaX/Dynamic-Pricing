import type { ImpactKind, Status } from "./api";
import { gbp } from "./format";

/** MVP-6: every impact number says whether it is an ESTIMATE or an ACTUAL. */
export function KindChip({ kind }: { kind: ImpactKind | null }) {
  if (!kind) return null;
  const label = kind === "ESTIMATE" ? "Estimate" : kind === "SIMULATED_ACTUAL" ? "Simulated actual" : "Actual";
  return (
    <span className={`chip ${kind === "ESTIMATE" ? "chip-estimate" : "chip-actual"}`}
          title={kind === "ESTIMATE" ? "Model forecast, not a measured result" : "Measured result"}>
      {label}
    </span>
  );
}

export function StatusPill({ status }: { status: Status }) {
  return <span className={`pill pill-${status.toLowerCase()}`}>{status}</span>;
}

export function SourceBadge({ source }: { source: "template" | "llm" }) {
  return (
    <span className={`badge ${source === "llm" ? "badge-llm" : "badge-template"}`}
          title={source === "llm" ? "Phrased by the local LLM; every number checked against the facts"
                                  : "Written by a fixed template (LLM off or output rejected)"}>
      {source === "llm" ? "LLM-phrased" : "Template"}
    </span>
  );
}

/** P10–P90 range drawn as a dashed band with a solid P50 tick: dashed = uncertain. */
export function RangeBar({ p10, p50, p90, min, max, estimate }: {
  p10: number; p50: number; p90: number; min: number; max: number; estimate: boolean;
}) {
  const span = max - min || 1;
  const x = (v: number) => `${((v - min) / span) * 100}%`;
  return (
    <div className="range" aria-label={`P10 ${gbp(p10)}, P50 ${gbp(p50)}, P90 ${gbp(p90)}`}>
      <div className={`range-band ${estimate ? "dashed" : ""}`}
           style={{ left: x(p10), width: `calc(${x(p90)} - ${x(p10)})` }} />
      <div className="range-mid" style={{ left: x(p50) }} />
    </div>
  );
}

export function Sparkline({ values, threshold }: { values: number[]; threshold: number }) {
  if (values.length < 2) return null;
  const w = 220, h = 48, pad = 4;
  const lo = Math.min(0, ...values), hi = Math.max(threshold, ...values);
  const y = (v: number) => h - pad - ((v - lo) / (hi - lo || 1)) * (h - 2 * pad);
  const pts = values.map((v, i) => `${(i / (values.length - 1)) * w},${y(v)}`).join(" ");
  return (
    <svg width={w} height={h} className="spark" role="img" aria-label="Price gap per day">
      <line x1={0} x2={w} y1={y(threshold)} y2={y(threshold)} className="spark-threshold" />
      <polyline points={pts} className="spark-line" />
    </svg>
  );
}

export function Loading({ what }: { what: string }) {
  return <div className="state"><div className="spinner" />Loading {what}…</div>;
}

export function ErrorBox({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="state state-error" role="alert">
      <strong>Something went wrong.</strong> {message}
      {onRetry && <button className="btn btn-ghost" onClick={onRetry}>Retry</button>}
    </div>
  );
}

export function Empty({ children }: { children: React.ReactNode }) {
  return <div className="state state-empty">{children}</div>;
}
