# UltronV2 — Forex Scalping and Day-Trading Extension

Specification version: 1.1

This extension updates the original UltronV2 build specification.
Where requirements conflict, this extension takes precedence for forex.
Existing crypto spot restrictions remain unchanged.

## 1. Updated product scope

UltronV2 becomes a multi-market trading dashboard supporting:

1. Crypto spot trading.
2. Forex scalping.
3. Forex day trading.
4. Crypto intraday trading where separately validated.

Users select the market, connected account and trading style before starting a session.

The following remain shared:
- Session budget.
- Session duration.
- Net-profit target.
- Maximum session loss.
- Minimum validated entry probability.
- Trade history.
- Win/loss metrics.
- Equity chart.
- Autonomous entry and exit management.
- Session reporting.

The original target logic remains mandatory:

Starting allocation: 10.00
Requested NET profit: 100.00
Required ending session equity: 110.00

Losses, commissions, financing and other attributed trading costs offset gains.

This target is a stopping condition, not an expected return.

## 2. Replace conflicting original requirements

Update the original specification as follows:

- "Crypto spot only" becomes "Crypto spot plus separately configured forex products".
- "Binance only initially" becomes "Binance crypto adapter and cTrader forex adapter, implemented in separate milestones".
- "Long positions only" remains applicable to crypto spot.
- Forex may support long and short positions when the broker, product and user configuration permit them.
- "No overnight positions" applies to forex day-trading and scalping modes.
- Futures, options, crypto margin and crypto borrowing remain excluded.
- Broker margin usage is confined to the forex module and requires explicit configuration.
- The original spot accounting model must not be applied directly to margined forex contracts.
- The validated 85% entry requirement applies separately to each supported strategy and market.

Do not weaken the original security, accounting, recovery or budget requirements.

## 3. Separate market from trading style

Use independent configuration fields:

market_type:
- CRYPTO_SPOT
- FOREX

trading_style:
- SCALPING
- INTRADAY

Do not treat scalping and day trading as separate asset classes.

Only show combinations supported by the selected broker, strategy and model.

Each combination requires its own:
- Strategy version.
- Model version.
- Validation report.
- Cost model.
- Execution assumptions.
- Risk configuration.

Crypto validation does not establish forex readiness.

## 4. User workflow

The Start Trade flow becomes:

1. Select market:
   - Crypto
   - Forex

2. Select account:
   - Connected crypto exchange account.
   - Connected forex broker account.

3. Select mode:
   - Paper simulation.
   - Broker demo, if supported.
   - Live.

4. Select trading style:
   - Scalping.
   - Day Trading.

5. Set:
   - Starting allocation.
   - Runtime.
   - Net-profit target.
   - Maximum session loss.
   - Approved instruments.

6. Review:
   - Account currency.
   - Target ending equity.
   - Maximum exposure.
   - Estimated trading costs.
   - Model readiness.
   - Market opening hours.
   - Daily closing cutoff.
   - Margin requirements, where applicable.

7. Start Session.

Do not silently switch accounts, providers, strategies or asset classes during a session.

## 5. Forex API architecture

Implement cTrader Open API as the first forex adapter.

cTrader is a trading platform/API provider. The user must connect a participating broker account that is eligible for the user's country and intended trading activity.

Do not advertise a broker as available before confirming eligibility.

### cTrader integration requirements

- Register the application.
- Configure the redirect URI.
- Implement OAuth authorisation.
- Store client credentials and tokens server-side.
- Discover authorised accounts.
- Let the user explicitly select the account.
- Distinguish demo and live environments.
- Authenticate the application and selected account.
- Subscribe to live bid/ask data.
- Retrieve instrument definitions.
- Retrieve balances, positions and pending orders.
- Place, amend and cancel supported orders.
- Attach and manage protective stops and take-profits.
- Process execution events.
- Reconcile deals, orders and positions.
- Refresh and rotate tokens correctly.
- Persist refreshed tokens atomically.
- Implement heartbeat, reconnect and rate-limit handling.

