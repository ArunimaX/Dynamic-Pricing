/**
 * Pure summary validation and state classification for UI-03.
 * Never converts failed, missing, or malformed data into numeric zero.
 */

export type SummaryViewStatus =
  | "loading"
  | "available"
  | "partial"
  | "unavailable"
  | "empty_zero";

export type SummaryErrorKind = "http" | "network" | "timeout" | "malformed" | "unknown";

export interface ParsedCommercialSummary {
  valid: boolean;
  partial: boolean;
  pending: number | null;
  total: number | null;
  approved: number | null;
  escalated: number | null;
  byStatus: Record<string, number> | null;
  executionStatus: string | null;
  dataClassification: string | null;
  malformedFields: string[];
}

export interface SummaryMetrics {
  pending: number | null;
  total: number | null;
  approved: number | null;
  escalated: number | null;
}

export interface SummaryViewState {
  status: SummaryViewStatus;
  isStale: boolean;
  message: string | null;
  errorMessage: string | null;
  malformedFields: string[];
  metrics: SummaryMetrics;
}

function isNonNegativeInt(v: unknown): v is number {
  return typeof v === "number" && Number.isFinite(v) && Number.isInteger(v) && v >= 0;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return Boolean(v) && typeof v === "object" && !Array.isArray(v);
}

/**
 * Strictly validate a raw `/api/commercial/summary` payload.
 * Missing or invalid fields become `null`, NEVER `0`.
 * When `by_status` is a valid object (e.g. `{ APPROVED: 1 }`), absent status keys
 * legitimately represent `0` because SQL `GROUP BY status` omits zero-count groups.
 */
export function parseCommercialSummary(raw: unknown): ParsedCommercialSummary {
  if (!isPlainObject(raw)) {
    return {
      valid: false,
      partial: false,
      pending: null,
      total: null,
      approved: null,
      escalated: null,
      byStatus: null,
      executionStatus: null,
      dataClassification: null,
      malformedFields: ["root"],
    };
  }

  const malformedFields: string[] = [];

  let byStatus: Record<string, number> | null = null;
  let pending: number | null = null;
  let total: number | null = null;
  let approved: number | null = null;

  if (!isPlainObject(raw.by_status)) {
    malformedFields.push("by_status");
  } else {
    const clean: Record<string, number> = {};
    let badEntry = false;
    for (const [k, v] of Object.entries(raw.by_status)) {
      if (isNonNegativeInt(v)) {
        clean[k] = v;
      } else {
        badEntry = true;
      }
    }
    if (badEntry) {
      malformedFields.push("by_status");
    } else {
      byStatus = clean;
      pending = clean.PENDING ?? 0;
      approved = clean.APPROVED ?? 0;
      total = Object.values(clean).reduce((acc, n) => acc + n, 0);
    }
  }

  let escalated: number | null = null;
  if (isNonNegativeInt(raw.pending_escalations)) {
    escalated = raw.pending_escalations;
  } else {
    malformedFields.push("pending_escalations");
  }

  const executionStatus =
    typeof raw.execution_status === "string" && raw.execution_status.trim()
      ? raw.execution_status
      : null;
  const dataClassification =
    typeof raw.data_classification === "string" && raw.data_classification.trim()
      ? raw.data_classification
      : null;

  const hasAnyMetric =
    pending !== null || total !== null || approved !== null || escalated !== null;
  const allCoreValid = byStatus !== null && escalated !== null;

  return {
    valid: hasAnyMetric,
    partial: hasAnyMetric && !allCoreValid,
    pending,
    total,
    approved,
    escalated,
    byStatus,
    executionStatus,
    dataClassification,
    malformedFields,
  };
}

export function classifySummaryError(
  error: string | null,
  errorKind?: string | null,
): string | null {
  if (!error) return null;
  if (errorKind === "timeout") {
    return "Request timed out while loading decision summary.";
  }
  if (errorKind === "network") {
    return "Unable to reach the decision summary service.";
  }
  if (errorKind === "malformed") {
    return "Decision summary response could not be validated.";
  }
  return error;
}

export function deriveSummaryViewState(input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
  listError?: string | null;
}): SummaryViewState {
  const { loading, rawData, error, errorKind, listError } = input;
  const hasRaw = rawData !== null && rawData !== undefined;
  const friendlyErr = classifySummaryError(error, errorKind);

  if (loading && !hasRaw) {
    return {
      status: "loading",
      isStale: false,
      message: "Loading decision summary…",
      errorMessage: null,
      malformedFields: [],
      metrics: { pending: null, total: null, approved: null, escalated: null },
    };
  }

  if (!hasRaw) {
    return {
      status: "unavailable",
      isStale: false,
      message: "Decision summary unavailable.",
      errorMessage: friendlyErr,
      malformedFields: [],
      metrics: { pending: null, total: null, approved: null, escalated: null },
    };
  }

  const parsed = parseCommercialSummary(rawData);

  if (!parsed.valid) {
    return {
      status: "unavailable",
      isStale: false,
      message: "Decision summary unavailable.",
      errorMessage: friendlyErr ?? "Decision summary response could not be validated.",
      malformedFields: parsed.malformedFields,
      metrics: { pending: null, total: null, approved: null, escalated: null },
    };
  }

  const isStale = Boolean(error);
  const metrics: SummaryMetrics = {
    pending: parsed.pending,
    total: parsed.total,
    approved: parsed.approved,
    escalated: parsed.escalated,
  };

  if (isStale) {
    return {
      status: parsed.partial ? "partial" : "available",
      isStale: true,
      message: "Showing previously loaded data. Refresh failed.",
      errorMessage: friendlyErr,
      malformedFields: parsed.malformedFields,
      metrics,
    };
  }

  if (parsed.partial || Boolean(listError)) {
    return {
      status: "partial",
      isStale: false,
      message: "Some summary information could not be loaded.",
      errorMessage: listError ?? null,
      malformedFields: parsed.malformedFields,
      metrics,
    };
  }

  if (parsed.pending === 0) {
    return {
      status: "empty_zero",
      isStale: false,
      message: "No pending decisions.",
      errorMessage: null,
      malformedFields: [],
      metrics,
    };
  }

  return {
    status: "available",
    isStale: false,
    message: null,
    errorMessage: null,
    malformedFields: [],
    metrics,
  };
}
