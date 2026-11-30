// T26: the UI clearly distinguishes session allocation, broker equity, margin and exposure.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Dashboard } from "./api";
import { DashboardView } from "./pages/Dashboard";

const m = (amount: string, currency = "USD") => ({ amount, currency });

function fixture(): Dashboard {
  return {
    session_id: "s1", state: "RUNNING", screen: "NORMAL", mode: "BROKER_DEMO", research_simulation: false,
    controls: { started: true, entries_paused: false, stop_requested: null, emergency: false, can_pause: true, can_resume: false, can_stop: true, can_emergency_stop: true },
    exposure: { owned_open_positions: 1, executable_entry_orders: 0, unresolved_order_outcomes: 0, unknown_ownership_records: 0, fully_flat: false, stale: false },
    header: { market_type: "FOREX", trading_style: "SCALPING", provider: "CTRADER", broker_name: "Demo Broker", mode: "BROKER_DEMO", environment: "DEMO", market_status: "OPEN" },
    metrics: { session_allocation: m("10.00"), session_equity: m("10.42"), net_profit: m("0.42"), total_trades: 3, ongoing_trades: 1, wins: 2, losses: 1,
      fees: m("0.21"), financing: m("0.03"), target_ending_balance: m("110.00"), target_status: "NOT_REACHED", time_remaining_seconds: 3600,
      realised_pnl: m("0.30"), unrealised_pnl: m("0.12"), estimated_exit_costs: m("0.04"), stale: false, stale_reasons: [] },
    forex_risk: { account_currency: "USD", broker_balance: m("5000.00"), broker_equity: m("5012.34"), broker_equity_source: "DERIVED_BROKER_PNL",
      free_margin: m("4976.34"), free_margin_source: "DERIVED_BROKER_PNL", margin_used: m("36.00"), margin_used_source: "REPORTED",
      notional_exposure: m("1080.00"), effective_leverage: "108.0", effective_leverage_cap: "200", spread_pips: { EURUSD: "0.8" },
      daily_flatten_at: null, financing_charged: m("0.03") },
    positions: [], timing: { deadline: null, time_remaining_seconds: 3600, market_status: "OPEN", next_entry_window_start: null, next_forced_exit: null, daily_flatten_at: null, entries_blocked_reason: null },
    readiness: { items: [{ category: "CONNECTION", status: "OK", code: "OK", cause: "connected", next_action: null }], entries_allowed: true },
    readiness_flags: { operational_ready: true, model_valid: false, live_permitted: false }, decisions: [],
    performance: { sample_size: 3, wins: 2, losses: 1, win_rate: "0.6667", net_expectancy: m("0.10"), average_win: m("0.30"), average_loss: m("-0.18"), profit_factor: "3.3", max_drawdown: m("0.18"), net_pnl: m("0.30"), stale: false },
    freshness: { stale: false, stale_reasons: [], newest_quote_received_at: null, clock_status: "OK" },
    banners: [], notifications: [], equity_series: [], outcome: null, as_of: "2026-11-30T12:00:00Z",
  };
}

describe("T26 dashboard separation", () => {
  it("labels allocation, broker equity, margin and exposure separately", () => {
    const html = renderToStaticMarkup(<DashboardView d={fixture()} onChange={() => undefined} />);
    expect(html).toContain("Session allocation");
    expect(html).toContain("10.00 USD");
    expect(html).toContain("not broker equity");
    expect(html).toContain("Broker equity");
    expect(html).toContain("5,012.34 USD");
    expect(html).toContain("derived from broker P&amp;L");
    expect(html).toContain("Margin used (collateral, not a cost)");
    expect(html).toContain("Notional exposure (not cash spent)");
    expect(html).toContain("1,080.00 USD");
    expect(html).toContain("Broker demo");
  });
  it("renders the EXIT_PENDING screen note", () => {
    const d = { ...fixture(), state: "EXIT_PENDING", screen: "EXIT_PENDING" };
    expect(renderToStaticMarkup(<DashboardView d={d} onChange={() => undefined} />)).toContain("NOT reported flat");
  });
});
