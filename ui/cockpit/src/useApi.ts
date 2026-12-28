import { useCallback, useEffect, useRef, useState } from "react";

/** Loading / error / data for one API call. Optional `refreshMs` re-fetches quietly in the
 *  background (only while the tab is visible) so the screen stays live. */
export function useApi<T>(load: () => Promise<T>, deps: unknown[], refreshMs?: number) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [errorKind, setErrorKind] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const loadRef = useRef(load);
  loadRef.current = load;
  const requestId = useRef(0);

  const reload = useCallback((quiet = false) => {
    const id = ++requestId.current;          // ignore answers that arrive after a newer request
    if (!quiet) setLoading(true);
    return loadRef.current()
      .then((d) => {
        if (id === requestId.current) {
          setData(d);
          setError(null);
          setErrorKind(null);
          setUpdatedAt(Date.now());
        }
      })
      .catch((e: Error & { kind?: string }) => {
        if (id === requestId.current) {
          setError(e.message);
          setErrorKind(typeof e.kind === "string" ? e.kind : "unknown");
        }
      })
      .finally(() => {
        if (id === requestId.current) setLoading(false);
      });
  }, []);

  useEffect(() => {
    setData(null);
    setError(null);
    setErrorKind(null);
    reload();
  }, deps); // eslint-disable-line react-hooks/exhaustive-deps

  useEffect(() => {
    if (!refreshMs) return;
    const t = setInterval(() => { if (document.visibilityState === "visible") reload(true); }, refreshMs);
    return () => clearInterval(t);
  }, [refreshMs, reload]);

  return { data, error, errorKind, loading, reload, updatedAt };
}

/** Re-renders every `ms` so "updated 5s ago" style labels keep moving. */
export function useNow(ms = 1000) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), ms);
    return () => clearInterval(t);
  }, [ms]);
  return now;
}
