# UltronV2 Architecture (contract revision 3.1: v1.3 milestones 1–5)

> Revision 3.1 (architecture review of revision 3) is summarised in section 24. Where a section below and section 24 differ, section 24 wins.

Governing documents, in precedence order:
1. `UltronV2_Enhanced_Claude_Prompt.md` — **v1.3** ("v1.3"). It takes precedence where it clarifies scope.
2. `docs/spec/forex-extension-v1.1.md` — v1.1 forex extension (the "spec"; section numbers below are v1.1 unless prefixed "v1.3").
3. `docs/spec/original-baseline-assumptions.md` — the inferred crypto baseline (assumptions, not a specification).
4. `docs/research/ctrader-open-api.md` — cTrader facts (the "research"). Items marked UNVERIFIED there stay UNVERIFIED here until checked on a demo account.

Companion documents: `docs/REQUIREMENTS_MATRIX.md` (status of every requirement, T1–T26, S1–S17), `docs/AUDIT.md` (repository audit, excluded-dependency scan, product-owner decisions), `docs/PROGRESS.md` (resumable handover log).

## 1. Provenance and scope

**Provenance.** The user confirmed that there is **no prior repository and no original specification**. UltronV2 is a **from-scratch build**. It is not a continuation of an earlier codebase, and nothing here should be described as one. The v1.1 extension refers to an "original UltronV2 build specification". That document does not exist, so the crypto baseline is a set of **inferred assumptions** (`docs/spec/original-baseline-assumptions.md`), each one traced to the extension text (v1.3 §1, Mission: "If the original specification is missing, record that fact rather than inventing its contents").

**In scope for this build pass: v1.3 milestones 1–5.** Together they cover v1.1 implementation steps 1–8.

| v1.3 milestone | Content | v1.1 steps |
|---|---|---|
| 1 | Repository audit, baseline tests, requirements matrix | 1 |
| 2 | Typed configuration, state transitions, ledger, sizing, invariant tests | 2, 3, 5 |
| 3 | Reproducible forex simulation with realistic costs, plus dashboard integration | 4, 5 |
| 4 | cTrader demo authentication, metadata, read-only reconciliation | 6 |
| 5 | Demo order lifecycle, protection, recovery, fault injection | 7 (+ part of 12) |
| (7, partial) | Session timing, market schedules, daily flattening | 8 |

**Present only as fail-closed contracts with documented stubs:**
- **Milestone 6** (strategy research, calibration, validation reports): `backend/strategies/base.py` (`ResearchSpec`, `Strategy`, `EntrySignal`) and `backend/validation/base.py` (`ModelValidationRecord`, `validation_problems`, `evidence_gate`, `NoValidatedModels`). No approved validation record exists, so **no strategy can enter operationally**. PAPER and BROKER_DEMO sessions can still run. Each entry decision is then logged as an "insufficient evidence" no-trade. A clearly labelled `Mode.RESEARCH_SIMULATION` can execute unvalidated hypotheses, on the **PAPER simulator only**.
- **Milestone 7** (calendar monitoring, operations runbook): `UnavailableEventCalendar` (a strategy that requires a calendar is blocked from entries) and runbook stubs. Session timing, market schedules and daily flattening **are in scope** (v1.1 step 8).
- **Live** (v1.1 step 13): hard-disabled (section 20).
- **Binance**: an interface-only stub that reports unavailable (product-owner decision). Crypto runs in PAPER on the simulator.

Honest consequence: this build can be configured, connected to cTrader **demo**, previewed, sized, reconciled and paper-simulated end to end. It cannot place an *operational* entry anywhere, because no model is validated. The order lifecycle is exercised by tests, by fault injection and by `RESEARCH_SIMULATION` on the simulator.

## 2. Stack and justification

| Concern | Choice | Why |
|---|---|---|
| Backend | Python 3.12, FastAPI 0.165, pydantic 2.14 | Typed request/response models shared with config validation. Asyncio suits a long-lived broker socket plus HTTP. |
| Persistence | **SQLite through SQLAlchemy 2.1** | **SQLite** is local and single-user, needs no server, has ACID transactions, and WAL mode gives concurrent reads with one writer. **SQLAlchemy over stdlib sqlite3:** typed declarative tables shared by several packages, explicit `Session.begin()` transactions for atomic multi-row writes (token rotation, state plus audit), and custom column types that keep Decimal exact (`DecimalText`) and timestamps in UTC (`UtcDateTime`). SQLAlchemy `Numeric` on SQLite would pass through float, so it is banned. |
| Secrets | `cryptography` Fernet | Authenticated encryption at rest for client secret and tokens (section 13). |
| HTTP client | httpx | OAuth token endpoint. Async, with timeouts and no implicit retries. |
| cTrader wire | protobuf 7.36 runtime, with code generated from a **pinned** `spotware/openapi-proto-messages` release | Research section 4: never hand-copy payloadType numbers. Generation tooling (grpcio-tools/protoc) is added by work package E with a version compatible with the runtime. |
| Time zones | `zoneinfo` + pinned `tzdata` | Windows has no IANA database. DST-correct schedules (acceptance test 18). |
| Tests | pytest 9, pytest-asyncio (auto mode) | `tests/conftest.py` blocks every non-loopback destination: DNS (`getaddrinfo`/`gethostbyname`), sync `socket.connect`/`connect_ex`/`sendto`, and asyncio connects on both loop families. On Windows the default `ProactorEventLoop` connects via `IocpProactor.connect` (`ConnectEx`), bypassing `socket.connect`, so that is patched explicitly; httpx/anyio go through it. Smoke tests prove `asyncio.open_connection`, DNS of `demo.ctraderapi.com` and async httpx all fail. |
| Frontend | React 18 + Vite 5 + TypeScript 5 (`frontend/`) | Talks only to the local backend through the `/api` proxy. |

Dependencies are pinned exactly in `pyproject.toml`; the venv is `.venv/`. Run tests with `.venv/Scripts/python -m pytest`.
Dev-only protobuf generation: the optional extra `dev-proto` pins `grpcio-tools==1.85.4` / `grpcio==1.85.4` (wheel metadata requires `protobuf>=7.35.1,<8`, which is compatible with the runtime pin `protobuf==7.36.2`). It is product-owner approved as **dev-only**. The generated modules are saved under `backend/brokers/ctrader/proto/` with the release tag and SHA-256 recorded (this is not a git repository; nothing is committed) and are not a runtime dependency.

## 3. Layers

```
frontend (React)  --HTTP/JSON (decimal strings)-->  backend/api (FastAPI, read models + commands)
                                                        |  commands only; never owns timers
                        +-------------------------------+------------------------------+
                        v                               v                              v
              backend/sessions                 backend/persistence             backend/audit, notifications
   (engine, controls, preflight, worker loop,   (SQLite: sessions, leases,      (AuditSink, Notifier impls)
    decision log, readiness, dashboard read)     outbox, reservations, events,
        |            |              |             ledger, decisions, runs)
        v            v              v
 backend/execution  backend/risk   backend/accounting        backend/calendars + filters + data
 (outbox, dispatcher, (sizing,     (valuation, append-only   (trading calendar, timing, flatten,
  event processor,    margin, FX   ledger, target, outcome,   event policy, spread/vol filters,
  reservations,       conversion,  amendments, performance)   quote/clock freshness monitors)
  protection, exits,  headroom)
  reconciliation)          backend/validation + backend/strategies (evidence gate, research specs)
        |                 \               |                         |
        v                  +--------------+-------------------------+
 backend/brokers/base.py  (BrokerAdapter, InstrumentSpec, Quote, OrderRequest/Result, ...)
        |
   +----+---------------+---------------+-----------------+-------------+
   v                    v               v                 v             v
 ctrader/ (DEMO)   paper/ (simulator,  binance/ (stub)    oanda/ (stub)   ig/ (stub)
                   FillPolicy realism)

backend/core: money, enums, clock, state (+controls/observed), safety, ids, gates, ports,
              freshness, lease (fencing)                                   (imported by everything)
backend/config/schema.py: SessionConfig, running-change classification, preflight types, ReadinessFlags
backend/services/: contracts.py + dto.py (API protocols and DTOs)
```

The dependency rule is unchanged: arrows point downward only. `core` imports nothing from the project. Frozen-contract import order: `core` -> `brokers/base` -> `risk/base` -> `accounting/base` -> `calendars/base` -> `config/schema` -> `strategies/base` -> `validation/base` -> `execution/base` -> `sessions/base` -> `persistence/ports` -> `services`.

`BrokerAdapter` is **one connection**. `select_account` returns an account-scoped `BrokerAccountSession`, as before. The **browser never owns trading timers or broker secrets.** Closing or reloading the browser cannot interrupt server-side supervision (v1.3 §1, S14). The trading worker is a separately supervised process (section 15) that the API only sends commands to and reads from.

## 4. Module map

"Frozen" means the architect owns the file. A work package may **add** files inside its owned paths, but may not edit frozen files. It requests contract changes instead (section 21).

