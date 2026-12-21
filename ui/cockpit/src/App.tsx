import { useEffect, useState } from "react";
import { api } from "./api";
import { Toasts } from "./components";
import { ago } from "./format";
import { History } from "./pages/History";
import { Review } from "./pages/Review";
import { useApi, useNow } from "./useApi";

// Routes: #/review · #/decided · #/rec/<id> · #/history
function useHash() {
  const [hash, setHash] = useState(location.hash || "#/review");
  useEffect(() => {
    const on = () => setHash(location.hash || "#/review");
    addEventListener("hashchange", on);
    return () => removeEventListener("hashchange", on);
  }, []);
  return hash;
}

const HOW = [
  ["We watch competitors", "Their shelf prices are checked every day."],
  ["We spot real gaps", "Only when our unit price stays above a rival for consecutive calendar days."],
  ["We test the options", "Keep, match or go lower: conditional model scenarios with exact policy checks."],
  ["You decide", "Decision recorded. No store price changed."],
];

function HowItWorks({ onClose }: { onClose: () => void }) {
  return (
    <div className="how" role="note" aria-label="How it works">
      {HOW.map(([title, text], i) => (
        <div key={title} className="how-step">
          <span className="how-n">{i + 1}</span>
          <div><b>{title}</b><span>{text}</span></div>
        </div>
      ))}
      <button className="how-close" aria-label="Hide how it works" onClick={onClose}>×</button>
    </div>
  );
}

export function App() {
  const hash = useHash();
  const health = useApi(() => api.health(), [], 10_000);
  const me = useApi(() => api.me(), []);
  const now = useNow(1000);
  const [showHow, setShowHow] = useState(localStorage.getItem("hideHow") !== "1");
  const rec = hash.match(/^#\/rec\/([0-9a-f-]{36})$/);
  const page = hash.startsWith("#/history") ? "history" : "review";

  const toggleHow = (show: boolean) => { setShowHow(show); localStorage.setItem("hideHow", show ? "0" : "1"); };

  return (
    <>
      <header className="topbar">
        <div className="brand"><span className="brand-mark">£</span>Pricing Assistant</div>
        <a href="#/review" className={`nav ${page === "review" ? "active" : ""}`}>
          Decisions {health.data ? <span className="count">{health.data.pending_recommendations}</span> : null}
        </a>
        <a href="#/history" className={`nav ${page === "history" ? "active" : ""}`}>History</a>
        <div className="spacer" />
        {me.data?.simulated && (
          <span className="tag soft" style={{ marginRight: 10 }}
                title="Local demo identity only — not real authentication">
            Simulated demo · {me.data.actor_id}
          </span>
        )}
        {!showHow && <button className="icon-btn" onClick={() => toggleHow(true)}>How it works</button>}
        <div className={`live ${health.error ? "off" : ""}`} style={{ marginLeft: 14 }}
             title={health.data ? `Prices as of ${health.data.latest_data_date}` : undefined}>
          <span className="live-dot" />
          {health.error ? "Offline · retrying" : health.updatedAt ? `Live · updated ${ago(health.updatedAt, now)}` : "Connecting…"}
        </div>
      </header>
      <div className="page">
        {showHow && page === "review" && <HowItWorks onClose={() => toggleHow(false)} />}
        {page === "history"
          ? <History />
          : <Review tabHint={hash.startsWith("#/decided") ? "decided" : "review"} selectedId={rec ? rec[1] : null} />}
      </div>
      <Toasts />
    </>
  );
}
