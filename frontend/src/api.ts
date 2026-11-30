// Thin client for the local UltronV2 API. Money and decimals arrive as
// strings and stay strings: the UI never does arithmetic on JS numbers for
// money. The browser holds only the local API token, never broker secrets.

const TOKEN_KEY = "ultronv2.apiToken";

export function captureTokenFromHash(): void {
  const m = /[#&]token=([^&]+)/.exec(window.location.hash);
  if (m?.[1]) {
    localStorage.setItem(TOKEN_KEY, decodeURIComponent(m[1]));
    history.replaceState(null, "", window.location.pathname + window.location.search);
  }
}

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(t: string): void {
  localStorage.setItem(TOKEN_KEY, t.trim());
}

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

export async function api<T = unknown>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const res = await fetch(path, { ...init, headers });
  const text = await res.text();
  const data = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = data && typeof data === "object" && "detail" in data ? String(data.detail) : res.statusText;
    throw new ApiError(res.status, detail);
  }
  return data as T;
}

export const post = <T = unknown>(path: string, body?: unknown) =>
  api<T>(path, { method: "POST", body: body === undefined ? undefined : JSON.stringify(body) });

// ---- shapes used by the UI (mirroring backend/services/dto.py) ----
export interface Money {
  amount: string;
  currency: string;
}

export interface Banner {
  kind: string;
  level: "INFO" | "WARNING" | "CRITICAL";
  message: string;
}

export interface ReadinessItem {
  category: string;
  status: "OK" | "WARNING" | "BLOCKED" | "UNKNOWN" | "NOT_APPLICABLE";
  code: string;
  cause: string;
  next_action: string | null;
}

export interface PositionRow {
  position_id: string;
  canonical_symbol: string;
  direction: "LONG" | "SHORT";
  quantity: string;
  lot_equivalent: string | null;
  entry_price: string;
  executable_close_price: string | null;
  stop_loss: string | null;
  take_profit: string | null;
  net_pnl: Money;
  pips: string | null;
  opened_at: string;
  holding_seconds: number;
  exit_deadline: string | null;
  entry_slippage_bps?: string | null;
}

export interface Decision {
  decision_id: string;
  decided_at: string;
  canonical_symbol: string | null;
  direction: string | null;
  strategy_version: string | null;
  model_version: string | null;
  calibrated_probability: string | null;
  expected_net_outcome: Money | null;
  cost_estimate: Money | null;
  risk_reservation: Money | null;
  outcome: "ENTRY_APPROVED" | "NO_TRADE";
  reasons: string[];
  gate_codes: string[];
  explanation: string;
  research_unvalidated: boolean;
}

