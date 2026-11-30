import { useCallback, useEffect, useState } from "react";
import { api, post, type Dashboard as D, type Decision, type Money } from "../api";
import { decimal, duration, label, money, percent, signOf, when } from "../format";

function Pnl({ m, signed = true }: { m: Money | null | undefined; signed?: boolean }) {
  const s = signOf(m);
  return <span className={s > 0 ? "pos" : s < 0 ? "neg" : undefined}>{money(m, { signed })}</span>;
}

export function Header({ d }: { d: D }) {
  const h = d.header;
  return (
    <div className="row" style={{ justifyContent: "space-between", marginBottom: 14 }}>
      <div className="badges" aria-label="session badges">
        <span className={`badge ${d.research_simulation ? "research" : "mode"}`}>
          {d.mode === "PAPER" ? "Paper" : d.mode === "BROKER_DEMO" ? "Broker demo" : d.research_simulation ? "Research simulation" : d.mode}
        </span>
        <span className="badge">{h.market_type === "FOREX" ? "Forex" : "Crypto"}</span>
        <span className="badge">{h.trading_style === "SCALPING" ? "Scalping" : "Day trading"}</span>
        <span className="badge">{h.broker_name ?? h.provider}</span>
        <span className="badge">
          <span className={`dot ${h.market_status === "OPEN" ? "on" : ""}`} /> Market {label(h.market_status)}
        </span>
        <span className="badge">{label(d.state)}</span>
      </div>
      <span className="faint" style={{ fontSize: 12 }}>
        Updated {when(d.as_of)}
      </span>
    </div>
  );
}

export function Metrics({ d }: { d: D }) {
  const m = d.metrics;
  const stale = m.stale ? <span className="src">stale</span> : null;
  return (
    <div className="grid cols-4">
      <div className="glass card metric hero" data-testid="session-allocation">
        <h3>Session allocation</h3>
        <div className="value">{money(m.session_allocation)}</div>
        <div className="sub">Authorised capital for this session (not broker equity)</div>
      </div>
      <div className="glass card metric hero" data-testid="session-equity">
        <h3>Session equity {stale}</h3>
        <div className="value">{money(m.session_equity)}</div>
        <div className="sub">
          Net profit <Pnl m={m.net_profit} />
        </div>
      </div>
      <div className="glass card metric">
        <h3>Target ending balance</h3>
        <div className="value">{money(m.target_ending_balance)}</div>
        <div className="sub">{label(m.target_status)} · a stopping rule, not an expected return</div>
      </div>
      <div className="glass card metric">
        <h3>Time remaining</h3>
        <div className="value">{duration(m.time_remaining_seconds)}</div>
        <div className="sub">Elapsed hours; weekends do not pause it</div>
      </div>
      <div className="glass card metric">
        <h3>Trades</h3>
        <div className="value">{m.total_trades}</div>
        <div className="sub">{m.ongoing_trades} ongoing</div>
      </div>
      <div className="glass card metric">
        <h3>Wins vs losses</h3>
        <div className="value">
          {m.wins} <span className="faint">/</span> {m.losses}
        </div>
        <div className="sub">Win rate {d.performance.sample_size ? percent(d.performance.win_rate) : "— (no closed trades)"}</div>
      </div>
      <div className="glass card metric">
        <h3>Fees</h3>
        <div className="value">{money(m.fees)}</div>
        <div className="sub">Financing {money(m.financing)}</div>
      </div>
      <div className="glass card metric">
        <h3>Realised / unrealised</h3>
        <div className="value" style={{ fontSize: 18 }}>
          <Pnl m={m.realised_pnl} /> <span className="faint">/</span> <Pnl m={m.unrealised_pnl} />
        </div>
        <div className="sub">Estimated exit costs {money(m.estimated_exit_costs)}</div>
      </div>
    </div>
  );
}

