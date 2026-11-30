# Broker setup (demo / testnet only)

Placeholders are in `<angle brackets>`. Never paste keys into chat, issues or source control; enter them only in the Settings tab.

## Binance Spot Testnet

1. Sign in at `https://testnet.binance.vision` and generate an HMAC API key.
2. Permissions: reading and spot trading only. **Do not enable withdrawals.** (Live keys can be stored in the vault but cannot be used in this build.)
3. Dashboard -> Settings -> Binance -> Spot Testnet: paste `<api key>` and `<api secret>`, Save, then *Test connection* (lists the spot account).
4. Start flow: Crypto -> Load accounts -> *Binance Spot Testnet* -> mode:
   * **Paper**: real testnet quotes, simulated execution;
   * **Broker demo**: orders go to the testnet (entries still require a validated model, so they are logged as no-trades in this build);
   * **Research simulation**: unvalidated hypothesis on the simulator only.
5. Known limits (see `docs/research/binance-spot.md`): order status is polled (the REST user-data stream was removed by Binance on 2026-02-20); the WebSocket `userDataStream.subscribe` replacement is future work.

## cTrader Open API (demo)

1. Create an application at `https://openapi.ctrader.com/apps` and wait for approval.
2. Add the redirect URI `http://127.0.0.1:8000/api/oauth/ctrader/callback` to the application.
3. Dashboard -> Settings -> cTrader: paste `<client id>`, `<client secret>` and the redirect URI, Save.
4. Click *Connect demo account*, approve access (scope `trading`) in the new tab; the callback exchanges the code immediately (codes expire after about a minute).
5. *Test connection* lists your accounts. Live accounts are shown as "live, not supported" and cannot be selected.
6. Verify the research items marked UNVERIFIED (`docs/research/ctrader-open-api.md` section 12) with the opt-in sandbox suite before relying on demo results:

```powershell
$env:ULTRON_DEMO_SANDBOX = "1"   # demo hosts only; never live
.venv\Scripts\python -m pytest -q -m demo_sandbox
```

## If something goes wrong

* **Reconnect broker** banner / `REAUTH_REQUIRED`: the refresh token was rejected - click *Connect demo account* again.
* **Worker offline**: start `python -m backend.app.run_all`. On start the worker reconciles every unfinished session before any new entry; positions are never assumed closed.
