import { useEffect, useState } from "react";
import { api, type SessionSummary } from "../api";
import { label, when } from "../format";

export function Sessions({ onOpen, onNew }: { onOpen: (id: string) => void; onNew: () => void }) {
  const [items, setItems] = useState<SessionSummary[] | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const load = () => api<SessionSummary[]>("/api/sessions").then(setItems).catch((e) => setErr((e as Error).message));
    load();
    const t = window.setInterval(load, 4000);
    return () => window.clearInterval(t);
  }, []);
  if (err) return <div className="glass card empty">Cannot reach the API: {err}</div>;
  if (!items) return <div className="glass card empty">Loading sessions…</div>;
  return (
    <div className="fade-in">
      <div className="row" style={{ justifyContent: "space-between" }}>
        <div>
          <h1>Sessions</h1>
          <p className="muted" style={{ marginTop: 0 }}>Supervised server-side - closing this tab never stops a session.</p>
        </div>
        <button className="btn primary" onClick={onNew}>Start a session</button>
      </div>
      {items.length === 0 ? (
        <div className="glass card empty">No sessions yet. Start with Paper or Research simulation.</div>
      ) : (
        <div className="glass card table-wrap">
          <table>
            <thead><tr><th>Created</th><th>Mode</th><th>Market</th><th>Style</th><th>Instruments</th><th>State</th><th>Outcome</th><th /></tr></thead>
            <tbody>
              {items.map((s) => (
                <tr key={s.session_id}>
                  <td className="mono">{when(s.created_at)}</td>
                  <td><span className={`badge ${s.mode === "RESEARCH_SIMULATION" ? "research" : "mode"}`}>{label(s.mode)}</span></td>
                  <td>{s.market_type === "FOREX" ? "Forex" : "Crypto"}</td>
                  <td>{label(s.trading_style)}</td>
                  <td>{s.instruments.join(", ")} <span className="faint">{s.currency}</span></td>
                  <td>{label(s.state)}</td>
                  <td>{s.outcome ? label(s.outcome) : "—"}</td>
                  <td><button className="btn small" onClick={() => onOpen(s.session_id)}>Open</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
