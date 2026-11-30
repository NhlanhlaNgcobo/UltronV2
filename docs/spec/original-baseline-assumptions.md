# Original UltronV2 baseline: inferred assumptions

Status: **ASSUMPTIONS, not a specification.** The "original UltronV2 build specification" that `forex-extension-v1.1.md` extends does not exist in this repository. The user chose to build from scratch. Every item below is inferred from the extension text, and each one cites the extension section that implies it. Where the extension is silent, the item is marked **[ARCHITECT DEFAULT]**. It is a conservative choice made for this build, open to change by the product owner.

When the extension and this file disagree, the extension wins (extension preamble: "Where requirements conflict, this extension takes precedence for forex. Existing crypto spot restrictions remain unchanged").

## A. Product scope (crypto spot baseline)

| # | Assumed baseline requirement | Evidence |
|---|---|---|
| A1 | UltronV2 is an autonomous trading dashboard that runs time-boxed **sessions**. | §1 "Session budget, Session duration ... Autonomous entry and exit management. Session reporting." |
| A2 | The original market was **crypto spot only**. | §2 "'Crypto spot only' becomes ..." |
| A3 | The original exchange was **Binance only** ("initially"). | §2 "'Binance only initially' becomes ..." |
| A4 | Crypto spot is **long-only**. | §2 "'Long positions only' remains applicable to crypto spot." |
| A5 | Crypto spot is **unleveraged**. Futures, options, margin and borrowing are excluded. | §2 "Futures, options, crypto margin and crypto borrowing remain excluded"; §10 "Crypto remains unleveraged spot." |
| A6 | **No overnight positions** existed as a rule. The extension applies it to forex scalping and day trading. For crypto spot it is **[ARCHITECT DEFAULT]**: `allow_overnight_positions=false` by default, and crypto sessions may run 24/7 within the session duration. | §2 "'No overnight positions' applies to forex day-trading and scalping modes." |

## B. Session parameters

| # | Assumed baseline requirement | Evidence |
|---|---|---|
| B1 | Each session has a **starting allocation (budget)** set by the user. The bot never raises it. | §1, §10 "Do not raise the allocation." |
| B2 | Each session has a **duration** in elapsed hours. The deadline is never extended automatically. | §1, §9 "A 72-hour session means 72 elapsed hours ... Never extend the deadline automatically." |
| B3 | Each session has a **NET profit target**. Required ending equity = allocation + target (10.00 + 100.00 = 110.00). Losses, commissions, financing and other costs offset gains. The target is a **stopping condition, not an expected return**. | §1 (verbatim) |
| B4 | Each session has a **maximum session loss**. Reaching it stops the session. | §1, §4 step 5, §10 "remaining session loss allowance" |
| B5 | Entries require a **validated entry probability ≥ 85%**. The threshold may be raised but never lowered. | §1, §15 "Do not lower the threshold to create more trades." |
| B6 | The user sets **approved instruments**. The bot never adds instruments by itself. | §4 step 5, §6 |
| B7 | Configuration is chosen before Start, and the bot **does not silently switch** accounts, providers, strategies or asset classes during a session. | §4 last line |
| B8 | **[ARCHITECT DEFAULT]** `max_concurrent_positions` defaults to 1. | §17 example |

## C. Trading behaviour

| # | Assumed baseline requirement | Evidence |
|---|---|---|
| C1 | **Autonomous entry and exit management.** The bot opens and closes positions without per-trade confirmation once the session has started. | §1 |
| C2 | Protective exits (stop, time exit, session shutdown, emergency) **never depend on the entry probability**. | §15 |
| C3 | Stopping conditions are the target reached (confirmed), the max loss reached, the deadline, a user stop and an emergency. After the deadline no new entries are made, but the remaining exits are still managed. | §1, §9 |
| C4 | **No LLM is called per tick or per execution decision.** | §7. Assumed to have been a baseline principle too. |
| C5 | **[ARCHITECT DEFAULT]** Crypto spot entries use market or limit orders on Binance spot. Protection is done by bot-managed exits, plus exchange-native stop orders where the adapter supports them. | not stated |

## D. Accounting (crypto spot)

| # | Assumed baseline requirement | Evidence |
|---|---|---|
| D1 | A **spot accounting model** exists. Buying spends quote currency and receives base asset, and fees reduce proceeds or holdings. It must **not** be applied to margined forex. | §2 "The original spot accounting model must not be applied directly to margined forex contracts." |
| D2 | Session equity = allocation + realised P&L + executable unrealised P&L (long closes at bid) − fees not already included. | §12, generalised to spot |
| D3 | A target reached only on estimates is **not achieved** until positions are closed and realised. | §19 test 25 |
| D4 | Only session-owned trades count. Deposits, transfers and unrelated holdings never satisfy the target. | §12 "Account attribution". Assumed to be a baseline rule. |
| D5 | **[ARCHITECT DEFAULT]** The crypto account currency is the quote asset of the approved pairs (e.g. USDT). Targets are frozen in it. | §12 "Target currency", by analogy |

## E. Dashboard and reporting

| # | Assumed baseline requirement | Evidence |
|---|---|---|
| E1 | Primary metrics: balance, net profit, total trades, ongoing trades, wins vs losses, fees, target ending balance, time remaining. | §16 "Preserve the original primary metrics" (verbatim list) |
| E2 | Trade history, win/loss metrics and an equity chart. | §1 shared list |
| E3 | A session report at the end of each session. | §1 |
| E4 | Paper results are never mixed with real-money results. | §16 last line. Assumed to have been a baseline principle too. |

## F. Security, accounting, recovery and budget (non-weakening clause)

§2: "Do not weaken the original security, accounting, recovery or budget requirements." Because the originals are unknown, this build assumes the following minimum. Each item is **[ARCHITECT DEFAULT]** unless cited.

| # | Assumed requirement |
|---|---|
| F1 | Exchange/broker credentials and tokens are stored **server-side only**, encrypted at rest, never sent to the browser and never logged. (§5 "Store client credentials and tokens server-side.") |
| F2 | An **append-only audit log** records config changes, preflight results, state transitions, orders, executions, reconciliation decisions and safety events. (§18 "Audit logs" shared.) |
| F3 | All money, prices and quantities use exact **Decimal** arithmetic; floats are never used for money. |
| F4 | **Crash recovery:** on restart, unfinished sessions are reloaded. No new entries are allowed until broker/exchange state has been reconciled against local records. Unknown order outcomes are never blindly retried. (§18 "Recovery framework"; §19 test 22.) |
| F5 | **Single worker per session**: at most one process/task can place orders for a session at any time. (§19 test 21.) |
| F6 | **Budget:** the bot never increases allocation or leverage, and never reduces a stop just to make a trade fit. (§10.) |
| F7 | **Live trading** requires explicit enablement after broker, budget and model checks. In this build Live is **hard-disabled**. (§20 step 13, "Do not activate real trading as part of implementing this extension.") |
| F8 | A single local user operates the dashboard. Authentication of that user is shared infrastructure (§18 "Authentication"). The mechanism is **[ARCHITECT DEFAULT]**: a local bearer token, bound to `127.0.0.1`. |

## G. What this build therefore implements for crypto

- `MarketType.CRYPTO_SPOT` sessions in **PAPER** mode on the built-in simulator. The rules are long-only, unleveraged, spot accounting, the 85% gate and the full session lifecycle.
- A **Binance adapter interface stub** that reports unavailable. No Binance connectivity or keys exist in this build, and nothing fakes a connection.
- Acceptance test 1 ("Crypto spot rules remain unchanged") is checked against items A4–A6, B1–B7, C2–C3 and D1–D4.
