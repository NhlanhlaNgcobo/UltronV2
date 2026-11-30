import { useEffect, useState } from "react";
import { api, post, type Catalogue } from "../api";
import { label, when } from "../format";

interface FieldDef { name: string; label: string; secret: boolean; help: string }
interface Meta { provider: string; environment: string; name: string; hint: string; updated_at: string }

const PROVIDERS: { provider: string; title: string; envs: { env: string; title: string; note: string }[] }[] = [
  { provider: "BINANCE", title: "Binance (crypto spot)", envs: [
    { env: "DEMO", title: "Spot Testnet", note: "Used for Broker demo sessions and as a real-data feed for Paper sessions." },
    { env: "LIVE", title: "Live", note: "Stored encrypted but unusable: live trading is disabled in this build." },
  ] },
  { provider: "CTRADER", title: "cTrader Open API (forex)", envs: [
    { env: "DEMO", title: "Application credentials", note: "After saving, click Connect to authorise a demo account in your browser." },
  ] },
];

export function Settings() {
  const [fields, setFields] = useState<Record<string, FieldDef[]>>({});
  const [meta, setMeta] = useState<Meta[]>([]);
  const [cat, setCat] = useState<Catalogue | null>(null);
  const [values, setValues] = useState<Record<string, string>>({});
  const [msg, setMsg] = useState<string | null>(null);
  const [err, setErr] = useState<string | null>(null);

  const reload = async () => {
    try {
      setFields(await api("/api/settings/fields"));
      setMeta(await api("/api/settings/credentials"));
      setCat(await api("/api/catalogue"));
    } catch (e) {
      setErr((e as Error).message);
    }
  };
  useEffect(() => { void reload(); }, []);

  const key = (p: string, e: string, n: string) => `${p}/${e}/${n}`;
  const save = async (provider: string, environment: string) => {
    setErr(null);
    setMsg(null);
    try {
      for (const f of fields[provider] ?? []) {
        const v = values[key(provider, environment, f.name)];
        if (v && v.trim()) {
          await api("/api/settings/credentials", { method: "PUT", body: JSON.stringify({ provider, environment, name: f.name, value: v }) });
        }
      }
      setValues((old) => Object.fromEntries(Object.entries(old).filter(([k]) => !k.startsWith(`${provider}/${environment}/`))));
      setMsg("Saved. Values are encrypted on the server and never shown again.");
      await reload();
    } catch (e) {
      setErr((e as Error).message);
    }
  };
  const remove = async (provider: string, environment: string) => {
    if (!window.confirm(`Delete all stored ${provider} ${environment} credentials?`)) return;
    await api(`/api/settings/credentials/${provider}/${environment}`, { method: "DELETE" });
    await reload();
  };
  const test = async (connectionId: string) => {
    setErr(null);
    setMsg(null);
    try {
      const accounts = await post<unknown[]>(`/api/connections/${connectionId}/accounts`);
      setMsg(`${connectionId}: connected - ${accounts.length} account(s) found.`);
    } catch (e) {
      setErr(`${connectionId}: ${(e as Error).message}`);
    }
  };
  const connect = async () => {
    setErr(null);
    try {
      const r = await post<{ authorization_url: string }>("/api/oauth/ctrader/start");
      window.open(r.authorization_url, "_blank", "noopener");
      setMsg("Finish the authorisation in the new tab, then come back and press Test connection.");
    } catch (e) {
      setErr((e as Error).message);
    }
  };

  return (
    <div className="fade-in">
      <h1>Settings · API keys</h1>
      <p className="muted" style={{ marginTop: 0, maxWidth: 760 }}>
        Keys are sent once to your local UltronV2 server, encrypted at rest, and never displayed again - you only see a
        masked hint. Use trading-only keys: never enable withdrawals. Demo/testnet and live keys are stored separately and are
        never mixed.
      </p>
      {PROVIDERS.map((pr) => (
        <div key={pr.provider} className="glass card section">
          <h2>{pr.title}</h2>
          <div className="grid cols-2">
            {pr.envs.map((env) => {
              const stored = meta.filter((m) => m.provider === pr.provider && m.environment === env.env);
              const conn = cat?.connections.find((c) => c.provider === pr.provider && c.environment === env.env);
              return (
                <form key={env.env} onSubmit={(e) => { e.preventDefault(); void save(pr.provider, env.env); }}>
                  <h3>{env.title}{conn ? ` · ${label(conn.status)}` : ""}</h3>
                  <div className="help" style={{ marginBottom: 10 }}>
                    {env.note}
                    {conn && env.env !== "LIVE" ? <><br />Status: {conn.reason.charAt(0).toUpperCase() + conn.reason.slice(1)}.</> : null}
                  </div>
                  {(fields[pr.provider] ?? []).map((f) => {
                    const s = stored.find((m) => m.name === f.name);
                    return (
                      <div className="field" key={f.name}>
                        <label>{f.label}{s ? <span className="src">stored {s.hint} · {when(s.updated_at)}</span> : <span className="src">not set</span>}</label>
                        <input type={f.secret ? "password" : "text"} autoComplete="off" spellCheck={false}
                          placeholder={s ? "Enter a new value to replace" : ""} value={values[key(pr.provider, env.env, f.name)] ?? ""}
                          onChange={(e) => setValues({ ...values, [key(pr.provider, env.env, f.name)]: e.target.value })} />
                        <span className="help">{env.env === "LIVE" ? "Kept encrypted for a future, separately authorised live build. Never enable withdrawals." : f.help}</span>
                      </div>
                    );
                  })}
                  <div className="row">
                    <button className="btn primary">Save</button>
                    {conn && env.env !== "LIVE" && <button type="button" className="btn" onClick={() => test(conn.connection_id)}>Test connection</button>}
                    {pr.provider === "CTRADER" && <button type="button" className="btn" onClick={connect}>Connect demo account</button>}
                    {stored.length > 0 && <button type="button" className="btn small danger" onClick={() => remove(pr.provider, env.env)}>Delete</button>}
                  </div>
                </form>
              );
            })}
          </div>
        </div>
      ))}
      {msg && <div className="banner INFO section">{msg}</div>}
      {err && <div className="err">{err}</div>}
    </div>
  );
}