| Path | Content | Owner |
|---|---|---|
| `backend/core/` | `money`, `enums` (incl. `SessionState` v1.3, `SessionEndReason`, `SessionOutcome`, `RunKind`, `NoTradeReason`), `clock`, `state` (transition table, `SessionControls`, `ObservedExposure`, `completion_blockers`), `safety` (Live switch, `assert_execution_route`), `ids`, `gates`, `ports`, `errors`, **`freshness`** (quote/clock/value freshness gates), **`lease`** (`LeaseGrant`, fencing) | frozen |
| `backend/config/schema.py` | `SessionConfig` v1.3, settings, `classify_running_change`, `config_hash`, `ReadinessFlags`, preflight types | frozen |
| `backend/brokers/base.py`, `_unavailable.py`, `oanda/`, `ig/` | Broker contracts, interface-only adapters | frozen |
| `backend/brokers/paper/policy.py` | `FillPolicy` and the simulator realism rules | frozen |
| `backend/risk/base.py`, `backend/accounting/base.py`, `backend/calendars/base.py` | Risk, ledger and calendar contracts | frozen |
| `backend/strategies/base.py`, `backend/validation/base.py` | `ResearchSpec`, `EntrySignal`, `ModelValidationRecord`, `evidence_gate` | frozen |
| `backend/execution/base.py` | Outbox intent, priorities, intent transitions, event keys, reservations, retry, protection, reconcile contracts | frozen |
| `backend/sessions/base.py` | Controls, readiness panel, `DecisionRecord`, gate-code → no-trade reason | frozen |
| `backend/persistence/{db,types,ports}.py` | DB foundation and ports (`LeaseStore`, `SessionStore`, `OutboxStore`, `ReservationStore`, `BrokerEventStore`, `DecisionLogStore`, `TradeStore`, `RunStore`) | frozen |
| `backend/services/**`, `backend/security/**` | API protocols and DTOs; secrets | frozen |
| `backend/instruments/`, `backend/risk/*`, `backend/accounting/*` | Instruments, conversion, margin, sizing, valuation, ledger, target, performance | WP-A |
| `backend/calendars/*`, `backend/filters/`, `backend/data/` | Calendars, timing, flattening, event policy, filters, data-quality monitors | WP-C |
| `backend/sessions/*` | Engine, controls, preflight, worker loop, decision pipeline, readiness, dashboard assembly | WP-D |
| `backend/execution/*` | Outbox use, dispatcher, event processor, reservations logic, protection verifier, exit manager, reconciliation | WP-X |
| `backend/brokers/paper/*`, `backend/brokers/binance/`, `backend/validation/*`, `backend/strategies/<baselines>`, `backend/research/` | Simulator, Binance stub, validation checks, baseline hypotheses, backtest/run manifests | WP-S |
| `backend/brokers/ctrader/` | cTrader DEMO adapter | WP-E |
| `backend/persistence/*`, `backend/api/`, `backend/audit/`, `backend/notifications/`, `backend/app/` | SQLite repositories, migrations, API, auth, audit, notifier, process composition | WP-F |
| `frontend/` | Dashboard | WP-G |

## 5. Data flow

### 5.1 Start flow (spec section 4)

Steps 1–6 are unchanged from revision 2. Market → account (explicit selection; nothing is auto-selected) → mode → style → parameters (`with_changes`, explicit diff) → review (`PreflightResult`). Additions:
- **Mode** offers PAPER, BROKER_DEMO (demo accounts only), RESEARCH_SIMULATION (simulator only, labelled "unvalidated research") and LIVE (shown disabled).
- **Review** shows `ReadinessFlags` as three separate flags: operational readiness, model validity, live permission. Every `PreflightIssue` has a plain-language `message` and a `next_action`. The review also states that maximum session loss is a **trigger, not a cap**.
- **Start** (step 7): the server re-runs preflight atomically. Start proceeds only with **no BLOCKER**:
  - `MODEL_NOT_VALIDATED` / `EVIDENCE_NO_TRADE_MODE` is a **WARNING** in PAPER/BROKER_DEMO. The session runs, and every decision is an "insufficient evidence" no-trade.
  - `STRATEGY_MISSING` / `STRATEGY_SPEC_UNKNOWN` is a BLOCKER: `strategy_version` must name a registered `ResearchSpec`.
  - `LIVE_DISABLED` is always a BLOCKER for LIVE.
  - For forex with a null leverage cap (1x), `BELOW_MINIMUM_VOLUME` / `LEVERAGE_CAP_EXCEEDED` is a BLOCKER. The message says that a 10-unit allocation cannot carry the broker minimum at 1x, and that paper/demo users must set an explicit `maximum_effective_leverage`. The allocation and leverage are never raised automatically.
- At Start the engine:
  1. latches `controls.started`;
  2. freezes the config, persisting `config_hash`, `strategy_version` and `model_version`;
  3. freezes the target (section 11) and the timing plan;
  4. acquires the execution lease (section 15);
  5. enters `RECONCILING`, and moves to `RUNNING` only after reconciliation.

### 5.2 Running session

```
QuoteEvent / timer --> worker (never the browser)
   |-- 0. apply pending ControlCommandStore commands under the fence (section 15)
   |-- 1. protective checks first, independent of probability: broker SL/TP state, max holding,
   |      flatten cutoff, weekly close, deadline, max loss, margin protection
   |      (RiskSettings.margin_protection_free_margin_ratio), event exits
   |      (should_exit_for_event when EventPolicy.exit_open_positions), protection
   |      verification, emergency latch  -> PROTECTIVE/EMERGENCY intents via ExitController
   |-- 2. ledger.mark_to_market(valuations, as_of, unresolved_order_outcomes=...)
   |      (stale inputs -> snapshot.stale) -> target monitor:
   |      target_latch_required (REACHED_ESTIMATED or ACHIEVED) => latch TARGET_TRIGGERED, close all;
   |      target_blocks_entries (UNRESOLVED) => no entries this cycle
   |-- 3. if entries_permitted(state, controls): decision cycle per instrument
   |      gates = [freshness(quote/clock/conversion/account), data quality + history warm,
   |               timing, market hours, calendar, spread, volatility, cooldown, frequency,
   |               concurrency, ownership-clean, netting, capabilities]
   |      strategy.evaluate(instrument, quote, MarketHistory(as_of=now), now) -> EntrySignal
   |      -> sizing (incl. live round-trip cost) -> NetExpectedValue -> evidence_gate
   |      -> combine_gates -> EntrySubmitter.submit_entry (ONLY caller of try_reserve:
   |         reserve_order_seq -> try_reserve -> persist PERSISTED -> enqueue)
   |      -> DecisionRecord written AFTER the submission result
   |         (ENTRY_APPROVED with reservation, or NO_TRADE incl. a ReservationRefusal)
   |-- 4. dispatcher: PreDispatchGuard for OPEN intents (else ABANDONED_UNSENT + release),
   |      check_dispatch_route(mode, intent, handle.account.environment), claim under fence, send
   |-- 5. publish DashboardState to ReadModelStore under the fence; worker heartbeat
ExecutionEvent --> EventRouter --> BrokerEventStore.append (scoped by provider/env/account) -> event processor
   -> intent status (forward only) + TradeStore/ledger (dedupe by deal id) + reservation convert/release
   -> fill => ProtectionVerifier (timeout) -> failure => latch PROTECTION_FAILURE (emergency)
ConnectionEvent --> BLOCKED (entries) / RECONCILING on reconnect / reauth banner
Periodic timer (reconcile_interval_seconds) --> Reconciler(PERIODIC)
```

### 5.3 Reconciliation (startup, reconnect, UNKNOWN outcome, ownership change, periodic, pre-completion)

The ownership attribution rules, `order_absence_proven`, UNKNOWN close handling and unsent-request semantics are unchanged from revision 2:
1. A `client_order_id` that parses to this session and has a local record is SESSION_OWNED.
2. The label `ultronv2:<session_id>` is SESSION_OWNED.
3. A record of another UltronV2 session is OTHER_SESSION.
4. An untagged record is UNRELATED and is never touched.
5. A tagged record that is inconsistent with local records is UNKNOWN.

An UNKNOWN entry is retried only after a **complete** snapshot proves absence, and the retry always uses a new `command_id` and `client_order_id`. UNKNOWN closes are never resent; the close quantity is recomputed from the position's current quantity and its closing deals.

v1.3 additions:
- `Reconciler.reconcile(session_id, reason, fence, now)` returns a `ReconcileResult` whose `observed: ObservedExposure` is persisted on `SessionRecord.observed`. This is the observed broker state, kept separate from the desired controls.
- It runs at STARTUP, on RECONNECT, for an UNKNOWN_OUTCOME, on OWNERSHIP_CHANGE (a new lease holder reconciles every DISPATCHING/UNKNOWN/CANCEL_REQUESTED intent before any entry), PERIODIC (`ExecutionPolicy.reconcile_interval_seconds`), on a LATE_OR_INCONSISTENT_EVENT, and PRE_COMPLETION.
- If an outcome or ownership cannot be established, new exposure stays blocked (`RECONCILING`, or `BLOCKED` with `UNKNOWN_OWNERSHIP`), the user is alerted, and known positions are still managed.

