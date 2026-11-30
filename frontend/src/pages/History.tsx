import { useEffect, useState } from "react";
import { api, type Money } from "../api";
import { label, money, signOf, when } from "../format";

interface Row {
  session_id: string; canonical_symbol: string; direction: string; quantity: string; entry_price: string; exit_price: string;
  opened_at: string; closed_at: string; gross_pnl: Money; costs: Money; net_pnl: Money; market_type: string; trading_style: string;
  confirmed_by_broker: boolean;
}
interface Result { rows: Row[]; totals: { currency: string; trades: number; wins: number; losses: number; net_pnl: Money; fees: Money }[]; label: string }

export function History() {
  const [mode, setMode] = useState("PAPER");
  const [market, setMarket] = useState("");
  const [style, setStyle] = useState("");
  const [direction, setDirection] = useState("");
  const [res, setRes] = useState<Result | null>(null);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    const q = new URLSearchParams({ mode });
    if (market) q.set("market_type", market);
    if (style) q.set("trading_style", style);
    if (direction) q.set("direction", direction);
    api<Result>(`/api/history?${q}`).then(setRes).catch((e) => setErr((e as Error).message));
  }, [mode, market, style, direction]);
  return (
    <div className="fade-in">
      <h1>Trade history</h1>
      <p className="muted" style={{ marginTop: 0 }}>One mode at a time: Paper, Research, Broker demo and Live results are never combined.</p>
      <div className="row" style={{ marginBottom: 14 }}>
        <select value={mode} onChange={(e) => setMode(e.target.value)} aria-label="mode">
          {["PAPER", "RESEARCH_SIMULATION", "BROKER_DEMO"].map((m) => <option key={m} value={m}>{label(m)}</option>)}
        </select>
        <select value={market} onChange={(e) => setMarket(e.target.value)} aria-label="market">
          <option value="">All markets</option><option value="FOREX">Forex</option><option value="CRYPTO_SPOT">Crypto</option>
        </select>
        <select value={style} onChange={(e) => setStyle(e.target.value)} aria-label="style">
          <option value="">All styles</option><option value="SCALPING">Scalping</option><option value="INTRADAY">Day trading</option>
        </select>
        <select value={direction} onChange={(e) => setDirection(e.target.value)} aria-label="direction">
          <option value="">Both directions</option><option value="LONG">Buy</option><option value="SHORT">Sell</option>
        </select>
      </div>
      {err && <div className="err">{err}</div>}
      {res && (
        <>
          <div className="grid cols-3" style={{ marginBottom: 14 }}>
            {res.totals.map((t) => (
              <div key={t.currency} className="glass card metric">
                <h3>{label(mode)} · {t.currency}</h3>
                <div className="value">{money(t.net_pnl, { signed: true })}</div>
                <div className="sub">{t.trades} trades · {t.wins} wins / {t.losses} losses · fees {money(t.fees)}</div>
              </div>
            ))}
          </div>
          <div className="glass card table-wrap">
            {res.rows.length === 0 ? <div className="muted">No closed trades for this filter.</div> : (
              <table>
                <thead><tr><th>Closed</th><th>Pair</th><th>Side</th><th className="num">Qty</th><th className="num">Entry</th><th className="num">Exit</th><th className="num">Gross</th><th className="num">Costs</th><th className="num">Net</th></tr></thead>
                <tbody>
                  {res.rows.map((r, i) => (
                    <tr key={i}>
                      <td className="mono">{when(r.closed_at)}</td>
                      <td>{r.canonical_symbol}</td>
                      <td>{r.direction === "LONG" ? "BUY" : "SELL"}</td>
                      <td className="num">{r.quantity}</td>
                      <td className="num">{r.entry_price}</td>
                      <td className="num">{r.exit_price}</td>
                      <td className="num">{money(r.gross_pnl)}</td>
                      <td className="num">{money(r.costs)}</td>
                      <td className={`num ${signOf(r.net_pnl) > 0 ? "pos" : signOf(r.net_pnl) < 0 ? "neg" : ""}`}>{money(r.net_pnl, { signed: true })}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}
    </div>
  );
}
