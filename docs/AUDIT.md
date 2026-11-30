# UltronV2 repository audit (v1.3 §1 and "Excluded dependencies")

Audit date: 2026-11-27. Auditor: lead architect session (Claude Code). Scope: the whole tree under the project root, excluding `.venv/` (third-party packages installed from the pinned `pyproject.toml`) and `__pycache__/`.

## 1. Repository provenance

- **The repository was empty when work began.** The user confirmed that there is **no prior repository, no prior code and no original UltronV2 specification**. The tree contains three kinds of files: (1) files written during this from-scratch build by the architect sessions (contract revisions 1–3.1); (2) the governing documents the user supplied; (3) **third-party reference material copied at the user's request**: `docs/design/motionsites-web-builder/**` (see below). *Correction (revision 3.1): the revision-3 text said every file was authored in this build and the inventory omitted the third-party folder; that was inaccurate.*
- The v1.3 prompt says "Continue the current repository; do not start a replacement project", and asks to "request the repository URL or a project ZIP" if none is accessible. Following the user's explicit confirmation, this build is recorded **honestly as a new build, not a continuation**. Nothing in the docs or the UI may describe it as a continuation of an earlier codebase (v1.3 §1).
- The "original specification" referenced by v1.1 does not exist. Its crypto-spot baseline is reconstructed as **inferred assumptions** in `docs/spec/original-baseline-assumptions.md`. Each item cites the v1.1 sentence that implies it, or is marked `[ARCHITECT DEFAULT]`. No content was invented and presented as original.
- The directory is **not a git repository** (`git status` is unavailable). No `git init` or commit was made, per instruction. There is therefore no VCS history to preserve, and no uncommitted foreign work existed.

### Inventory at the time of this audit (all authored in this build)

| Area | Files |
|---|---|
| Governing docs (user supplied) | `UltronV2_Enhanced_Claude_Prompt.md` (v1.3 + embedded v1.1), `docs/spec/forex-extension-v1.1.md` |
| Architect docs | `docs/ARCHITECTURE.md`, `docs/spec/original-baseline-assumptions.md`, `docs/research/ctrader-open-api.md`, `docs/REQUIREMENTS_MATRIX.md`, `docs/AUDIT.md`, `docs/PROGRESS.md` |
| Frozen contracts | `backend/core/*`, `backend/config/schema.py`, `backend/brokers/{base,_unavailable}.py`, `backend/brokers/{oanda,ig}/*`, `backend/brokers/paper/policy.py`, `backend/{risk,accounting,calendars,strategies,validation,execution,sessions}/base.py`, `backend/persistence/{db,types,ports}.py`, `backend/services/{contracts,dto}.py`, `backend/security/secrets.py` |
| Empty package placeholders | `backend/{api,audit,execution,filters,instruments,notifications,sessions}/__init__.py`, `backend/brokers/{binance,ctrader,paper}/__init__.py`, `backend/strategies/{forex_scalping,forex_intraday}/__init__.py` |
| Tests | `tests/conftest.py`, `tests/test_contracts_smoke.py`, `tests/test_contracts_v2_smoke.py`, `tests/test_contracts_v3_smoke.py` |
| Frontend | `frontend/{index.html,package.json,tsconfig.json,vite.config.ts}`, `frontend/src/{App.tsx,main.tsx}` (placeholder shell only) |
| Build | `pyproject.toml`, `.gitignore` |
| **Third-party reference (user-requested, not authored here)** | `docs/design/motionsites-web-builder/{LICENSE,PROVENANCE.md,SKILL.md,references/**,scripts/shoot.py}`: copied from the MotionSites `claude-skill` GitHub repository at commit `a57e6d245ec4982fd804db5ac38711569bdfd094` (2026-11-23), MIT licence. Design reference for the frontend only; not imported, built, packaged or executed by the application. |
| Added in revision 3.1 | `backend/data/{__init__,base}.py`, `tests/test_contracts_v31_smoke.py`, `tests/test_audit_excluded_refs.py` |

### Review of the third-party design folder (revision 3.1)

- `scripts/shoot.py` was read in full. It takes a local file path or URL given on the command line, screenshots it with Playwright (or a headless Chrome fallback via `subprocess`) and prints a QA report (console errors, failed requests, overflow, fonts). It downloads nothing, imports nothing from UltronV2, is not referenced by any build or test, and only touches the URL its operator passes. Running it is a manual developer action; it must only be pointed at the local dev server.
- `SKILL.md` and `references/` contain instructions that **do not apply to UltronV2** and must not be followed by WP-G: the MotionSites "credit line" (a link with tracking parameters; the skill itself says it belongs in a chat message, never in code), pinned **CDN** libraries, Google Fonts and remote media/background videos. The dashboard has no external links, analytics, CDN assets or remote fonts (WP-G brief; `PROVENANCE.md` usage rules say the same).
- The folder contains no excluded-workflow reference (automated scan below).

