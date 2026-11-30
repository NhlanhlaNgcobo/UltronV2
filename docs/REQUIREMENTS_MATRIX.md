# UltronV2 requirements matrix

Format per v1.3 §1. Last updated 2026-11-30, after contract revision 3.1 (architecture review). Suite at the time of writing: `.venv/Scripts/python -m pytest -q` → see `docs/PROGRESS.md` (revision 3.1 entry) for the exact count. The skip is the demo-sandbox switch self-test, which runs only with `ULTRON_DEMO_SANDBOX=1`. All checks so far are **contract-level unit/smoke tests with no broker**. No observed broker-demo test has run.

## Status legend

| Status | Meaning |
|---|---|
| IMPLEMENTED_AND_TESTED | Code exists and an automated test that was actually run checks it. Here this is almost always a *frozen contract* (types, invariants, pure gate logic) plus smoke tests. |
| IMPLEMENTED_UNVERIFIED | Code exists but is not yet exercised by a test that was run. |
| PARTIAL | The contract exists (and may be tested), but the behaviour implementation is assigned to a work package and not yet built. |
| MISSING | Nothing implemented beyond a mention in the architecture. |
| EXTERNALLY_BLOCKED | Needs something outside the repository: credentials, a demo account, a licensed data source, or a product-owner or live authorisation. |

Owners: WP-A money/risk/accounting, WP-C calendars/filters/data, WP-D session engine, WP-X execution, WP-S simulation/research/validation, WP-E cTrader, WP-F API/persistence, WP-G frontend.

Cross-cutting evidence files: `tests/test_contracts_smoke.py` (**v1**), `tests/test_contracts_v2_smoke.py` (**v2**), `tests/test_contracts_v3_smoke.py` (**v3**), `tests/test_contracts_v31_smoke.py` (**v3.1**), `tests/test_audit_excluded_refs.py` (**scan**).

**Revision 3.1 status corrections.** Rows whose evidence was only a document review are IMPLEMENTED_UNVERIFIED (documentation), not IMPLEMENTED_AND_TESTED; rows whose behaviour needs the engine are PARTIAL. A PARTIAL row moves to IMPLEMENTED_AND_TESTED only with work-package tests **and** the lead integration pass (`tests/integration/**`, PROGRESS next actions).

## A. v1.3 preamble, mission and audit

| ID | Requirement | Implementation files | Status | Evidence / test | Missing work | Blocker |
|---|---|---|---|---|---|---|
| R13-EX1 | Excluded compiler/funding workflow (S3 ide-compile script, paste.debian contract, Phantom compile/deploy/add-liquidity/withdraw) is never used, embedded, fetched or linked; repo scanned; changes recorded | `docs/AUDIT.md` §2 | IMPLEMENTED_AND_TESTED | scan `test_excluded_workflow_is_not_referenced` (whole tree incl. third-party design folder); network guard in `tests/conftest.py` | Keep the allow-list to the audit/handover docs | — |
| R13-EX2 | Videos are not strategy evidence without inspectable transcripts/source | `docs/AUDIT.md` §2 | IMPLEMENTED_UNVERIFIED | Documented. No rule extracted. | — | No transcripts supplied |
| R13-AU1 | Autonomy only inside deterministic server-side controls. No changes to limits, capital, leverage, accounts, instruments, gate or models; no withdrawals; no martingale; no-trade is valid | `backend/config/schema.py` (`classify_running_change`), `backend/core/state.py`, `backend/validation/base.py` | PARTIAL | v3 `test_running_change_tighten_vs_loosen`, `test_evidence_gate_fails_closed_and_scopes` | Engine enforcement (WP-D), sizing has no loss-recovery (WP-A) | — |
| R13-AU2 | Default to paper and broker demo; live configuration and interlocks only, never activated | `backend/core/safety.py` | IMPLEMENTED_AND_TESTED | v1 `test_live_is_hard_disabled`; v3 `test_execution_route_is_enforced_server_side` | Live config UI shows disabled (WP-G) | Live authorisation (by design) |
| R13-M1 | No prior repository: record it honestly; do not present this as a continuation | `docs/AUDIT.md` §1, `docs/ARCHITECTURE.md` §1, `docs/spec/original-baseline-assumptions.md` | IMPLEMENTED_UNVERIFIED | Documentation only (AUDIT §1 corrected in rev 3.1: third-party design folder listed) | — | — |
| R13-M2 | Original spec missing: record the fact, do not invent it | `docs/spec/original-baseline-assumptions.md` | IMPLEMENTED_UNVERIFIED | Documentation only; each item cites v1.1 text or is marked `[ARCHITECT DEFAULT]` | Product owner may confirm defaults | — |
| R13-1a | Requirements matrix with the six columns and five statuses | this file | IMPLEMENTED_UNVERIFIED | Documentation only | Keep updated at each milestone | — |
| R13-1b | Inspect execution paths, lifecycle, money, ownership, retries, secrets, model outputs, data lineage, dashboard sources; no fake metrics or hardcoded confidence | `docs/AUDIT.md` §3 | IMPLEMENTED_UNVERIFIED | Audit table; rev-3.1 correction (third-party folder reviewed, `shoot.py` read) | Re-audit after the work packages land | — |
| R13-1c | Modular app, durable storage, separately supervised worker; the browser never owns timers or secrets | `docs/ARCHITECTURE.md` §3, §15; `backend/services/contracts.py` | PARTIAL | Contract docstrings; rev 3.1 `ControlCommandStore` / `ReadModelStore` | Worker host + API split (WP-F), command handler (WP-D), S14 | — |

