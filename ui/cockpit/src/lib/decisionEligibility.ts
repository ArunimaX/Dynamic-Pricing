/**
 * Centralized, state-aware decision action eligibility, lifecycle status labeling,
 * and financial vs. operational feasibility display helpers (Phase 7C-1).
 *
 * Pure module (zero DOM/React imports) so it runs directly under `node --test`.
 * Backend authorization always remains authoritative.
 */
import type { IdentityState } from "./identityState";

export interface DecisionRecContext {
  status: string;
  world_version?: string | null;
  selected_action?: string | null;
  category?: string | null;
  financial_status?: string | null;
  stock_feasible?: boolean | null;
  risk_classification?: string | null;
  assumption_sensitive?: boolean | null;
  escalation_required?: boolean | null;
  requires_human_approval?: boolean | null;
  net_contribution_low?: string | number | null;
  net_contribution_high?: string | number | null;
  reason_codes?: string[] | null;
  expires_at?: string | null;
  team_escalation_state?: "NONE" | "OPEN_TEAM_REVIEW" | "COMPLETED_TEAM_REVIEW" | "LEGACY_ESCALATION_REQUIRES_RECONCILIATION" | null;
  open_team_escalation?: OpenEscalationSummary | null;
}

export interface OpenEscalationSummary {
  escalation_id: string;
  status: string;
  submitting_manager_id?: string | null;
  escalation_reason?: string | null;
  created_at?: string | null;
}

export type DisplayStatusKey =
  | "PENDING_MANAGER"
  | "PENDING_ESCALATION"
  | "AWAITING_DIRECTOR"
  | "LEGACY_RECONCILIATION"
  | "APPROVED"
  | "REJECTED"
  | "EXPIRED"
  | "SUPERSEDED"
  | "OTHER";

export interface DisplayStatusInfo {
  key: DisplayStatusKey;
  label: string;
  pillClasses: string;
}

export type FinancialDisplayKey =
  | "BENEFICIAL"
  | "NEUTRAL"
  | "UNFAVORABLE"
  | "INSUFFICIENT_EVIDENCE"
  | "UNKNOWN";

export interface FinancialDisplayInfo {
  key: FinancialDisplayKey;
  label: string;
  badgeClasses: string;
  note: string | null;
  rawBackendStatus: string | null;
}

export interface FeasibilityDisplayInfo {
  feasible: boolean | null;
  label: string;
  badgeClasses: string;
  reasonCodes: string[];
}

export interface DecisionActionEligibility {
  displayStatus: DisplayStatusInfo;
  approvalAuthority: "Director" | "Manager";
  financial: FinancialDisplayInfo;
  feasibility: FeasibilityDisplayInfo;
  isAlreadyEscalated: boolean;
  requiresRiskAck: boolean;
  showDecisionControls: boolean;
  showDecisionReasonForm: boolean;
  showEscalate: boolean;
  showTeamReviewLink: boolean;
  showSubmissionsLink: boolean;
  canApprove: boolean;
  canReject: boolean;
  canEditReason: boolean;
  canAckRisk: boolean;
  canEscalate: boolean;
  blockingReasons: string[];
  nextActionLabel: string;
}

function parseFiniteNum(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = typeof v === "number" ? v : Number(v);
  return Number.isFinite(n) ? n : null;
}

export function deriveApprovalAuthority(rec: Pick<DecisionRecContext, "escalation_required">, openEscalation?: OpenEscalationSummary | null): "Director" | "Manager" {
  return rec.escalation_required || (openEscalation?.status === "OPEN") ? "Director" : "Manager";
}

function isManualIntakeRecord(
  rec: Pick<DecisionRecContext, "world_version" | "reason_codes">,
): boolean {
  if (rec.world_version === "manual-intake") return true;
  return Array.isArray(rec.reason_codes) && rec.reason_codes.includes("MANUAL_SUBMISSION_INTAKE");
}