export function RiskPanel({ d }: { d: D }) {
  const r = d.forex_risk;
  if (!r) return null;
  const src = (s: string) => <span className="src">{s === "REPORTED" ? "reported" : s === "DERIVED_BROKER_PNL" ? "derived from broker P&L" : "unavailable"}</span>;
  return (
    <details className="glass card panel section" data-testid="forex-risk">
      <summary>
        <h2 style={{ margin: 0 }}>Forex risk details</h2>
        <span className="muted" style={{ fontSize: 12 }}>
          Broker account figures, kept separate from the session allocation
        </span>
      </summary>
      <div className="grid cols-2">
        <dl className="kv">
          <dt>Account currency</dt>
          <dd>{r.account_currency}</dd>
          <dt>Broker cash balance</dt>
          <dd>{money(r.broker_balance)}</dd>
          <dt>Broker equity {src(r.broker_equity_source)}</dt>
          <dd data-testid="broker-equity">{money(r.broker_equity)}</dd>
          <dt>Free margin {src(r.free_margin_source)}</dt>
          <dd>{money(r.free_margin)}</dd>
          <dt>Margin used (collateral, not a cost) {src(r.margin_used_source)}</dt>
          <dd data-testid="margin-used">{money(r.margin_used)}</dd>
        </dl>
        <dl className="kv">
          <dt>Notional exposure (not cash spent)</dt>
          <dd data-testid="notional">{money(r.notional_exposure)}</dd>
          <dt>Effective leverage / cap</dt>
          <dd>
            {decimal(r.effective_leverage, 2)}x / {decimal(r.effective_leverage_cap, 0)}x
          </dd>
          {Object.entries(r.spread_pips).map(([k, v]) => (
            <FragmentRow key={k} k={`Spread ${k}`} v={`${decimal(v, 1)} pips`} />
          ))}
          <dt>Daily flattening</dt>
          <dd>{when(r.daily_flatten_at)}</dd>
          <dt>Financing charged</dt>
          <dd>{money(r.financing_charged)}</dd>
        </dl>
      </div>
    </details>
  );
}

function FragmentRow({ k, v }: { k: string; v: string }) {
  return (
    <>
      <dt>{k}</dt>
      <dd>{v}</dd>
    </>
  );
}

export function Readiness({ d }: { d: D }) {
  return (
    <div className="section">
      <div className="row" style={{ justifyContent: "space-between" }}>
        <h2>Readiness</h2>
        <span className="muted" style={{ fontSize: 12 }}>
          Operational {d.readiness_flags.operational_ready ? "ready" : "blocked"} · Model {d.readiness_flags.model_valid ? "validated" : "not validated"} · Live {d.readiness_flags.live_permitted ? "permitted" : "disabled"}
        </span>
      </div>
      <div className="ready">
        {d.readiness.items.map((i) => (
          <div className="item" key={i.category}>
            <div className="cat">
              <span className={`dot ${i.status === "OK" ? "on" : i.status === "BLOCKED" ? "crit" : i.status === "NOT_APPLICABLE" ? "" : "warn"}`} />
              {label(i.category)}
            </div>
            <div className="cause">{i.cause}</div>
            {i.next_action && <div className="next">{i.next_action}</div>}
          </div>
        ))}
      </div>
    </div>
  );
}