## B. v1.3 sections 2–9

| ID | Requirement | Implementation files | Status | Evidence / test | Missing work | Blocker |
|---|---|---|---|---|---|---|
| R13-2a | Versioned ResearchSpec with every §2 field, frozen before optimisation | `backend/strategies/base.py` (`ResearchSpec`, `content_hash`) | IMPLEMENTED_AND_TESTED | v3 `test_research_spec_and_signal_rules` | Baseline specs registered (WP-S) | — |
| R13-2b | One transparent EUR/USD baseline plus a no-trade reference, under identical costs and risk | `backend/strategies/base.py` (`baseline_spec_id`, `is_no_trade_reference`) | PARTIAL | — | WP-S registers the baseline and no-trade specs (hypothesis only) | Historical bid/ask data licence for evaluation (milestone 6) |
| R13-2c | Chronological disjoint splits, purge and embargo, walk-forward, untouched holdout, all trials recorded | `backend/validation/base.py` (`DataSplits`, `validation_problems`, `trials_recorded`) | IMPLEMENTED_AND_TESTED | v3 `test_validation_problems_detect_bad_evidence` | Pipelines (milestone 6, stub) | Data |
| R13-3a | ModelValidationRecord with every §3 field | `backend/validation/base.py` | IMPLEMENTED_AND_TESTED | v3 `_record` fixture builds every field | Report template (WP-S) | — |
| R13-3b | Entry gate = calibrated p ≥ 0.85 AND approved in-scope validation AND EV > 0 after costs AND risk/execution gates; fails closed without evidence | `backend/validation/base.py` (`evidence_gate`), `backend/core/gates.py` | IMPLEMENTED_AND_TESTED | v3 `test_evidence_gate_fails_closed_and_scopes` (incl. COSTS_EXCEED_EDGE); v3.1 `test_model_valid_checks_broker_spec_and_label` | Engine composition with live costs (WP-D) | — |
| R13-3c | One-sided lower bound ≥ 0.85 in the traded region; effective-sample policy declared before the holdout; no universal sample count | `backend/validation/base.py` (`LowerBoundPolicy`, `EffectiveSamplePolicy`) | IMPLEMENTED_AND_TESTED | v3 (`LOWER_BOUND_BELOW_THRESHOLD`, `INSUFFICIENT_EFFECTIVE_SAMPLE`) | Bootstrap implementation (milestone 6) | — |
| R13-3d | Stress cases with pass criteria declared before the run | `backend/validation/base.py` (`StressCase`) | IMPLEMENTED_AND_TESTED | v3 (STRESS_* codes) | Stress runner (WP-S, stub) | — |
| R13-3e | RESEARCH_SIMULATION may run unvalidated hypotheses on PAPER only, labelled everywhere | `backend/core/enums.py` (`Mode.RESEARCH_SIMULATION`), `backend/core/safety.py`, `backend/validation/base.py`, `backend/sessions/base.py` | PARTIAL | v3 `test_research_simulation_mode_and_po_decisions`, route test, gate test | Simulator run path (WP-S); UI labels (WP-G) | — |
| R13-4a | Fill no earlier than first eligible quote after decision + latency; no same-bar-close fills | `backend/brokers/paper/policy.py` | PARTIAL | v3 `test_fill_policy_and_session_record` | Simulator (WP-S) | — |
| R13-4b | Conservative candle ambiguity; gaps beyond stops; partial fills; rejects; minimum commissions; expiry; closures; queue/liquidity assumptions | `backend/brokers/paper/policy.py` | PARTIAL | — | WP-S (S12) | — |
| R13-4c | Seeds and config hashes persisted; modes labelled separately (`RunKind`) | `backend/persistence/ports.py` (`RunManifest`), `backend/config/schema.py` (`config_hash`) | PARTIAL | v3 config-hash test | RunStore (WP-F), simulator (WP-S) | — |
| R13-4d | Candle-only data labelled; cannot establish scalping readiness | `backend/validation/base.py` (`CANDLE_ONLY_SCALPING`) | IMPLEMENTED_UNVERIFIED | — | Covered by S11 tests (WP-S) | — |
| R13-5a | Order intent persisted before submission (outbox); unique command ids; durable events; idempotent processing | `backend/execution/base.py`, `backend/persistence/ports.py` | PARTIAL | v3 `test_outbox_intent_rules`, `test_event_key_dedupes_deals_and_retry_plateaus` | WP-X, WP-F | — |
| R13-5b | Timeout ⇒ UNKNOWN ⇒ reconcile before resubmission | `backend/brokers/base.py` (`order_absence_proven`), `backend/execution/base.py` | PARTIAL | v2 `test_order_absence_proof` | WP-X (T22, S2) | — |
| R13-5c | One execution owner: renewable lease + fencing on every dispatch; reconcile in-flight requests on ownership change | `backend/core/lease.py`, `backend/persistence/ports.py` (`LeaseStore`) | PARTIAL | v3 `test_fencing_token_check` | SQLite CAS (WP-F), worker (WP-D), S4 incl. stale-fence convert/release refused (WP-X) | — |
| R13-5d | Partial fills, cancel/fill races, cancel rejection, late and out-of-order fills, duplicate deals | `backend/execution/base.py` (`INTENT_TRANSITIONS`, `execution_event_key`) | PARTIAL | v3 transition asserts | WP-X (S5), WP-A (S6) | — |
| R13-5e | Reserve risk for pending orders and filled positions, atomically | `backend/execution/base.py` (`RiskReservationBook`), `backend/accounting/base.py` (`pending_reservations`) | PARTIAL | v2 `test_remaining_loss_allowance_subtracts_open_stop_risk` | WP-X (S1, orphan release), WP-F SQLite (BEGIN IMMEDIATE helper) | — |
| R13-5f | Reconcile after reconnect and at a configurable interval | `backend/config/schema.py` (`reconcile_interval_seconds`), `backend/execution/base.py` (`ReconcileReason`) | PARTIAL | — | WP-X, WP-D | — |
| R13-5g | Broker-native stops verified on each filled quantity; failure ⇒ block entries + emergency flatten; never cancel protection on pause | `backend/execution/base.py` (`ProtectionVerification`), `backend/core/enums.py` (`PROTECTION_FAILURE`) | PARTIAL | — | WP-X (S7) | Demo check of cTrader SL semantics (UNVERIFIED) |
| R13-5h | Bounded retry/backoff, alert escalation, protective priority over research; EXIT_PENDING never abandoned | `backend/execution/base.py` (`CommandPriority`, `RetryPolicy`) | PARTIAL | v3 retry plateau test | WP-X | — |
| R13-6a | States DRAFT…BLOCKED with tested transitions | `backend/core/state.py`, `backend/core/enums.py` | IMPLEMENTED_AND_TESTED | v1 `test_state_machine`; v2 latch test; v3 lifecycle, latch and completion tests | Engine driver (WP-D) | — |
| R13-6b | Desired state separate from observed broker state; a fault never implies flat | `backend/core/state.py` (`SessionControls`, `ObservedExposure.mark_stale`) | IMPLEMENTED_AND_TESTED | v3 `test_completion_requires_verification` | WP-D/WP-X persistence of observed state | — |
| R13-6c | Pause entries / stop-and-flatten / emergency stop as distinct controls; emergency has the highest priority and never just kills the worker | `backend/sessions/base.py` (`ControlCommand`), `backend/services/contracts.py`, `backend/execution/base.py` | PARTIAL | v3 `test_controls_latch_semantics` | WP-D, WP-X, WP-F (routes), WP-G (buttons) | — |
| R13-6d | Latch STOPPING at target before exits; confirm only from reconciled net; TARGET_TRIGGERED_BUT_NOT_ACHIEVED; no chasing; auditable fee amendments | `backend/accounting/base.py` (`evaluate_target`, `classify_outcome`, `amend_report`) | PARTIAL | v3 `test_outcome_and_post_completion_amendment`; v3.1 `test_target_latch_and_unvalued_residuals` | Engine latch before exits (WP-D), target monitor (WP-A) | — |
| R13-6e | Completion requires no owned positions, no executable entry orders, no unresolved outcomes; dust disclosed | `backend/core/state.py` (`completion_blockers`, `ResidualHolding`) | IMPLEMENTED_AND_TESTED | v3 completion test | WP-X observed exposure, WP-A dust valuation | — |
| R13-6f | Config and strategy/model versions frozen at start; tightening audited; loosening needs a new session | `backend/config/schema.py` (`classify_running_change`, `config_hash`), `backend/persistence/ports.py` | PARTIAL | v3 `test_running_change_tighten_vs_loosen`; v3.1 started-record freeze test | Freeze at Start + spec-hash resume check (WP-D), audit | — |
| R13-7a | Decimal only; explicit currency and units; broker precision recorded | `backend/core/money.py`, `backend/brokers/base.py` | IMPLEMENTED_AND_TESTED | v1 float/currency tests; v2 broker float test | — | — |
| R13-7b | Pre-submit recheck of freshness, spread, status, ownership, exposure, stop, margin, costs, risk, allowance | `docs/ARCHITECTURE.md` §8; gate contracts | PARTIAL | — | WP-D PreDispatchGuard + decision gates; WP-X dispatcher calls it (rev 3.1 contract) | — |
| R13-7c | Worst-case loss of open positions and outstanding orders vs remaining allowance; account-wide margin headroom | `backend/accounting/base.py`, `backend/risk/base.py` (`ACCOUNT_MARGIN_HEADROOM`), `backend/config/schema.py` | PARTIAL | v2 allowance test | WP-A sizing, WP-X book | — |
| R13-7d | Append-only ledger, unique deal ids, explicit amendments, reconciled to the provider; separate realised, unrealised, estimated exit cost and settled fee figures | `backend/accounting/base.py` (`LedgerEntry`, `LedgerAmendment`, snapshot fields) | PARTIAL | v3 target/amendment tests | WP-A ledger, WP-F tables | — |
| R13-7e | Time-stamped conversions; stale/missing ⇒ block entries; stale equity shown as stale | `backend/risk/base.py` (`ConversionRate.is_stale`), `backend/accounting/base.py` (`stale`), `backend/services/dto.py` | PARTIAL | v3 stale-target test | WP-A converter, WP-G rendering (S15) | — |
| R13-7f | Deposits and external profits never satisfy the target; 10 + 100 = 110 is a stopping rule only | `backend/accounting/base.py` | PARTIAL | v1 target test | WP-A (S16) | — |
| R13-8a | Event vs receive time, missing intervals, outliers, quote age, clock health, per-strategy freshness | `backend/core/freshness.py`, `backend/strategies/base.py` (`data_freshness`) | PARTIAL | v3 `test_quote_freshness_and_clock` | WP-C monitors (missing intervals, outliers) | — |
| R13-8b | No future or revised data leaks into historical decisions | `backend/strategies/base.py` (`inputs_as_of`), `backend/core/freshness.py` | PARTIAL | v3 signal and freshness tests | WP-S replay, WP-C | — |
| R13-8c | Secrets encrypted server-side, redacted; minimum scopes; withdrawals disabled; per-command ownership | `backend/security/secrets.py`, ARCHITECTURE §14, §16 | PARTIAL | v1 `test_secret_box_roundtrip` | WP-E token store, WP-F auth | — |
| R13-8d | Server-side demo/live separation; token refresh with concurrency control; pinned dependencies | `backend/core/safety.py`, ARCHITECTURE §13 | PARTIAL | v3 route test | WP-E | — |
| R13-8e | LLMs never in the decision path; untrusted documents; no self-modification | `backend/strategies/base.py` (`ProbabilitySource`), `backend/sessions/base.py` | PARTIAL | v3 signal rules (no LLM member) | Decision pipeline exists only as contract; WP-D test that no LLM is called | — |
| R13-8f | Monitoring can block entries; retraining only produces a candidate; three separate flags | `backend/validation/base.py` (`ValidationStatus`), `backend/config/schema.py` (`ReadinessFlags`) | PARTIAL | v3 `test_readiness_flags_are_separate` | Monitoring (milestone 7, stub) | — |
| R13-9a | Readiness panel (7 categories, each with cause and next action) | `backend/sessions/base.py`, `backend/services/dto.py` | PARTIAL | v3 `test_readiness_panel_and_decisions` | WP-D assembly, WP-G UI | — |
| R13-9b | "Why no trade" decision log with the per-decision fields | `backend/sessions/base.py` (`DecisionRecord`, `GATE_CODE_REASONS`) | PARTIAL | v3 decision tests | WP-D, WP-F store, WP-G | — |
| R13-9c | Charts and totals from the same ledger with freshness and mode; drawdown, expectancy, average win/loss, sample size; zero-denominator safety | `backend/services/dto.py` (`PerformanceStats`, `DashboardState`) | PARTIAL | v3 `test_performance_zero_denominator_safety` | WP-A computation, WP-G | — |
| R13-9d | Loading, disconnected, stale, empty, blocked and EXIT_PENDING screens; mode prominent | `backend/services/dto.py` (`ScreenState`) | PARTIAL | DTO validator (EXIT_PENDING screen) | WP-G | — |
| R13-10a | Example config without secrets, setup/run instructions, validation report template, runbook | — | MISSING | — | WP-F (examples, runbook), WP-S (report template), WP-E (demo setup) | — |
| R13-10b | Mocked tests reported separately from observed broker-demo tests; sandbox-only switch; never point CI at live | `tests/conftest.py`, `pyproject.toml` markers | IMPLEMENTED_AND_TESTED | v3 sandbox tests | — | — |
| R13-10c | Final handover states separately: software implemented / broker-demo verified / strategy validated / live disabled | `docs/PROGRESS.md` | PARTIAL | — | Final milestone report | — |