export function deriveDisplayStatus(
  rec: Pick<DecisionRecContext, "status" | "world_version" | "reason_codes" | "escalation_required" | "team_escalation_state" | "open_team_escalation">,
  openEscalation?: OpenEscalationSummary | null,
): DisplayStatusInfo {
  const s = (rec.status || "").toUpperCase();
  const effectiveOpen = openEscalation ?? rec.open_team_escalation ?? null;
  const hasPersistedOpen =
    effectiveOpen?.status === "OPEN" || rec.team_escalation_state === "OPEN_TEAM_REVIEW";
  const isManualPendingEsc =
    !hasPersistedOpen &&
    Boolean(rec.escalation_required) &&
    rec.team_escalation_state !== "COMPLETED_TEAM_REVIEW" &&
    isManualIntakeRecord(rec);
  const isLegacyUnreconciled =
    !isManualPendingEsc &&
    (rec.team_escalation_state === "LEGACY_ESCALATION_REQUIRES_RECONCILIATION" ||
      (!hasPersistedOpen && Boolean(rec.escalation_required) && rec.team_escalation_state !== "COMPLETED_TEAM_REVIEW"));

  if (s === "PENDING") {
    if (hasPersistedOpen) {
      return {
        key: "AWAITING_DIRECTOR",
        label: "Awaiting Category Director Review",
        pillClasses: "bg-[#fff2da] text-[#805118]",
      };
    }
    if (isManualPendingEsc) {
      return {
        key: "PENDING_ESCALATION",
        label: "Pending Manager Escalation",
        pillClasses: "bg-[#e9edff] text-[#293d9e]",
      };
    }
    if (isLegacyUnreconciled) {
      return {
        key: "LEGACY_RECONCILIATION",
        label: "Legacy escalation — requires reconciliation",
        pillClasses: "bg-[#fdf2f4] text-[#a13447]",
      };
    }
    return {
      key: "PENDING_MANAGER",
      label: "Pending Manager Decision",
      pillClasses: "bg-[#e9edff] text-[#293d9e]",
    };
  }
  if (s === "APPROVED") {
    return { key: "APPROVED", label: "Approved", pillClasses: "bg-[#e7f5ef] text-[#18766f]" };
  }
  if (s === "REJECTED") {
    return { key: "REJECTED", label: "Rejected", pillClasses: "bg-[#fdf2f4] text-[#a13447]" };
  }
  if (s === "EXPIRED") {
    return { key: "EXPIRED", label: "Expired", pillClasses: "bg-[#edf1f6] text-[#536075]" };
  }
  if (s === "SUPERSEDED") {
    return { key: "SUPERSEDED", label: "Superseded", pillClasses: "bg-[#edf1f6] text-[#536075]" };
  }
  return {
    key: "OTHER",
    label: s ? s.charAt(0) + s.slice(1).toLowerCase().replace(/_/g, " ") : "Unknown",
    pillClasses: "bg-[#edf1f6] text-[#536075]",
  };
}

/**
 * Separate financial classification from operational feasibility.
 * Zero incremental net impact (`0.00–0.00`) is labelled "Financially neutral",
 * never falsely displayed as "Financially beneficial" — while preserving the
 * raw persisted backend status for audit transparency.
 */
export function deriveFinancialDisplay(
  rec: Pick<DecisionRecContext, "financial_status" | "net_contribution_low" | "net_contribution_high" | "selected_action">,
): FinancialDisplayInfo {
  const raw = rec.financial_status ?? null;
  const lo = parseFiniteNum(rec.net_contribution_low);
  const hi = parseFiniteNum(rec.net_contribution_high);

  if (raw === "INSUFFICIENT_FINANCIAL_EVIDENCE") {
    return {
      key: "INSUFFICIENT_EVIDENCE",
      label: "Insufficient financial evidence",
      badgeClasses: "bg-[#fff2da] text-[#805118]",
      note: "Requires explicit risk acknowledgement before approval.",
      rawBackendStatus: raw,
    };
  }
  if (raw === "FINANCIALLY_UNFAVORABLE" || (hi !== null && hi < 0)) {
    return {
      key: "UNFAVORABLE",
      label: "Financially unfavorable",
      badgeClasses: "bg-[#fdf2f4] text-[#a13447]",
      note: "Projected net incremental contribution is negative.",
      rawBackendStatus: raw,
    };
  }
  if (lo !== null && hi !== null && lo === 0 && hi === 0) {
    const backendNote =
      raw === "FINANCIALLY_BENEFICIAL"
        ? "Zero incremental impact vs. hold baseline (persisted backend enum: FINANCIALLY_BENEFICIAL)."
        : "Zero incremental impact vs. hold baseline.";
    return {
      key: "NEUTRAL",
      label: "Financially neutral",
      badgeClasses: "bg-[#edf1f6] text-[#4c5568]",
      note: backendNote,
      rawBackendStatus: raw,
    };
  }
  if (raw === "FINANCIALLY_BENEFICIAL" || (lo !== null && lo > 0)) {
    return {
      key: "BENEFICIAL",
      label: "Financially beneficial",
      badgeClasses: "bg-[#e7f5ef] text-[#18766f]",
      note: "Strictly positive projected net incremental contribution.",
      rawBackendStatus: raw,
    };
  }
  return {
    key: "UNKNOWN",
    label: "Financial status unavailable",
    badgeClasses: "bg-[#edf1f6] text-[#536075]",
    note: null,
    rawBackendStatus: raw,
  };
}

