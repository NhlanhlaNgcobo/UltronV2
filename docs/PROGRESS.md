# UltronV2 progress and handover log

This log lets a later session resume **without inventing history**. Append new entries at the top of "Session log". Never edit past entries; correct them with a new entry. Work packages write `docs/wp/<WP>.md`, and the lead merges those into this file.

## How to resume

1. Read `UltronV2_Enhanced_Claude_Prompt.md` (v1.3, takes precedence), `docs/spec/forex-extension-v1.1.md`, `docs/ARCHITECTURE.md`, `docs/REQUIREMENTS_MATRIX.md`, `docs/AUDIT.md` and this file.
2. Environment:
   - Windows 10, project root `c:/Users/user/Desktop/UltronV2`. It is **not** a git repository; do not `git init` or commit.
   - Python venv at `.venv/` (3.12); run tests with `.venv/Scripts/python -m pytest -q`.
   - Dev-only proto tooling: `.venv/Scripts/python -m pip install -e .[dev-proto]` (WP-E only).
3. Re-run the excluded-dependency scan from `docs/AUDIT.md` §2 before every milestone report.
4. Never contact brokers or live endpoints from tests. Observed demo tests run only with `ULTRON_DEMO_SANDBOX=1` and demo credentials. Live stays hard-disabled.

## Current status (2026-11-27, after contract revision 3)

The four statements v1.3 §10 requires, kept separate:

| Statement | Status |
|---|---|
| **Software implemented** | Frozen contracts only: types, invariants, pure gate/transition/outcome logic, with smoke tests. No work-package implementation exists yet (no engine, no adapters, no simulator, no API, no UI). |
| **Broker-demo verified** | **No.** No cTrader connection has been made. No observed demo test has run. Every UNVERIFIED research item stays UNVERIFIED. |
| **Strategy validated** | **No.** No ModelValidationRecord exists, and `NoValidatedModels` is the only registry. Every operational entry fails closed with INSUFFICIENT_EVIDENCE. |
| **Live disabled** | **Yes.** `LIVE_TRADING_ENABLED = False` (Final constant), `assert_execution_route` on every dispatch, demo-only host allow-list (WP-E to implement), Live shown disabled. |

Tests actually run: `.venv/Scripts/python -m pytest -q` → **80 passed, 1 skipped** (the skip is the sandbox-switch self-test). All of them are contract/unit tests. None is mocked-broker or observed-broker.

### v1.3 milestone progress

| Milestone | State |
|---|---|
| 1 Audit, baseline tests, requirements matrix | **Done**: `docs/AUDIT.md`, `docs/REQUIREMENTS_MATRIX.md`, suite green |
| 2 Typed config, state transitions, ledger, sizing, invariant tests | Contracts done; implementations assigned (WP-A, WP-D) |
| 3 Reproducible forex simulation + dashboard integration | Contracts done (`FillPolicy`, `RunManifest`, DTOs); implementations assigned (WP-S, WP-D, WP-F, WP-G) |
| 4 cTrader demo auth, metadata, read-only reconciliation | Research done; implementation assigned (WP-E); observed checks EXTERNALLY_BLOCKED on credentials |
| 5 Demo order lifecycle, protection, recovery, fault injection | Contracts done (`execution/base.py`); implementation assigned (WP-X, WP-E) |
| 6 Strategy research, calibration, validation reports | Fail-closed contracts and stubs only (this pass) |
| 7 Scheduling/calendar rules, monitoring, runbook | Session timing, schedules and flattening in scope (WP-C); calendar monitoring and runbook stubs |

### Next actions

1. Dispatch the 8 work packages (A, C, D, X, S, E, F, G) in parallel, each against the frozen contracts with in-memory fakes.
2. Merge the `docs/wp/*.md` handovers into this file, update `REQUIREMENTS_MATRIX.md` statuses, and re-run the full suite and the scan.
3. Integration pass (lead): wire the composition root (WP-F `backend/app/`), then run the end-to-end PAPER and RESEARCH_SIMULATION sessions.
4. With user-supplied demo credentials: run the `demo_sandbox` checks and resolve the UNVERIFIED items one by one, recording evidence.

## Session log

### 2026-11-27: lead architect, contract revision 3 (v1.3 amendments)
- Read v1.3 (`UltronV2_Enhanced_Claude_Prompt.md`), the v1.1 spec, ARCHITECTURE revision 2, the baseline assumptions, the cTrader research and all frozen contracts.
- Recorded provenance: the user confirmed **no prior repository and no original spec**, so this is a from-scratch build (AUDIT §1).
- Scanned for the excluded URLs, `PRECOMPILED_CONTRACT` and wallet-funding flows. Only inert/legitimate hits were found (AUDIT §2). No files needed removal.
- Applied product-owner decisions PO-1 … PO-8 (AUDIT §4).
- Amended the frozen contracts (ARCHITECTURE §23, Revision 3):
  - v1.3 session states, controls and observed exposure;
  - outbox, fencing, reservations, priorities and retry (`backend/execution/base.py`, `backend/core/lease.py`);
  - append-only ledger, amendments and outcomes;
  - evidence gate and validation records (`backend/validation/base.py`) and `ResearchSpec`;
  - freshness and clock gates (`backend/core/freshness.py`);
  - `RESEARCH_SIMULATION` mode and `assert_execution_route`;
  - dashboard DTOs (readiness, decisions, performance, screens);
  - paper `FillPolicy`;
  - persistence ports (leases, outbox, reservations, events, decisions, runs);
  - `SessionService` controls.
