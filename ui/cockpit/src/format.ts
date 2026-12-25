// Formatting + plain-English wording. Everything a non-pricing person reads comes from here.

const gbpFmt = new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" });
const gbpRound = new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP", maximumFractionDigits: 0 });

/** Shelf prices: always pennies (£0.89). */
export const price = (v: string | number | null | undefined) => (v == null ? "–" : gbpFmt.format(Number(v)));
/** Money totals: whole pounds (£853). */
export const money = (v: string | number | null | undefined) => (v == null ? "–" : gbpRound.format(Number(v)));
export const pct = (v: string | number, digits = 2) => `${Number(v).toFixed(digits)}%`;
export const count = (v: string | number) => Math.round(Number(v)).toLocaleString("en-GB");

export const COMPETITORS: Record<string, string> = { DISC: "the Discounter", MAIN: "the Mainstream rival" };
export const competitor = (id: string) => COMPETITORS[id] ?? id;
export const Competitor = (id: string) => { const c = competitor(id); return c.charAt(0).toUpperCase() + c.slice(1); };

/** HOLD / MATCH / BEAT in everyday words. */
export const OPTION_LABEL: Record<string, string> = {
  HOLD: "Keep our price",
  MATCH: "Match their price",
  BEAT: "Go below their price",
};
export const optionLabel = (name: string) => OPTION_LABEL[name] ?? name;

export function suggestionHeadline(option: string, from: string, to: string) {
  if (option === "HOLD") return `Keep the price at ${price(from)}`;
  return `Lower the price from ${price(from)} to ${price(to)}`;
}

/** "0.100" + "kg" -> "100 g"; "1.800" + "l" -> "1.8 L". */
export function packSize(size: string | number, unit?: string) {
  const n = Number(size);
  if (unit === "kg") return n < 1 ? `${Math.round(n * 1000)} g` : `${n} kg`;
  if (unit === "l") return n < 1 ? `${Math.round(n * 1000)} ml` : `${n} L`;
  return `${n}${unit ? ` ${unit}` : ""}`;
}

export const horizonWords = (days: number) => (days % 7 === 0 ? `${days / 7} weeks` : `${days} days`);

export function gapStrengthWords(score: number) {
  if (score >= 0.9) return "Strong gap signal";
  if (score >= 0.8) return "Moderate gap signal";
  return "Early gap signal";
}

/** Turn a guardrail result into a sentence. Handles exact Phase 1E and legacy detail formats. */
export function ruleSentence(ruleId: string, detail: string, passed: boolean) {
  const [a, b] = (detail.match(/-?\d+(\.\d+)?/g) ?? []).map(Number);
  if (ruleId.endsWith("MARGIN_FLOOR")) {
    if (passed) return `Keeps at least ${b}% margin (exact check passed)`;
    return detail.includes("exact check failed")
      ? detail
      : `Profit per sale would drop to ${a.toFixed(2)}% (minimum is ${b}%)`;
  }
  if (ruleId.endsWith("MAX_PRICE_STEP")) {
    if (passed) return `Price cut stays within ${b}% (exact check passed)`;
    return detail.includes("exact check failed")
      ? detail
      : `A ${a.toFixed(2)}% price cut is too big in one go (maximum is ${b}%)`;
  }
  return detail;
}

export function ago(ts: number | string, now = Date.now()) {
  const s = Math.max(0, Math.round((now - new Date(ts).getTime()) / 1000));
  if (s < 5) return "just now";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return new Date(ts).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

export const when = (iso: string) =>
  new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

// ---- Decimal-safe helpers for Phase 2C–3 multi-agent endpoints ----

const CURRENCY_SYMBOLS: Record<string, string> = {
  GBP: "£",
  USD: "$",
  EUR: "€",
};

/**
 * Formats a backend decimal string with thousands separators WITHOUT converting to
 * IEEE-754 float. Distinguishes null / undefined / empty ("–") from literal "0".
 */
export function formatDecimal(value: string | null | undefined, fallback = "–"): string {
  if (value === null || value === undefined || value.trim() === "") return fallback;
  const trimmed = value.trim();
  const match = trimmed.match(/^([+-]?)(\d+)(?:\.(\d+))?$/);
  if (!match) return trimmed;
  const [, sign, intPart, fracPart] = match;
  const groupedInt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  return fracPart !== undefined ? `${sign}${groupedInt}.${fracPart}` : `${sign}${groupedInt}`;
}

/**
 * Formats a backend decimal string using the backend-provided ISO currency code
 * without hardcoding USD/GBP or losing decimal precision.
 */
export function formatCurrency(
  value: string | null | undefined,
  currency: string | null | undefined,
  fallback = "–",
): string {
  if (value === null || value === undefined || value.trim() === "") return fallback;
  const trimmed = value.trim();
  const negative = trimmed.startsWith("-");
  const abs = negative ? trimmed.slice(1) : trimmed;
  const formatted = formatDecimal(abs, fallback);
  if (formatted === fallback) return fallback;
  const code = currency?.trim().toUpperCase();
  if (!code) return negative ? `-${formatted}` : formatted;
  const symbol = CURRENCY_SYMBOLS[code];
  if (symbol) return `${negative ? "-" : ""}${symbol}${formatted}`;
  return `${negative ? "-" : ""}${code} ${formatted}`;
}

export function formatUnitPrice(
  value: string | null | undefined,
  currency: string | null | undefined,
  unit: string | null | undefined,
  fallback = "–",
): string {
  const base = formatCurrency(value, currency, fallback);
  if (base === fallback) return fallback;
  const u = unit?.trim();
  return u ? `${base} / ${u}` : base;
}

const DATA_CLASSIFICATION_LABELS: Record<string, string> = {
  ESTIMATE: "Estimate",
  SYNTHETIC_MASTER: "Synthetic master",
  SYNTHETIC_FEED: "Synthetic feed",
  ASSUMPTION: "Assumption",
  SIMULATED_ACTUAL: "Simulated actual",
  HISTORICAL_ACTUAL: "Historical actual",
};

export function formatDataClassification(cls: string | null | undefined): string {
  if (!cls) return "Unknown";
  return DATA_CLASSIFICATION_LABELS[cls] ?? cls;
}
