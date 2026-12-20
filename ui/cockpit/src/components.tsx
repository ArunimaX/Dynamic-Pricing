import { useEffect, useRef, useState } from "react";
import type { Status } from "./api";

/** MVP-6: any forecast number carries this dashed "Estimate" tag. */
export function EstimateTag() {
  return (
    <span className="tag estimate" title="A forecast from our simulation, not a measured result">
      Estimate
    </span>
  );
}

export function StatusTag({ status }: { status: Status }) {
  if (status === "APPROVED") return <span className="tag fill">Approved</span>;
  if (status === "REJECTED") return <span className="tag done-rej">Rejected</span>;
  if (status === "EXPIRED") return <span className="tag soft">Expired</span>;
  return <span className="tag">Needs review</span>;
}

/** Animates a number from its previous value to the new one. */
export function CountUp({ value, format }: { value: number; format: (n: number) => string }) {
  const [shown, setShown] = useState(0);
  const from = useRef(0);
  useEffect(() => {
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) { setShown(value); return; }
    const start = performance.now(), a = from.current, dur = 900;
    let raf = 0;
    const tick = (t: number) => {
      const k = Math.min(1, (t - start) / dur);
      const eased = 1 - Math.pow(1 - k, 3);
      setShown(a + (value - a) * eased);
      if (k < 1) raf = requestAnimationFrame(tick); else from.current = value;
    };
    raf = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(raf);
  }, [value]);
  return <>{format(shown)}</>;
}

/** true one frame after mount, so CSS width transitions run from 0. */
export function useMounted() {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    const r = requestAnimationFrame(() => setReady(true));
    return () => cancelAnimationFrame(r);
  }, []);
  return ready;
}

export function Skeleton({ h = 80, n = 1 }: { h?: number; n?: number }) {
  return <>{Array.from({ length: n }, (_, i) => <div key={i} className="skel" style={{ height: h, marginBottom: 8 }} />)}</>;
}

export function ErrorBox({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="error-box" role="alert">
      <div><strong>Couldn't load this.</strong> <span className="muted">{message}</span></div>
      {onRetry && <button className="btn ghost" onClick={() => onRetry()}>Try again</button>}
    </div>
  );
}

// ---- toasts: call toast("Saved") from anywhere ----
export const toast = (msg: string) => dispatchEvent(new CustomEvent("app-toast", { detail: msg }));

export function Toasts() {
  const [items, setItems] = useState<{ id: number; msg: string }[]>([]);
  useEffect(() => {
    const on = (e: Event) => {
      const id = Date.now() + Math.random();
      setItems((xs) => [...xs, { id, msg: (e as CustomEvent<string>).detail }]);
      setTimeout(() => setItems((xs) => xs.filter((x) => x.id !== id)), 3200);
    };
    addEventListener("app-toast", on);
    return () => removeEventListener("app-toast", on);
  }, []);
  return (
    <div className="toasts" aria-live="polite">
      {items.map((t) => <div key={t.id} className="toast">{t.msg}</div>)}
    </div>
  );
}