## C. v1.1 requirements (sections 1–18, 20)

| ID | Requirement | Implementation files | Status | Evidence / test | Missing work | Blocker |
|---|---|---|---|---|---|---|
| V1-1 | Shared session budget, duration, net target, max loss, 85% gate, metrics; 10 + 100 = 110 | `backend/config/schema.py`, `backend/accounting/base.py` | PARTIAL | v1 config/target tests | Engine, ledger | — |
| V1-2 | Replaced original requirements (crypto long-only spot, forex long/short, no overnight forex, no futures/margin crypto, separate 85% per strategy/market) | `backend/config/schema.py`, `backend/strategies/base.py`, `backend/validation/base.py` | PARTIAL | v1 `test_crypto_invariants`, `test_forex_overnight_rejected`; v3.1 crypto overnight test | Margin confined to forex with explicit config (WP-A sizing/WP-D preflight tests) | — |
| V1-3 | market_type separate from trading_style; per-combination versions, reports, cost and execution assumptions | `backend/core/enums.py`, `StrategyKey`, `ValidationScope` | PARTIAL | v3 scope test; v3.1 `SupportedCombination` DTO | `supported_combinations` (WP-D) + route (WP-F) + Start-flow filtering (WP-G); per-combination cost models | — |
| V1-4 | Start flow: market → account → mode → style → settings → review → start; no silent switches | `backend/services/contracts.py`, `dto.py`, `config/schema.py` | PARTIAL | v2 `with_changes` test | WP-D preflight/start, WP-F routes, WP-G flow | — |
| V1-5a | cTrader OAuth, app registration, redirect, server-side tokens, account discovery and explicit selection, demo/live distinction | `docs/research/ctrader-open-api.md`; `backend/brokers/ctrader/` (empty) | MISSING | — | WP-E | Application registration + demo credentials (user) |
| V1-5b | Bid/ask subscription, instruments, balances, positions, orders, place/amend/cancel, protection, events, reconciliation, token rotation, heartbeat, reconnect, rate limits | `backend/brokers/base.py` | PARTIAL | v2 broker contract tests | WP-E | Demo credentials |
| V1-5c | OANDA and IG extension points; never fake connections; capability-driven selection | `backend/brokers/oanda`, `ig`, `_unavailable.py` | IMPLEMENTED_AND_TESTED | v1 `test_interface_only_adapters_never_fake` | — | — |
| V1-5d | Capability discovery (13 items); a missing capability blocks the strategy | `backend/brokers/base.py` (`BrokerCapabilities`, `missing_*`) | PARTIAL | v2 `test_instrument_level_capabilities_exist` | WP-E mapping, WP-D preflight | — |
| V1-6 | EUR/USD first; actual broker instrument ids; no automatic exotics or CFDs | `backend/instruments/` (empty), `SessionRecord.resolved_instruments` | MISSING | — | WP-A registry, WP-E resolution | — |
| V1-7 | Scalping: fresh bid/ask, spread, minimum commission, cost-vs-edge rejection, latency/slippage measurement, frequency limit, cooldown, max hold, native protection, no LLM per tick | `backend/config/schema.py` (`ExecutionPolicy`), `backend/strategies/base.py` | PARTIAL | — | WP-X `ExecutionQuality` (latency/slippage), WP-F persistence, WP-G display; WP-D gates; WP-S | — |
| V1-8 | Day trading: window, flatten cutoff, entry cutoff, no rollover, weekly close, continue next day, timezone-aware, EXIT_PENDING on failure | `backend/calendars/base.py`, `ScheduleSettings` | PARTIAL | v2 schedule validation test | WP-C, WP-D, WP-X | — |
| V1-9 | 72 elapsed hours; persisted start, deadline, windows, cutoffs, closures, maintenance, holidays; show time remaining etc. | `backend/calendars/base.py` (`SessionTimingPlan`), `SessionRecord` | PARTIAL | — | WP-C (T17) | — |
| V1-10 | Broker cash, equity, margin and free margin stored separately from allocation; leverage policy; $10 handling | `backend/brokers/base.py` (`AccountSnapshot`), `backend/risk/base.py`, `effective_leverage_cap` | PARTIAL | v1 leverage test; v2 account snapshot test | WP-A, WP-D preflight | — |
| V1-11 | 10-step sizing from broker metadata | `backend/risk/base.py` | PARTIAL | — | WP-A (T11, T13) | — |
| V1-12 | Forex accounting: equity formula, no double-counted spread or fees, gross/net, executable side, target currency, attribution | `backend/accounting/base.py` | PARTIAL | v1 quote side test | WP-A | cTrader GROSS/NET basis UNVERIFIED |
| V1-13 | Explicit direction; netting vs hedging; position-specific close; never touch unrelated positions | `backend/brokers/base.py` (`netting_entry_permitted`, `OrderRequest`) | PARTIAL | v1 close test; v2 netting test | WP-X (T14, T15) | — |
| V1-14 | Event filter policy; licensed calendar only; stale ⇒ block entries; spread and volatility filters | `backend/calendars/base.py` (`EventPolicy`, `UnavailableEventCalendar`), `FilterSettings` | PARTIAL | v1 `test_fail_closed_stubs` | WP-C filters | No licensed calendar API (EXTERNALLY_BLOCKED for real events) |
| V1-15 | 85% gate kept, separate models per market/style/direction/broker, EV with full distribution; protective exits independent of probability | `backend/validation/base.py`, `backend/strategies/base.py` | PARTIAL | v3 evidence-gate test | WP-D (T24), milestone 6 | — |
| V1-16 | Dashboard header, metrics, forex panel, position table, filters, no mixed modes | `backend/services/dto.py` | PARTIAL | v2 `test_history_result_refuses_mixed_modes` | WP-G, WP-D | — |
| V1-17 | Config schema; preflight rejects incomplete config; resolved ids; null leverage ≠ unlimited | `backend/config/schema.py` | PARTIAL | v1/v2/v3 config tests | WP-D preflight | — |
| V1-18 | Provider-neutral layer and the suggested module layout | `backend/` tree, ARCHITECTURE §4 | IMPLEMENTED_AND_TESTED | v1 `test_all_backend_modules_import` | — | — |
| V1-20 | Implementation sequence; no real trading activated | ARCHITECTURE §1, §20 | IMPLEMENTED_AND_TESTED | Live tests | — | Live authorisation (by design) |