export interface Dashboard {
  session_id: string;
  state: string;
  screen: string;
  mode: string;
  research_simulation: boolean;
  disconnected_note?: string;
  published_at?: string;
  controls: {
    started: boolean;
    entries_paused: boolean;
    stop_requested: string | null;
    emergency: boolean;
    can_pause: boolean;
    can_resume: boolean;
    can_stop: boolean;
    can_emergency_stop: boolean;
  };
  exposure: {
    owned_open_positions: number;
    executable_entry_orders: number;
    unresolved_order_outcomes: number;
    unknown_ownership_records: number;
    fully_flat: boolean;
    stale: boolean;
  };
  header: {
    market_type: string;
    trading_style: string;
    provider: string;
    broker_name: string | null;
    mode: string;
    environment: string;
    market_status: string;
  };
  metrics: {
    session_allocation: Money;
    session_equity: Money;
    net_profit: Money;
    total_trades: number;
    ongoing_trades: number;
    wins: number;
    losses: number;
    fees: Money;
    financing: Money;
    target_ending_balance: Money;
    target_status: string;
    time_remaining_seconds: number;
    realised_pnl: Money | null;
    unrealised_pnl: Money | null;
    estimated_exit_costs: Money | null;
    stale: boolean;
    stale_reasons: string[];
  };
  forex_risk: null | {
    account_currency: string;
    broker_balance: Money;
    broker_equity: Money | null;
    broker_equity_source: string;
    free_margin: Money | null;
    free_margin_source: string;
    margin_used: Money | null;
    margin_used_source: string;
    notional_exposure: Money;
    effective_leverage: string | null;
    effective_leverage_cap: string;
    spread_pips: Record<string, string>;
    daily_flatten_at: string | null;
    financing_charged: Money;
  };
  positions: PositionRow[];
  timing: {
    deadline: string | null;
    time_remaining_seconds: number;
    market_status: string;
    next_entry_window_start: string | null;
    next_forced_exit: string | null;
    daily_flatten_at: string | null;
    entries_blocked_reason: string | null;
  };
  readiness: { items: ReadinessItem[]; entries_allowed: boolean };
  readiness_flags: { operational_ready: boolean; model_valid: boolean; live_permitted: boolean };
  decisions: Decision[];
  performance: {
    sample_size: number;
    wins: number;
    losses: number;
    win_rate: string | null;
    net_expectancy: Money | null;
    average_win: Money | null;
    average_loss: Money | null;
    profit_factor: string | null;
    max_drawdown: Money;
    net_pnl: Money;
    stale: boolean;
  };
  freshness: { stale: boolean; stale_reasons: string[]; newest_quote_received_at: string | null; clock_status: string };
  banners: Banner[];
  notifications: { notification_id: string; level: string; title: string; message: string; created_at: string }[];
  equity_series: { at: string; session_equity: Money; stale: boolean }[];
  outcome: null | {
    outcome: string;
    final_equity: Money;
    required_ending_equity: Money;
    amended: boolean;
    amendment_notes: string[];
  };
  as_of: string;
}

export interface SessionSummary {
  session_id: string;
  mode: string;
  market_type: string;
  trading_style: string;
  provider: string;
  account_id: string | null;
  state: string;
  created_at: string;
  started_at: string | null;
  ended_at: string | null;
  outcome: string | null;
  instruments: string[];
  currency: string;
}

export interface Catalogue {
  providers: { provider: string; available: boolean; reason: string }[];
  connections: {
    connection_id: string;
    provider: string;
    environment: string;
    status: string;
    reason: string;
    markets: string[];
  }[];
  strategies: {
    strategy_version: string;
    title: string;
    market_type: string;
    trading_style: string;
    instruments: string[];
    directions: string[];
    max_hold_minutes: number;
    research_hypothesis: boolean;
    no_trade_reference: boolean;
    entry_predicate: string;
    validated: boolean;
  }[];
  modes: { mode: string; enabled: boolean; reason?: string }[];
}

export interface AccountView {
  connection_id: string;
  provider: string;
  environment: string;
  account_id: string;
  display_name: string;
  broker_name: string | null;
  currency: string | null;
  supported_markets: string[];
  can_trade: boolean;
  selectable: boolean;
  refusal_reason: string | null;
}

export interface PreflightIssue {
  code: string;
  severity: "BLOCKER" | "WARNING" | "INFO";
  message: string;
  next_action: string | null;
  instrument: string | null;
}

export interface PreflightResult {
  evaluated_at: string;
  issues: PreflightIssue[];
  review: null | {
    account_currency: string;
    session_allocation: Money;
    target_net_profit: Money;
    target_ending_equity: Money;
    maximum_session_loss: Money | null;
    maximum_exposure: Money | null;
    effective_leverage_cap: string;
    estimated_round_trip_costs: Money | null;
    model_readiness: string;
    market_status: string;
    next_market_open: string | null;
    daily_flatten_cutoff: string | null;
    margin_required_minimum_trade: Money | null;
    broker_equity: Money | null;
    broker_free_margin: Money | null;
    session_deadline: string | null;
    evidence_no_trade_mode: boolean;
    evidence_mode_note: string;
    loss_limit_note: string;
  };
}
