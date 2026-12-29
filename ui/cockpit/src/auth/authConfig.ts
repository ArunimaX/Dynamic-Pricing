/**
 * Pure, zero-DOM dual-mode frontend authentication configuration helpers (Phase 7B-2).
 * Tested directly with `node --test`.
 */

export type FrontendAuthMode = "demo" | "deny" | "oidc";

export interface FrontendAuthEnv {
  VITE_AUTH_MODE?: string;
  VITE_ENTRA_CLIENT_ID?: string;
  VITE_ENTRA_TENANT_ID?: string;
  VITE_ENTRA_API_SCOPE?: string;
  VITE_API_BASE_URL?: string;
  VITE_ENTRA_REDIRECT_URI?: string;
}

export interface ParsedFrontendAuthConfig {
  configuredMode: FrontendAuthMode | null;
  clientId: string;
  tenantId: string;
  apiScope: string;
  apiBaseUrl: string;
  redirectUri: string;
  configError: string | null;
}

export interface BackendAuthBootstrap {
  auth_mode: FrontendAuthMode;
  available_demo_principals?: string[];
}

const VALID_MODES = new Set<string>(["demo", "deny", "oidc"]);

export function resolveFrontendAuthConfig(
  env: FrontendAuthEnv,
  defaultOrigin = "http://localhost:5173",
): ParsedFrontendAuthConfig {
  const rawMode = (env.VITE_AUTH_MODE ?? "").trim().toLowerCase();
  const configuredMode = rawMode ? (VALID_MODES.has(rawMode) ? (rawMode as FrontendAuthMode) : null) : null;
  const clientId = (env.VITE_ENTRA_CLIENT_ID ?? "").trim();
  const tenantId = (env.VITE_ENTRA_TENANT_ID ?? "").trim();
  const apiScope = (env.VITE_ENTRA_API_SCOPE ?? "").trim();
  const apiBaseUrl = (env.VITE_API_BASE_URL ?? "").trim().replace(/\/+$/, "");
  const redirectUri = (env.VITE_ENTRA_REDIRECT_URI ?? "").trim() || defaultOrigin;

  let configError: string | null = null;
  if (rawMode && !configuredMode) {
    configError = `Invalid VITE_AUTH_MODE "${rawMode}". Expected demo, deny, or oidc.`;
  } else if (configuredMode === "oidc") {
    const missing: string[] = [];
    if (!clientId) missing.push("VITE_ENTRA_CLIENT_ID");
    if (!tenantId) missing.push("VITE_ENTRA_TENANT_ID");
    if (!apiScope) missing.push("VITE_ENTRA_API_SCOPE");
    if (missing.length > 0) {
      configError = `Incomplete OIDC frontend configuration: missing ${missing.join(", ")}.`;
    }
  }

  return {
    configuredMode,
    clientId,
    tenantId,
    apiScope,
    apiBaseUrl,
    redirectUri,
    configError,
  };
}

export function parseBackendAuthBootstrap(raw: unknown): {
  valid: boolean;
  config: BackendAuthBootstrap | null;
  error: string | null;
} {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) {
    return { valid: false, config: null, error: "Malformed /api/auth/config response." };
  }
  const obj = raw as Record<string, unknown>;
  const mode = typeof obj.auth_mode === "string" ? obj.auth_mode.trim().toLowerCase() : "";
  if (!VALID_MODES.has(mode)) {
    return { valid: false, config: null, error: `Unsupported backend auth_mode "${mode}".` };
  }
  const out: BackendAuthBootstrap = { auth_mode: mode as FrontendAuthMode };
  if (mode === "demo") {
    if (!Array.isArray(obj.available_demo_principals)) {
      return {
        valid: false,
        config: null,
        error: "Backend demo auth config is missing available_demo_principals.",
      };
    }
    const clean = obj.available_demo_principals
      .filter((x): x is string => typeof x === "string" && x.trim().length > 0)
      .map((x) => x.trim());
    if (clean.length === 0) {
      return {
        valid: false,
        config: null,
        error: "Backend demo auth config returned an empty available_demo_principals list.",
      };
    }
    out.available_demo_principals = Array.from(new Set(clean));
  }
  return { valid: true, config: out, error: null };
}

/** Fail closed if frontend and backend disagree on authentication mode. */
export function validateAuthModeAlignment(
  configuredMode: FrontendAuthMode | null,
  backendMode: FrontendAuthMode,
): string | null {
  if (configuredMode && configuredMode !== backendMode) {
    return `Authentication mode mismatch: frontend is configured for "${configuredMode}" but backend reports "${backendMode}". Refusing to fall back.`;
  }
  return null;
}

/**
 * Only attach Bearer tokens or demo headers when targeting the configured backend.
 * Prevents accidental token leakage to third-party origins.
 */
export function isSameBackendTarget(requestUrl: string, apiBaseUrl: string): boolean {
  const trimmed = requestUrl.trim();
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) {
    return true;
  }
  if (!apiBaseUrl) {
    return false;
  }
  try {
    const req = new URL(trimmed);
    const base = new URL(apiBaseUrl);
    return req.origin === base.origin;
  } catch {
    return false;
  }
}

export function buildMsalConfiguration(cfg: ParsedFrontendAuthConfig) {
  return {
    auth: {
      clientId: cfg.clientId,
      authority: `https://login.microsoftonline.com/${cfg.tenantId}`,
      redirectUri: cfg.redirectUri,
      postLogoutRedirectUri: cfg.redirectUri,
      navigateToLoginRequestUrl: false,
    },
    cache: {
      // Session-scoped cache limits exposure vs localStorage and never stores tokens in custom app storage.
      cacheLocation: "sessionStorage" as const,
      storeAuthStateInCookie: false,
    },
  };
}