## D. v1.1 acceptance tests T1–T26 (spec section 19)

All are `@pytest.mark.acceptance(N)` in the owner's `test_acceptance_NN_*.py`. None of these files exists yet.

| ID | Test | Owner | Implementation files | Status | Evidence / test | Missing work | Blocker |
|---|---|---|---|---|---|---|---|
| T1 | Crypto spot rules remain unchanged | WP-D | `config/schema.py`, baseline assumptions | PARTIAL | v1 `test_crypto_invariants` | Full preflight/engine test | — |
| T2 | Selecting Forex requires a forex broker account | WP-D | `config/schema.py` (`ACCOUNT_MARKET_MISMATCH`) | PARTIAL | — | Preflight implementation | — |
| T3 | Demo and live broker accounts cannot be mixed | WP-E | `core/safety.py` | PARTIAL | v2 account-environment test | Adapter allow-list and isLive refusal | — |
| T4 | Switching style does not silently change risk limits | WP-F | `config/schema.py` (`with_changes`, diff) | PARTIAL | v2 `test_with_changes_revalidates_and_diffs` | API edit route test | — |
| T5 | 10 + 100 requires 110 session equity | WP-A | `accounting/base.py` | PARTIAL | v1 target test | Ledger test | — |
| T6 | Spread, commissions, financing affect target accounting correctly | WP-A | `accounting/base.py` | MISSING | — | Valuation + ledger | — |
| T7 | Margin not deducted as an expense | WP-A | `accounting/base.py` | MISSING | — | Ledger | — |
| T8 | Gross notional not treated as cash spent | WP-A | `accounting/base.py` | MISSING | — | Valuation | — |
| T9 | Account-currency conversion for non-USD accounts | WP-A | `risk/base.py` | MISSING | — | Converter | — |
| T10 | Long/short P&L use the correct executable prices | WP-A | `brokers/base.py` (`Quote.exit_price`) | PARTIAL | v1 `test_quote_close_sides` | Valuation test | — |
| T11 | Minimum volume failure skips the trade | WP-A | `risk/base.py` | MISSING | — | Sizer | — |
| T12 | Leverage never raised automatically | WP-A | `config/schema.py` | PARTIAL | v1 leverage test | Sizer test | — |
| T13 | Sizing includes conversion and minimum commissions | WP-A | `risk/base.py` | MISSING | — | Sizer | — |
| T14 | Netting cannot accidentally reverse a position | WP-X | `brokers/base.py` (`netting_entry_permitted`) | PARTIAL | v2 netting test | Order manager test | — |
| T15 | Unrelated manual positions are untouched | WP-X | `brokers/base.py` | MISSING | — | Reconciler/exit manager | — |
| T16 | Market closure blocks entries | WP-C | `calendars/base.py` | MISSING | — | Trading calendar | — |
| T17 | A 72-hour session does not extend over a weekend | WP-C | `calendars/base.py` | MISSING | — | Timing policy | — |
| T18 | Daily flattening respects DST changes | WP-C | `config/schema.py` (IANA tz) | MISSING | — | Timing policy | — |
| T19 | Rollover charges recorded when an exit is delayed | WP-A | `accounting/base.py` | MISSING | — | Ledger + financing events | — |
| T20 | Stale required calendar blocks new entries | WP-C | `calendars/base.py` | PARTIAL | v1 `test_fail_closed_stubs` | Event policy gate | — |
| T21 | Token refresh does not lose access or create duplicate workers | WP-D | `persistence/ports.py`, `core/lease.py` | PARTIAL | — | Worker registry + lease; WP-E/WP-F supporting | Observed demo check: credentials |
| T22 | Unknown broker outcomes reconciled before retry | WP-X | `brokers/base.py`, `execution/base.py` | PARTIAL | v2 absence-proof test | Order manager | — |
| T23 | Crypto model confidence cannot authorise a forex trade | WP-S | `validation/base.py` | PARTIAL | v3 `MODEL_SCOPE_MISMATCH` assertion | Acceptance test with registry + baseline strategies | — |
| T24 | Protective exits do not require an 85% prediction | WP-D | ARCHITECTURE §8 | MISSING | — | Engine | — |
| T25 | Target reached on estimates but missed after closure is not achieved | WP-A | `accounting/base.py` | PARTIAL | v1/v3 target tests | Ledger acceptance test | — |
| T26 | UI distinguishes allocation, broker equity, margin and exposure | WP-G | `services/dto.py` (`PrimaryMetrics` vs `ForexRiskPanel`) | PARTIAL | — | Frontend | — |