export function Positions({ d }: { d: D }) {
  return (
    <div className="glass card section">
      <h2>Open positions</h2>
      {d.positions.length === 0 ? (
        <div className="muted">No open positions{d.exposure.unresolved_order_outcomes ? " (order outcomes being reconciled)" : ""}.</div>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Pair</th>
                <th>Side</th>
                <th className="num">Qty (units)</th>
                <th className="num">Lots</th>
                <th className="num">Entry</th>
                <th className="num">Close at</th>
                <th className="num">Stop</th>
                <th className="num">Target</th>
                <th className="num">Net P&amp;L</th>
                <th className="num">Pips</th>
                <th className="num">Held</th>
                <th>Exit by</th>
              </tr>
            </thead>
            <tbody>
              {d.positions.map((p) => (
                <tr key={p.position_id}>
                  <td>{p.canonical_symbol}</td>
                  <td>{p.direction === "LONG" ? "BUY" : "SELL"}</td>
                  <td className="num">{p.quantity}</td>
                  <td className="num">{decimal(p.lot_equivalent, 2)}</td>
                  <td className="num">{p.entry_price}</td>
                  <td className="num">{p.executable_close_price ?? "—"}</td>
                  <td className="num">{p.stop_loss ?? <span className="neg">none</span>}</td>
                  <td className="num">{p.take_profit ?? "—"}</td>
                  <td className="num">
                    <Pnl m={p.net_pnl} />
                  </td>
                  <td className="num faint">{decimal(p.pips, 1)}</td>
                  <td className="num">{duration(p.holding_seconds)}</td>
                  <td>{when(p.exit_deadline)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="faint" style={{ fontSize: 12, marginTop: 8 }}>
        Money is the primary result; pips are informational. Stops are loss triggers, not guaranteed caps.
      </div>
    </div>
  );
}

export function Decisions({ items }: { items: Decision[] }) {
  return (
    <div className="glass card section">
      <h2>Why it traded - or didn't</h2>
      {items.length === 0 ? (
        <div className="muted">No decisions yet. The worker evaluates once the market data is warm.</div>
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Time</th>
                <th>Instrument</th>
                <th>Outcome</th>
                <th>Reason</th>
                <th className="num">Probability</th>
                <th className="num">Cost est.</th>
                <th className="num">Risk reserved</th>
                <th>Strategy</th>
              </tr>
            </thead>
            <tbody>
              {items.slice(0, 40).map((x) => (
                <tr key={x.decision_id}>
                  <td className="mono">{when(x.decided_at)}</td>
                  <td>
                    {x.canonical_symbol ?? "—"} {x.direction ? <span className="faint">{x.direction === "LONG" ? "BUY" : "SELL"}</span> : null}
                  </td>
                  <td>{x.outcome === "ENTRY_APPROVED" ? <span className="pos">Entry{x.research_unvalidated ? " (research)" : ""}</span> : "No trade"}</td>
                  <td>
                    {x.reasons.map(label).join(", ") || "—"}
                    <div className="faint" style={{ fontSize: 12 }}>{x.explanation}</div>
                  </td>
                  <td className="num">{x.calibrated_probability ? percent(x.calibrated_probability) : "none"}</td>
                  <td className="num">{money(x.cost_estimate)}</td>
                  <td className="num">{money(x.risk_reservation)}</td>
                  <td className="faint">{x.strategy_version}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function Performance({ d }: { d: D }) {
  const p = d.performance;
  return (
    <div className="glass card">
      <h2>Performance ({label(d.mode)} only)</h2>
      <dl className="kv">
        <dt>Closed trades (sample size)</dt>
        <dd>{p.sample_size}</dd>
        <dt>Win rate</dt>
        <dd>{p.sample_size ? percent(p.win_rate) : "—"}</dd>
        <dt>Net expectancy / trade</dt>
        <dd>{money(p.net_expectancy)}</dd>
        <dt>Average win / loss</dt>
        <dd>
          {money(p.average_win)} / {money(p.average_loss)}
        </dd>
        <dt>Profit factor</dt>
        <dd>{decimal(p.profit_factor, 2)}</dd>
        <dt>Max drawdown</dt>
        <dd>{money(p.max_drawdown)}</dd>
      </dl>
      {p.sample_size < 30 && <div className="faint" style={{ fontSize: 12, marginTop: 8 }}>Small sample: these figures are not evidence of an edge.</div>}
    </div>
  );
}

export function EquityChart({ d }: { d: D }) {
  const pts = d.equity_series;
  if (pts.length < 2) return <div className="glass card"><h2>Session equity</h2><div className="muted">Not enough data yet.</div></div>;
  // Plotting only: converting display values to numbers here never feeds back into money logic.
  const ys = pts.map((p) => Number(p.session_equity.amount));
  const min = Math.min(...ys);
  const max = Math.max(...ys);
  const span = max - min || 1;
  const path = ys.map((y, i) => `${(i / (ys.length - 1)) * 100},${100 - ((y - min) / span) * 90 - 5}`).join(" ");
  return (
    <div className="glass card">
      <div className="row" style={{ justifyContent: "space-between" }}>
        <h2>Session equity</h2>
        <span className="faint" style={{ fontSize: 12 }}>{money(pts[pts.length - 1]!.session_equity)}</span>
      </div>
      <svg className="spark" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="session equity over time">
        <polyline points={path} fill="none" stroke="var(--accent)" strokeWidth="1.2" vectorEffect="non-scaling-stroke" />
      </svg>
    </div>
  );
}

export function Controls({ d, onChange }: { d: D; onChange: () => void }) {
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const c = d.controls;
  const act = async (path: string, confirmText?: string) => {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(true);
    setErr(null);
    try {
      await post(`/api/sessions/${d.session_id}/${path}`);
      onChange();
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="row">
      {c.can_resume ? (
        <button className="btn" disabled={busy} onClick={() => act("resume")}>Resume entries</button>
      ) : (
        <button className="btn" disabled={busy || !c.can_pause} onClick={() => act("pause")}>Pause entries</button>
      )}
      <button className="btn" disabled={busy || !c.can_stop} onClick={() => act("stop", "Stop the session and close its positions?")}>
        Stop &amp; flatten
      </button>
      <button className="btn danger" disabled={busy || !c.can_emergency_stop}
        onClick={() => act("emergency-stop", "Emergency stop: close all session positions at highest priority?")}>
        Emergency stop
      </button>
      {err && <span className="err">{err}</span>}
    </div>
  );
}

const SCREEN_NOTES: Record<string, [string, string]> = {
  DISCONNECTED: ["CRITICAL", "The trading worker is not responding. Supervision resumes server-side when it restarts; positions are never assumed closed."],
  STALE: ["WARNING", "The figures below are stale; entries wait for fresh data. Exits are never blocked by stale data."],
  BLOCKED: ["WARNING", "New entries are blocked. Known positions are still managed. See Readiness for the cause and next step."],
  EXIT_PENDING: ["CRITICAL", "An exit has not been confirmed by the broker. Retries continue; the account is NOT reported flat."],
};

export function DashboardView({ d, onChange }: { d: D; onChange: () => void }) {
  const note = SCREEN_NOTES[d.screen];
  return (
    <div className="fade-in">
      <Header d={d} />
      {note && <div className={`banner ${note[0]} screen-note`}><strong>{label(d.screen)}</strong> {d.disconnected_note ?? note[1]}</div>}
      <div className="grid" style={{ marginBottom: 14 }}>
        {d.banners.map((b) => (
          <div key={b.kind} className={`banner ${b.level}`}>
            <strong>{label(b.kind)}</strong> {b.message}
          </div>
        ))}
      </div>
      {d.outcome && (
        <div className="glass card" style={{ marginBottom: 14 }}>
          <h2>Outcome: {label(d.outcome.outcome)}</h2>
          <div className="muted">
            Final realised equity {money(d.outcome.final_equity)} vs required {money(d.outcome.required_ending_equity)}
            {d.outcome.amended ? ` · amended: ${d.outcome.amendment_notes.join("; ")}` : ""}
          </div>
        </div>
      )}
      <div className="row" style={{ justifyContent: "space-between", marginBottom: 14 }}>
        <div className="muted" style={{ fontSize: 13 }}>
          Next entry window {when(d.timing.next_entry_window_start)} · Next forced exit {when(d.timing.next_forced_exit)}
          {d.timing.entries_blocked_reason ? ` · Entries: ${d.timing.entries_blocked_reason}` : ""}
        </div>
        <Controls d={d} onChange={onChange} />
      </div>
      <Metrics d={d} />
      <RiskPanel d={d} />
      <Readiness d={d} />
      <Positions d={d} />
      <div className="grid cols-2 section">
        <EquityChart d={d} />
        <Performance d={d} />
      </div>
      <Decisions items={d.decisions} />
    </div>
  );
}

export function DashboardPage({ sessionId }: { sessionId: string }) {
  const [d, setD] = useState<D | null>(null);
  const [state, setState] = useState<{ screen?: string; err?: string }>({});
  const load = useCallback(async () => {
    try {
      const res = await api<D & { draft?: unknown }>(`/api/sessions/${sessionId}/dashboard`);
      if ("metrics" in res && res.metrics) {
        setD(res);
        setState({});
      } else setState({ screen: res.screen });
    } catch (e) {
      setState({ err: (e as Error).message });
    }
  }, [sessionId]);
  useEffect(() => {
    void load();
    const t = window.setInterval(() => void load(), 2000);
    return () => window.clearInterval(t);
  }, [load]);
  if (state.err && !d) return <div className="glass card empty">Cannot reach the API: {state.err}</div>;
  if (!d) return <div className="glass card empty">{state.screen === "EMPTY" ? "This session has not started yet." : "Loading the worker's latest view…"}</div>;
  return <DashboardView d={d} onChange={() => void load()} />;
}