Follow the current official documentation rather than hardcoding old protocol details.

### Alternative adapters

Design extension points for:
- OANDA v20.
- IG REST and streaming APIs.

Do not implement all three simultaneously unless the core system is already complete.

OANDA v20 access depends on the account's division and type.
IG API access has its own account and demo setup requirements.

Provider selection must be capability-driven.

### Capability discovery

Each broker adapter reports:
- Supported products.
- Supported order types.
- Long/short availability.
- Netting or hedging account behaviour.
- Attached protection support.
- Minimum volume and volume increments.
- Contract size and price precision.
- Margin requirements.
- Stop-distance restrictions.
- Trading schedule.
- Commission rules.
- Financing and rollover rules.
- Guaranteed-stop availability and fees, if applicable.

If a required capability is unavailable, block that strategy.

## 6. Forex candidate instruments

Initial research watchlist:

- EUR/USD.
- GBP/USD.
- USD/JPY.

Start evaluation with EUR/USD.
Enable additional instruments only after separate cost and performance evaluation.

This is a research watchlist, not a recommendation to buy or sell now.

Retrieve the actual broker instrument IDs and definitions.
Do not assume symbols are identical across providers.

Do not automatically add exotic currencies, gold, indices or other CFDs.

Do not enable a pair merely because its quoted price looks low.

For each pair, check:
- Current spread.
- Depth or available executable liquidity information.
- Minimum trade size.
- Commission.
- Expected slippage.
- Stop distance.
- Trading status.
- Account-currency conversion.
- Relevant scheduled economic events.

## 7. Forex scalping behaviour

Purpose:
Test short-horizon trades seeking small price changes after costs.

Initial research horizon:
- Approximately 1–15 minutes.

These are configurable research parameters, not performance claims.

Requirements:
- Use fresh broker bid/ask prices.
- Model opening and closing spread correctly.
- Account for minimum commissions.
- Reject trades when costs consume the expected advantage.
- Measure execution latency and slippage.
- Limit entry frequency.
- Enforce a cooldown after exits.
- Enforce maximum holding time.
- Use broker-native protective orders where supported.
- Never call an LLM for every tick or execution decision.
- Never describe this retail system as guaranteed high-frequency execution.

An expired holding period triggers an exit attempt, regardless of the current entry probability.

Do not assume frequent trades are desirable.
Zero trades is valid when costs or conditions are unsuitable.

## 8. Forex day-trading behaviour

Purpose:
Test intraday opportunities with longer holding periods than scalping.

Initial research horizon:
- Approximately 15 minutes to several hours.

Requirements:
- Define an intraday trading window.
- Define a daily flattening cutoff.
- Stop new entries sufficiently before that cutoff.
- Close positions before the configured day ends.
- Avoid intentionally holding through broker rollover.
- Close before the weekly market shutdown.
- Continue the overall session on the next eligible trading day if time remains.

Use timezone-aware calendars.

Do not define "end of day" as a fixed UTC time for every broker and season.

Handle daylight-saving changes in relevant market sessions.

If a position cannot be closed:
- Enter EXIT_PENDING.
- Keep retrying under the configured execution policy.
- Alert the user.
- Account for any resulting financing.
- Do not claim the account is flat.

## 9. Session duration versus market hours

A 72-hour session means 72 elapsed hours.

It does not mean 72 open-market trading hours.

Persist:
- Overall start time.
- Overall deadline.
- Daily entry windows.
- Daily flattening cutoffs.
- Broker market closures.
- Maintenance periods.
- Relevant holidays.

Rules:
- Never extend the deadline automatically.
- Weekend closures do not pause the session timer.
- Do not open a position that cannot reasonably be managed before the next closure.
- At the overall deadline, block all new entries.
- Manage any remaining exit even after the deadline.

Show:
- Time remaining.
- Market open/closed status.
- Next permitted entry window.
- Next forced-exit cutoff.

