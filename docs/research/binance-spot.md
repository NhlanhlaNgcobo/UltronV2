# Binance Spot (Testnet) — implementer's notes

Verified against developers.binance.com on 2026-11-30 (pages: `binance-spot-api-docs/rest-api`, `/testnet`, `/CHANGELOG`, `catalog/core-trading-spot-trading/api/rest-api/trade`, `/account`, `products/spot/filters`, `/errors`, `/user-data-stream`). Items marked UNVERIFIED must be confirmed against the testnet before relying on them.

| Topic | Fact used by `backend/brokers/binance/adapter.py` |
|---|---|
| Hosts | Testnet REST `https://testnet.binance.vision` (also `api1.testnet.binance.vision`). These are the only allowed hosts; the live host is never contacted (Live is disabled). |
| Signing | HMAC-SHA256 hex of the **percent-encoded** query string (+ body), header `X-MBX-APIKEY`, `timestamp` (ms), `recvWindow` ≤ 60000. Ed25519/RSA also supported (not used). |
| Orders | `POST /api/v3/order` MARKET with `quantity`; `newClientOrderId`; `newOrderRespType=FULL` (default for MARKET). Fill fields (`fills[].price/qty/commission/commissionAsset`) — UNVERIFIED on the docs page; the adapter falls back to `GET /api/v3/myTrades?orderId=`. |
| Queries | `GET /api/v3/order` (`origClientOrderId`), `GET /api/v3/openOrders`, `GET /api/v3/allOrders`, `GET /api/v3/myTrades`, `DELETE /api/v3/order`, `GET /api/v3/account` (`balances`, `commissionRates`). |
| Protection | `STOP_LOSS` (quantity + stopPrice, executes as MARKET) placed after each fill; order lists exist at `/api/v3/orderList/oco|oto|otoco` (not used). |
| Filters | PRICE_FILTER (tickSize), LOT_SIZE / MARKET_LOT_SIZE (minQty, maxQty, stepSize), NOTIONAL / MIN_NOTIONAL (minNotional). |
| User data | The REST listenKey stream was **removed on 2026-02-20**; replacement is the WebSocket API `userDataStream.subscribe`. This build **polls** order status instead (documented; a WebSocket subscriber is future work). |
| Rate limits | `X-MBX-USED-WEIGHT-*` headers; 429 then 418 (IP ban) with `Retry-After`; the adapter backs off locally. |
| Errors | `-1007` TIMEOUT = execution status unknown → outcome UNKNOWN, reconcile by client id, never resend. `-2013` NO_SUCH_ORDER. |
| Keys | Create keys at testnet.binance.vision with reading + spot trading only; **never enable withdrawals**. Keys are entered in Settings and stored encrypted (write-only). |
| newClientOrderId | Max length/charset UNVERIFIED on the page; UltronV2 ids are ≤ 30 chars of `[A-Za-z0-9-]`. |
