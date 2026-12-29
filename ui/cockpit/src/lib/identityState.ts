/**
 * Pure identity validation, demo-switching authorization gate, and fail-closed
 * write-permission helpers for Phase 8B (UI-05 & UI-06).
 *
 * Zero framework/DOM imports so it runs directly under `node --test`.
 * Matches `infra/auth.py` and `api/main.py` (`GET /api/me`).
 */

export type IdentityStatus = "loading" | "ready" | "error" | "insufficient_scope";

export const ALLOWED_DECISION_ROLES: ReadonlySet<string> = new Set([
  "pricing_manager",
  "category_director",
]);

export const IDENTITY_MESSAGES = {
  loading: "Verifying your identity…",
  error: "Unable to verify your identity. Refresh and try again.",
  insufficientScope: "Your account does not have permission to perform this action.",
  demoContractMissing:
    "Demo identity switching is unavailable because the backend /api/me response does not authoritatively declare demo mode (auth_mode) and permitted demo principals (available_demo_principals).",
} as const;

export interface ValidatedPrincipal {
  actor_id: string;
  role: string;
  allowed_categories: string[] | null;
  allowed_stores?: string[] | null;
  simulated: boolean;
  /** Optional future authoritative backend fields; never assumed when absent. */
  auth_mode?: string;
  available_demo_principals?: string[];
  permissions?: string[];
  org_hierarchy?: {
    approval_authority_level: string;
    managed_categories: string[];
    responsible_manager_by_category: Record<string, string>;
    authorizing_director_by_category: Record<string, string>;
  };
}

export interface ParsedPrincipalResult {
  valid: boolean;
  principal: ValidatedPrincipal | null;
  malformedFields: string[];
  demoSwitchingAllowed: boolean;
  availableDemoPrincipals: string[];
  demoUnavailableReason: string | null;
}

export interface IdentityState {
  status: IdentityStatus;
  principal: ValidatedPrincipal | null;
  errorMessage: string | null;
  malformedFields: string[];
  demoSwitchingAllowed: boolean;
  availableDemoPrincipals: string[];
  demoUnavailableReason: string | null;
}

function isPlainObject(v: unknown): v is Record<string, unknown> {
  return Boolean(v) && typeof v === "object" && !Array.isArray(v);
}

function isNonEmptyString(v: unknown): v is string {
  return typeof v === "string" && v.trim().length > 0;
}

function isValidStringArray(v: unknown): v is string[] {
  return Array.isArray(v) && v.every((item) => isNonEmptyString(item));
}

/**
 * Authoritatively check whether the backend payload allows controlled demo
 * principal switching.
 *
 * Security rule (UI-05):
 *   `simulated: true` alone does NOT prove that identity switching is safe or
 *   supported. The backend must explicitly declare `auth_mode === "demo"`,
 *   `simulated === true`, AND a non-empty `available_demo_principals` allowlist.
 */
