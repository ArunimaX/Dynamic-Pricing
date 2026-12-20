import { useEffect, useState } from "react";
import { api } from "./api";
import { Audit } from "./pages/Audit";
import { Detail } from "./pages/Detail";
import { Inbox } from "./pages/Inbox";
import { useApi } from "./useApi";

// Tiny hash router: #/  ·  #/rec/<id>  ·  #/audit
function useHash() {
  const [hash, setHash] = useState(location.hash || "#/");
  useEffect(() => {
    const on = () => { setHash(location.hash || "#/"); window.scrollTo(0, 0); };
    addEventListener("hashchange", on);
    return () => removeEventListener("hashchange", on);
  }, []);
  return hash;
}

export function App() {
  const hash = useHash();
  const health = useApi(() => api.health(), [hash]);
  const rec = hash.match(/^#\/rec\/([0-9a-f-]{36})$/);

  return (
    <div className="shell">
      <nav className="topbar">
        <div className="brand"><span className="logo">◆</span> Pricing Cockpit <span className="ver">v1</span></div>
        <a href="#/" className={!hash.startsWith("#/audit") ? "nav active" : "nav"}>
          Inbox{health.data ? <span className="count">{health.data.pending_recommendations}</span> : null}
        </a>
        <a href="#/audit" className={hash.startsWith("#/audit") ? "nav active" : "nav"}>Audit</a>
        <div className="spacer" />
        <div className={`health ${health.error ? "down" : "up"}`}
             title={health.error ?? `Data as of ${health.data?.latest_data_date ?? "?"}`}>
          {health.error ? "API offline" : health.data ? `Data as of ${health.data.latest_data_date}` : "…"}
        </div>
      </nav>
      <main className="content">
        {rec ? <Detail id={rec[1]} /> : hash.startsWith("#/audit") ? <Audit /> : <Inbox />}
      </main>
      <footer className="foot muted tiny">Mock world data · agents propose, policy checks, humans decide</footer>
    </div>
  );
}