## 10. Broker account, margin and budget handling

A forex broker balance is not the same as a crypto spot wallet.

Store separately:
- Broker cash balance.
- Broker equity.
- Margin used.
- Free margin.
- Session allocation.
- Session economic equity.
- Position notional exposure.
- Planned stop-loss risk.
- Session loss allowance.

Do not count margin as an expense.
Do not treat the full contract notional as a spot purchase.
Do not confuse available margin with authorised capital.

### Leverage policy

- Default forex to demo mode.
- Do not automatically increase leverage.
- Require an explicit maximum effective leverage configuration before margined Live operation.
- Explain leverage through both notional exposure and potential loss.
- Account leverage offered by the broker is not permission to use all of it.
- Crypto remains unleveraged spot.

### $10 handling

Run preflight for the actual account and instrument.

A trade must satisfy:
- Minimum trade size.
- Margin requirements.
- Margin buffer.
- Commission reserve.
- Stop-distance rules.
- Planned risk limit.
- Remaining session loss allowance.

If no valid quantity exists:
- Skip the trade.
- Display the minimum-size or margin blocker.
- Offer demo mode.
- Do not raise the allocation.
- Do not raise leverage.
- Do not reduce the stop merely to force a position to fit.

A $10 application allocation is not a guaranteed maximum loss on a margined account.

Use a dedicated broker account where practical.
Document that execution gaps, liquidation and broker account rules can cause losses beyond the configured trigger.

## 11. Forex position sizing

Use broker metadata, not hardcoded lot assumptions.

For each proposed position:

1. Determine the permitted stop distance.
2. Determine the loss per unit at that stop.
3. Convert the loss into the account currency.
4. Include commissions and a documented slippage allowance.
5. Determine maximum quantity from the per-trade risk allowance.
6. Apply remaining session loss allowance.
7. Apply margin and notional exposure constraints.
8. Round quantity down to the broker's volume increment.
9. Re-evaluate risk and margin after rounding.
10. Skip if below the broker minimum.

Account for:
- Different pip locations.
- Contract multipliers.
- Account currency differing from base/quote currency.
- Different commissions by account type.
- Minimum commission amounts.
- Conversion charges.
- Broker-specific volume units.

Never assume "0.01 lots" means the same allowable economic exposure for every product.

## 12. Forex accounting

Use an adapter-specific valuation model feeding a shared accounting interface.

Session equity should represent:

Initial allocation
+ realised trading P&L
+ estimated executable unrealised P&L
- attributed costs not already included

Costs may include:
- Commissions.
- Financing/swap.
- Conversion charges.
- Guaranteed-stop premiums.
- Other broker transaction charges.

Do not deduct spread twice:
- Executed bid/ask fills already incorporate spread.
- Estimated liquidation values must use the correct executable side.

Do not deduct commissions twice if broker P&L fields already include them.

Record whether broker-reported P&L is gross or net.

Long positions generally close using the executable bid.
Short positions generally close using the executable ask.
Apply the actual broker/product valuation rules.

### Target currency

Freeze the target in the broker account currency.

If the account is USD:
- 10 USD allocation.
- 100 USD net-profit target.
- 110 USD required ending session equity.

If the account is ZAR:
- Show the target in ZAR.
- Treat any USD display as a labelled conversion.
- Do not silently change the target as exchange rates move.

### Account attribution

Do not treat the entire broker account equity as the session's equity when unrelated funds or positions exist.

Use session-owned positions and deals.

Deposits, transfers, promotional credits and unrelated profits must not satisfy the target.

## 13. Long/short and account-position semantics

Forex can support both BUY/long and SELL/short.

Direction must be explicit in:
- Signals.
- Model labels.
- Risk checks.
- Position sizing.
- Order submission.
- P&L calculations.
- Charts.
- Trade reports.

Discover whether the account uses:
- Netting.
- Hedging.

On a netting account, an opposite order may reduce or reverse an existing position.