export function isDemoSwitchingAuthorized(raw: unknown): {
  allowed: boolean;
  principals: string[];
  reason: string | null;
} {
  if (!isPlainObject(raw)) {
    return { allowed: false, principals: [], reason: IDENTITY_MESSAGES.demoContractMissing };
  }
  if (raw.simulated !== true) {
    return {
      allowed: false,
      principals: [],
      reason: "Identity switching is disabled outside an explicitly simulated demo session.",
    };
  }
  if (typeof raw.auth_mode !== "string" || raw.auth_mode.trim().toLowerCase() !== "demo") {
    return {
      allowed: false,
      principals: [],
      reason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }
  if (!isValidStringArray(raw.available_demo_principals) || raw.available_demo_principals.length === 0) {
    return {
      allowed: false,
      principals: [],
      reason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }
  const unique = Array.from(new Set(raw.available_demo_principals.map((p) => p.trim())));
  return { allowed: true, principals: unique, reason: null };
}

/**
 * Strictly validate a raw `/api/me` JSON response. Fails closed on missing or
 * wrong-typed fields.
 */
export function parsePrincipalResponse(raw: unknown): ParsedPrincipalResult {
  if (!isPlainObject(raw)) {
    return {
      valid: false,
      principal: null,
      malformedFields: ["root"],
      demoSwitchingAllowed: false,
      availableDemoPrincipals: [],
      demoUnavailableReason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }

  const malformedFields: string[] = [];

  if (!isNonEmptyString(raw.actor_id)) {
    malformedFields.push("actor_id");
  }
  if (!isNonEmptyString(raw.role)) {
    malformedFields.push("role");
  }
  if (raw.allowed_categories !== null && !isValidStringArray(raw.allowed_categories)) {
    malformedFields.push("allowed_categories");
  }
  if (typeof raw.simulated !== "boolean") {
    malformedFields.push("simulated");
  }

  if (malformedFields.length > 0) {
    return {
      valid: false,
      principal: null,
      malformedFields,
      demoSwitchingAllowed: false,
      availableDemoPrincipals: [],
      demoUnavailableReason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }

  const demoGate = isDemoSwitchingAuthorized(raw);
  const principal: ValidatedPrincipal = {
    actor_id: (raw.actor_id as string).trim(),
    role: (raw.role as string).trim(),
    allowed_categories:
      raw.allowed_categories === null
        ? null
        : (raw.allowed_categories as string[]).map((c) => c.trim()),
    simulated: raw.simulated as boolean,
  };

  if (typeof raw.auth_mode === "string" && raw.auth_mode.trim().length > 0) {
    principal.auth_mode = raw.auth_mode.trim();
  }
  if (demoGate.allowed) {
    principal.available_demo_principals = demoGate.principals;
  }
  if (isValidStringArray(raw.permissions)) {
    principal.permissions = Array.from(new Set(raw.permissions.map((p) => p.trim())));
  }
  if (raw.allowed_stores === null || isValidStringArray(raw.allowed_stores)) {
    principal.allowed_stores =
      raw.allowed_stores === null
        ? null
        : (raw.allowed_stores as string[]).map((s) => s.trim());
  }
  if (isPlainObject(raw.org_hierarchy)) {
    const oh = raw.org_hierarchy;
    const toStrRecord = (v: unknown): Record<string, string> => {
      if (!isPlainObject(v)) return {};
      const out: Record<string, string> = {};
      for (const [k, val] of Object.entries(v)) {
        if (isNonEmptyString(val)) out[k] = val.trim();
      }
      return out;
    };
    principal.org_hierarchy = {
      approval_authority_level: isNonEmptyString(oh.approval_authority_level)
        ? oh.approval_authority_level.trim()
        : "NONE",
      managed_categories: isValidStringArray(oh.managed_categories)
        ? oh.managed_categories.map((c) => c.trim())
        : [],
      responsible_manager_by_category: toStrRecord(oh.responsible_manager_by_category),
      authorizing_director_by_category: toStrRecord(oh.authorizing_director_by_category),
    };
  }

  return {
    valid: true,
    principal,
    malformedFields: [],
    demoSwitchingAllowed: demoGate.allowed,
    availableDemoPrincipals: demoGate.principals,
    demoUnavailableReason: demoGate.reason,
  };
}

/**
 * Derive the centralized application identity state from the `/api/me` request.
 * Always fails closed:
 * - Loading without valid response -> `loading`
 * - Any error (including refresh failure after prior success!) -> `error`
 * - Missing/malformed response -> `error`
 * - Non-decision role (e.g. `viewer`) -> `insufficient_scope`
 */
export function deriveIdentityState(input: {
  loading: boolean;
  rawData: unknown;
  error: string | null;
  errorKind?: string | null;
}): IdentityState {
  // Any error immediately invalidates identity and disables writes (fail closed).
  if (input.error) {
    return {
      status: "error",
      principal: null,
      errorMessage: IDENTITY_MESSAGES.error,
      malformedFields: [],
      demoSwitchingAllowed: false,
      availableDemoPrincipals: [],
      demoUnavailableReason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }

  if (input.loading && (input.rawData === null || input.rawData === undefined)) {
    return {
      status: "loading",
      principal: null,
      errorMessage: null,
      malformedFields: [],
      demoSwitchingAllowed: false,
      availableDemoPrincipals: [],
      demoUnavailableReason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }

  if (input.rawData === null || input.rawData === undefined) {
    return {
      status: "error",
      principal: null,
      errorMessage: IDENTITY_MESSAGES.error,
      malformedFields: ["root"],
      demoSwitchingAllowed: false,
      availableDemoPrincipals: [],
      demoUnavailableReason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }

  const parsed = parsePrincipalResponse(input.rawData);
  if (!parsed.valid || !parsed.principal) {
    return {
      status: "error",
      principal: null,
      errorMessage: IDENTITY_MESSAGES.error,
      malformedFields: parsed.malformedFields,
      demoSwitchingAllowed: false,
      availableDemoPrincipals: [],
      demoUnavailableReason: parsed.demoUnavailableReason,
    };
  }

  const status: IdentityStatus = ALLOWED_DECISION_ROLES.has(parsed.principal.role)
    ? "ready"
    : "insufficient_scope";

  return {
    status,
    principal: parsed.principal,
    errorMessage: status === "insufficient_scope" ? IDENTITY_MESSAGES.insufficientScope : null,
    malformedFields: [],
    demoSwitchingAllowed: parsed.demoSwitchingAllowed,
    availableDemoPrincipals: parsed.availableDemoPrincipals,
    demoUnavailableReason: parsed.demoUnavailableReason,
  };
}

/**
 * Validate whether a requested demo principal change is strictly permitted.
 * Rejects arbitrary user-supplied strings and blocks switching outside an
 * authoritative demo contract.
 */
export function validateDemoPrincipalSelection(
  candidate: unknown,
  identityState: Pick<IdentityState, "demoSwitchingAllowed" | "availableDemoPrincipals">,
): { valid: boolean; value: string | null; reason: string | null } {
  if (!identityState.demoSwitchingAllowed) {
    return {
      valid: false,
      value: null,
      reason: IDENTITY_MESSAGES.demoContractMissing,
    };
  }
  if (!isNonEmptyString(candidate)) {
    return {
      valid: false,
      value: null,
      reason: "A permitted demo principal must be selected.",
    };
  }
  const trimmed = candidate.trim();
  if (!identityState.availableDemoPrincipals.includes(trimmed)) {
    return {
      valid: false,
      value: null,
      reason: `Principal "${trimmed}" is not in the backend-approved demo allowlist.`,
    };
  }
  return { valid: true, value: trimmed, reason: null };
}

export interface WriteTargetContext {
  category?: string | null;
  status?: string | null;
  expired?: boolean;
  approvable?: boolean;
  escalationRequired?: boolean;
  requiresRiskAck?: boolean;
  riskAcknowledged?: boolean;
  reasonValid?: boolean;
  busy?: boolean;
}

export interface WritePermissions {
  identityStatus: IdentityStatus;
  hasDecisionRole: boolean;
  hasCategoryScope: boolean;
  needsDirectorForApproval: boolean;
  canEditReason: boolean;
  canAckRisk: boolean;
  canApprove: boolean;
  canReject: boolean;
  blockReason:
    | null
    | "identity_loading"
    | "identity_error"
    | "role_denied"
    | "category_denied"
    | "not_pending"
    | "expired"
    | "not_approvable"
    | "director_required"
    | "reason_invalid"
    | "risk_ack_required"
    | "busy";
  userMessage: string | null;
}

/**
 * Pure, fail-closed write permission derivation for Approve/Reject controls and
 * direct submit handlers. Backend authorization remains authoritative.
 */
export function deriveWritePermissions(
  identityState: IdentityState,
  target: WriteTargetContext,
): WritePermissions {
  const deniedBase = (
    identityStatus: IdentityStatus,
    blockReason: WritePermissions["blockReason"],
    userMessage: string | null,
    extras?: Partial<Pick<WritePermissions, "hasDecisionRole" | "hasCategoryScope" | "needsDirectorForApproval">>,
  ): WritePermissions => ({
    identityStatus,
    hasDecisionRole: extras?.hasDecisionRole ?? false,
    hasCategoryScope: extras?.hasCategoryScope ?? false,
    needsDirectorForApproval: extras?.needsDirectorForApproval ?? false,
    canEditReason: false,
    canAckRisk: false,
    canApprove: false,
    canReject: false,
    blockReason,
    userMessage,
  });

  if (identityState.status === "loading") {
    return deniedBase("loading", "identity_loading", IDENTITY_MESSAGES.loading);
  }

  if (identityState.status === "error" || !identityState.principal) {
    return deniedBase("error", "identity_error", IDENTITY_MESSAGES.error);
  }

  const principal = identityState.principal;
  const hasDecisionRole = ALLOWED_DECISION_ROLES.has(principal.role);
  if (!hasDecisionRole || identityState.status === "insufficient_scope") {
    return deniedBase("insufficient_scope", "role_denied", IDENTITY_MESSAGES.insufficientScope, {
      hasDecisionRole: false,
      hasCategoryScope: false,
    });
  }

  // Category scope check: null means unrestricted; array requires exact non-empty match.
  let hasCategoryScope = true;
  if (principal.allowed_categories !== null) {
    const targetCategory = typeof target.category === "string" ? target.category.trim() : "";
    hasCategoryScope =
      targetCategory.length > 0 && principal.allowed_categories.includes(targetCategory);
  }

  if (!hasCategoryScope) {
    return deniedBase("insufficient_scope", "category_denied", IDENTITY_MESSAGES.insufficientScope, {
      hasDecisionRole: true,
      hasCategoryScope: false,
    });
  }

  const isPending = (target.status ?? "PENDING") === "PENDING";
  const isExpired = Boolean(target.expired);
  const busy = Boolean(target.busy);

  if (isExpired) {
    return deniedBase("ready", "expired", null, { hasDecisionRole: true, hasCategoryScope: true });
  }
  if (!isPending) {
    return deniedBase("ready", "not_pending", null, { hasDecisionRole: true, hasCategoryScope: true });
  }

  const needsDirectorForApproval =
    Boolean(target.escalationRequired) && principal.role !== "category_director";
  const reasonValid = Boolean(target.reasonValid);
  const riskOk = !target.requiresRiskAck || Boolean(target.riskAcknowledged);
  const approvable = target.approvable !== false;

  const canReject = !busy && reasonValid;
  const canApprove =
    !busy && reasonValid && approvable && !needsDirectorForApproval && riskOk;
  const canEditReason = !busy;
  const canAckRisk = !busy && approvable && !needsDirectorForApproval && Boolean(target.requiresRiskAck);

  let blockReason: WritePermissions["blockReason"] = null;
  if (busy) blockReason = "busy";
  else if (!approvable) blockReason = "not_approvable";
  else if (needsDirectorForApproval) blockReason = "director_required";
  else if (!riskOk) blockReason = "risk_ack_required";
  else if (!reasonValid) blockReason = "reason_invalid";

  return {
    identityStatus: "ready",
    hasDecisionRole: true,
    hasCategoryScope: true,
    needsDirectorForApproval,
    canEditReason,
    canAckRisk,
    canApprove,
    canReject,
    blockReason,
    userMessage: null,
  };
}

/** Fail-closed fallback state when a legacy/unmounted component lacks identity props. */
export const FAIL_CLOSED_IDENTITY_STATE: IdentityState = {
  status: "error",
  principal: null,
  errorMessage: IDENTITY_MESSAGES.error,
  malformedFields: [],
  demoSwitchingAllowed: false,
  availableDemoPrincipals: [],
  demoUnavailableReason: IDENTITY_MESSAGES.demoContractMissing,
};
