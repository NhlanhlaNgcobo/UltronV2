import { useEffect, useState } from "react";
import { api, captureTokenFromHash, getToken, setToken } from "./api";
import { DashboardPage } from "./pages/Dashboard";
import { History } from "./pages/History";
import { Sessions } from "./pages/Sessions";
import { Settings } from "./pages/Settings";
import { StartFlow } from "./pages/StartFlow";
import "./styles.css";

type View = { page: "sessions" } | { page: "start" } | { page: "session"; id: string } | { page: "history" } | { page: "settings" };

captureTokenFromHash();

export function App() {
  const [view, setView] = useState<View>({ page: "sessions" });
  const [token, setTok] = useState(getToken());
  const [health, setHealth] = useState<{ worker_alive: boolean } | null>(null);

  useEffect(() => {
    const load = () => api<{ worker_alive: boolean }>("/api/health").then(setHealth).catch(() => setHealth(null));
    load();
    const t = window.setInterval(load, 5000);
    return () => window.clearInterval(t);
  }, []);

  if (!token) {
    return (
      <div className="shell">
        <div className="glass card" style={{ maxWidth: 520, margin: "80px auto" }}>
          <h1>UltronV2</h1>
          <p className="muted">Paste the local API token printed by <span className="mono">python -m backend.app.run_all</span> (also in <span className="mono">data/api_token</span>).</p>
          <form onSubmit={(e) => { e.preventDefault(); const v = new FormData(e.currentTarget).get("t"); if (typeof v === "string" && v) { setToken(v); setTok(v); } }}>
            <div className="field"><input name="t" type="password" aria-label="API token" /></div>
            <button className="btn primary">Continue</button>
          </form>
        </div>
      </div>
    );
  }

  const nav: [View["page"], string][] = [["sessions", "Sessions"], ["start", "Start"], ["history", "History"], ["settings", "Settings"]];
  return (
    <div className="shell">
      <header className="topbar">
        <div className="mark">UltronV2<sup>DEMO</sup></div>
        <nav className="nav" aria-label="main">
          {nav.map(([p, t]) => (
            <button key={p} aria-current={view.page === p ? "page" : undefined} onClick={() => setView({ page: p } as View)}>{t}</button>
          ))}
        </nav>
        <div className="spacer" />
        <span className="live-off"><span className={`dot ${health?.worker_alive ? "on" : "crit"}`} />Worker {health?.worker_alive ? "supervising" : "offline"}</span>
        <span className="live-off"><span className="dot" />Live trading disabled</span>
      </header>
      {view.page === "sessions" && <Sessions onOpen={(id) => setView({ page: "session", id })} onNew={() => setView({ page: "start" })} />}
      {view.page === "start" && <StartFlow onStarted={(id) => setView({ page: "session", id })} />}
      {view.page === "session" && <DashboardPage sessionId={view.id} />}
      {view.page === "history" && <History />}
      {view.page === "settings" && <Settings />}
    </div>
  );
}
