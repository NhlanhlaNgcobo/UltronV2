import { useEffect, useMemo, useState } from "react";
import { api, post, type AccountView, type Catalogue, type PreflightResult } from "../api";
import { label, money, when } from "../format";

type Market = "FOREX" | "CRYPTO_SPOT";
const STEPS = ["Market", "Account", "Mode", "Style", "Parameters", "Review"];

interface Params {
  initial_budget: string;
  target_net_profit: string;
  maximum_session_loss: string;
  duration_hours: string;
  max_risk_per_trade: string;
  slippage_allowance_bps: string;
  maximum_effective_leverage: string;
  max_holding_minutes: string;
  max_spread_pips: string;
  instruments: string[];
  directions: string[];
  entry_window_start: string;
  entry_window_end: string;
  daily_flatten_time: string;
  market_timezone: string;
}

const DEFAULTS: Params = {
  initial_budget: "10.00", target_net_profit: "100.00", maximum_session_loss: "10.00", duration_hours: "72",
  max_risk_per_trade: "1.00", slippage_allowance_bps: "1", maximum_effective_leverage: "", max_holding_minutes: "15",
  max_spread_pips: "1.5", instruments: [], directions: ["LONG"], entry_window_start: "03:00",
  entry_window_end: "15:30", daily_flatten_time: "16:45", market_timezone: "America/New_York",
};