## 2. Excluded dependencies: scan and result

v1.3 excludes the following. They are listed here **only as inert audit text**. They are deliberately defanged and are never runtime resources, links, dependencies, scripts or UI actions:

| Excluded item (defanged) | Nature |
|---|---|
| `hxxps://s3.amazonaws[.]com/ide-compile/open` and any of its scripts | remote "IDE compile" script loader |
| `hxxps://paste.debian[.]net/plainh/33f5a388` | pasted "contract" source |
| The eight-step Phantom wallet → compile → deploy → add-liquidity → Start → Withdraw guide | wallet-funding flow |

These match a **known crypto-drainer scam pattern**: a victim funds a "bot" contract that the scammer can drain. Nothing in UltronV2 deploys contracts, connects wallets, signs transactions, requests seed phrases or moves funds. Nothing in it ever will as part of this build.

**Scan performed** (grep, case-insensitive, whole tree excluding `.venv`, `node_modules`, `__pycache__`):

```
ide-compile | paste\.debian | 33f5a388 | PRECOMPILED_CONTRACT | phantom | liquidity | withdraw\w* |
seed phrase | mnemonic | solana | web3 | ethers | metamask | private.?key
```

**Result: no integration, dependency, script, UI action or wallet-funding flow exists.** Each hit was reviewed:

| Hit | Location | Verdict |
|---|---|---|
| The excluded URLs, `PRECOMPILED_CONTRACT`, the Phantom guide | `UltronV2_Enhanced_Claude_Prompt.md` lines 11, 13, 35 | The user's own exclusion instructions. Inert text. |
| The defanged URLs | `docs/AUDIT.md` (this file) | Inert audit documentation. |
| `liquidity` | `backend/brokers/base.py` (`Quote.bid_size` docstring), `backend/brokers/paper/policy.py`, `docs/ARCHITECTURE.md`, `docs/research/ctrader-open-api.md`, `docs/spec/forex-extension-v1.1.md` | Market liquidity / top-of-book size. Legitimate; unrelated to "add liquidity". |
| `withdraw*` | `backend/core/enums.py` (`BALANCE_CHANGE` comment: deposits/withdrawals are never session P&L), `docs/ARCHITECTURE.md` (withdrawal permissions disabled), `docs/research/ctrader-open-api.md` (cTrader balance-change enum names) | Legitimate broker accounting semantics. No withdrawal capability exists. |
| `SPOT_WALLET` | `backend/core/enums.py`, `backend/brokers/base.py` | The crypto spot *account mode* (exchange wallet balance semantics). Not a blockchain wallet. Kept: "do not assume all wallet code is malicious solely by name". |

- **Files changed to remove the workflow:** none. Nothing to remove; the workflow was never present.
- **Verification that these paths cannot execute:**
  - no module imports, fetches or references them;
  - `pyproject.toml` and `frontend/package.json` contain only the pinned packages listed there;
  - tests block all non-loopback network (`tests/conftest.py`), except the explicit demo sandbox switch, which allows only `demo.ctraderapi.com` and `openapi.ctrader.com`.

No deployed contract or wallet exposure was discovered, so there is nothing to report to the user beyond this audit. The two referenced videos are **not** strategy evidence. No transcript or source was obtained, and no rule was extracted from them.

**Automated re-scan (revision 3.1).** `tests/test_audit_excluded_refs.py` runs with the normal suite: it walks the whole tree (excluding `.venv`, `node_modules`, caches and `data/`), fails on any excluded-workflow fragment outside this file, `docs/PROGRESS.md`, `docs/REQUIREMENTS_MATRIX.md` and the governing prompt, and fails on any undefanged excluded URL anywhere except the governing prompt. It covers the third-party design folder too.

**Manual re-scan instruction for later sessions.** Re-run the grep above for the wider wallet vocabulary. Expected hits are this file, the prompt document, inert textual mentions in `docs/PROGRESS.md` and `docs/REQUIREMENTS_MATRIX.md` (names only, never URLs), and the legitimate semantic hits in the table. Any new hit outside those is a finding.

## 3. v1.3 §1 inspection items

