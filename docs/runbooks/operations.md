# Operations and recovery runbook

## Processes

| Process | Command | Owns |
|---|---|---|
| Worker | `python -m backend.app.worker_main` | broker sockets, execution leases, every order, exits, reconciliation, read model |
| API | `python -m backend.app.api_main` | HTTP on 127.0.0.1:8000; appends commands; never holds a lease |
| Both | `python -m backend.app.run_all` | starts the two above and prints the dashboard URL |

Closing or reloading the browser, or restarting the API, never affects supervision (S14).

## Controls

* **Pause entries** - blocks new exposure; exits, stops and reconciliation continue; protection is never cancelled.
* **Stop & flatten** - latches `USER_STOPPED` (cannot be undone), cancels queued entries, closes owned positions by position id, reconciles, completes only when verified flat.
* **Emergency stop** - the same with EMERGENCY dispatch priority and critical alerts. It never just kills the worker.

## States you may see

| State / screen | Meaning | Action |
|---|---|---|
| RECONCILING | comparing broker records with local records | wait; entries resume only when they match |
| BLOCKED | entries blocked (unknown ownership, stale data, spec changed...) | read the Readiness panel's cause and next action |
| EXIT_PENDING | an exit was not confirmed; retries continue with backoff and alerts | check connectivity; the account is **not** reported flat |
| STALE / DISCONNECTED | the worker's view is old / the worker is not running | restart the worker; it reconciles before trading |

## Recovery procedures

* **Worker crash or restart** - start the worker. For each unfinished session it acquires a new lease (new fencing token), rebuilds the ledger from the append-only store, reconciles in-flight orders (UNKNOWN entries are adopted or proven absent; UNKNOWN closes are never resent) and only then resumes.
* **Lost order response** - the intent becomes UNKNOWN; the session moves to RECONCILING; the order is found by client order id or proven absent before any retry with a new id.
* **Two workers** - only the lease holder can write; an old worker that resumes gets `LeaseLostError` on its next dispatch.
* **Protective stop missing after a fill** - the worker amends immediately; if that fails the session latches PROTECTION_FAILURE and flattens at emergency priority.
* **Unrelated positions on the account** - never touched; on a netting account they block entries on that instrument.

## Data and keys

* `data/ultronv2.sqlite3` (WAL, `synchronous=FULL`), `data/secret.key` (vault key - back it up and keep it private), `data/api_token`.
* `ULTRON_SQLITE_SYNCHRONOUS=NORMAL` exists for tests only; do not use it for real sessions.
* To rotate the API token: delete `data/api_token` and restart `run_all`.
