import { useCallback, useEffect, useMemo, useState } from "react";
import { api, setDemoPrincipal } from "./api";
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
import { Promotions } from "./pages/Promotions";
import { TodoList } from "./pages/TodoList";
import { useApi, useNow } from "./useApi";

// Routes: #/decisions · #/decisions/<id> · #/history · #/notifications · #/todo · #/messages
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
  if (hash.startsWith("#/promotions")) return "promotions";
  if (hash.startsWith("#/history")) return "history";
  if (hash.startsWith("#/notifications")) return "notifications";
  if (hash.startsWith("#/todo")) return "todo";
  if (hash.startsWith("#/analytics")) return "analytics";
  if (hash.startsWith("#/messages")) return "messages";
  return "decisions";
}

export function App() {
  const hash = useHash();
  const [identityEpoch, setIdentityEpoch] = useState(0);
  const [identityVerifying, setIdentityVerifying] = useState(false);

  const health = useApi(() => api.health(), [], 10_000);
  const me = useApi(() => api.me(), [identityEpoch]);
  const commSum = useApi(() => api.commercial.summary(), [identityEpoch], 15_000);
  const cmdSum = useApi(() => api.commodity.summary(), [identityEpoch], 15_000);
  const invSum = useApi(() => api.inventory.summary(), [identityEpoch], 15_000);
  const now = useNow(1000);
  const commRecId = parseDecisionRouteId(hash);
  const section = resolveSection(hash);

  const identityState = useMemo(
    () =>
      deriveIdentityState({
        loading: me.loading || identityVerifying,
        rawData: identityVerifying ? null : me.data,
        error: me.error,
        errorKind: me.errorKind,
      }),
    [me.loading, identityVerifying, me.data, me.error, me.errorKind],
  );

  const reloadMe = me.reload;
  const handleRetryIdentity = useCallback(() => {
    setIdentityVerifying(true);
    reloadMe().finally(() => setIdentityVerifying(false));
  }, [reloadMe]);

  const handleSwitchDemoPrincipal = useCallback(
    (nextPrincipal: string) => {
      const check = validateDemoPrincipalSelection(nextPrincipal, identityState);
      if (!check.valid || !check.value) return;
      const updated = setDemoPrincipal(check.value, identityState.availableDemoPrincipals);
      if (!updated) return;
      // Bump epoch so every identity-dependent hook clears previous-identity data and reloads.
      setIdentityEpoch((e) => e + 1);
    },
    [identityState],
  );

  const compPending = health.data && !health.error && typeof health.data.pending_recommendations === "number" ? health.data.pending_recommendations : null;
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
        principal={identityState.principal}
        identityState={identityState}
        onRetryIdentity={handleRetryIdentity}
        onSwitchDemoPrincipal={handleSwitchDemoPrincipal}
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

        {section === "promotions" && (
          <Promotions key={identityEpoch} identityState={identityState} />
        )}

        {section === "history" && <History key={identityEpoch} />}

        {section === "notifications" && <Notifications key={identityEpoch} />}

        {section === "todo" && <TodoList key={identityEpoch} />}

        {section === "analytics" && <Analytics key={identityEpoch} />}

        {section === "messages" && <Messages />}
      </WorkspaceShell>
      <Toasts />
    </>
  );
}