| Item | Finding |
|---|---|
| Execution paths | No order can be sent yet: no adapter is implemented beyond interface stubs. Contract revision 3 requires the outbox, fencing and `assert_execution_route` on every dispatch. |
| Session lifecycle | Revised to the v1.3 states (`backend/core/state.py`), with a smoke-tested transition table and a never-cleared latch. |
| Money arithmetic | Decimal-only; floats are refused at every contract boundary (smoke-tested). |
| Position ownership | Attribution rules from revision 2 are kept. Unknown ownership blocks entries and completion. |
| Order retries | UNKNOWN is never retried before reconciliation. Protective retries never give up. |
| Secrets | `Secret`/`SecretBox`, env/keyfile, never logged (revision 1). No secrets in the tree. `.gitignore` covers `.env`, `data/` (the default key file `data/secret.key` and the SQLite DB live there) and `*.sqlite3*`. |
| Model outputs | No model exists. `NoValidatedModels` is the only registry, and the evidence gate fails closed. `ProbabilitySource` has no LLM member. |
| Data lineage | `Quote.time`/`received_at`, `ConversionRate.as_of/received_at`, `RunManifest` (seed, config/spec/fill-policy hashes, data source/licence). |
| Dashboard data sources | The frontend is a placeholder: **no fake metrics, no hardcoded confidence, no simulated performance presented as actual results.** The DTOs require mode labels, ledger-derived figures, stale flags and zero-denominator safety. |
| Mock broker connections | None fake success. OANDA/IG/Binance are documented `UnavailableAdapter`s that raise on every call. The paper simulator will be labelled SIMULATED/PAPER everywhere. |

## 4. Product-owner decisions (recorded and applied)

| # | Decision | Where applied |
|---|---|---|
| PO-1 | `maximum_session_loss` must be ≤ the initial allocation. It is documented as a **trigger, not a guaranteed cap**. | `SessionConfig._invariants`; schema docstring; `PreflightCode.LOSS_TRIGGER_NOT_CAP`; `PreflightReview.loss_limit_note`; `BannerKind.LOSS_TRIGGER_NOT_CAP`; ARCHITECTURE §12 |
| PO-2 | Crypto spot may set `allow_overnight_positions=true`, default false. Forex is always false. | `SessionConfig` (forex refused, crypto allowed); smoke test `test_research_simulation_mode_and_po_decisions` |
| PO-3 | The slippage allowance is in **bps of price**, displayed with a pip equivalent. | `RiskSettings.slippage_allowance_bps`; ARCHITECTURE §12 (UI shows pips) |
| PO-4 | Null leverage ⇒ a 1x cap, so $10 forex entries block with a clear explanation. Paper/demo users must set an explicit cap. | `effective_leverage_cap()`; preflight BLOCKER (`BELOW_MINIMUM_VOLUME`/`LEVERAGE_CAP_EXCEEDED` + `next_action`); ARCHITECTURE §5.1, §12 |
| PO-5 | Cross-midnight entry windows remain rejected (future work). | `ScheduleSettings._window_order` |
| PO-6 | No real Binance adapter this pass: an unavailable stub plus PAPER crypto. | ARCHITECTURE §1; WP-S brief |
| PO-7 | `grpcio-tools` is approved as a **dev-only** dependency for proto generation. | `pyproject.toml` extra `dev-proto` (`grpcio-tools==1.85.4`, `grpcio==1.85.4`; compatible with `protobuf==7.36.2` per wheel metadata) |
| PO-8 | UNVERIFIED cTrader items remain UNVERIFIED pending demo checks. | ARCHITECTURE §22; research §12; WP-E brief |

Architect decisions taken under v1.3's "resolve ordinary engineering decisions yourself" (reversible, documented):
- **Pending product-owner confirmation (AD-1):** `model_version=None` is allowed at Start in PAPER/BROKER_DEMO, as a WARNING (`EVIDENCE_NO_TRADE_MODE`). The session runs in "insufficient-evidence no-trade mode" and logs "insufficient evidence" no-trades; the Review step says so (`PreflightReview.evidence_no_trade_mode` / `evidence_mode_note`). This departs from v1.1 §17's literal wording ("preflight must reject Start until all required … model settings are supplied") but cannot enable a trade (fail closed). If the product owner prefers the literal rule, preflight turns `MODEL_NOT_VALIDATED` into a BLOCKER; no other change is needed. `strategy_version` must name a registered `ResearchSpec` (`"<spec_id>@<version>"`).
- Forex sessions require a spread filter (`SPREAD_FILTER_MISSING` BLOCKER; revision 3.1).
- Crypto overnight semantics (PO-2 at runtime): with `allow_overnight_positions=false` the schedule's daily flatten is the overnight boundary; with `true` the schedule is optional and no daily flatten applies (revision 3.1).
- `Mode.RESEARCH_SIMULATION` is a separate mode (not a flag), so every existing mode-labelling rule (storage, history queries, charts) separates it automatically.
- One started session per execution account (`ACCOUNT_IN_USE`). The execution lease is scoped to the account.
- A protection failure latches `PROTECTION_FAILURE`: the session ends with an emergency flatten instead of pausing. This is the conservative reading of "block entries and initiate emergency flattening".
