import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  api,
  clearDemoPrincipal,
  configureApiAuth,
  getDemoPrincipal,
  setDemoPrincipal,
} from "../api";
import {
  buildMsalConfiguration,
  parseBackendAuthBootstrap,
  resolveFrontendAuthConfig,
  validateAuthModeAlignment,
  type FrontendAuthMode,
} from "./authConfig";

export type AuthBootstrapStatus =
  | "initializing"
  | "ready"
  | "unauthenticated"
  | "denied"
  | "error";

export interface AuthContextValue {
  status: AuthBootstrapStatus;
  mode: FrontendAuthMode | null;
  availableDemoPrincipals: string[];
  activeDemoPrincipal: string | null;
  accountLabel: string | null;
  errorMessage: string | null;
  login: () => Promise<void>;
  logout: () => Promise<void>;
  switchDemoPrincipal: (next: string) => boolean;
  retryBootstrap: () => void;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) {
    throw new Error("useAuth must be used inside AuthProvider");
  }
  return ctx;
}

function readViteAuthEnv() {
  const env = import.meta.env ?? {};
  return resolveFrontendAuthConfig(
    {
      VITE_AUTH_MODE: env.VITE_AUTH_MODE,
      VITE_ENTRA_CLIENT_ID: env.VITE_ENTRA_CLIENT_ID,
      VITE_ENTRA_TENANT_ID: env.VITE_ENTRA_TENANT_ID,
      VITE_ENTRA_API_SCOPE: env.VITE_ENTRA_API_SCOPE,
      VITE_API_BASE_URL: env.VITE_API_BASE_URL,
      VITE_ENTRA_REDIRECT_URI: env.VITE_ENTRA_REDIRECT_URI,
    },
    typeof window !== "undefined" ? window.location.origin : "http://localhost:5173",
  );
}

/**
 * Dual-mode AuthProvider (Phase 7B-2):
 * - `demo`: NEVER instantiates MSAL; discovers permitted demo principals from `/api/auth/config`.
 * - `deny`: NEVER instantiates MSAL; blocks anonymous business API calls with a clear restricted state.
 * - `oidc`: Lazily loads `@azure/msal-browser`, handles PKCE redirect once, attaches Bearer tokens only.
 */
