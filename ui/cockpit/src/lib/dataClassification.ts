/**
 * Pure multi-dimensional data origin, value-nature, and freshness normalizer
 * for Phase 8E (UI-10). Zero framework/DOM imports so it runs under `node --test`.
 *
 * Separates three independent concepts so they are never collapsed into one badge:
 *   1. Data origin      — real_world | simulated | synthetic | historical | local_file | unknown
 *   2. Value nature     — observed | observed_in_simulation | forecast | estimate | assumption | derived | model_output | unknown
 *   3. Evidence freshness — current | historical | stale | unavailable | unknown
 *
 * Authoritative backend values discovered in `contracts/` and `api/main.py`:
 *   - Envelope `data_classification`: ESTIMATE | SYNTHETIC_MASTER | SYNTHETIC_FEED | ASSUMPTION
 *   - `ImpactKind`: ESTIMATE | SIMULATED_ACTUAL | HISTORICAL_ACTUAL
 *   - `EvidenceOrigin`: SYNTHETIC_FEED | LOCAL_FILE | OBSERVED | ASSUMPTION
 *   - `estimation_flag`: "ESTIMATE"
 */

export type DataOrigin =
  | "real_world"
  | "simulated"
  | "synthetic"
  | "historical"
  | "local_file"
  | "unknown";

export type ValueNature =
  | "observed"
  | "observed_in_simulation"
  | "forecast"
  | "estimate"
  | "assumption"
  | "derived"
  | "model_output"
  | "unknown";

export type EvidenceFreshness =
  | "current"
  | "historical"
  | "stale"
  | "unavailable"
  | "unknown";

export interface ClassificationInput {
  /** Raw backend `data_classification`, `margin_kind`, or `evidence_origin` value. */
  classification?: unknown;
  /** Raw backend `estimation_flag` (e.g. "ESTIMATE"). */
  estimationFlag?: unknown;
  /** Explicit origin metadata when provided by an authoritative source field. */
  explicitOrigin?: DataOrigin;
  /** Explicit value nature when the record semantics are unambiguously known (e.g. forecast row). */
  explicitValueNature?: ValueNature;
  /** True when the displayed number is a client-computed aggregate/count of source fields. */
  isDerived?: boolean;
  /** Optional formula / source-field explanation for derived values. */
  derivationNote?: string | null;
  /** True when this record is a historical snapshot (e.g. v1 provenance or audit entry). */
  isHistoricalSnapshot?: boolean;
  /** True when the latest refresh failed and previously loaded data is displayed. */
  isStale?: boolean;
  /** True when the underlying data source failed/is unavailable. */
  isUnavailable?: boolean;
  /** Optional run/model/source identifier for tooltip context. */
  sourceRef?: string | null;
  /** Optional ISO timestamp or date for tooltip context. */
  timestamp?: string | null;
}

export interface NormalizedClassification {
  rawClassification: string | null;
  rawEstimationFlag: string | null;
  origin: DataOrigin;
  valueNature: ValueNature;
  freshness: EvidenceFreshness;
  label: string;
  originLabel: string;
  valueNatureLabel: string;
  freshnessLabel: string;
  description: string;
  isUnknown: boolean;
  isMalformed: boolean;
  isContradictory: boolean;
  isStale: boolean;
  tone: "neutral" | "warning";
}

export const ORIGIN_LABELS: Record<DataOrigin, string> = {
  real_world: "Real-world source",
  simulated: "Simulated environment",
  synthetic: "Synthetic dataset",
  historical: "Historical snapshot",
  local_file: "Local file",
  unknown: "Origin unknown",
};

export const VALUE_NATURE_LABELS: Record<ValueNature, string> = {
  observed: "Observed measurement",
  observed_in_simulation: "Observed in simulation",
  forecast: "Forecast / prediction",
  estimate: "Estimated value",
  assumption: "Assumption",
  derived: "Derived calculation",
  model_output: "Model output",
  unknown: "Nature unknown",
};

export const FRESHNESS_LABELS: Record<EvidenceFreshness, string> = {
  current: "Current snapshot",
  historical: "Historical snapshot",
  stale: "Stale (refresh failed)",
  unavailable: "Unavailable",
  unknown: "Freshness not specified",
};