export function StartFlow({ onStarted }: { onStarted: (sessionId: string) => void }) {
  const [step, setStep] = useState(0);
  const [cat, setCat] = useState<Catalogue | null>(null);
  const [market, setMarket] = useState<Market | null>(null);
  const [accounts, setAccounts] = useState<AccountView[]>([]);
  const [account, setAccount] = useState<AccountView | null>(null);
  const [mode, setMode] = useState<string | null>(null);
  const [style, setStyle] = useState<string | null>(null);
  const [strategy, setStrategy] = useState<string | null>(null);
  const [p, setP] = useState<Params>(DEFAULTS);
  const [draft, setDraft] = useState<{ session_id: string } | null>(null);
  const [pf, setPf] = useState<PreflightResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    api<Catalogue>("/api/catalogue").then(setCat).catch((e) => setErr((e as Error).message));
  }, []);

  const connections = useMemo(() => (cat?.connections ?? []).filter((c) => market && c.markets.includes(market)), [cat, market]);
  const strategies = useMemo(
    () => (cat?.strategies ?? []).filter((s) => s.market_type === market && (!style || s.trading_style === style)),
    [cat, market, style],
  );

  const loadAccounts = async () => {
    setBusy(true);
    setErr(null);
    const all: AccountView[] = [];
    for (const c of connections) {
      if (c.status !== "OK") continue;
      try {
        all.push(...(await post<AccountView[]>(`/api/connections/${c.connection_id}/accounts`)));
      } catch (e) {
        setErr(`${c.connection_id}: ${(e as Error).message}`);
      }
    }
    setAccounts(all);
    setBusy(false);
  };

  const buildConfig = () => {
    const forex = market === "FOREX";
    const needsSchedule = true;
    return {
      market_type: market, trading_style: style, provider: account?.provider, mode,
      connection_id: account?.connection_id, account_id: account?.account_id,
      account_currency: account?.currency ?? (forex ? "USD" : "USDT"),
      initial_budget: p.initial_budget, target_net_profit: p.target_net_profit,
      duration_hours: Number(p.duration_hours), maximum_session_loss: p.maximum_session_loss,
      allowed_instruments: p.instruments, allowed_directions: forex ? p.directions : ["LONG"],
      maximum_effective_leverage: forex && p.maximum_effective_leverage ? p.maximum_effective_leverage : null,
      risk: { max_risk_per_trade: p.max_risk_per_trade, slippage_allowance_bps: p.slippage_allowance_bps },
      execution: { max_holding_minutes: Number(p.max_holding_minutes) },
      schedule: needsSchedule ? { market_timezone: forex ? p.market_timezone : "UTC", entry_window_start: p.entry_window_start,
        entry_window_end: p.entry_window_end, daily_flatten_time: p.daily_flatten_time } : null,
      filters: forex ? { max_spread_pips: p.max_spread_pips } : null,
      strategy_version: strategy,
    };
  };

  const review = async () => {
    setBusy(true);
    setErr(null);
    setPf(null);
    try {
      const d = await post<{ session_id: string }>("/api/sessions", buildConfig());
      setDraft(d);
      setPf(await post<PreflightResult>(`/api/sessions/${d.session_id}/preflight`));
      setStep(5);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const start = async () => {
    if (!draft) return;
    setBusy(true);
    setErr(null);
    try {
      const r = await post<{ started: boolean; preflight: PreflightResult }>(`/api/sessions/${draft.session_id}/start`);
      if (r.started) onStarted(draft.session_id);
      else {
        setPf(r.preflight);
        setErr("Start was refused: preflight found blockers (re-checked at Start).");
      }
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const set = (k: keyof Params) => (e: React.ChangeEvent<HTMLInputElement>) => setP({ ...p, [k]: e.target.value });
  const blockers = pf?.issues.filter((i) => i.severity === "BLOCKER") ?? [];

  return (
    <div className="glass card fade-in">
      <h1>Start a session</h1>
      <p className="muted" style={{ marginTop: 0 }}>Nothing is selected for you. Live trading is disabled in this build.</p>
      <div className="steps">{STEPS.map((s, i) => <span key={s} className={i === step ? "on" : ""}>{i + 1}. {s}</span>)}</div>

      {step === 0 && (
        <div className="choice">
          {(["FOREX", "CRYPTO_SPOT"] as Market[]).map((m) => (
            <button key={m} aria-pressed={market === m} onClick={() => { setMarket(m); setP({ ...DEFAULTS, instruments: [m === "FOREX" ? "EURUSD" : "BTCUSDT"] }); setAccount(null); setAccounts([]); setStep(1); }}>
              {m === "FOREX" ? "Forex" : "Crypto"}
              <small>{m === "FOREX" ? "cTrader demo or paper · long and short · daily flattening" : "Binance Spot Testnet or paper · long-only · unleveraged"}</small>
            </button>
          ))}
        </div>
      )}

      {step === 1 && (
        <div>
          <div className="muted" style={{ marginBottom: 10 }}>
            Connections: {connections.map((c) => `${c.connection_id} (${label(c.status)})`).join(" · ")}
          </div>
          <button className="btn" disabled={busy} onClick={loadAccounts}>{busy ? "Loading…" : "Load accounts"}</button>
          <div className="choice section">
            {accounts.filter((a) => market && a.supported_markets.includes(market)).map((a) => (
              <button key={`${a.connection_id}/${a.account_id}`} aria-pressed={account?.account_id === a.account_id && account.connection_id === a.connection_id}
                disabled={!a.selectable} onClick={() => { setAccount(a); setStep(2); }}>
                {a.display_name}
                <small>{a.broker_name} · {label(a.environment)} · {a.currency ?? "?"}{a.selectable ? "" : ` · ${a.refusal_reason}`}{a.can_trade ? "" : " · view only"}</small>
              </button>
            ))}
          </div>
        </div>
      )}

      {step === 2 && account && (
        <div className="choice">
          {(cat?.modes ?? []).map((m) => {
            const demoOk = m.mode !== "BROKER_DEMO" || (account.environment === "DEMO" && account.can_trade);
            return (
              <button key={m.mode} aria-pressed={mode === m.mode} disabled={!m.enabled || !demoOk} onClick={() => { setMode(m.mode); setStep(3); }}>
                {label(m.mode)}
                <small>
                  {m.mode === "PAPER" && "Simulated execution. Validated-model entries only (none exist yet)."}
                  {m.mode === "RESEARCH_SIMULATION" && "Unvalidated hypotheses on the simulator only - never evidence."}
                  {m.mode === "BROKER_DEMO" && (demoOk ? "Orders go to the broker demo / testnet account." : "Needs a demo account with trading permission.")}
                  {m.mode === "LIVE" && (m.reason ?? "disabled")}
                </small>
              </button>
            );
          })}
        </div>
      )}

      {step === 3 && (
        <div>
          <div className="choice">
            {["SCALPING", "INTRADAY"].map((s) => (
              <button key={s} aria-pressed={style === s} onClick={() => { setStyle(s); setStrategy(null); }}>
                {s === "SCALPING" ? "Scalping" : "Day trading"}
                <small>{s === "SCALPING" ? "About 1–15 minute holds" : "15 minutes to several hours, flat before the day ends"}</small>
              </button>
            ))}
          </div>
          {style && (
            <div className="choice section">
              {strategies.map((s) => (
                <button key={s.strategy_version} aria-pressed={strategy === s.strategy_version} onClick={() => { setStrategy(s.strategy_version); setStep(4); }}>
                  {s.strategy_version}
                  <small>{s.no_trade_reference ? "Never trades (comparison reference)" : s.entry_predicate} · max hold {s.max_hold_minutes}m · {s.validated ? "validated" : "research hypothesis, not validated"}</small>
                </button>
              ))}
            </div>
          )}
        </div>
      )}

      {step === 4 && (
        <form onSubmit={(e) => { e.preventDefault(); void review(); }}>
          <div className="grid cols-3">
            <Field label={`Starting allocation (${account?.currency ?? ""})`} value={p.initial_budget} onChange={set("initial_budget")} />
            <Field label="Net-profit target" value={p.target_net_profit} onChange={set("target_net_profit")} help={`Ending equity required: ${addStrings(p.initial_budget, p.target_net_profit)}`} />
            <Field label="Maximum session loss" value={p.maximum_session_loss} onChange={set("maximum_session_loss")} help="A trigger, not a guaranteed cap; at most the allocation." />
            <Field label="Runtime (elapsed hours)" value={p.duration_hours} onChange={set("duration_hours")} />
            <Field label="Max risk per trade" value={p.max_risk_per_trade} onChange={set("max_risk_per_trade")} />
            <Field label="Slippage allowance (bps)" value={p.slippage_allowance_bps} onChange={set("slippage_allowance_bps")} />
            {market === "FOREX" && <Field label="Maximum effective leverage" value={p.maximum_effective_leverage} onChange={set("maximum_effective_leverage")} help="Blank means 1x. Never raised automatically." />}
            {market === "FOREX" && <Field label="Maximum spread (pips)" value={p.max_spread_pips} onChange={set("max_spread_pips")} />}
            <Field label="Maximum holding (minutes)" value={p.max_holding_minutes} onChange={set("max_holding_minutes")} />
            <Field label="Entry window start" value={p.entry_window_start} onChange={set("entry_window_start")} />
            <Field label="Entry window end" value={p.entry_window_end} onChange={set("entry_window_end")} />
            <Field label="Daily flatten time" value={p.daily_flatten_time} onChange={set("daily_flatten_time")} help={market === "FOREX" ? `${p.market_timezone} wall time (DST-aware)` : "UTC"} />
          </div>
          <div className="field">
            <label>Approved instruments</label>
            <div className="row">
              {(strategies.find((s) => s.strategy_version === strategy)?.instruments ?? []).map((i) => (
                <label key={i} className="row" style={{ gap: 6 }}>
                  <input type="checkbox" checked={p.instruments.includes(i)} onChange={(e) => setP({ ...p, instruments: e.target.checked ? [...p.instruments, i] : p.instruments.filter((x) => x !== i) })} /> {i}
                </label>
              ))}
            </div>
          </div>
          {market === "FOREX" && (
            <div className="field">
              <label>Directions</label>
              <div className="row">
                {["LONG", "SHORT"].map((d) => (
                  <label key={d} className="row" style={{ gap: 6 }}>
                    <input type="checkbox" checked={p.directions.includes(d)} onChange={(e) => setP({ ...p, directions: e.target.checked ? [...p.directions, d] : p.directions.filter((x) => x !== d) })} /> {d === "LONG" ? "Buy / long" : "Sell / short"}
                  </label>
                ))}
              </div>
            </div>
          )}
          <button className="btn primary" disabled={busy || p.instruments.length === 0}>{busy ? "Checking…" : "Review"}</button>
        </form>
      )}

      {step === 5 && pf && (
        <div>
          {pf.review && (
            <div className="grid cols-3" style={{ marginBottom: 14 }}>
              <Kv k="Account currency" v={pf.review.account_currency} />
              <Kv k="Target ending equity" v={money(pf.review.target_ending_equity)} />
              <Kv k="Maximum exposure" v={money(pf.review.maximum_exposure)} />
              <Kv k="Estimated round-trip costs" v={money(pf.review.estimated_round_trip_costs)} />
              <Kv k="Model readiness" v={label(pf.review.model_readiness)} />
              <Kv k="Market" v={`${label(pf.review.market_status)}${pf.review.next_market_open ? ` · opens ${when(pf.review.next_market_open)}` : ""}`} />
              <Kv k="Daily closing cutoff" v={when(pf.review.daily_flatten_cutoff)} />
              <Kv k="Margin for minimum trade" v={money(pf.review.margin_required_minimum_trade)} />
              <Kv k="Session deadline" v={when(pf.review.session_deadline)} />
            </div>
          )}
          {pf.issues.map((i, n) => (
            <div key={n} className={`issue ${i.severity}`}>
              <strong>{label(i.severity)}:</strong> {i.message}
              {i.next_action && <div className="next">{i.next_action}</div>}
            </div>
          ))}
          <div className="row section">
            <button className="btn" onClick={() => setStep(4)}>Back</button>
            <button className="btn primary" disabled={busy || blockers.length > 0} onClick={start}>{busy ? "Starting…" : "Start session"}</button>
            {blockers.length > 0 && <span className="muted">Resolve the blockers to start.</span>}
          </div>
        </div>
      )}
      {step > 0 && step < 5 && <button className="btn small section" onClick={() => setStep(step - 1)}>Back</button>}
      {err && <div className="err">{err}</div>}
    </div>
  );
}

function Field({ label: l, value, onChange, help }: { label: string; value: string; onChange: (e: React.ChangeEvent<HTMLInputElement>) => void; help?: string }) {
  return (
    <div className="field">
      <label>{l}</label>
      <input value={value} onChange={onChange} inputMode="decimal" />
      {help && <span className="help">{help}</span>}
    </div>
  );
}

function Kv({ k, v }: { k: string; v: string }) {
  return (
    <div className="glass card" style={{ padding: "12px 16px" }}>
      <h3>{k}</h3>
      <div className="mono">{v}</div>
    </div>
  );
}

/** Display-only addition of two decimal strings (no float rounding). */
export function addStrings(a: string, b: string): string {
  const [ai = "0", af = ""] = a.split(".");
  const [bi = "0", bf = ""] = b.split(".");
  const dp = Math.max(af.length, bf.length);
  try {
    const sum = BigInt(ai + af.padEnd(dp, "0")) + BigInt(bi + bf.padEnd(dp, "0"));
    const s = sum.toString().padStart(dp + 1, "0");
    return dp ? `${s.slice(0, -dp)}.${s.slice(-dp)}` : s;
  } catch {
    return "—";
  }
}
