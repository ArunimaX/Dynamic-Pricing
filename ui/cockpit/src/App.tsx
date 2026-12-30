import { useCallback, useEffect, useMemo, useState } from "react";
import { api } from "./api";
import { AuthProvider, useAuth } from "./auth/AuthProvider";
import { Toasts } from "./components";
import { WorkspaceShell } from "./components/WorkspaceShell";
import type { WorkspaceSection } from "./components/WorkspaceSidebar";
import { deriveIdentityState, validateDemoPrincipalSelection } from "./lib/identityState";
import { parseCommercialSummary } from "./lib/summaryState";
import { parseDecisionRouteId } from "./lib/todoNavigation";
import { Analytics } from "./pages/Analytics";
import { Decisions } from "./pages/Decisions";
import { History } from "./pages/History";
import { Messages } from "./pages/Messages";
import { Notifications } from "./pages/Notifications";
import { ReviewQueue } from "./pages/ReviewQueue";
import { Submissions } from "./pages/Submissions";
import { TeamReview } from "./pages/TeamReview";
import { TodoList } from "./pages/TodoList";
import { useApi, useNow } from "./useApi";

// Routes: #/decisions · #/decisions/<id> · #/submissions · #/review-queue · #/team-review · #/history · #/notifications · #/todo · #/analytics · #/messages
function useHash() {
  const [hash, setHash] = useState(location.hash || "#/decisions");
  useEffect(() => {
    const on = () => setHash(location.hash || "#/decisions");
    addEventListener("hashchange", on);
    return () => removeEventListener("hashchange", on);
  }, []);
  return hash;
}

function resolveSection(hash: string): WorkspaceSection {
  if (hash.startsWith("#/submissions")) return "submissions";
  if (hash.startsWith("#/review-queue")) return "review_queue";
  if (hash.startsWith("#/team-review")) return "team_review";
  if (hash.startsWith("#/history")) return "history";
  if (hash.startsWith("#/notifications")) return "notifications";
  if (hash.startsWith("#/todo")) return "todo";
  if (hash.startsWith("#/analytics")) return "analytics";
  if (hash.startsWith("#/messages")) return "messages";
  return "decisions";
}

function AuthenticatedCockpit() {
  const auth = useAuth();
  const hash = useHash();
  const [identityEpoch, setIdentityEpoch] = useState(0);
  const [identityVerifying, setIdentityVerifying] = useState(false);

  const health = useApi(() => api.health(), [], 10_000);
  const me = useApi(() => api.me(), [identityEpoch, auth.activeDemoPrincipal ?? ""]);
  const compRecs = useApi(() => api.recommendations("PENDING"), [identityEpoch], 15_000);
  const commSum = useApi(() => api.commercial.summary(), [identityEpoch], 15_000);
  const cmdSum = useApi(() => api.commodity.summary(), [identityEpoch], 15_000);
  const invSum = useApi(() => api.inventory.summary(), [identityEpoch], 15_000);
  const now = useNow(1000);
  const commRecId = parseDecisionRouteId(hash);
  const section = resolveSection(hash);

  const identityState = useMemo(() => {
    const derived = deriveIdentityState({
      loading: me.loading || identityVerifying,
      rawData: identityVerifying ? null : me.data,
      error: me.error,
      errorKind: me.errorKind,
    });
    // Never expose demo switching outside explicit demo mode.
    if (auth.mode !== "demo") {
      return { ...derived, demoSwitchingAllowed: false, availableDemoPrincipals: [] };
    }
    return derived;
  }, [me.loading, identityVerifying, me.data, me.error, me.errorKind, auth.mode]);

  const reloadMe = me.reload;
  const handleRetryIdentity = useCallback(() => {
    setIdentityVerifying(true);
    reloadMe().finally(() => setIdentityVerifying(false));
  }, [reloadMe]);

  const handleSwitchDemoPrincipal = useCallback(
    (nextPrincipal: string) => {
      if (auth.mode !== "demo") return;
      const check = validateDemoPrincipalSelection(nextPrincipal, identityState);
      if (!check.valid || !check.value) return;
      if (!auth.switchDemoPrincipal(check.value)) return;
      // Bump epoch so every identity-dependent hook clears previous-identity data and reloads.
      setIdentityEpoch((e) => e + 1);
    },
    [auth, identityState],
  );

  const compPending =
    compRecs.data && !compRecs.error && Array.isArray(compRecs.data) ? compRecs.data.length : null;
  const commParsed = commSum.data && !commSum.error ? parseCommercialSummary(commSum.data) : null;
  const commPending = commParsed?.pending ?? null;
  const cmdPending =
    cmdSum.data && !cmdSum.error && cmdSum.data.by_status && typeof cmdSum.data.by_status === "object"
      ? (typeof cmdSum.data.by_status.PENDING === "number" ? cmdSum.data.by_status.PENDING : 0)
      : null;
  const invPending =
    invSum.data && !invSum.error && invSum.data.by_status && typeof invSum.data.by_status === "object"
      ? (typeof invSum.data.by_status.PENDING === "number" ? invSum.data.by_status.PENDING : 0)
      : null;

  const allPendingLoaded =
    compPending !== null && commPending !== null && cmdPending !== null && invPending !== null;
  const totalPending = allPendingLoaded
    ? compPending + commPending + cmdPending + invPending
    : null;

  const pendingTitle = allPendingLoaded
    ? `Pending reviews — Commercial: ${commPending}, Commodity: ${cmdPending}, Inventory: ${invPending}, Competitive (legacy): ${compPending}`
    : "Some pending queue counts are unavailable";

  return (
    <>
      <WorkspaceShell
        active={section}
        pendingCount={totalPending}
        pendingTitle={pendingTitle}
        permissions={identityState.principal?.permissions}
        principal={identityState.principal}
        identityState={identityState}
        authMode={auth.mode}
        accountLabel={auth.accountLabel}
        onSignOut={auth.mode === "oidc" ? () => { void auth.logout(); } : undefined}
        onRetryIdentity={handleRetryIdentity}
        onSwitchDemoPrincipal={auth.mode === "demo" ? handleSwitchDemoPrincipal : undefined}
        liveError={Boolean(health.error)}
        updatedAt={health.updatedAt}
        latestDataDate={health.data?.latest_data_date ?? null}
        now={now}
      >
        {section === "decisions" && (
          <Decisions
            key={identityEpoch}
            principal={identityState.principal}
            identityState={identityState}
            onIdentityInvalidated={handleRetryIdentity}
            selectedId={commRecId}
          />
        )}

        {section === "submissions" && (
          <Submissions key={identityEpoch} principal={identityState.principal} />
        )}

        {section === "review_queue" && (
          <ReviewQueue key={identityEpoch} principal={identityState.principal} />
        )}

        {section === "team_review" && (
          <TeamReview key={identityEpoch} principal={identityState.principal} />
        )}

        {section === "history" && <History key={identityEpoch} />}

        {section === "notifications" && (
          <Notifications key={identityEpoch} principal={identityState.principal} />
        )}

        {section === "todo" && <TodoList key={identityEpoch} />}

        {section === "analytics" && <Analytics key={identityEpoch} />}

        {section === "messages" && <Messages />}
      </WorkspaceShell>
      <Toasts />
    </>
  );
}