## 6. Session state machine (v1.3 section 6)

Source of truth: `backend/core/state.py`. Three things are kept separate:
- the **lifecycle state** (`SessionState`);
- the **desired controls** (`SessionControls`: `started`, `entries_paused`, `stop_requested` latch, `emergency`);
- the **observed broker exposure** (`ObservedExposure`, from the last reconciliation).

A software fault never implies that positions are closed. `ObservedExposure.mark_stale` keeps the counts and only flags them stale.

```
 DRAFT -> PREFLIGHT -> READY --Start--> RECONCILING --> RUNNING <--> PAUSED_ENTRIES
   ^          |    \      |                 ^  |  \         |   \          |
   |          v     \     v                 |  |   \        v    v         v
   +------ BLOCKED <-+  (pre-start:         |  |    +--> BLOCKED (runtime blocker; positions managed)
          preflight blockers)               |  v                 |
                                            | EXIT_PENDING <-----+  (exit not completed/verified)
                                            |  |   ^
                 latch (target, max loss,   |  v   |
                 deadline, user, emergency, | STOPPING (cancel entry orders, close owned exposure)
                 protection failure, fatal) |  |
                                            +--+ RECONCILING --(completion_blockers empty)--> COMPLETED
 DRAFT / PREFLIGHT / READY / BLOCKED (never started) --latch CANCELLED_BEFORE_START--> COMPLETED
```

Mapping from revision 2:

| Revision 2 | Revision 3 |
|---|---|
| PREFLIGHT_BLOCKED | BLOCKED (pre-start) |
| STARTING | RECONCILING (startup) |
| ACTIVE | RUNNING |
| DEGRADED | BLOCKED (post-start, with blocker codes) |
| RECONCILIATION_REQUIRED | RECONCILING |
| ABORTED | COMPLETED, outcome CANCELLED_BEFORE_START |

The new states are PREFLIGHT and PAUSED_ENTRIES.

| State | New entries | Manages exits | Meaning |
|---|---|---|---|
| DRAFT / PREFLIGHT / READY | no | n/a | Configuring, evaluating, passed. |
| BLOCKED | no | yes, if started | Pre-start: preflight blockers. Post-start: a runtime blocker (connection, reauth, stale data or valuation, lease lost, unknown ownership). Every blocker has a cause and a next action. |
| RECONCILING | no | yes | Local vs broker comparison. It is the only route back to RUNNING after any doubt, and the only route to COMPLETED after Start. |
| RUNNING | **yes**, if every gate passes | yes | The only state where entries can happen. |
| PAUSED_ENTRIES | no | yes | User pause. Exits, stops and reconciliation continue, and protection is never cancelled. |
| STOPPING | no | yes | Latch set. Entry orders are cancelled and owned exposure is closed. |
| EXIT_PENDING | no | yes, retried with backoff and escalation | An exit was not completed or verified. It stays supervised beyond the deadline and is never reported flat. |
| COMPLETED | no | no | Terminal, with a `SessionOutcome`. |

Transition rules (`transition_refusal`):
- `controls` is a mandatory keyword, so the latch can never be forgotten.
- With the latch set, no transition leads to RUNNING, PAUSED_ENTRIES, BLOCKED or any pre-start state. This holds across restarts, because the latch is persisted and `SessionStore.save_state` refuses any `controls` that is not a legal successor (`SessionControls.can_follow`).
- After Start, COMPLETED is reached only from RECONCILING with `completion_blockers(observed) == ()`. That requires: a complete, non-stale snapshot; no owned positions; no executable entry orders; no unresolved order outcomes; no unknown ownership.
- Crypto **dust** (`ResidualHolding`) does not block completion. It is valued, and disclosed as residual exposure. The UI says "fully flat" only when `ObservedExposure.fully_flat`.
- Market closures, weekends, entry windows and daily cutoffs are **entry gates, not states**. The session timer keeps running (spec section 9). A daily flatten that cannot complete moves the session to EXIT_PENDING. Once it is verified flat (RECONCILING), and if no latch is set, the session returns to RUNNING and the next eligible day continues.

**Controls** (`SessionService`):
- `pause_entries` / `resume_entries`: resume is refused once the latch is set.
- `stop` (stop and flatten): latch the stop, block entries, cancel entry orders, close owned exposure, reconcile, complete.
- `emergency_stop`: the same intent as `stop`, but with `emergency=True`, dispatch priority EMERGENCY (above all protective work) and CRITICAL alerts. It **never merely kills the worker.**
- `tighten`: see below.

**Target crossing.** On `REACHED_ESTIMATED` the engine latches `TARGET_TRIGGERED` (STOPPING) **before** issuing exits. Achievement is confirmed only from reconciled net results after closure and attributed costs (section 9). Below the target, the outcome is `TARGET_TRIGGERED_BUT_NOT_ACHIEVED`, and the engine never re-enters to chase the target. Later fees are applied as auditable amendments.

**Max loss, runtime expiry, user stop:** latch, block entries, flatten. **Daily cutoff:** block entries and flatten according to policy, without latching.

**Frozen configuration.** The config, strategy version and model version are frozen at Start (`config_hash`). While running, `classify_running_change(old, new)` allows only **TIGHTENING** changes:
- lower loss or risk limits, fewer instruments or directions, lower leverage;
- a higher probability threshold, slippage allowance or margin buffer;
- stricter freshness and filter limits;
- a longer cooldown, `allow_overnight_positions` true -> false.

Each accepted change persists a new hash and writes audit events. Loosening changes, and changes to identity, target, budget, duration, mode, account, schedule, calendar policy, strategy or model, are refused. Those require ending the session and starting a new one. Active policy is never mutated silently.

## 7. Durable execution and recovery (v1.3 section 5)

Contracts: `backend/execution/base.py`, `backend/persistence/ports.py`, `backend/core/lease.py`.

1. **Outbox before submission.** Each command gets an `OrderIntentRecord` with a unique `command_id` (and, for an OPEN, a `client_order_id` taken from the DB-reserved sequence). It is persisted as `PERSISTED`, together with its risk reservation, before any send. `claim_for_dispatch` atomically moves it to `DISPATCHING` under the current fencing token (`attempts + 1`). After a crash, a `DISPATCHING` intent counts as possibly sent and is reconciled, never resent.
2. **Intent status moves forward only** (`INTENT_TRANSITIONS`). UNKNOWN is left only through reconciliation. In a cancel/fill race (`CANCEL_REQUESTED -> FILLED`) the fill wins. A cancel rejection returns the intent to its working status. A late fill after CANCELLED/EXPIRED is still booked (deal id), the intent is flagged `late_fill`, and protection verification plus reconciliation follow (S5). A fill after REJECTED is inconsistent: the intent goes to UNKNOWN and is reconciled.
3. **Durable, idempotent events.** Each event is stored in `BrokerEventStore` under `execution_event_key` *before* it is applied, and replayed if it was stored but not applied. Deals dedupe by deal id whichever event carried them, and costs dedupe by `(kind, source_id)`. Duplicate deal events therefore never duplicate P&L or fees (S6). An out-of-order status event is ignored for status, but its deals are still booked. No exactly-once claim is made.
4. **Atomic risk reservations** (`RiskReservationBook`). In one transaction, with a fencing check: `committed(HELD + CONVERTED) + new <= loss_capacity (equity - loss_floor)`, with concurrency and notional caps also checked. Two simultaneous signals therefore cannot overspend (S1). A reservation is HELD while the order is pending, CONVERTED once filled (it keeps covering the open position) and RELEASED when the order dies unfilled or the position closes. The ledger's `remaining_loss_allowance(pending_reservations=held)` agrees with the book.
5. **Lease + fencing on every dispatch.** Every guarded call takes the `LeaseGrant`: `save_state`, `reserve_order_seq`, `OutboxStore.persist/claim_for_dispatch`, `try_reserve`. The store checks the token in the same transaction. A worker that resumes after a takeover holds an old token and gets `LeaseLostError` (S4). A database lock cannot cancel a request that was already sent, so the new owner reconciles in-flight intents first.
6. **Priority and retry.** `CommandPriority`: EMERGENCY < PROTECTIVE (close, amend protection, cancel entry orders) < RECONCILIATION < ENTRY < RESEARCH. Rate-limit budget goes to protective work first. `RetryPolicy`: entries are dispatched at most `max_entry_dispatch_attempts` times and never retried after an ambiguous outcome. Protective commands use `max_attempts=None`: the delay plateaus at `exit_retry_max_seconds` and they keep retrying, with alerts escalating after `exit_retry_alert_after_attempts`. An EXIT_PENDING position is never abandoned.
7. **Protection verification.** After each fill, including partial and late fills, the actual broker SL must cover the filled quantity at no less than the sized distance within `protection_verify_timeout_seconds` (`ProtectionVerification`). If it does not:
   - the latch `PROTECTION_FAILURE` is set (emergency), which blocks entries;
   - the documented emergency flattening runs (close the position by id at EMERGENCY priority);
   - exposure keeps being reported until closure is verified (S7).

   Pausing entries never cancels protection.
