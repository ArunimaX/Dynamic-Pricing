import { useEffect, useState } from "react";
import { api } from "./api";
import { Toasts } from "./components";
import { WorkspaceShell } from "./components/WorkspaceShell";
import type { WorkspaceSection } from "./components/WorkspaceSidebar";
import { Decisions } from "./pages/Decisions";
import { History } from "./pages/History";
import { Messages } from "./pages/Messages";
import { Notifications } from "./pages/Notifications";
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
  if (hash.startsWith("#/history")) return "history";
  if (hash.startsWith("#/notifications")) return "notifications";
  if (hash.startsWith("#/todo")) return "todo";
  if (hash.startsWith("#/messages")) return "messages";
  return "decisions";
}

export function App() {
  const hash = useHash();
  const health = useApi(() => api.health(), [], 10_000);
  const me = useApi(() => api.me(), []);
  const commSum = useApi(() => api.commercial.summary(), [], 15_000);
  const cmdSum = useApi(() => api.commodity.summary(), [], 15_000);
  const invSum = useApi(() => api.inventory.summary(), [], 15_000);
  const now = useNow(1000);
  const commRec = hash.match(/^#\/decisions\/([0-9a-f-]{36})$/);
  const section = resolveSection(hash);

  const compPending = health.data?.pending_recommendations ?? null;
  const commPending = commSum.data?.by_status?.PENDING ?? null;
  const cmdPending = cmdSum.data?.by_status?.PENDING ?? null;
  const invPending = invSum.data?.by_status?.PENDING ?? null;

  const totalPending =
    compPending !== null
      ? compPending + (commPending ?? 0) + (cmdPending ?? 0) + (invPending ?? 0)
      : null;

  const pendingTitle =
    totalPending !== null
      ? `Pending reviews — Commercial: ${commPending ?? 0}, Commodity: ${cmdPending ?? 0}, Inventory: ${invPending ?? 0}, Competitive (legacy): ${compPending}`
      : undefined;

  return (
    <>
      <WorkspaceShell
        active={section}
        pendingCount={totalPending}
        pendingTitle={pendingTitle}
        principal={me.data}
        liveError={Boolean(health.error)}
        updatedAt={health.updatedAt}
        latestDataDate={health.data?.latest_data_date ?? null}
        now={now}
      >
        {section === "decisions" && (
          <Decisions principal={me.data} selectedId={commRec ? commRec[1] : null} />
        )}

        {section === "history" && <History />}

        {section === "notifications" && <Notifications />}

        {section === "todo" && <TodoList />}

        {section === "messages" && <Messages />}
      </WorkspaceShell>
      <Toasts />
    </>
  );
}