Do not submit a generic opposite-side order and assume it closes only the intended trade.

Use position-specific close operations where available.

Do not allow the bot to merge with or reverse unrelated manual positions.

If ownership cannot be determined, block entries and require reconciliation.

## 14. Economic events and spread filters

Add a scheduled-event filter for forex.

Relevant examples include:
- Central-bank rate decisions.
- Inflation releases.
- Employment reports.
- Other high-impact events affecting either currency.

Use a documented, licensed calendar API if implemented.

Do not scrape unsupported calendars or invent release times.

The event policy must define:
- Event relevance.
- Impact level.
- Entry blackout before the event.
- Entry blackout after the event.
- Whether open positions are exited.
- Handling of revised event times.
- Behaviour when the calendar is unavailable.

If the selected live strategy requires the calendar:
- Stale or unavailable calendar data blocks new entries.
- Existing positions remain managed.

Also implement independent spread and volatility filters.
Scheduled calendars do not cover unexpected news.

## 15. Confidence requirements for forex

Maintain the 85% validated probability gate.

Separate models/evaluation for:
- Forex scalping.
- Forex intraday.
- Crypto strategies.
- Direction where applicable.
- Broker cost and execution conditions.

Define success using:
- Take-profit.
- Stop-loss.
- Maximum holding horizon.
- Timeout outcome.
- Realistic entry and exit assumptions.

Evaluate net expected value as well as win probability.

An 85% win probability is insufficient if the losing outcomes outweigh the winners.

Do not reuse a crypto model's score as a forex probability.

Do not lower the threshold to create more trades.

Entry confidence must never prevent a protective exit:
- Stops.
- Time exits.
- Session shutdown.
- Margin protection.
- Emergency exits.

These operate independently of the entry probability.

## 16. Dashboard changes

Add to the header:
- Market badge: Crypto / Forex.
- Strategy badge: Scalping / Day Trading.
- Broker/exchange name.
- Paper / Broker Demo / Live badge.
- Market-hours status.

Preserve the original primary metrics:
- Balance.
- Net profit.
- Total trades.
- Ongoing trades.
- Wins versus losses.
- Fees.
- Target ending balance.
- Time remaining.

### Forex-only details

Show:
- Account currency.
- Broker equity.
- Free margin.
- Margin used.
- Notional exposure.
- Effective leverage.
- Spread in pips.
- Daily flattening time.
- Financing charged, if any.

Keep these in an expandable risk panel so the main screen stays simple.

### Position table

Add:
- Pair.
- BUY/SELL.
- Quantity in native units.
- Optional lot equivalent.
- Entry price.
- Current executable close price.
- Stop.
- Take-profit.
- Net P&L in account currency.
- Optional pips gained/lost.
- Holding time.
- Scheduled exit deadline.

Money is the primary result.
Pips must not replace net monetary P&L.

### Performance filters

Allow filtering by:
- Market.
- Trading style.
- Broker.
- Mode.
- Session.
- Instrument.
- Direction.

Never combine Paper, Broker Demo and Live results into one unlabelled performance figure.

## 17. Session configuration extension

Extend the configuration schema:

```json
{
  "market_type": "FOREX",
  "trading_style": "SCALPING",
  "provider": "CTRADER",
  "mode": "BROKER_DEMO",
  "connection_id": "selected-broker-connection",
  "account_id": "selected-authorised-account",
  "account_currency": "USD",
  "initial_budget": "10.00",
  "target_net_profit": "100.00",
  "duration_hours": 72,
  "maximum_session_loss": null,
  "minimum_validated_probability": "0.85",
  "allowed_instruments": ["EURUSD"],
  "allowed_directions": ["LONG", "SHORT"],
  "max_concurrent_positions": 1,
  "maximum_effective_leverage": null,
  "allow_overnight_positions": false,
  "calendar_policy_id": null,
  "strategy_version": null,
  "model_version": null
}
```

This is an incomplete setup example, not executable configuration.