interface KnownClassificationMapping {
  origin: DataOrigin;
  valueNature: ValueNature;
  label: string;
}

const BACKEND_CLASSIFICATION_MAP: Record<string, KnownClassificationMapping> = {
  ESTIMATE: {
    // ESTIMATE describes value nature only — it does NOT assert real-world vs simulated origin.
    origin: "unknown",
    valueNature: "estimate",
    label: "Estimate",
  },
  SYNTHETIC_MASTER: {
    origin: "synthetic",
    valueNature: "observed",
    label: "Synthetic master",
  },
  SYNTHETIC_FEED: {
    origin: "synthetic",
    valueNature: "observed",
    label: "Synthetic feed",
  },
  LOCAL_FILE: {
    origin: "local_file",
    valueNature: "observed",
    label: "Local file",
  },
  OBSERVED: {
    // Raw "OBSERVED" does not prove a production/real-world environment by itself.
    origin: "unknown",
    valueNature: "observed",
    label: "Observed",
  },
  ASSUMPTION: {
    origin: "unknown",
    valueNature: "assumption",
    label: "Assumption",
  },
  SIMULATED_ACTUAL: {
    origin: "simulated",
    valueNature: "observed_in_simulation",
    label: "Simulated actual",
  },
  HISTORICAL_ACTUAL: {
    origin: "historical",
    valueNature: "observed",
    label: "Historical actual",
  },
};

function sanitizeString(value: unknown): { text: string | null; malformed: boolean } {
  if (value === null || value === undefined) return { text: null, malformed: false };
  if (typeof value !== "string") return { text: null, malformed: true };
  const trimmed = value.trim();
  if (!trimmed) return { text: null, malformed: false };
  return { text: trimmed, malformed: false };
}

/**
 * Normalize backend classification, estimation, origin, and freshness metadata
 * without ever inferring real-world origin or hiding contradictory/unknown states.
 */