## E. v1.3 acceptance scenarios S1–S17 (numbered in v1.3 §10 order)

All are `@pytest.mark.scenario(N)` in the owner's `test_scenario_NN_*.py`. None exists yet. All are mocked or simulated unless they are marked `demo_sandbox`.

| ID | Scenario | Owner | Implementation files | Status | Evidence / test | Missing work | Blocker |
|---|---|---|---|---|---|---|---|
| S1 | Two simultaneous entry signals cannot overspend reserved risk | WP-X | `execution/base.py` (`RiskReservationBook`) | PARTIAL | v2 allowance test | Book + concurrency test (WP-F SQLite supporting) | — |
| S2 | Broker accepts an order but the response is lost: no duplicate entry | WP-X | `execution/base.py`, `brokers/base.py` | PARTIAL | v2 absence-proof test | Order manager + fault-injecting fake | — |
| S3 | Worker crashes after submission and restarts: exposure reconciles before trading | WP-X | `execution/base.py` (DISPATCHING semantics) | MISSING | — | Restart test | — |
| S4 | Old worker resumes after takeover: cannot dispatch | WP-X | `core/lease.py`, `persistence/ports.py` | PARTIAL | v3 `test_fencing_token_check` | Dispatcher + store test | — |
| S5 | Partial fill after cancellation: exposure protected and reconciled | WP-X | `execution/base.py` (`late_fill`) | PARTIAL | v3 transition asserts | Event processor + verifier | — |
| S6 | Duplicate deal events do not duplicate P&L or fees | WP-A | `execution/base.py` (`execution_event_key`), `accounting/base.py` (`LedgerEntry`) | PARTIAL | v3 event-key test | Ledger idempotency test | — |
| S7 | Stop attachment fails: entries block, emergency exit stays supervised | WP-X | `execution/base.py` (`ProtectionVerification`), `core/enums.py` | MISSING | — | Verifier + emergency flatten | — |
| S8 | Session expiry during a disconnect stays EXIT_PENDING until verified flat | WP-D | `core/state.py` | PARTIAL | v3 completion test | Engine test | — |
| S9 | Target crossed before costs but missed on closure is never reported achieved | WP-A | `accounting/base.py` | PARTIAL | v3 target/outcome tests | Ledger scenario | — |
| S10 | Low-data confidence estimates cannot unlock operational trading | WP-S | `validation/base.py` | PARTIAL | v3 `INSUFFICIENT_EVIDENCE` on low effective sample | Scenario via registry + engine fake | — |
| S11 | Calibration/test overlap or feature leakage fails validation | WP-S | `validation/base.py` | PARTIAL | v3 `SPLIT_OVERLAP`, `FEATURE_LEAKAGE` | Leakage detector on a sample dataset | — |
| S12 | Candle ambiguity never creates an automatic winning trade | WP-S | `brokers/paper/policy.py` | PARTIAL | — | Simulator | — |
| S13 | Demo credentials cannot reach the live execution route | WP-E | `core/safety.py` (`assert_execution_route`), `tests/conftest.py` | PARTIAL | v3 route + sandbox tests | Adapter host allow-list test | — |
| S14 | Browser reload or closed tab cannot interrupt server-side management | WP-F | ARCHITECTURE §15 | MISSING | — | Worker host + API test | — |
| S15 | Stale quotes, missing conversion rates and calendar failure block affected entries | WP-C | `core/freshness.py`, `risk/base.py`, `calendars/base.py` | PARTIAL | v3 freshness test | Composed gate test | — |
| S16 | Unrelated deposits/positions cannot improve reported session returns | WP-A | `accounting/base.py`, `core/enums.py` (`BALANCE_CHANGE`) | MISSING | — | Ledger | — |
| S17 | Property-based tests: currency units, rounding, long/short valuation, budget invariants | WP-A | `core/money.py` | MISSING | — | Seeded property tests (stdlib RNG harness; no new dependency) | — |