8. **Worker crash after submission** (S3): on restart, `list_unfinished` → acquire the lease (new token) → RECONCILING → resolve DISPATCHING/UNKNOWN intents against the broker → only then RUNNING.
9. **Lost response** (S2): the broker accepted the order but the response timed out, so the intent is UNKNOWN. Reconciliation finds the order by `client_order_id` and adopts it. No duplicate entry is sent.
10. **Session expiry during a disconnect** (S8): the deadline latch fires while the session is disconnected. The session goes to STOPPING, then EXIT_PENDING (exits cannot be sent), and stays EXIT_PENDING until a reconnect lets RECONCILING verify that it is flat.

## 8. Entry gates, evidence gate and protective exits

An operational entry (PAPER or BROKER_DEMO) needs **all** of the following, combined with `combine_gates` (an empty list fails closed):
- `entries_permitted(state, controls=...)`: RUNNING, started, no latch, not paused;
- the **evidence gate** (`backend/validation/base.evidence_gate`, v1.3 section 3):
  - a calibrated probability ≥ max(0.85, the session threshold, the record's traded-region minimum);
  - an **APPROVED**, unexpired `ModelValidationRecord` with no `validation_problems`, whose scope covers the exact market, style, provider/broker, strategy, model, instrument and direction (acceptance test 23);
  - a **positive estimated net EV after costs**: `NetExpectedValue` in account-currency Money = p × E[win] − (1−p) × E[loss incl. timeouts] (from the record's out-of-sample outcome distribution × the sized 1R) − the sizer's live round-trip cost (commission incl. minimum, spread, slippage allowance, conversion). Net ≤ 0 blocks with `COSTS_EXCEED_EDGE` (gross edge positive) or `NEGATIVE_EXPECTED_VALUE`;
  - the record matches the session broker (`SCOPE_BROKER_MISMATCH`), the frozen spec hash (`SPEC_HASH_MISMATCH`) and its success event (`LABEL_MISMATCH`).

  With no record the gate fails with `INSUFFICIENT_EVIDENCE`. That is the state of every strategy in this build.
- freshness: quote age and event-time age, no future timestamps, clock health OK, conversion rates and account snapshot fresh (section 16);
- timing (before the deadline, market open, inside the entry window, before the cutoff, manageable before the next closure), the calendar FRESH if required, the spread and volatility filters;
- cooldown, frequency and concurrency;
- ownership clean, `netting_entry_permitted`, account and instrument capabilities;
- sizing `ok`, including account margin headroom and non-stale valuation;
- an atomic risk reservation granted.

`RESEARCH_SIMULATION`: the evidence gate returns `allowed=True` with code `RESEARCH_UNVALIDATED`. Every other gate still applies. Orders reach only the simulator: `assert_execution_route` makes this a server-side check on every dispatch. The decisions are flagged `research_unvalidated`. These results are never operational evidence and are never presented as an approved strategy.

Every decision cycle writes a `DecisionRecord`, either ENTRY_APPROVED or NO_TRADE with `NoTradeReason`s. A no-trade is a valid autonomous outcome.

**Protective exits never consult the model or the probability** (acceptance test 24):
- broker-native SL/TP;
- max holding time;
- daily flatten and weekly close;
- deadline;
- target-trigger close;
- max session loss;
- margin protection (`RiskSettings.margin_protection_free_margin_ratio`; unknown broker equity/free margin on a margined position also triggers it);
- event-risk exits (`EventPolicy.exit_open_positions`);
- broker stop-out / broker SL-TP closes (booked, CRITICAL notification, reconcile);
- protection failure;
- emergency and user stop.

Stale data or a closed calendar never blocks an exit.

**LLMs are never in the decision path** (v1.3 section 8). `ProbabilitySource` has no LLM member. `DecisionRecord` explanations are composed from the gate reasons at decision time. LLMs may later *explain* decisions and summarise sessions, offline and outside the worker. They cannot change rules, models or probabilities.

## 9. Accounting model

The shared interface is `backend/accounting/base.py`. Implementations are provided by WP-A.

- `ValuationModel` is market-specific:
  - `ForexValuation` (margined contract): P&L = quantity × (close price − entry) × direction sign, in the quote currency, then converted to the account currency. Margin is informational. Notional is exposure, not cash spent.
  - `SpotValuation` (crypto): holdings valued at the executable bid. Fees come out of proceeds or holdings.
  - The spot model is never used for forex (spec section 2).
- `SessionLedger` holds **session-owned deals only**. It records costs idempotently by `(kind, source_id)` and produces `SessionEquitySnapshot`.
- Equity = allocation + realised + executable unrealised − unattributed costs.
- `fees_total` and `financing_total` are display totals. `unattributed_costs` holds only the costs not already in a P&L figure.
- **Gross vs net:**
  - `DealInfo.pnl_basis` records whether broker P&L is GROSS or NET.
  - If NET, the commission and swap it includes are recorded with `included_in_pnl=True`, so they are never deducted twice.
  - For cTrader the basis is UNVERIFIED (research section 12, item 9). The adapter therefore reports GROSS and separate cost fields until a demo check proves otherwise. Realised results are cross-checked against `balance`/`balanceVersion` deltas.
- **Spread:** never a separate deduction. Fills include it, and the unrealised value uses `Quote.exit_price(direction)` (long closes at bid, short at ask; acceptance test 10).
- **Margin** is not an expense (acceptance test 7). **Notional** is not cash spent (acceptance test 8).
- **Deposits, withdrawals and bonuses** (`ExecutionEventKind.BALANCE_CHANGE`) never enter the ledger.
- **Deal status:** `DealInfo.status` (FILLED, PARTIALLY_FILLED, REJECTED, ERROR) and `quantity` = **executed** quantity (cTrader `filledVolume`). The ledger and TradeStore refuse non-execution deals.
- **Commission mapping:** `DealInfo.commission` is only the commission charged by that fill (`ProtoOADeal.commission`). `closed_portion_commission` and `closed_portion_financing` (cTrader `closePositionDetail`) are informational and are never booked as costs, because they include amounts already booked. Cost idempotency is `(kind, deal_id)`.
- **Broker account figures:** `AccountSnapshot.equity`, `margin_used` and `free_margin` each carry a `FigureSource`. cTrader has no account equity or used-margin field, so the adapter reports `DERIVED_BROKER_PNL` (balance + broker `netUnrealizedPnL`; sum of position `usedMargin`), never a locally estimated P&L. A figure is `None` exactly when its source is `UNAVAILABLE`.
- **Target evaluation** (`evaluate_target`):
  - `REACHED_ESTIMATED` while positions are open.
  - `ACHIEVED` only when flat with all realised results broker-confirmed.
  - `TRIGGERED_BUT_NOT_ACHIEVED` when the target had been triggered on estimates but the realised result fell short. This is reported as not achieved (acceptance test 25, S9).

**v1.3 section 7 additions** (`backend/accounting/base.py`):
- **Append-only ledger.** Each booking is a `LedgerEntry` with a unique `entry_id`: `deal:<id>`, `cost:<kind>:<source>` or `amend:<id>`. Nothing is updated or deleted; corrections are explicit `LedgerAmendment`s. The ledger is reconciled to provider records.
- **Separate figures.**
  - `realised_pnl`;
  - executable `unrealized_pnl`;
  - `estimated_exit_costs`: closing commission, fees and conversion not yet charged. They are deducted from `equity`, so a target can never trigger on a figure that ignores the cost of getting out;
  - settled `fees_total` / `unattributed_costs`.
- **Margin** is reserved collateral (`margin_used`), never spending.
- **Staleness.** A snapshot built from a stale quote or a stale/missing conversion rate is `stale=True`, with reasons. Its target status is `UNRESOLVED` (it never triggers and never confirms). `remaining_loss_allowance` returns zero, which blocks entries. The DTOs carry `stale`, and the UI renders the figures as stale.
- **Target statuses:**
  - `NOT_REACHED`;
  - `REACHED_ESTIMATED` (open positions; equity after estimated exit costs);
  - `ACHIEVED` (flat, all realised confirmed, no unresolved outcomes, **realised** equity ≥ required, dust excluded);
  - `TRIGGERED_BUT_NOT_ACHIEVED`;
  - `UNRESOLVED`.
- **Outcome.** `classify_outcome(stop_reason, evaluation, target_triggered=...)` gives the final `SessionOutcome`. A post-completion fee is applied with `amend_report`, which appends a `ReportAmendment` holding the previous and new outcome and equity. For example, a 0.05 late commission turns `TARGET_ACHIEVED` into `TARGET_TRIGGERED_BUT_NOT_ACHIEVED`, and the original outcome stays visible.
- **Residual dust** (`residual_dust_value`) is disclosed separately and never counts towards achievement.
- **Performance statistics** (WP-A `accounting/performance.py`, shown in the `PerformanceStats` DTO) are computed from the same ledger as the charts and totals: sample size, wins/losses, win rate, net expectancy, average win/loss, profit factor and max drawdown. If a denominator is zero, the rate is `None`, never a fabricated percentage.

## 10. Money, Decimal and currency rules

1. Money, prices, rates and quantities are always `Decimal`. `to_decimal` raises `FloatNotAllowedError` on float. Pydantic `StrictDecimal` refuses JSON numbers that would arrive as floats; clients send decimal **strings**. The API serialises Decimal as strings, and the frontend never does arithmetic on JS numbers for money (it formats strings, and uses a decimal library if it must compute).
2. **Wire boundary:** protocol doubles (cTrader absolute prices and rates) enter only through `decimal_from_wire_double(value, digits)`. Requests go out through `decimal_to_wire_double`. No arithmetic is done on the floats.
3. **cTrader scaling** (research section 6), inside the adapter only:
   - volume: `units = raw/100`;
   - integer prices: `raw/100000`, quantised to `digits`;
   - money: `Decimal(raw).scaleb(-moneyDigits)`, using the `moneyDigits` **from the same message**. A missing `moneyDigits` is an error, never assumed.
4. `Money` arithmetic requires the same currency. Conversion is explicit: `CurrencyConverter` with a `ConversionPurpose`.
   - RISK: the conservative side.
   - VALUATION_LONG / VALUATION_SHORT: the side matching the close.
   - DISPLAY: mid, labelled, never used for accounting.
   - A missing or stale rate raises `ConversionUnavailableError`, which blocks the entry. Values are never guessed.
5. Quantities are **native units**. Lots are display only (`contract_size`). Broker steps are honoured with `quantize_down_to_step`. While cTrader step origin is UNVERIFIED, `VolumeStepOrigin.BOTH` requires alignment from both 0 and `min_quantity`.
6. Rounding: stored values keep full precision. Display rounding happens in the UI or report layer. Sizing rounds quantity **down**, and cost estimates round **up**.
- **Time-stamped conversions (v1.3 section 7).** Each `ConversionRate` carries `as_of` / `received_at`. A rate older than `ExecutionPolicy.max_conversion_rate_age_ms` raises `ConversionUnavailableError`, which blocks the entry with `CONVERSION_STALE`/`CONVERSION_UNAVAILABLE`. Display conversions are labelled `LabelledConversion` values.

## 11. Target freeze in account currency

At Start the engine builds `FrozenTarget` from the config and persists it on the `SessionRecord`:
- allocation;
- target_net_profit;
- required_ending_equity = allocation + target;
- maximum_session_loss.

All values are in the **broker account currency**, which preflight verifies equals `SessionConfig.account_currency` (`ACCOUNT_CURRENCY_MISMATCH` otherwise).

- For a ZAR account, the target stays in ZAR. Any USD figure is a `LabelledConversion` carrying a rate, a timestamp and a label, and it never changes the target as rates move (spec section 12; acceptance test 9).
- The frozen target never changes after Start. Neither do the deadline or the risk limits.

## 12. Risk sizing, reservations and leverage

- `PositionSizer` implements the 10-step algorithm (spec section 11; `backend/risk/base.py`).
- **Leverage.** `effective_leverage_cap()` = `maximum_effective_leverage`, or **1 when null**. The cap is never unlimited and never taken from the broker's offered leverage.
  - With 10 USD at 1x, a typical 1,000-unit EURUSD minimum (about 1,080 USD notional) cannot fit. Preflight BLOCKS with a plain-language explanation, and paper/demo users must set an explicit cap (product-owner decision).
  - The sizer never raises allocation or leverage, and never shrinks a stop.
- **Slippage allowance** is `slippage_allowance_bps` (bps of price). The UI shows the pip equivalent per instrument.
- **Commission** covers the per-fill minimum on both sides, conversion fees and the slippage allowance (acceptance test 13).
- **Worst-case committed loss** (v1.3 section 7) = planned loss at the stop of every open position **and every outstanding order** (HELD + CONVERTED reservations), including costs and slippage. It is checked atomically against `loss_capacity = equity - loss_floor` (section 7.4). `remaining_loss_allowance(as_of, pending_reservations=...)` makes the pending part explicit.
- **Stops are loss triggers, not guaranteed caps.** `maximum_session_loss` (≤ allocation) is a trigger. Gaps, slippage beyond the allowance, liquidation and broker rules can lose more, and the review and dashboard say so (`LOSS_TRIGGER_NOT_CAP`).
- **Account-wide margin headroom.** After the entry, broker free margin must stay ≥ `min_free_margin_ratio_after_entry` × broker equity (default 0.50), otherwise the sizer returns `ACCOUNT_MARGIN_HEADROOM`. Unrelated positions on the account affect liquidation even though their P&L is excluded. Unknown broker equity on a margined instrument blocks.
- Margin sources and the authoritative stop distance are unchanged from revision 2:
  1. the broker's `expected_margin`;
  2. the `MarginRule`;
  3. otherwise `MARGIN_UNKNOWN`.

  The sized distance is sent as `stop_loss_distance`, rounded up to the tick.
- No martingale, no averaging down, no grid recovery and no automatic leverage increase. The 10 + 100 = 110 target is a stopping rule only. It never alters sizing.

## 13. Persistence and atomic token storage

**SQLite file** at `data/ultronv2.sqlite3`. It runs with WAL, `synchronous=FULL` and foreign keys on. All multi-row changes use `transaction(factory)`.

Records are keyed by `(provider, environment, account_id, broker_id)` (`BrokerRecordKey`), because cTrader ids repeat across brokers.

**Client order sequence** numbers are reserved in the DB (`reserve_order_seq`) **before** sending. A crash therefore cannot reuse a `client_order_id`.

**Token storage** (WP-E, `brokers/ctrader/token_store.py`):
- The table holds one row per connection: encrypted access token, encrypted refresh token, expiry, scope, version and `rotation_state`.
- **Refresh is single-flight:** an asyncio lock per connection, plus a DB-level guard via `UPDATE ... WHERE version = ?`. Two workers cannot both spend the same refresh token.
- **Rotation sequence:**
  1. Mark the row `REFRESHING` (committed).
  2. Call the token endpoint.
  3. In **one transaction**, write the new encrypted pair, set the version to `+1` and the state to `OK`.
  4. Only after the commit, use the new access token, and re-send `AccountAuthReq` when `AccountsTokenInvalidatedEvent` arrives.
- **Restart with a row in `REFRESHING`.** The crash may have happened before the request reached the token endpoint, in which case the old refresh token is still valid. So under the single-flight lock the store tries the stored old refresh token **once**:
  - On success it persists the new pair atomically (step 3).
  - On an invalid-grant style `errorCode` (the refresh had been spent, research section 2.3) it moves to `REAUTH_REQUIRED`.
  - On a transport error it stays `REFRESHING` and retries with backoff.

  `REAUTH_REQUIRED` makes the UI show "Reconnect broker" instead of retrying forever. Sessions on that connection go BLOCKED (`REAUTH_REQUIRED`: no new entries, known positions supervised as far as the connection allows) and do not lose state.
- **Trading during account re-auth.** Between `AccountsTokenInvalidatedEvent` (or a reconnect) and a successful `AccountAuthReq`, `place_order`, `close_position`, `amend_protection` and `amend_order` wait for a bounded time or return `REJECTED(ACCOUNT_REAUTHORISING)` with `sent_to_broker=False`. They never return UNKNOWN for a request that was not sent.
- Token refresh never creates a new worker. The execution lease (section 15) is unrelated to the connection, and the adapter re-authorises in place (acceptance test 21).

## 14. Secrets handling

- The cTrader `clientId`/`clientSecret` come from environment variables: `ULTRON_CTRADER_CLIENT_ID`, `ULTRON_CTRADER_CLIENT_SECRET` and `ULTRON_CTRADER_REDIRECT_URI`. They can also come from a git-ignored `.env` read by pydantic-settings. The client secret is never persisted in plaintext and never sent to the browser.
- OAuth tokens are encrypted at rest with `SecretBox`. The key is `ULTRON_SECRET_KEY`, or a key file at `ULTRON_SECRET_KEYFILE` (default `data/secret.key`), created on first use with mode 0600 where the OS supports it.
- `Secret` redacts itself in `repr` and `str`. Audit events and logs must never contain tokens or secrets. Token endpoint URLs with query parameters are never logged.
- The OAuth callback is served by the backend:
  - It verifies a server-side `state` nonce. The research notes `state` echo is UNVERIFIED; if it is not echoed, the flow is bound by a server-side session nonce instead.
  - It exchanges the code immediately, because the code expires in 1 minute.
  - The browser only ever sees `connection_id`.
- The API binds to `127.0.0.1` and requires a local bearer token (`ULTRON_API_TOKEN`) on all non-health endpoints. CORS allows only the Vite dev origin.

## 15. Worker, lease and fencing (single execution owner)

- **Separate supervised worker process.** `backend/app/worker_main.py` (WP-F composition; the loop and command handler are WP-D) hosts the session workers and **all broker sockets**. The API process (`backend/app/api_main.py`) holds no lease: it writes pre-start drafts, performs the OAuth code exchange, appends every other request to the fence-free `ControlCommandStore` and waits for the worker's result, and reads the worker-published `ReadModelStore` snapshot, `DecisionLogStore` and `TradeStore` (section 24.1). A browser reload or closed tab does nothing to the worker (S14).
- **Per process:** one `SessionWorker` task per session, in a registry behind an asyncio lock.
- **Per execution account:**
  - `LeaseStore.acquire(execution_lease_scope(provider, env, account_id), holder, ttl, now)` is an atomic CAS. A new holder gets `token + 1`.
  - The lease is renewed every ttl/3 (`ExecutionPolicy.lease_ttl_seconds`). If a renewal fails, the worker stops dispatching at once, keeps no in-memory authority and exits that session.
  - At most one started session per execution account (preflight `ACCOUNT_IN_USE`). A PAPER/RESEARCH session's execution account is its own simulated account.
- **Fencing on every dispatch** (section 7.5). An old worker cannot dispatch after a takeover, even if its clock is skewed (S4).
- **Ownership change:** the new holder reconciles in-flight intents before any entry.
- **Token refresh** never creates a worker or a lease change (acceptance test 21). The adapter re-authorises in place.
- **Startup recovery:** `list_unfinished()` → lease → RECONCILING → RUNNING, PAUSED_ENTRIES, STOPPING, EXIT_PENDING or BLOCKED, according to the persisted controls and the observed exposure. Entries never resume before reconciliation.

## 16. Data, clock and AI boundaries (v1.3 section 8)

- **Event time vs receive time.** `Quote.time` (the source timestamp) and `Quote.received_at` (local) are both kept.
  - `quote_freshness_gate` refuses future timestamps (beyond `max_future_skew_ms`), a stale receive age and a stale event age.
  - Thresholds are explicit per strategy (`ResearchSpec.data_freshness`) and per session (`ExecutionPolicy.freshness_policy()`); the stricter one wins.
- **Clock health** (`ClockHealth`): the local clock is compared with broker server timestamps. UNKNOWN or DEGRADED blocks entries.
- **Data quality** monitors (WP-C, `backend/data/`) track missing intervals, outliers and quote age.
- **Historical decisions** use only data with event time ≤ the decision time (`EntrySignal.inputs_as_of ≤ generated_at`). Revised data never overwrites what a past decision saw.
- **Security:**
  - credentials stay encrypted server-side, and tokens are redacted in logs, URLs and errors;
  - the minimum API scope is used, with withdrawals disabled where available;
  - every command and subscription is checked against the authenticated user and account ownership;
  - demo/live separation is enforced server-side (`assert_execution_route`, the adapter host allow-list), not just by a badge.
- **LLMs:** never in the decision path. Never hold credentials. Never change models or rules. News, transcripts and documents are untrusted data.
- **Monitoring** can flag calibration deterioration, drift, cost changes or stale validation, and block entries (`ValidationStatus.REVOKED` / `EXPIRED`). Retraining produces a **CANDIDATE**. It never replaces an approved model automatically, and the model of a running session is frozen.
- **Three separate flags** (`ReadinessFlags`): `operational_ready`, `model_valid`, `live_permitted` (always False). None implies another.

## 17. Simulation realism and run labels (v1.3 section 4)

The rules are in the contract `backend/brokers/paper/policy.py` (`FillPolicy`). The simulator is a `BrokerAdapter`, so signal, risk, sizing and accounting code is shared with broker modes, and only the execution/data adapters change. It must:
- fill no earlier than the first eligible quote after `decision_time + latency`. Fills at the same bar's close are refused;
- fill at executable sides;
- resolve candle ambiguity conservatively (`STOP_FIRST` or `REJECT_SAMPLE`), never awarding the win automatically (S12);
- fill gaps beyond stops at the gap price;
- model partial fills beyond top-of-book size, with liquidity and queue assumptions stated (a touched limit is not a fill);
- model rejects, minimum commissions, order expiry and closures;
- charge financing at rollover, including while EXIT_PENDING.

Seeds, the fill-policy hash, the config hash, the research-spec hash, data source, licence, resolution and the candle-only flag are persisted in a `RunManifest` (`RunStore`).

Every result series carries a `RunKind`: BACKTEST, RESEARCH_SIMULATION, PAPER, BROKER_DEMO or LIVE. Candle-only data is labelled, and it cannot establish production readiness for scalping (`validation_problems` → `CANDLE_ONLY_SCALPING`).

## 18. Dashboard (v1.3 section 9)

`DashboardState` (in `backend/services/dto.py`) keeps the v1.1 header, metrics, forex risk panel, positions, timing and equity series. It adds:
- **`mode`** shown prominently, plus `research_simulation`, which must match the mode;
- **`readiness`**: a `ReadinessPanel` with exactly one `ReadinessItem` per category, in this order: CONNECTION, DATA, STRATEGY_EVIDENCE, RISK, MARKET_SCHEDULE, CALENDAR, RECONCILIATION. Every non-OK item has a plain-language `cause` and a `next_action`;
- **`readiness_flags`**: the three separate flags;
- **`decisions`**: the decision log. Each row has timestamp, instrument, direction, strategy and model version, the calibrated estimate if any, expected net outcome, cost estimate, risk reservation, outcome and reasons. Reasons include INSUFFICIENT_EVIDENCE, CONFIDENCE_BELOW_THRESHOLD, NEGATIVE_EXPECTED_VALUE, EXCESSIVE_SPREAD, INSUFFICIENT_BUDGET, STALE_QUOTE, SCHEDULE_CLOSED, RISK_LIMIT and others;
- **`performance`**: `PerformanceStats`, derived from the same ledger, with zero-denominator safety enforced by the DTO validator;
- **`freshness`**, **`controls`** (desired) vs **`exposure`** (observed), and **`outcome`** (with amendments and the residual-exposure disclosure);
- **`screen`**: LOADING, DISCONNECTED, STALE, EMPTY, BLOCKED, EXIT_PENDING, NORMAL or COMPLETED. An EXIT_PENDING session must render the EXIT_PENDING screen;
- **banners** for PAUSED_ENTRIES, INSUFFICIENT_EVIDENCE, RESEARCH_SIMULATION, STALE_DATA, PROTECTION_FAILURE, EMERGENCY_STOP, RESIDUAL_EXPOSURE and LOSS_TRIGGER_NOT_CAP.

Risk details stay in an expandable panel. Live activation needs explicit confirmation **and** server-side authorisation in a future build. This build exposes no such action.

## 19. Paper, Research simulation, Broker Demo and Live separation

| Mode | Execution environment | Selected account may be | Orders go to | Evidence gate |
|---|---|---|---|---|
| PAPER | SIMULATED | SIMULATED, or DEMO (read-only specs/quotes) | simulator only | approved validation required (fails closed in this build) |
| RESEARCH_SIMULATION | SIMULATED | SIMULATED, or DEMO (read-only) | simulator only | replaced by the hypothesis predicate; labelled "unvalidated research" |
| BROKER_DEMO | DEMO | DEMO | cTrader `demo.ctraderapi.com:5035` | approved validation required (fails closed in this build) |
| LIVE | LIVE | — | **nowhere: disabled** | n/a |

- `core/safety.py`: `EXECUTION_ENVIRONMENT`, `ACCOUNT_ENVIRONMENTS_FOR_MODE`, `SIMULATOR_ONLY_MODES` and `OPERATIONAL_MODES`.
- `assert_execution_route(mode, env)` runs on every dispatch, so demo credentials can never reach a live route and a simulator-only mode can never reach a broker (S13).
- Preflight blocks `ACCOUNT_ENVIRONMENT_MISMATCH`. A LIVE account is refused in every mode.
- All persisted results carry mode, environment and `RunKind`. `HistoryQuery` requires a mode, and cross-mode aggregates are refused.

## 20. Why Live is hard-disabled

Live trading is hard-disabled in this build because spec section 20 says "Do not activate real trading as part of implementing this extension", and Live enablement is step 13, which needs broker, budget and model checks. Model validation (step 10 / v1.3 milestone 6) is stubbed: no approved `ModelValidationRecord` exists, so the evidence gate would block every Live entry in any case. The disablement is defence in depth:

1. `core/safety.LIVE_TRADING_ENABLED = False` is a `Final` constant. No environment variable or config can flip it.
2. `assert_mode_permitted(Mode.LIVE)` and `assert_environment_permitted(LIVE)` raise `LiveTradingDisabledError`. Preflight emits the `LIVE_DISABLED` blocker.
3. The cTrader adapter allow-lists only `demo.ctraderapi.com`. The live host string must not appear in a connectable code path. Accounts with `isLive=true` are `selectable=false`.
4. OANDA, IG and Binance adapters cannot connect at all.
5. The UI shows Live as disabled.
6. Tests block all non-loopback network. The only exception is the explicit `demo_sandbox` switch (`ULTRON_DEMO_SANDBOX=1`), which allows only the demo and token hosts.
7. `assert_execution_route` is checked on every dispatch.

Enabling Live later requires a reviewed code change touching all of the above.

## 21. Contract-change process and work packages

Frozen files (architect-owned):
- `backend/core/**`
- `backend/config/**`
- `backend/brokers/{base.py,_unavailable.py,__init__.py}`, `backend/brokers/oanda/**`, `backend/brokers/ig/**`, `backend/brokers/paper/policy.py`
- `backend/{risk,accounting,calendars,strategies,validation,execution,sessions}/base.py`
- every package `__init__.py` that already exists
- `backend/persistence/{db,types,ports}.py`
- `backend/services/**`, `backend/security/**`
- `tests/conftest.py`, `tests/test_contracts_*.py`
- `pyproject.toml`

Rules:
- A package may **only add** files inside its owned paths. To extend a frozen contract, it adds its own files (wrapping, subclassing, new protocols). It does not edit the frozen file.
- A contract change (enum member, field, dependency) is **requested** in the package's final summary and in `docs/wp/<WP>.md`. The package works around the gap locally until the architect makes the change.
- Acceptance tests live in the owner's test directory:
  - v1.1 tests: `test_acceptance_NN_*.py` with `@pytest.mark.acceptance(NN)`;
  - v1.3 scenarios: `test_scenario_NN_*.py` with `@pytest.mark.scenario(NN)`.

  Each T1–T26 and S1–S17 has exactly one owner. Supporting packages ship unit tests for their part.
- Tests that use mocks/fakes are reported separately from **observed broker-demo** tests. Observed tests are marked `@pytest.mark.demo_sandbox` and run only with `ULTRON_DEMO_SANDBOX=1` (`tests/conftest.py` allows only the demo and token hosts). A check that was not run is never claimed as passed.
- Each package writes `docs/wp/<WP>.md` (handover: implemented, tests run, blockers, requested contract changes). The lead merges these into `docs/PROGRESS.md`.

| WP | Scope | Owns T | Owns S |
|---|---|---|---|
| A | instruments, conversion, margin, sizing, valuation, append-only ledger, target/outcome, performance | 5, 6, 7, 8, 9, 10, 11, 12, 13, 19, 25 | 6, 9, 16, 17 |
| C | calendars, session timing, flattening, event policy, spread/volatility filters, data-quality and clock monitors | 16, 17, 18, 20 | 15 |
| D | session engine, controls, preflight, worker loop, decision pipeline, readiness, dashboard assembly | 1, 2, 21, 24 | 8 |
| X | execution: outbox, dispatcher, event processor, reservations, protection verifier, exit manager, reconciliation | 14, 15, 22 | 1, 2, 3, 4, 5, 7 |
| S | paper simulator (FillPolicy realism), Binance stub, baseline research specs, validation checks, research runs | 23 | 10, 11, 12 |
| E | cTrader DEMO adapter | 3 | 13 |
| F | SQLite repositories and migrations, API, auth, audit, notifications, worker host process, event router | 4 | 14 |
| G | frontend dashboard and screens | 26 | — |
| (lead) | integration pass `tests/integration/**` (not a work package; no T/S ownership) | — | re-runs S1, S3, S4, S6, S8 on the real composition |

Scenario numbering, in v1.3 §10 order: S1 simultaneous signals; S2 lost response; S3 crash after submission; S4 old worker after takeover; S5 partial fill after cancel; S6 duplicate deals; S7 stop attachment fails; S8 expiry during disconnect; S9 target crossed before costs; S10 low-data confidence; S11 calibration/test overlap or leakage; S12 candle ambiguity; S13 demo credentials vs live route; S14 browser reload; S15 stale quotes, missing rates, calendar failure; S16 unrelated deposits/positions; S17 property-based invariants.

## 22. Known unknowns carried from research (must stay explicit)

These are confirmed on a demo account, not assumed. Each is listed in research section 12.
- Token endpoint method and encoding: configurable.
- `state` echo.
- Relative SL/TP reference price.
- Clearing an SL/TP.
- Pip and point size for `slDistance`. Use `StopDistanceRule.verified=False` with a conservative distance.
- Volume step origin: `BOTH`.
- `maxExposure` unit: informational only.
- Historical rate-limit classification: treat the listed requests as historical.
- Heartbeat: send every 10 s; liveness timeout 30 s.
- Execution events carrying `clientMsgId`: also correlate by ids.
- Commission, swap and gross-profit signs and the net formula: GROSS plus cross-check against balance.
- `scheduleTimeZone` format: map to IANA, or block the instrument if unmappable.

## 23. Contract revision history

### Revision 2 (architecture review, before any work package was dispatched)

- **Test network guard:** blocks DNS, sync sockets and asyncio connects on the proactor and selector loops.
- **State machine:** wind-down latch `stop_requested` (section 6).
- **Persistence ports:**
  - `SessionRecord` gains `timing_plan`, `resolved_instruments`, `stop_requested` and `stop_requested_at`.
  - `SessionPositionRecord` carries planned stop risk, probability, exit deadline and strategy key.
  - `TradeStore` gains account snapshots, the equity series, realised trades and order history.
  - `save_state` and `reserve_order_seq` take `now`; `save_state` also takes `audit`.
- **Calendars:** `SessionTimingPlan`, `TimeWindow`, `MaintenanceWindow` (on `TradingScheduleSpec` and `TradingCalendar.with_maintenance`), and `SessionTimingPolicy.plan`.
- **Accounting:** `remaining_loss_allowance` subtracts open planned stop risk, adds `register_planned_risk`, and `record_deal` refuses non-execution deals.
- **Brokers:**
  - Connection and account-handle split.
  - `expected_margin` and `MarginTier`.
  - `amend_order`.
  - `BrokerAccountRef.supported_markets`.
  - `Quote.bid_size` and `ask_size`.
  - `OrderHistoryInfo`, `orders_since` and `order_absence_proven`.
  - Close idempotency via `expected_position_quantity` / `local_ref`.
  - `DealStatus` and the executed quantity.
  - Authoritative protection distances, and actual SL/TP on `OrderResult`.
  - `missing_instrument_capabilities`, and the GSL/amend requirements.
  - `FigureSource` on account figures.
  - Slippage validation.
  - `ProtectionAmendment`, in which the SL is mandatory and TP `None` keeps the current TP.
  - The commission mapping.
  - Float coercion on every Decimal field.
  - `netting_entry_permitted`.
  - Local reject codes.
- **Config:**
  - `with_changes` + `config_diff` + `FieldChange`, and the validating `model_copy` override.
  - `ScheduleSettings` window-order validation: same-day windows only, `end <= flatten - cutoff`.
  - Option A Paper semantics (`execution_provider`, `account_environment_permitted`).
  - New preflight codes.
- **IDs:** `client_order_id` is at most 30 characters (seq at most 7 digits) for IG `dealReference` compatibility.
- **Services:** frozen `backend/services/contracts.py` and `dto.py`.

### Revision 3 (v1.3 amendments, 2026-11-27)
- **State machine:**
  - v1.3 states DRAFT, PREFLIGHT, READY, RUNNING, PAUSED_ENTRIES, STOPPING, EXIT_PENDING, RECONCILING, COMPLETED, BLOCKED, with the mapping table in section 6;
  - `SessionControls` (desired state, never-cleared latch, emergency) and `ObservedExposure` (observed broker state), `completion_blockers`, COMPLETED only from RECONCILING;
  - `SessionEndReason.TARGET_TRIGGERED`, `PROTECTION_FAILURE`, `CANCELLED_BEFORE_START`, and the new `SessionOutcome`;
  - `TargetStatus.TRIGGERED_BUT_NOT_ACHIEVED` (renamed from MISSED_AFTER_CLOSE) and `UNRESOLVED`.
- **Modes:** `Mode.RESEARCH_SIMULATION` (simulator only), `RunKind`, `assert_execution_route`, `SIMULATOR_ONLY_MODES`, `OPERATIONAL_MODES`.
- **Config:**
  - schema 1.3;
  - `RiskSettings.min_free_margin_ratio_after_entry`;
  - `ExecutionPolicy` freshness, retry, reconcile-interval, protection-timeout and lease fields, plus `freshness_policy()`;
  - `classify_running_change`, `config_hash`, `ReadinessFlags`, `PreflightIssue.next_action`;
  - new preflight codes (`EVIDENCE_NO_TRADE_MODE`, `STRATEGY_SPEC_UNKNOWN`, `ACCOUNT_IN_USE`, `CLOCK_UNHEALTHY`, `QUOTE_STALE`, `ACCOUNT_MARGIN_HEADROOM`, `LOSS_TRIGGER_NOT_CAP`, `RESEARCH_SIMULATION_ONLY`);
  - `ModelReadiness` members.
- **Core:** `freshness.py` (quote, clock and value gates) and `lease.py` (`LeaseGrant`, fencing); `LeaseLostError` moved to `core.errors` and re-exported by `persistence.ports`.
- **Accounting:**
  - `estimated_exit_costs`, stale fields, `residual_dust_value` and `unresolved_order_outcomes` on the snapshot;
  - `realised_equity`;
  - `evaluate_target` v1.3;
  - `LedgerEntry`, `LedgerAmendment`, `classify_outcome`, `SessionReport`, `amend_report`;
  - `remaining_loss_allowance(..., pending_reservations=)`, which returns zero when stale.
- **Risk:** `ConversionRate.received_at` / `is_stale`; `SizingRequest.broker_equity`, `min_free_margin_ratio_after_entry`, `valuation_stale`; blocker codes `ACCOUNT_MARGIN_HEADROOM`, `CONVERSION_STALE`, `VALUATION_STALE`.
- **Strategies and validation:** `ResearchSpec`, `ProbabilitySource` (no LLM member), a stricter `EntrySignal`; `backend/validation/base.py` (`ModelValidationRecord`, `validation_problems`, `evidence_gate`, `model_valid`, `NoValidatedModels`, which moved from strategies).
- **Execution:** `backend/execution/base.py`.
- **Sessions:** `backend/sessions/base.py` (controls, readiness, `DecisionRecord`).
- **Paper:** `backend/brokers/paper/policy.py`.
- **Persistence:**
  - `LeaseStore` with fencing; `save_state`/`reserve_order_seq` take a `LeaseGrant`; `save_draft`;
  - `OutboxStore`, `ReservationStore`, `BrokerEventStore`, `DecisionLogStore`, `RunStore`/`RunManifest`;
  - TradeStore ledger entries and amendments;
  - `SessionRecord` gains controls, observed exposure, config hash, outcome and report.
- **Services:** v1.3 dashboard DTOs (`ScreenState`, `FreshnessView`, `ControlsView`, `ExposureView`, `PerformanceStats`, `OutcomeView`, `RunningChangeView`), new banner kinds, `SessionSummary.stop_reason/outcome`, `HistoryTotals.performance`, and `SessionService` controls (pause, resume, stop, emergency, tighten, readiness, decisions, cancel_draft).
- **Tests:** `tests/test_contracts_v3_smoke.py`; the sandbox-only integration switch in `tests/conftest.py`; the `scenario` and `demo_sandbox` markers.
- **pyproject:** the `dev-proto` extra (`grpcio-tools==1.85.4`, dev-only).

## 24. Contract revision 3.1 (architecture review, 2026-11-30)

All items below are frozen contracts; tests in `tests/test_contracts_v31_smoke.py` and `tests/test_audit_excluded_refs.py`.

### 24.1 Process split, commands and read model (review blocker)
- Broker sockets and every lease-guarded write live only in the worker process (`backend/app/worker_main.py`). The API process (`backend/app/api_main.py`) holds no lease.
- API → worker: `ControlCommandStore` (`backend/persistence/ports.py`): fence-free, append-only, idempotent on `command_id`. Kinds: PREFLIGHT, START, CANCEL_DRAFT, PAUSE_ENTRIES, RESUME_ENTRIES, STOP_AND_FLATTEN (always USER_STOPPED), EMERGENCY_STOP (always EMERGENCY_STOP), TIGHTEN_CONFIG, DISCOVER_ACCOUNTS, SELECT_ACCOUNT. The worker applies each under its fence (`save_state`, `SessionControls.can_follow`) and writes the result (`mark_applied`).
- Worker → API: `ReadModelStore.publish(session_id, DashboardState JSON, fence, now, stale_after)` each cycle, plus a worker heartbeat. Older than `stale_after` → STALE screen; no heartbeat → DISCONNECTED ("server-side supervision continues").
- Pre-start drafts are written by the API through `SessionStore.create/save_draft` (no fence).
- WP-D: `backend/sessions/service.py` (API-side facade: validate, authorise, audit, append, await) and `backend/sessions/command_handler.py` (worker side). WP-F: SQLite stores and both entry points.
- `SessionService.stop(session_id, actor)` has no reason parameter; every other latch reason is engine-internal.

### 24.2 Simulator, routing and events
- PAPER / RESEARCH_SIMULATION execute on `sim-<session_id>` (`simulated_execution_account_id`), built by `SimulatorFactory.create_execution_session` (WP-S) and fed by a `ReadOnlyMarketData` wrapper (`backend/data/base.py`) — never the broker handle. Simulator ids are session-prefixed.
- `BrokerEventStore` keys and outbox dispatch are scoped by `(provider, environment, account_id)`; `OutboxStore.dispatchable(lease_scope)`.
- `EventRouter` (`backend/services/contracts.py`, WP-F `backend/app/event_router.py`): one handler per adapter; store-before-apply for execution events; quote fan-out incl. simulators; connection events never create workers.
- `check_dispatch_route(mode, intent, handle_environment)` uses the actual handle's environment and requires it to equal the intent's.
- `execution_event_key`: repeatable order events (cancel rejected, amended, protection changed) include `occurred_at`.

### 24.3 Execution
- `EntrySubmitter` (WP-X OrderManager) is the only caller of `try_reserve`; `ExitController` (WP-X ExitManager) defines flatten/close/cancel signatures.
- `RiskReservationBook.convert/release` take the fence; `release_orphans` releases HELD reservations without a persisted intent (`ORPHANED_BEFORE_PERSIST`) on STARTUP / OWNERSHIP_CHANGE.
- `PreDispatchGuard` (implemented by WP-D, injected into WP-X's dispatcher) rechecks OPEN intents; `ExecutionPolicy.max_entry_queue_age_seconds`.
- `ExecutionQuality` (latency, slippage bps/pips) from `OrderIntentRecord.decision_at/decision_reference_price`; `TradeStore.record_execution_quality`; `PositionRow.entry_slippage_*`.

### 24.4 Accounting
- `PositionValuation` carries `quote_time`, `quote_received_at`, `stale`/`stale_reason`, `estimated_exit_cost`; `SessionLedger.mark_to_market(..., *, unresolved_order_outcomes, extra_stale_reasons, unvalued_residuals)`.
- `SessionEquitySnapshot.unvalued_residuals`; flat with unvalued residuals → UNRESOLVED.
- `target_latch_required` (REACHED_ESTIMATED or ACHIEVED) and `target_blocks_entries` (UNRESOLVED).
- One financing rule: cumulative `PositionInfo.accrued_financing` (signed as a charge) → `financing_cost_delta` books the delta; source id `fin:<position>:<cumulative>:<as_of>`.

### 24.5 Evidence, strategy identity and data
- `NetExpectedValue`; `ModelValidationRecord.oos_avg_win_gross_r`, `oos_avg_loss_gross_r`, `observed_net_positive_rate`; problems `WALK_FORWARD_MISSING`, `APPROVAL_INCOMPLETE`, `SCOPE_BROKER_MISSING`; `model_valid`/`evidence_gate` take `broker_name` and `spec`.
- `strategy_version = "<spec_id>@<version>"` (validated); `session_strategy_key(config)` (provider = selected account's provider, model `"none"` when null); registry API `strategy_for(spec_id, key)`.
- `ResearchSpec.content_hash` covers `capability_requirements`.
- `SessionRecord.research_spec_hash`, `model_validation_record_id`, `account_broker_name`, `execution_account_id` are frozen at Start; the worker refuses to resume (BLOCKED `SPEC_CHANGED`) if the registered spec hash differs, and blocks entries if the record is revoked/expired. `SessionPositionRecord.strategy` is mandatory; there is no signal-injection path.
- `backend/data/base.py` (frozen): `Bar`, `MarketHistory` (point-in-time, nothing after `as_of`), `HistoricalDataSource` (RESEARCH priority), `ReadOnlyMarketData`. `Strategy.evaluate(instrument, quote, history, now)`.

### 24.6 Config and preflight
- `RiskSettings.margin_protection_free_margin_ratio` (default 0.25, below `min_free_margin_ratio_after_entry`).
- Crypto overnight (PO-2) at runtime: `SessionConfig.schedule_required()` / `daily_flatten_enforced()` are False only for crypto spot with `allow_overnight_positions=true`; the timing policy then skips the daily flatten and its cutoff.
- `RISK_FIELD_PATHS` add `filters.`, `allowed_instruments`, `calendar_policy_id`; `IDENTITY_FIELD_PATHS` + `FieldChange.identity_related`.
- Preflight codes `SPREAD_FILTER_MISSING` (BLOCKER), `TRADING_SCOPE_MISSING` (BLOCKER for BROKER_DEMO on a view-scope account), `HISTORY_UNAVAILABLE`; `PreflightReview.evidence_no_trade_mode` + note.
- OAuth scope: view ("accounts") scope for PAPER/RESEARCH read-only use (account selectable, `can_trade=False`); `trading` only for BROKER_DEMO.

### 24.7 Gate codes, tests and evidence
- `GATE_CODE_REASONS` maps every code emitted by a frozen contract (automated test); `NoTradeReason.DATA_QUALITY` for WP-C quality codes `QUOTE_OUTLIER`, `QUOTE_GAP`, `QUOTE_INVALID`, `HISTORY_NOT_WARM`.
- `demo_sandbox_orders` marker: opt-in DEMO order-lifecycle suite (also needs `ULTRON_DEMO_SANDBOX_ORDERS=1`).
- `tests/test_audit_excluded_refs.py` automates the excluded-workflow scan.
- Lead integration pass owns `tests/integration/**` (PROGRESS next actions).
