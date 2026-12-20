export const gbp = (v: string | number | null | undefined) =>
  v === null || v === undefined
    ? "–"
    : new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" }).format(Number(v));

export const pct = (v: string | number) => `${Number(v).toFixed(1)}%`;

export const when = (iso: string) =>
  new Date(iso).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });

export const COMPETITORS: Record<string, string> = { DISC: "Discounter", MAIN: "Mainstream" };

export const shortHash = (h: string) => `${h.slice(0, 8)}…${h.slice(-4)}`;