export function AuthProvider({ children }: { children: ReactNode }) {
  const cfg = useMemo(() => readViteAuthEnv(), []);
  const [status, setStatus] = useState<AuthBootstrapStatus>("initializing");
  const [mode, setMode] = useState<FrontendAuthMode | null>(null);
  const [availableDemoPrincipals, setAvailableDemoPrincipals] = useState<string[]>([]);
  const [activeDemoPrincipal, setActiveDemoPrincipal] = useState<string | null>(getDemoPrincipal());
  const [accountLabel, setAccountLabel] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  // Kept in refs so MSAL is never serialized into React state or localStorage.
  const msalInstanceRef = useRef<any>(null);
  const msalAccountRef = useRef<any>(null);

  const retryBootstrap = useCallback(() => {
    setErrorMessage(null);
    setStatus("initializing");
    setAttempt((n) => n + 1);
  }, []);

  useEffect(() => {
    let cancelled = false;

    async function bootstrap() {
      if (cfg.configError) {
        if (!cancelled) {
          setErrorMessage(cfg.configError);
          setStatus("error");
        }
        return;
      }

      // Configure base URL before bootstrap fetch so `/api/auth/config` targets the backend.
      configureApiAuth({ mode: "deny", apiBaseUrl: cfg.apiBaseUrl });

      let rawBootstrap: unknown;
      try {
        rawBootstrap = await api.authConfig();
      } catch (err) {
        if (!cancelled) {
          setErrorMessage(
            err instanceof Error ? err.message : "Unable to load authentication configuration.",
          );
          setStatus("error");
        }
        return;
      }

      const parsed = parseBackendAuthBootstrap(rawBootstrap);
      if (!parsed.valid || !parsed.config) {
        if (!cancelled) {
          setErrorMessage(parsed.error ?? "Invalid authentication configuration from backend.");
          setStatus("error");
        }
        return;
      }

      const backendMode = parsed.config.auth_mode;
      const mismatch = validateAuthModeAlignment(cfg.configuredMode, backendMode);
      if (mismatch) {
        if (!cancelled) {
          setMode(backendMode);
          setErrorMessage(mismatch);
          setStatus("error");
        }
        return;
      }

      if (cancelled) return;
      setMode(backendMode);

      // ----- DEMO MODE (no MSAL instantiated) -----
      if (backendMode === "demo") {
        const allowlist = parsed.config.available_demo_principals ?? [];
        setAvailableDemoPrincipals(allowlist);
        const existing = getDemoPrincipal();
        const chosen = existing && allowlist.includes(existing) ? existing : allowlist[0];
        setDemoPrincipal(chosen, allowlist);
        setActiveDemoPrincipal(chosen);
        setAccountLabel(null);
        configureApiAuth({ mode: "demo", apiBaseUrl: cfg.apiBaseUrl });
        setStatus("ready");
        return;
      }

      // ----- DENY MODE (no MSAL instantiated, zero business calls) -----
      if (backendMode === "deny") {
        clearDemoPrincipal();
        setActiveDemoPrincipal(null);
        setAvailableDemoPrincipals([]);
        setAccountLabel(null);
        configureApiAuth({ mode: "deny", apiBaseUrl: cfg.apiBaseUrl });
        setStatus("denied");
        return;
      }

      // ----- OIDC MODE (lazy-load MSAL only here) -----
      clearDemoPrincipal();
      setActiveDemoPrincipal(null);
      setAvailableDemoPrincipals([]);

      if (!cfg.clientId || !cfg.tenantId || !cfg.apiScope) {
        setErrorMessage(
          "Backend requires OIDC authentication, but VITE_ENTRA_CLIENT_ID / VITE_ENTRA_TENANT_ID / VITE_ENTRA_API_SCOPE are not configured.",
        );
        setStatus("error");
        return;
      }

      try {
        const msalBrowser = await import("@azure/msal-browser");
        const instance = new msalBrowser.PublicClientApplication(buildMsalConfiguration(cfg));
        await instance.initialize();
        const redirectResult = await instance.handleRedirectPromise();
        const account =
          redirectResult?.account ??
          instance.getActiveAccount() ??
          instance.getAllAccounts()[0] ??
          null;

        if (account) {
          instance.setActiveAccount(account);
        }

        if (cancelled) return;
        msalInstanceRef.current = instance;
        msalAccountRef.current = account;

        const getAccessToken = async (forceRefresh = false): Promise<string | null> => {
          const active = msalAccountRef.current ?? instance.getActiveAccount();
          if (!active) return null;
          try {
            const resp = await instance.acquireTokenSilent({
              scopes: [cfg.apiScope],
              account: active,
              forceRefresh,
            });
            return resp.accessToken || null;
          } catch {
            // Silent renewal failed; interactive login required. Never log tokens or loop redirects.
            if (!cancelled) {
              setStatus("unauthenticated");
            }
            return null;
          }
        };

        configureApiAuth({
          mode: "oidc",
          apiBaseUrl: cfg.apiBaseUrl,
          getAccessToken,
          onAuthRequired: () => {
            if (!cancelled) setStatus("unauthenticated");
          },
        });

        if (account) {
          setAccountLabel(account.username || account.name || account.localAccountId || "Signed-in user");
          setStatus("ready");
        } else {
          setAccountLabel(null);
          setStatus("unauthenticated");
        }
      } catch (err) {
        if (!cancelled) {
          setErrorMessage(
            err instanceof Error ? err.message : "Failed to initialize Microsoft Entra ID authentication.",
          );
          setStatus("error");
        }
      }
    }

    bootstrap();
    return () => {
      cancelled = true;
    };
  }, [cfg, attempt]);

  const login = useCallback(async () => {
    if (mode !== "oidc" || !msalInstanceRef.current) return;
    await msalInstanceRef.current.loginRedirect({
      scopes: [cfg.apiScope],
      prompt: "select_account",
    });
  }, [mode, cfg.apiScope]);

  const logout = useCallback(async () => {
    if (mode !== "oidc" || !msalInstanceRef.current) return;
    const active = msalAccountRef.current ?? msalInstanceRef.current.getActiveAccount();
    msalAccountRef.current = null;
    setAccountLabel(null);
    setStatus("unauthenticated");
    await msalInstanceRef.current.logoutRedirect({
      account: active ?? undefined,
      postLogoutRedirectUri: cfg.redirectUri,
    });
  }, [mode, cfg.redirectUri]);

  const switchDemoPrincipal = useCallback(
    (next: string): boolean => {
      if (mode !== "demo") return false;
      if (!availableDemoPrincipals.includes(next)) return false;
      const ok = setDemoPrincipal(next, availableDemoPrincipals);
      if (!ok) return false;
      setActiveDemoPrincipal(next);
      return true;
    },
    [mode, availableDemoPrincipals],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      status,
      mode,
      availableDemoPrincipals,
      activeDemoPrincipal,
      accountLabel,
      errorMessage,
      login,
      logout,
      switchDemoPrincipal,
      retryBootstrap,
    }),
    [
      status,
      mode,
      availableDemoPrincipals,
      activeDemoPrincipal,
      accountLabel,
      errorMessage,
      login,
      logout,
      switchDemoPrincipal,
      retryBootstrap,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}