export function deriveFeasibilityDisplay(
  rec: Pick<DecisionRecContext, "stock_feasible" | "reason_codes">,
): FeasibilityDisplayInfo {
  const codes = Array.isArray(rec.reason_codes) ? rec.reason_codes : [];
  if (rec.stock_feasible === true) {
    return {
      feasible: true,
      label: "Operationally feasible",
      badgeClasses: "bg-[#e7f5ef] text-[#18766f]",
      reasonCodes: codes,
    };
  }
  if (rec.stock_feasible === false) {
    return {
      feasible: false,
      label: "Operationally infeasible",
      badgeClasses: "bg-[#fdf2f4] text-[#a13447]",
      reasonCodes: codes,
    };
  }
  return {
    feasible: null,
    label: "Feasibility unavailable",
    badgeClasses: "bg-[#edf1f6] text-[#536075]",
    reasonCodes: codes,
  };
}

export function deriveDecisionActionEligibility(input: {
  rec: DecisionRecContext;
  identityState: IdentityState;
  openEscalation?: OpenEscalationSummary | null;
  riskAcknowledged: boolean;
  reasonValid: boolean;
  busy: boolean;
}): DecisionActionEligibility {
  const { rec, identityState, openEscalation = null, riskAcknowledged, reasonValid, busy } = input;
  const effectiveOpen = openEscalation ?? rec.open_team_escalation ?? null;
  const hasPersistedOpenEscalation =
    effectiveOpen?.status === "OPEN" || rec.team_escalation_state === "OPEN_TEAM_REVIEW";
  const isManualPendingEscalation =
    rec.status === "PENDING" &&
    !hasPersistedOpenEscalation &&
    Boolean(rec.escalation_required) &&
    rec.team_escalation_state !== "COMPLETED_TEAM_REVIEW" &&
    isManualIntakeRecord(rec);
  const isLegacyUnreconciled =
    rec.status === "PENDING" &&
    !isManualPendingEscalation &&
    (rec.team_escalation_state === "LEGACY_ESCALATION_REQUIRES_RECONCILIATION" ||
      (!hasPersistedOpenEscalation &&
        Boolean(rec.escalation_required) &&
        rec.team_escalation_state !== "COMPLETED_TEAM_REVIEW"));
  const displayStatus = deriveDisplayStatus(rec, effectiveOpen);
  const isAlreadyEscalated = hasPersistedOpenEscalation || isLegacyUnreconciled;
  const approvalAuthority = deriveApprovalAuthority(rec, effectiveOpen);
  const financial = deriveFinancialDisplay(rec);
  const feasibility = deriveFeasibilityDisplay(rec);
  const requiresRiskAck =
    Boolean(rec.assumption_sensitive) || rec.financial_status === "INSUFFICIENT_FINANCIAL_EVIDENCE";

  const isPending = rec.status === "PENDING";
  const principal = identityState.principal;
  const role = principal?.role ?? null;
  const perms = new Set(principal?.permissions ?? []);

  const isIdentityReady =
    identityState.status === "ready" || identityState.status === "insufficient_scope";
  const isEmployee = role === "employee_contributor";
  const isViewer = role === "viewer";
  const isManager = role === "pricing_manager";
  const isDirector = role === "category_director";
  const inCategoryScope =
    principal != null &&
    (principal.allowed_categories === null ||
      (typeof rec.category === "string" && principal.allowed_categories.includes(rec.category)));

  const hasDecisionRole = isManager || isDirector;
  // Phase 7C-3 / 8A-0:
  // - OPEN Team Review escalation: Team Review is the EXCLUSIVE decision workspace (hide Decisions controls for ALL roles).
  // - Legacy escalation without persisted Team Review row: block decisions until reconciled.
  // - Newly converted manual-intake recommendation (escalation_required=true, no Team Review row yet):
  //   manager cannot self-approve, must explicitly Send for team review to create the escalation record.
  const blockedOnDecisionsPage =
    hasPersistedOpenEscalation || isLegacyUnreconciled || isManualPendingEscalation;
  const canEditReason = Boolean(
    isPending && isIdentityReady && hasDecisionRole && inCategoryScope && !blockedOnDecisionsPage && !busy,
  );
  const canAckRisk = Boolean(canEditReason && requiresRiskAck);
  const riskOk = !requiresRiskAck || riskAcknowledged;
  const canReject = Boolean(canEditReason && reasonValid);
  const canApprove = Boolean(canEditReason && reasonValid && riskOk);

  const blockingReasons: string[] = [];

  if (!isIdentityReady || !principal) {
    blockingReasons.push(
      identityState.status === "loading"
        ? "Verifying your identity before enabling actions."
        : "Unable to verify your identity; actions are disabled.",
    );
  } else if (isEmployee) {
    blockingReasons.push("Employee contributors cannot approve, reject, or escalate formal recommendations. Use My Submissions to submit observations.");
  } else if (isViewer) {
    blockingReasons.push("Viewer accounts are strictly read-only.");
  } else if (!inCategoryScope) {
    blockingReasons.push(`Your account is not authorized for category "${rec.category ?? "unknown"}".`);
  } else if (!isPending) {
    blockingReasons.push(`Recommendation is in terminal state (${displayStatus.label}).`);
  } else {
    if (hasPersistedOpenEscalation) {
      blockingReasons.push(
        isDirector
          ? "Open Team Review escalation — complete the director decision exclusively inside Team Review."
          : "Awaiting Category Director Review — Pricing Manager cannot take another decision on this recommendation.",
      );
    } else if (isManualPendingEscalation) {
      blockingReasons.push(
        "Manual-intake recommendation requires Category Director sign-off. Send for team review to create the formal Team Review escalation record.",
      );
    } else if (isLegacyUnreconciled) {
      blockingReasons.push(
        "LEGACY_ESCALATION_REQUIRES_RECONCILIATION: escalation_required is true, but no persisted collaboration.team_escalation record exists. Submitting manager, reason, and timestamp are unavailable.",
      );
    } else {
      if (requiresRiskAck && !riskAcknowledged) {
        blockingReasons.push("Acknowledge unvalidated assumptions or incomplete financial evidence to enable Approve.");
      }
      if (!reasonValid) {
        blockingReasons.push("Enter a decision reason (3–500 characters) to enable Approve / Reject.");
      }
    }
    if (rec.stock_feasible === false && feasibility.reasonCodes.includes("INVENTORY_SHORTAGE")) {
      blockingReasons.push("Operational warning: INVENTORY_SHORTAGE — action is marked operationally infeasible.");
    }
  }

  // Escalation button visibility:
  // - Shown ONLY to Pricing Manager when pending, in scope, and neither escalated nor legacy-unreconciled.
  // - Never shown to Category Director on escalation_required records (backend blocks director self-escalation).
  const hasEscalatePermission = perms.has("escalate_recommendation") || isManager;
  const showEscalate = Boolean(
    isPending &&
      isIdentityReady &&
      principal &&
      inCategoryScope &&
      hasEscalatePermission &&
      !isEmployee &&
      !isViewer &&
      !(isDirector && Boolean(rec.escalation_required)) &&
      !isAlreadyEscalated &&
      !effectiveOpen,
  );

  // Team Review link: ONLY when a genuine persisted OPEN escalation exists.
  const showTeamReviewLink = Boolean(hasPersistedOpenEscalation && (isDirector || isManager));

  const showDecisionControls = Boolean(isPending && hasDecisionRole && inCategoryScope && !blockedOnDecisionsPage);
  const showDecisionReasonForm = showDecisionControls;
  const showSubmissionsLink = Boolean(isEmployee);

  let nextActionLabel = "No action available";
  if (!isPending) {
    nextActionLabel = `No action required (${displayStatus.label})`;
  } else if (isEmployee) {
    nextActionLabel = "Submit supporting observations via My Submissions";
  } else if (isViewer) {
    nextActionLabel = "Read-only inspection";
  } else if (!inCategoryScope && principal) {
    nextActionLabel = "Outside your authorized category scope";
  } else if (hasPersistedOpenEscalation && isDirector) {
    nextActionLabel = "Open Team Review to complete director decision";
  } else if (hasPersistedOpenEscalation && isManager) {
    nextActionLabel = "Track Team Review (awaiting Category Director)";
  } else if (isManualPendingEscalation && isManager) {
    nextActionLabel = "Send for team review to route this manual-intake recommendation to the Category Director";
  } else if (isManualPendingEscalation && isDirector) {
    nextActionLabel = "Awaiting Pricing Manager escalation into Team Review";
  } else if (isLegacyUnreconciled) {
    nextActionLabel = "Reconcile legacy escalation record before deciding";
  } else if (isManager) {
    nextActionLabel = "Enter a decision reason to Approve / Reject, or Send for team review";
  } else if (isDirector) {
    nextActionLabel = "Enter a decision reason to Approve / Reject";
  }

  return {
    displayStatus,
    approvalAuthority,
    financial,
    feasibility,
    isAlreadyEscalated,
    requiresRiskAck,
    showDecisionControls,
    showDecisionReasonForm,
    showEscalate,
    showTeamReviewLink,
    showSubmissionsLink,
    canApprove,
    canReject,
    canEditReason,
    canAckRisk,
    canEscalate: showEscalate && !busy,
    blockingReasons,
    nextActionLabel,
  };
}