## F. External blockers (precise setup steps)

1. **cTrader demo (WP-E observed tests):**
   - register an Open API application at the cTrader Open API portal (see `docs/research/ctrader-open-api.md` §1) with redirect URI `http://127.0.0.1:<port>/api/oauth/ctrader/callback`;
   - set `ULTRON_CTRADER_CLIENT_ID`, `ULTRON_CTRADER_CLIENT_SECRET` and `ULTRON_CTRADER_REDIRECT_URI` in a git-ignored `.env`;
   - connect a **demo** account of an eligible broker;
   - run `ULTRON_DEMO_SANDBOX=1 .venv/Scripts/python -m pytest -m demo_sandbox`.

   Until then, every UNVERIFIED research item stays UNVERIFIED.
2. **Economic calendar:** no licensed calendar API is configured. A strategy whose policy requires a calendar is blocked from entries.
3. **Historical bid/ask data** (milestone 6): a data source and licence must be chosen before any validation report can exist.
4. **Live:** needs a future explicit authorisation for a concrete account, strategy and risk configuration, plus a reviewed code change (ARCHITECTURE §20).

## G. Revision 3.1 additions (architecture review)

| ID | Requirement | Implementation files | Status | Evidence / test | Missing work | Blocker |
|---|---|---|---|---|---|---|
| R31-1 | API process never holds a lease; commands via ControlCommandStore; dashboard via ReadModelStore | `backend/persistence/ports.py`, `backend/services/contracts.py` | PARTIAL | v3.1 started-record/command test | WP-F stores + processes, WP-D facade/handler | — |
| R31-2 | Per-session simulated execution account, scoped event keys/outbox, read-only market data to the simulator | `ports.py`, `backend/data/base.py`, `services/contracts.py` (`SimulatorFactory`) | PARTIAL | v3.1 `test_dispatch_route_uses_the_actual_handle` | WP-S factory, WP-F registry/router, WP-X dispatcher | — |
| R31-3 | Single reservation owner; fenced convert/release; orphan release; pre-dispatch guard | `backend/execution/base.py` | PARTIAL | — | WP-X, WP-D guard | — |
| R31-4 | EV in account money from the record's outcome distribution minus live costs | `backend/validation/base.py` (`NetExpectedValue`) | IMPLEMENTED_AND_TESTED | v3 evidence-gate test | WP-D builds it from sizing | — |
| R31-5 | Margin-protection and event exits; stop-out handling | `config/schema.py` (`margin_protection_free_margin_ratio`), ARCHITECTURE §8 | PARTIAL | v3.1 margin ratio test | WP-D (T24), WP-X (STOP_OUT) | — |
| R31-6 | Point-in-time market history; no future data | `backend/data/base.py` | PARTIAL | v3.1 `test_bars_and_no_future_data` | WP-C buffer + warm-up, WP-S/WP-E sources | Historical data licence (research) |
| R31-7 | One financing booking rule (cumulative delta) | `accounting/base.py` (`financing_cost_delta`) | IMPLEMENTED_AND_TESTED | v3.1 financing test | WP-A ledger (T19), WP-E/WP-S sign normalisation | cTrader swap sign UNVERIFIED |
| R31-8 | Every emitted gate code maps to a NoTradeReason | `sessions/base.py` | IMPLEMENTED_AND_TESTED | v3.1 `test_every_emitted_gate_code_is_mapped` | Packages adding codes must add mappings (request) | — |
| R31-9 | Opt-in DEMO order-lifecycle evidence for UNVERIFIED cTrader items | `tests/conftest.py` (`demo_sandbox_orders`) | PARTIAL | switch only | WP-E suite | Demo credentials (user) |

