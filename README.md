# UltronV2

A multi-market trading dashboard and supervised trading worker for **crypto spot** (Binance Spot Testnet) and **forex** (cTrader Open API demo), with paper simulation and labelled research simulation.

> **Live trading is disabled in this build.** Nothing here can place a real-money order. No strategy has been validated, so operational entries (Paper / Broker demo) are logged as *insufficient-evidence no-trades*; unvalidated hypotheses can only run as clearly labelled **Research simulation** on the simulator. This software does not promise profits, an 85% win rate, or attainment of any target. The 10 + 100 = 110 target is a stopping rule, not an expected return.

## What is in the box

| Part | Where |
|---|---|
| Supervised worker (owns broker sockets, leases, exits, reconciliation) | `backend/app/worker.py`, `backend/sessions/runtime.py` |
| Local API (FastAPI, loopback only, bearer token) | `backend/app/api.py` |
| Dashboard (React + Vite + TypeScript) | `frontend/` |
| Money domain: sizing, conversion, margin, ledger, target | `backend/risk/`, `backend/accounting/` |
| Execution: outbox, fencing, reservations, protection, reconciliation | `backend/execution/engine.py` |
| Market timing: DST-aware schedules, daily flatten, event policy | `backend/calendars/` |
| Paper simulator (no look-ahead, executable sides, gaps, partial fills) | `backend/brokers/paper/` |
| cTrader Open API demo adapter (pinned protobufs) | `backend/brokers/ctrader/` |
| Binance Spot Testnet adapter | `backend/brokers/binance/` |
| Encrypted Settings vault for API keys | `backend/security/credentials.py` |

Specs: `UltronV2_Enhanced_Claude_Prompt.md` (v1.3), `docs/spec/forex-extension-v1.1.md`. Architecture: `docs/ARCHITECTURE.md`. Status of every requirement: `docs/REQUIREMENTS_MATRIX.md`.

## Run it (Windows, Python 3.12, Node 20+)

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
cd frontend; npm ci; cd ..

# terminal 1 - worker + API (prints the dashboard URL with a one-time token)
.venv\Scripts\python -m backend.app.run_all

# terminal 2 - dashboard
cd frontend; npm run dev
```

Open the URL printed by `run_all` (`http://127.0.0.1:5173/#token=...`). Data lives in `data/` (git-ignored): the SQLite database, the vault key `data/secret.key` and the API token `data/api_token`. Back up `data/secret.key`: without it the stored API keys cannot be decrypted.

## API keys (Settings tab)

* **Binance:** create *Spot Testnet* keys at testnet.binance.vision (reading + spot trading only; **never enable withdrawals**), paste them under Settings -> Binance -> Spot Testnet, then *Test connection*.
* **cTrader:** register an Open API application, add the redirect URI `http://127.0.0.1:8000/api/oauth/ctrader/callback`, paste client ID / secret / redirect URI under Settings -> cTrader, then *Connect demo account*.

Keys are write-only: they are encrypted on your machine and never shown again (only a masked hint). Details: `docs/runbooks/broker-setup.md`.

## Tests

```powershell
.venv\Scripts\python -m pytest -q        # backend (mocked brokers; no network)
cd frontend; npx vitest run; npx tsc -b --noEmit
```

Observed broker-demo checks are separate and opt-in (`ULTRON_DEMO_SANDBOX=1` with demo credentials); none have been run yet - see the matrix.