export function normalizeClassification(input: ClassificationInput): NormalizedClassification {
  const cls = sanitizeString(input.classification);
  const est = sanitizeString(input.estimationFlag);
  const isMalformed = cls.malformed || est.malformed;

  let origin: DataOrigin = input.explicitOrigin ?? "unknown";
  let valueNature: ValueNature = input.explicitValueNature ?? "unknown";
  let label = "";
  let isUnknown = false;
  let isContradictory = false;
  const notes: string[] = [];

  if (cls.text) {
    const key = cls.text.toUpperCase();
    const mapped = BACKEND_CLASSIFICATION_MAP[key];
    if (mapped) {
      if (input.explicitOrigin && mapped.origin !== "unknown" && mapped.origin !== input.explicitOrigin) {
        isContradictory = true;
        origin = "unknown";
        notes.push(
          `Conflicting origin metadata: ${cls.text} implies ${ORIGIN_LABELS[mapped.origin]}, explicit origin was ${ORIGIN_LABELS[input.explicitOrigin]}.`,
        );
      } else if (!input.explicitOrigin) {
        origin = mapped.origin;
      }

      if (
        input.explicitValueNature &&
        mapped.valueNature !== "unknown" &&
        mapped.valueNature !== input.explicitValueNature
      ) {
        // Forecast is a valid refinement of ESTIMATE; anything else (e.g. observed vs estimate) contradicts.
        const isForecastRefinement =
          key === "ESTIMATE" &&
          (input.explicitValueNature === "forecast" ||
            input.explicitValueNature === "model_output" ||
            input.explicitValueNature === "derived");
        if (!isForecastRefinement) {
          isContradictory = true;
          valueNature = "unknown";
          notes.push(
            `Conflicting value nature: ${cls.text} conflicts with ${VALUE_NATURE_LABELS[input.explicitValueNature]}.`,
          );
        } else {
          valueNature = input.explicitValueNature;
        }
      } else if (!input.explicitValueNature) {
        valueNature = mapped.valueNature;
      }

      label = isContradictory ? "Classification conflict" : mapped.label;
    } else {
      isUnknown = true;
      label = `Unrecognized (${cls.text})`;
      notes.push(`Backend returned unrecognized classification "${cls.text}".`);
    }
  } else if (isMalformed) {
    isUnknown = true;
    label = "Invalid classification";
    notes.push("Classification metadata was malformed and could not be interpreted.");
  }

  // Apply explicit `estimation_flag` (e.g. "ESTIMATE") without erasing origin.
  if (est.text) {
    const estUpper = est.text.toUpperCase();
    if (estUpper === "ESTIMATE") {
      if (valueNature === "observed" || valueNature === "observed_in_simulation") {
        isContradictory = true;
        valueNature = "estimate";
        label = "Estimate (conflicting flag)";
        notes.push("Record claims observed value nature but also sets estimation_flag=ESTIMATE.");
      } else if (valueNature === "unknown") {
        valueNature = "estimate";
        if (!label) label = "Estimate";
      }
    } else {
      notes.push(`Estimation flag: ${est.text}.`);
    }
  }

  // Derived calculation indicator.
  if (input.isDerived) {
    if (valueNature === "observed" || valueNature === "observed_in_simulation") {
      isContradictory = true;
      notes.push("Derived value marked as observed; treating conservatively as derived.");
    }
    valueNature = "derived";
    if (!label) label = "Derived";
    if (input.derivationNote) notes.push(`Derived: ${input.derivationNote}`);
  }

  // Forecast refinement when caller explicitly denotes a forecast value.
  if (!isContradictory && input.explicitValueNature === "forecast" && !cls.text) {
    valueNature = "forecast";
    if (!label) label = "Forecast";
  }

  // Honest unknown fallback when neither classification, estimation flag, nor nature exists.
  if (!label) {
    if (origin === "unknown" && valueNature === "unknown") {
      isUnknown = true;
      label = "Origin unknown";
      notes.push("No data classification metadata was returned by the backend for this record.");
    } else if (valueNature !== "unknown") {
      label = VALUE_NATURE_LABELS[valueNature];
    } else {
      label = ORIGIN_LABELS[origin];
    }
  }

  // Forecast label refinement when ESTIMATE wraps a forecast point.
  if (!isContradictory && valueNature === "forecast" && cls.text?.toUpperCase() === "ESTIMATE") {
    label = "Forecast (estimate)";
  }

  // Freshness dimension (independent from origin and value nature).
  let freshness: EvidenceFreshness = "unknown";
  if (input.isUnavailable) freshness = "unavailable";
  else if (input.isStale) freshness = "stale";
  else if (input.isHistoricalSnapshot || origin === "historical") freshness = "historical";
  else if (input.timestamp) freshness = "current";

  if (input.isStale) {
    label = `${label} · stale`;
    notes.push("Refresh failed; showing previously loaded classification metadata.");
  }

  const originLabel = ORIGIN_LABELS[origin];
  const valueNatureLabel = VALUE_NATURE_LABELS[valueNature];
  const freshnessLabel = FRESHNESS_LABELS[freshness];

  const descParts = [
    `Origin: ${originLabel}`,
    `Nature: ${valueNatureLabel}`,
    `Freshness: ${freshnessLabel}`,
  ];
  if (cls.text) descParts.push(`Backend classification: ${cls.text}`);
  if (est.text) descParts.push(`Estimation flag: ${est.text}`);
  if (input.sourceRef) descParts.push(`Source: ${input.sourceRef}`);
  if (input.timestamp) descParts.push(`Timestamp: ${input.timestamp}`);
  if (notes.length > 0) descParts.push(...notes);

  const tone: "neutral" | "warning" =
    isContradictory || Boolean(input.isStale) || isMalformed ? "warning" : "neutral";

  return {
    rawClassification: cls.text,
    rawEstimationFlag: est.text,
    origin,
    valueNature,
    freshness,
    label,
    originLabel,
    valueNatureLabel,
    freshnessLabel,
    description: descParts.join(" · "),
    isUnknown,
    isMalformed,
    isContradictory,
    isStale: Boolean(input.isStale),
    tone,
  };
}