## Implementation status - 2026-11-30 (lead build, supersedes earlier per-row statuses where they differ)

The four statements v1.3 section 10 requires, kept separate:

| Statement | Status |
|---|---|
| **Software implemented** | Yes for v1.3 milestones 1-5 (and v1.1 steps 1-8): money domain, timing, simulator, execution engine, session engine, worker, API, Settings vault, dashboard, cTrader demo adapter, Binance Spot Testnet adapter. Milestones 6-7 (model validation pipeline, licensed calendar) remain fail-closed contracts. |
| **Broker-demo verified** | **No.** Every broker test is MOCKED (fake cTrader server on loopback; mocked Binance HTTP). No observed demo/testnet check has run; the cTrader UNVERIFIED items (research section 12) stay UNVERIFIED. |
| **Strategy validated** | **No.** No `ModelValidationRecord` exists; every operational entry is an insufficient-evidence no-trade. Baselines are research hypotheses. |
| **Live disabled** | **Yes** (`LIVE_TRADING_ENABLED = False`; demo/testnet host allow-lists; route checks on every dispatch; schema refuses LIVE configs). |

| Id | Owner test (mocked unless stated) | Status |
|---|---|---|
| T1, T2, T24, S8 | `tests/sessions/test_session_runtime.py` | IMPLEMENTED_AND_TESTED |
| T3, S13 | `tests/ctrader/test_ctrader_adapter.py` | IMPLEMENTED_AND_TESTED (mocked); observed demo check EXTERNALLY_BLOCKED (credentials) |
| T4, T21, S14 | `tests/api/test_api_worker.py` | IMPLEMENTED_AND_TESTED |
| T5-T13, T19, T25, S6, S9, S16 | `tests/money/test_money_acceptance.py` | IMPLEMENTED_AND_TESTED |
| S17 | `tests/money/test_money_properties.py` (hypothesis) | IMPLEMENTED_AND_TESTED |
| T14, T15, T22, S1-S5, S7 | `tests/execution/test_execution_scenarios.py` (real engine + SQLite + simulator with fault injection) | IMPLEMENTED_AND_TESTED |
| T16, T17, T18, T20, S15 | `tests/calendars/test_timing_acceptance.py` | IMPLEMENTED_AND_TESTED |
| T23, S10, S11, S12 | `tests/simulation/test_simulation.py` | IMPLEMENTED_AND_TESTED |
| T26 | `frontend/src/dashboard.test.tsx` (vitest) | IMPLEMENTED_AND_TESTED |
| Binance spot (user request) | `tests/binance/test_binance_adapter.py` | IMPLEMENTED_AND_TESTED (mocked); observed testnet check EXTERNALLY_BLOCKED (keys) |
| Settings key vault | `tests/persistence/test_sqlite_store.py`, `tests/api/test_api_worker.py` | IMPLEMENTED_AND_TESTED |

Test runs on 2026-11-30: backend `pytest` 174 passed, 1 skipped (demo sandbox switch off); frontend `vitest` 5 passed, `tsc` clean, `vite build` ok. Manual end-to-end run: worker + API + Vite, research session started through the API, worker restarted and resumed the session through reconciliation, screenshots reviewed (desktop and mobile, no console errors, no overflow).

Known gaps (honest): Binance user data is polled (WebSocket `userDataStream.subscribe` not implemented); cTrader uses account-leverage margin as a fallback when no broker expected-margin prefetch is done; no licensed economic calendar; no model-validation pipeline; no observed broker-demo runs.