- Added `tests/test_contracts_v3_smoke.py`, the sandbox-only integration switch in `tests/conftest.py`, the `scenario`/`demo_sandbox` markers, and the `dev-proto` extra (grpcio-tools 1.85.4, dev-only).
- Re-planned into 8 work packages with disjoint owned paths. Each of T1–T26 and S1–S17 has exactly one owner (ARCHITECTURE §21 table).
- Suite: 80 passed, 1 skipped (was 59 passed before this session).

### Earlier (contract revisions 1–2, same build, before v1.3 arrived)
- Revision 1: initial frozen contracts and ARCHITECTURE against v1.1, plus the cTrader research document.
- Revision 2: architecture-review changes (ARCHITECTURE §23 "Revision 2"). 59 tests passing at the end of revision 2.
- No work package had been dispatched before revision 3.

### 2026-11-30: lead (solo build, no workflows - user request)
- The v1.3 alignment workflow's final fix step was cut off when the previous Claude Code session ended; its contract changes (revision 3.1) had landed. Fixed the self-matching pattern in `tests/test_audit_excluded_refs.py`.
- User decisions recorded: "crypto mining" means crypto **spot trading**; build a real Binance spot adapter (testnet first) plus a Settings tab for all API keys (encrypted server-side, write-only). Frontend design reference: `docs/design/motionsites-web-builder/` (MIT parts only; see PROVENANCE.md). Push to `github.com/NhlanhlaNgcobo/UltronV2` when the build is done.
- Implemented WP-A (money domain): `backend/instruments/registry.py`, `backend/risk/{currency_conversion,costs,margin,sizing}.py`, `backend/accounting/{forex,spot,ledger,target_monitor,performance}.py`, `backend/brokers/paper/fixtures.py` (ILLUSTRATIVE fixtures). Tests: `tests/money/` (T5-T13, T19, T25, S6, S9, S16, S17 property-based).
- Implemented WP-C (timing): `backend/calendars/{timezones,trading_calendar,flattening,session_timing,event_policy}.py`, `backend/filters/spread_volatility.py`, `backend/data/history.py`. Tests: `tests/calendars/` (T16, T17, T18, T20, S15).
- Next: persistence codec + SQLite stores (WP-F part 1), paper simulator (WP-S), execution engine (WP-X), session engine + worker (WP-D), API + Settings vault, frontend (WP-G), cTrader adapter (WP-E), Binance adapter.
- (2026-11-30, cont.) Implemented persistence (`backend/persistence/{codec,sqlite_store}.py`; BEGIN IMMEDIATE writes, autocommit reads, order sequence in its own column so a stale record can never reuse a client order id, `ULTRON_SQLITE_SYNCHRONOUS` override for tests only), credential vault (`backend/security/{credentials,redaction}.py`), paper simulator + synthetic feed + factory (`backend/brokers/paper/{simulator,market_data}.py`), baselines (`backend/strategies/baselines.py`), bar replay (`backend/research/bar_replay.py`), execution engine (`backend/execution/engine.py`), preflight/runtime/read model (`backend/sessions/{preflight,runtime,read_model}.py`). Lapsed lease -> re-acquire only if free, then reconcile (OWNERSHIP_CHANGE) before entries.
- Tests added: tests/persistence, tests/simulation (T23, S10-S12), tests/execution (T14, T15, T22, S1-S5, S7), tests/sessions (T1, T2, T24, S8, controls, evidence no-trade mode).
- Next: worker host + event router + adapter registry + FastAPI (incl. Settings vault routes, OAuth callback) [WP-F], frontend [WP-G], cTrader adapter [WP-E], Binance spot adapter, integration tests, docs/matrix, git push.
- (2026-11-30, end of build) Added WP-F composition (`backend/app/`: registry, worker, API, run_all), Binance Spot Testnet adapter (`backend/brokers/binance/adapter.py`, `docs/research/binance-spot.md`), cTrader demo adapter (`backend/brokers/ctrader/`: pinned protobufs release 100 commit a9676f2, transport, OAuth, token store, adapter), frontend (`frontend/src/`), runbooks, example configs, validation report template. Matrix status section added. 174 backend + 5 frontend tests pass. Next: observed demo/testnet checks with real credentials; WebSocket user data for Binance; model validation (milestone 6).