function AuthGate() {
  const auth = useAuth();

  if (auth.status === "ready") {
    return <AuthenticatedCockpit />;
  }

  return (
    <div className="tw-scope flex min-h-screen w-full items-center justify-center bg-[#f9fafc] px-[20px] text-[#171e31]">
      <div className="flex w-full max-w-[460px] flex-col gap-[14px] rounded-[12px] border border-solid border-[#e2e7f0] bg-white px-[28px] py-[28px]">
        <p className="text-[11px] font-semibold tracking-[1.2px] text-[#596275]">
          DYNAMIC PRICING · UC4 COCKPIT
        </p>

        {auth.status === "initializing" && (
          <>
            <h1 className="text-[22px] font-semibold leading-[28px]">Checking authentication…</h1>
            <p className="text-[14px] leading-[20px] text-[#536075]">
              Verifying workspace authentication mode before loading business data.
            </p>
          </>
        )}

        {auth.status === "denied" && (
          <>
            <h1 className="text-[22px] font-semibold leading-[28px]">Access restricted</h1>
            <p className="text-[14px] leading-[20px] text-[#536075]">
              This API is running in <strong>deny</strong> mode (AUTH_MODE=deny). Protected business data is disabled. Contact your administrator or switch to an authorized mode.
            </p>
          </>
        )}

        {auth.status === "unauthenticated" && (
          <>
            <h1 className="text-[22px] font-semibold leading-[28px]">Sign in required</h1>
            <p className="text-[14px] leading-[20px] text-[#536075]">
              Sign in with your Microsoft Entra ID account to access the UC4 Commercial Cockpit.
            </p>
            <button
              type="button"
              onClick={() => { void auth.login(); }}
              className="mt-[4px] cursor-pointer rounded-[8px] border-0 bg-[#3b4db6] px-[16px] py-[10px] text-[14px] font-semibold text-white hover:bg-[#3141a0]"
            >
              Sign in with Microsoft
            </button>
          </>
        )}

        {auth.status === "error" && (
          <>
            <h1 className="text-[22px] font-semibold leading-[28px]">Authentication unavailable</h1>
            <p role="alert" className="rounded-[8px] border border-solid border-[#ebcdd3] bg-[#fdf2f4] p-[12px] text-[13px] leading-[19px] text-[#a13447]">
              {auth.errorMessage ?? "Unable to initialize authentication."}
            </p>
            <button
              type="button"
              onClick={auth.retryBootstrap}
              className="self-start cursor-pointer rounded-[8px] border border-solid border-[#e2e7f0] bg-white px-[14px] py-[8px] text-[13px] font-semibold text-[#293d9e] hover:bg-[#f2f4ff]"
            >
              Retry
            </button>
          </>
        )}
      </div>
    </div>
  );
}

export function App() {
  return (
    <AuthProvider>
      <AuthGate />
    </AuthProvider>
  );
}