Preflight must reject Start until all required risk, strategy, schedule and model settings are supplied and valid.

Instrument identifiers must be resolved to the selected broker's actual IDs.

Never interpret null leverage as unlimited leverage.

## 18. Codebase changes

Introduce a provider-neutral execution layer.

Suggested additions:
- backend/brokers/base.py
- backend/brokers/ctrader/
- backend/brokers/oanda/
- backend/brokers/ig/
- backend/instruments/
- backend/calendars/
- backend/strategies/forex_scalping/
- backend/strategies/forex_intraday/
- backend/risk/margin.py
- backend/risk/currency_conversion.py
- backend/accounting/forex.py

Only the first selected forex broker adapter needs full implementation initially.
Other adapters may remain documented interfaces, never fake working connections.

Share:
- Sessions.
- Commands.
- Authentication.
- Dashboard.
- Audit logs.
- Notifications.
- Target monitoring.
- Recovery framework.

Keep provider-specific:
- Order semantics.
- Position semantics.
- Margin.
- Instrument units.
- Fees.
- Financing.
- Currency conversion.
- Trading schedules.
- Reconciliation.

## 19. Additional acceptance tests

1. Crypto spot rules remain unchanged.
2. Selecting Forex requires a forex broker account.
3. Demo and live broker accounts cannot be mixed.
4. Switching style does not silently change risk limits.
5. Ten dollars of starting capital plus a 100-dollar net target requires 110 dollars of session equity.
6. Spread, commissions and financing affect target accounting correctly.
7. Margin is not incorrectly deducted as a trading expense.
8. Gross contract notional is not treated as cash spent.
9. Account-currency conversion works for non-USD accounts.
10. Long and short P&L use the correct executable prices.
11. Minimum volume failure skips the trade.
12. Leverage is never raised automatically.
13. Risk sizing includes conversion and minimum commissions.
14. Netting behaviour cannot accidentally reverse a position.
15. Unrelated manual positions are untouched.
16. Market closure blocks entries.
17. A 72-hour session does not extend over a weekend.
18. Daily flattening respects daylight-saving changes.
19. Rollover charges are recorded when an exit is delayed.
20. Required calendar data becoming stale blocks new entries.
21. Token refresh does not lose account access or create duplicate workers.
22. Unknown broker order outcomes are reconciled before retry.
23. Crypto model confidence cannot authorise a forex trade.
24. Protective exits do not require an 85% prediction.
25. A target reached on estimates but missed after actual closure is not reported as achieved.
26. The UI clearly distinguishes session allocation, broker equity, margin and exposure.

## 20. Implementation sequence

1. Preserve the existing crypto build.
2. Introduce market and trading-style configuration.
3. Add broker-neutral contracts and capability discovery.
4. Build the forex dashboard states.
5. Implement forex paper accounting and sizing.
6. Implement the cTrader demo connection.
7. Implement long/short execution, protection and reconciliation.
8. Add market schedules and daily flattening.
9. Add cost-aware scalping and intraday research strategies.
10. Build separate model validation pipelines.
11. Add event filtering where required by the strategy.
12. Complete recovery and fault tests.
13. Enable Live configuration only after broker, budget and model checks pass.

Do not activate real trading as part of implementing this extension.

## 21. Official references

cTrader Open API:
https://help.ctrader.com/open-api/

cTrader authentication:
https://help.ctrader.com/open-api/account-authentication/

cTrader environments:
https://help.ctrader.com/open-api/proxies-endpoints/

cTrader connection requirements:
https://help.ctrader.com/open-api/connection/

OANDA v20 and division eligibility:
https://developer.oanda.com/rest-live-v20/introduction/

OANDA instrument definitions:
https://developer.oanda.com/rest-live-v20/primitives-df/

IG South Africa API guide:
https://www.ig.com/za/trading-platforms/trading-apis/how-to-use-ig-api

Verify current documentation, account eligibility, broker terms and instrument constraints before implementation.
