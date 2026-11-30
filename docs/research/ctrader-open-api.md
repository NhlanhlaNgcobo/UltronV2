# cTrader Open API: implementer's reference (UltronV2 forex adapter)

Researched: 2026-11-27. Scope: what the UltronV2 cTrader adapter must implement, as required by `docs/spec/forex-extension-v1.1.md` section 5.

## Sources and how to read this document

| Tag | Source | Notes |
|---|---|---|
| [HOME] | https://help.ctrader.com/open-api/ | Landing page, rate limits |
| [REG] | https://help.ctrader.com/open-api/api-application/ | App registration |
| [NEWAPP] | https://help.ctrader.com/open-api/creating-new-app/ | Approval policy |
| [AUTH] | https://help.ctrader.com/open-api/account-authentication/ | OAuth, tokens |
| [EP] | https://help.ctrader.com/open-api/proxies-endpoints/ | Hosts and ports |
| [CONN] | https://help.ctrader.com/open-api/connection/ | TLS, heartbeat, connection rules |
| [PBJ] | https://help.ctrader.com/open-api/protocol-buffers-json/ | Wire envelope, framing |
| [PB] | https://help.ctrader.com/open-api/sending-receiving-protobuf/ | Protobuf send/receive |
| [JSON] | https://help.ctrader.com/open-api/sending-receiving-json/ | JSON send/receive |
| [SYM] | https://help.ctrader.com/open-api/symbol-data/ | Prices, spots, bars, ticks |
| [PNL] | https://help.ctrader.com/open-api/profit-loss-calculation/ | Unrealized P&L |
| [CONV] | https://help.ctrader.com/open-api/symbol-rate-conversion/ | Deposit-currency conversion |
| [ERR] | https://help.ctrader.com/open-api/error-handling/ | Error handling |
| [MSG] | https://help.ctrader.com/open-api/messages/ | Protobuf message reference (help site) |
| [MODEL] | https://help.ctrader.com/open-api/model-messages/ | Model/enum reference (help site) |
| [FAQ] | https://help.ctrader.com/open-api/faq/ | FAQ |
| [PROTO] | https://github.com/spotware/openapi-proto-messages (branch `main`, "100 Release", commit dated 2026-11-04) | The official `.proto` files: `OpenApiCommonMessages.proto`, `OpenApiCommonModelMessages.proto`, `OpenApiMessages.proto`, `OpenApiModelMessages.proto`. **This is the primary source for field names, field numbers, enum values and payloadType numbers.** [PBJ] and [FAQ] tell developers to follow this repo. |
| [PYSDK] | https://github.com/spotware/OpenApiPy (`ctrader_open_api/tcpProtocol.py`, `endpoints.py`) | Official Spotware Python SDK. Used only to confirm framing and behaviour. |

Conventions:
- **UNVERIFIED** means I could not confirm the item in an official source. Treat it as an assumption and confirm it on a demo account (or with Spotware support) before relying on it.
- **DOC-CONFLICT** means two official sources disagree. The note says which one to follow.
- [PROTO] comments are quoted or closely paraphrased.
- The help-site reference [MSG] lags [PROTO]. For example, [MSG] does not list `ProtoOAv1PnLChangeSubscribeReq` or `ProtoOAGSLScheduleChangedEvent`, but [PROTO] release 100 defines both. Pin a specific proto release in the build, and record the version from `ProtoOAVersionReq` at runtime.

---

## 1. Access, registration and redirect URI

- Anyone with a cTrader ID (cTID) can create an application. The API covers accounts at cTrader-affiliated brokers, and by default it works with all trading accounts of those brokers. [HOME]
  - Architecture note: spec section 5 says "Do not advertise a broker as available before confirming eligibility". The API being available technically does not make a broker eligible for the user's country. Eligibility checks stay a product/compliance concern.
- Registration steps [REG]:
  1. Go to https://openapi.ctrader.com/ and log in with a cTID.
  2. Go to https://openapi.ctrader.com/apps and click "Add new app".
  3. Fill in the form and click Save. A detailed description speeds up approval.
- A new app starts with status **"submitted"**. Spotware reviews it and emails either an approval or a request for more detail. [REG] Start coding only after approval. [NEWAPP]
- **Redirect URIs can be added, changed or removed only after approval.** The default redirect URI works only in the **playground** and cannot be used in your code. [REG]
- Credentials are a **Client ID** and a **Client Secret** ("provided during the registration"). [PROTO `ProtoOAApplicationAuthReq`]
  - UNVERIFIED: where in the portal UI the credentials are shown. [REG] does not say.
- Spec rule: store the client secret and tokens **server-side only** (spec section 5). The secret appears in `ProtoOAApplicationAuthReq` and in the token-endpoint calls, so it must never reach a browser.

## 2. OAuth 2 authorization-code flow

### 2.1 Authorization URL [AUTH]

```
https://id.ctrader.com/my/settings/openapi/grantingaccess/?client_id={clientId}&redirect_uri={redirectUri}&scope={scope}&product=web
```

| Parameter | Required | Meaning |
|---|---|---|
| `client_id` | yes | Application client ID |
| `redirect_uri` | yes | Must match a redirect URI configured on the app |
| `scope` | yes | `accounts` gives view-only access. `trading` gives full access, including trading. |
| `product` | optional (recommended) | `web` removes the header and footer from the consent screen |

- After the user clicks "Allow access", the browser is redirected to `redirect_uri?code=...`. **The authorization code expires after 1 minute** [AUTH], so the callback must exchange it immediately, server-side.
- DOC-CONFLICT: the Python SDK's `endpoints.py` uses `AUTH_URI = "https://openapi.ctrader.com/apps/auth"` [PYSDK]. Follow [AUTH] (`id.ctrader.com`) and keep the URL configurable.
- UNVERIFIED: [AUTH] does not document a `state` parameter. The adapter should still generate and check a CSRF `state` value. Confirm on demo that the server echoes `state` back. If it does not, bind the flow with a server-side session nonce instead.
- UNVERIFIED: whether PKCE is supported. Not documented, so do not depend on it.
- The scope actually granted is visible after login. `ProtoOAGetAccountListByAccessTokenRes.permissionScope` is `SCOPE_VIEW` (0) or `SCOPE_TRADE` (1). [PROTO] Trading requests are "Allowed only if the accessToken has the 'trade' permissions". [PROTO `ProtoOANewOrderReq` and others]

### 2.2 Token endpoint [AUTH]

Endpoint: `https://openapi.ctrader.com/apps/token`. The same endpoint is in [PYSDK] `TOKEN_URI`.

Exchange the code (`grant_type=authorization_code`):

| Param | Required |
|---|---|
| `grant_type=authorization_code` | yes |
| `code` | yes |
| `redirect_uri` | yes (must match the one used in the authorization request) |
| `client_id` | yes |
| `client_secret` | yes |

Refresh (`grant_type=refresh_token`): send `grant_type`, `refresh_token`, `client_id` and `client_secret`. `refresh_token` appears in the [AUTH] example but is missing from its parameter table.

- DOC-CONFLICT and UNVERIFIED: the [AUTH] parameter table gives the method as **GET**, but the refresh example uses **POST**. The docs also do not say whether parameters go in the query string or a form body. Implement the transport so both are configurable, and confirm on demo. Never log the URL when parameters are in the query string, because it contains the secret.

Response JSON (camelCase) [AUTH]:

| Field | Type | Notes |
|---|---|---|
| `accessToken` | string | Used in `ProtoOAAccountAuthReq` and `ProtoOAGetAccountListByAccessTokenReq` |
| `tokenType` | string | `"bearer"` |
| `expiresIn` | integer (seconds) | Default **2628000** (about 30.4 days) |
| `refreshToken` | string | Does not expire (see 2.3) |
| `errorCode` | string or null | null on success |
| `description` | string or null | null on success |

Architecture note: errors can come back inside the JSON body (`errorCode` not null). Do not rely on the HTTP status alone.

### 2.3 Token lifetime and refresh-token rotation

- Access token lifetime is `expiresIn`, default 2,628,000 s. [AUTH] Compute `expires_at = obtained_at + expiresIn` and refresh well before it. You can refresh before or after expiry. [FAQ]
- A refresh token has **no expiration period** [AUTH]. It stays valid "until you use it to refresh an access token" or until the user re-authorises their cTID and accounts. [FAQ]
- **Rotation:** a refresh returns a **new `accessToken` and a new `refreshToken`**, and the **old values are automatically invalidated**. [AUTH]
  - Architecture consequences:
    1. Persist the new token pair **atomically**, for example in one DB transaction or with write-temp-then-rename, **before** using the new access token. Spec section 5: "Persist refreshed tokens atomically".
    2. Use a **single-flight lock** per credential set. Two concurrent refreshes with the same refresh token: the second will fail and can strand the user.
    3. If the process crashes between receiving the new pair and persisting it, the old refresh token is already dead. Recovery is a full re-authorisation through the consent screen. Surface this as a "reconnect broker" state rather than retrying forever.
- In-band refresh: you can also refresh over the socket [PROTO; AUTH]:
  - `ProtoOARefreshTokenReq { refreshToken }`, payloadType 2173.
  - `ProtoOARefreshTokenRes { accessToken, tokenType, expiresIn, refreshToken }`, payloadType 2174. The response comment says "Your new Refresh Token".
- **A refresh invalidates live account sessions.** [PROTO] lists "token was refreshed" as a trigger for `ProtoOAAccountsTokenInvalidatedEvent`. After any refresh, expect that event and re-send `ProtoOAAccountAuthReq` with the new access token.
  - UNVERIFIED: whether the event always fires on refresh, and whether an already-authorised session survives an in-band refresh. Handle both cases: if the event arrives, re-authorise.

## 3. Environments, hosts, ports and transport

### 3.1 Endpoints [EP]

| Environment | Format | Host:Port |
|---|---|---|
| Live | Protobuf | `live.ctraderapi.com:5035` |
| Live | JSON | `live.ctraderapi.com:5036` |
| Demo | Protobuf | `demo.ctraderapi.com:5035` |
| Demo | JSON | `demo.ctraderapi.com:5036` |

- Port 5035 carries Protobuf only and port 5036 carries JSON only. **Each port accepts both raw TCP and WebSocket.** The hostname is the same for TCP and WebSocket. [EP]
- **Demo and live are fully separated.** A live endpoint cannot be used with demo accounts, and a demo endpoint cannot be used with live accounts. Supporting both needs two connections. [EP]
- The service is routed through AWS Global Accelerator to the nearest proxy. [EP]
- How to pick the host per account: `ProtoOACtidTraderAccount.isLive` is "If TRUE then the account is belong to Live environment and live host must be used to authorize it". [PROTO]
  - UltronV2 rule: **the adapter must refuse to open the live host.** Hard-code only `demo.ctraderapi.com` as allowed and filter out accounts with `isLive=true`. Show them to the user as "live, not supported", and never authorise them.
- DOC-CONFLICT: the [CONN] examples use a legacy host, `live1.p.ctrader.com:5035`. Use the [EP] hosts. [PYSDK] `endpoints.py` agrees with [EP]: `demo.ctraderapi.com` and `live.ctraderapi.com`, port 5035.

### 3.2 Connection rules [CONN]

- **TCP must use SSL/TLS**, otherwise "you will not be able to connect". The C# SDK uses `SslStream.AuthenticateAsClientAsync(host)`, which means standard TLS with SNI and hostname verification.
- WebSocket URL: `wss://{host}:{port}`. The C# SDK sends and receives **binary** frames, each containing one serialised `ProtoMessage` (port 5035).
- **Authorise the application immediately after connecting.** Messages sent before that produce an error (`CH_CLIENT_NOT_AUTHENTICATED`, 102 [PROTO]).
- Use **one connection per environment per user**. A user should need at most two connections (live and demo).
- Use a message queue so sends and receives are not concurrent on the same stream. Serialise writes through one writer task.
- The C# SDK uses a 10 s timeout and disables automatic WebSocket reconnect. Reconnect is the application's job.
  - UNVERIFIED: the server-side idle timeout in seconds.
- Limit errors: `CONNECTIONS_LIMIT_EXCEEDED` (67) means "Limit of connections is reached for this Open API client". [PROTO]
  - UNVERIFIED: the numeric connection limit.

### 3.3 Framing and envelope

Every message, in both directions, is wrapped in `ProtoMessage` [PROTO `OpenApiCommonMessages.proto`]:

```proto
message ProtoMessage {
  required uint32 payloadType = 1; // id of ProtoPayloadType / ProtoOAPayloadType
  optional bytes  payload     = 2; // serialized inner message matching payloadType
  optional string clientMsgId = 3; // "Request message id, assigned by the client that will be returned in the response."
}
```

- The `.proto` files are **proto2** syntax. [PROTO]
- **TCP Protobuf framing:** each message is a 4-byte length prefix followed by the serialised `ProtoMessage`. [PBJ] The prefix is **big-endian (network order) uint32**:
  - [PBJ] says that because the host "architecture is little-endian", the length bytes must be reversed when sending and receiving.
  - The C# sample reverses the output of `BitConverter.GetBytes(len)`. [PB]
  - The official Python SDK subclasses Twisted `Int32StringReceiver` [PYSDK], which uses a 4-byte big-endian prefix.
  - DOC-CONFLICT: the [PB] Python snippet shows `struct.pack("!H", ...)` (2 bytes), which contradicts its own text and the SDK. Use 4 bytes.
- Maximum frame size: [PYSDK] sets `MAX_LENGTH = 15000000` bytes (client-side). A server-side error exists: `FRAME_TOO_LONG` (8), "Message is too large". [PROTO]
  - UNVERIFIED: the server's maximum frame size.
- **WebSocket:** one `ProtoMessage` per binary frame, no length prefix. This is inferred from [CONN], whose C# SDK parses `msg.Binary` directly.
  - UNVERIFIED: whether a frame is ever split or batched.
- **JSON (port 5036):** each message is `{"clientMsgId": "<string>", "payloadType": <integer>, "payload": { ...inner message fields... }}`. [JSON; PBJ] The [PBJ] example uses `payloadType: 2100` with `clientId`/`clientSecret` in the payload.
  - Note: the [PBJ] example contains trailing commas and is not valid JSON.
  - UNVERIFIED: the framing for JSON over raw TCP (delimiter or length prefix). JSON over WebSocket is presumably one message per text frame, also UNVERIFIED.
  - UNVERIFIED: whether enums are encoded as numbers or names in JSON, and whether int64 values are JSON numbers or strings.
  - **Recommendation:** use **Protobuf over TLS TCP on port 5035**. It is the format the official SDKs use, and its framing is confirmed. Generate code from the pinned `.proto` files.
- Precision warning for JSON: monetary and price values are int64. A JSON parser that converts numbers to binary floating point loses precision. If JSON is ever used, parse numbers straight to `Decimal` or int.

### 3.4 clientMsgId correlation

- `clientMsgId` is optional, set by the client, and **returned in the response** to that request. [PROTO `ProtoMessage`] It should be unique per message and generated client-side; the samples use a GUID or `uuid4`. [JSON]
- Use it for request-to-response matching. Keep a pending map `clientMsgId -> (expected response payloadTypes, deadline)`.
- For trading requests, the "response" is a `ProtoOAExecutionEvent` or a `ProtoOAOrderErrorEvent`, not a `*Res` message. [PROTO `ProtoOAExecutionEvent`: "Acts as response to the ProtoOANewOrderReq, ProtoOACancelOrderReq, ProtoOAAmendOrderReq, ProtoOAAmendPositionSLTPReq, ProtoOAClosePositionReq requests"]
  - UNVERIFIED: whether every follow-up execution event carries the original `clientMsgId`. For example, a later `ORDER_FILLED` after an `ORDER_ACCEPTED` may not.
  - Correlate by `clientMsgId` first. Then also match on the server IDs (`orderId`, `positionId`, `dealId`) and the client-set `clientOrderId` (max 50 chars) and `label` (max 100 chars) [PROTO `ProtoOANewOrderReq`].
  - Set a unique `clientOrderId` on every order. It is the idempotency key used during crash-recovery reconciliation.
- Events not caused by a request (spot events, server-side stop-outs with `isServerEvent=true`, deposits) arrive without your `clientMsgId`.

### 3.5 Heartbeat

- `ProtoHeartbeatEvent`, payloadType **51**. [PROTO]
- [CONN] says to "keep sending a heartbeat event" **every 10 seconds** to keep the connection alive. [FAQ] says the server disconnects apps after inactivity and to send a heartbeat at least every 10 seconds.
- DOC-CONFLICT (softer): the [PROTO] comment says a client "can send this message when he needs to keep the connection open for a period without other messages longer than 30 seconds". [PYSDK] sends one after 20 s idle and also replies to every heartbeat it receives.
  - Follow the stricter rule: send a heartbeat when nothing has been sent for 10 s.
  - Treat a silent inbound stream as unhealthy. The server sends heartbeats too: per [PROTO], heartbeats "can be used as criteria that connection is healthy".
  - UNVERIFIED: the server's own heartbeat interval. Choose a liveness timeout, for example 30 s with no inbound traffic, and confirm it on demo.

## 4. payloadType numbers (documented in [PROTO], release 100)

Common [PROTO `OpenApiCommonModelMessages.proto`]: `PROTO_MESSAGE=5`, `ERROR_RES=50` (ProtoErrorRes), `HEARTBEAT_EVENT=51`.

`ProtoOAPayloadType` [PROTO `OpenApiModelMessages.proto`]. Entries marked * are required by spec section 5.

| # | Message | # | Message |
|---|---|---|---|
| 2100* | ApplicationAuthReq | 2101* | ApplicationAuthRes |
| 2102* | AccountAuthReq | 2103* | AccountAuthRes |
| 2104 | VersionReq | 2105 | VersionRes |
| 2106* | NewOrderReq | 2107 | TrailingSLChangedEvent |
| 2108* | CancelOrderReq | 2109* | AmendOrderReq |
| 2110* | AmendPositionSLTPReq | 2111* | ClosePositionReq |
| 2112 | AssetListReq | 2113 | AssetListRes |
| 2114* | SymbolsListReq | 2115* | SymbolsListRes |
| 2116* | SymbolByIdReq | 2117* | SymbolByIdRes |
| 2118 | SymbolsForConversionReq | 2119 | SymbolsForConversionRes |
| 2120 | SymbolChangedEvent | 2121* | TraderReq |
| 2122* | TraderRes | 2123 | TraderUpdatedEvent (enum name `PROTO_OA_TRADER_UPDATE_EVENT`) |
| 2124* | ReconcileReq | 2125* | ReconcileRes |
| 2126* | ExecutionEvent | 2127* | SubscribeSpotsReq |
| 2128* | SubscribeSpotsRes | 2129 | UnsubscribeSpotsReq |
| 2130 | UnsubscribeSpotsRes | 2131* | SpotEvent |
| 2132* | OrderErrorEvent | 2133* | DealListReq |
| 2134* | DealListRes | 2135 | SubscribeLiveTrendbarReq |
| 2136 | UnsubscribeLiveTrendbarReq | 2137 | GetTrendbarsReq |
| 2138 | GetTrendbarsRes | 2139 | ExpectedMarginReq |
| 2140 | ExpectedMarginRes | 2141 | MarginChangedEvent |
| 2142* | ErrorRes (ProtoOAErrorRes) | 2143 | CashFlowHistoryListReq |
| 2144 | CashFlowHistoryListRes | 2145 | GetTickDataReq |
| 2146 | GetTickDataRes | 2147* | AccountsTokenInvalidatedEvent |
| 2148* | ClientDisconnectEvent | 2149* | GetAccountListByAccessTokenReq |
| 2150* | GetAccountListByAccessTokenRes | 2151 | GetCtidProfileByTokenReq |
| 2152 | GetCtidProfileByTokenRes | 2153 | AssetClassListReq |
| 2154 | AssetClassListRes | 2155 | DepthEvent |
| 2156 | SubscribeDepthQuotesReq | 2157 | SubscribeDepthQuotesRes |
| 2158 | UnsubscribeDepthQuotesReq | 2159 | UnsubscribeDepthQuotesRes |
| 2160 | SymbolCategoryListReq | 2161 | SymbolCategoryListRes |
| 2162 | AccountLogoutReq | 2163 | AccountLogoutRes |
| 2164* | AccountDisconnectEvent | 2165 | SubscribeLiveTrendbarRes |
| 2166 | UnsubscribeLiveTrendbarRes | 2167 | MarginCallListReq |
| 2168 | MarginCallListRes | 2169 | MarginCallUpdateReq |
| 2170 | MarginCallUpdateRes | 2171 | MarginCallUpdateEvent |
| 2172 | MarginCallTriggerEvent | 2173* | RefreshTokenReq |
| 2174* | RefreshTokenRes | 2175* | OrderListReq |
| 2176* | OrderListRes | 2177 | GetDynamicLeverageReq |
| 2178 | GetDynamicLeverageRes | 2179 | DealListByPositionIdReq |
| 2180 | DealListByPositionIdRes | 2181 | OrderDetailsReq |
| 2182 | OrderDetailsRes | 2183 | OrderListByPositionIdReq |
| 2184 | OrderListByPositionIdRes | 2185 | DealOffsetListReq |
| 2186 | DealOffsetListRes | 2187 | GetPositionUnrealizedPnLReq |
| 2188 | GetPositionUnrealizedPnLRes | 2189 | v1PnLChangeEvent |
| 2190 | v1PnLChangeSubscribeReq | 2191 | v1PnLChangeSubscribeRes |
| 2192 | v1PnLChangeUnSubscribeReq | 2193 | v1PnLChangeUnSubscribeRes |
| 2194 | v1SubscribeExecutionEventsReq | 2195 | v1SubscribeExecutionEventsRes |
| 2196 | TraderGetGSLScheduleReq | 2197 | TraderGetGSLScheduleRes |
| 2198 | GSLScheduleChangedEvent | | |

All message names above carry the `ProtoOA` prefix, for example `ProtoOANewOrderReq`. 2187 and 2188 are also confirmed by [PNL]. **Do not hardcode these numbers by hand.** Take them from code generated from the pinned `.proto` files (spec section 5: "Follow the current official documentation rather than hardcoding old protocol details").

## 5. Message flow

### 5.1 Session bring-up (per connection)

1. Open a TLS TCP connection to `demo.ctraderapi.com:5035`. [EP; CONN]
2. Send `ProtoOAApplicationAuthReq { clientId, clientSecret }` and receive `ProtoOAApplicationAuthRes` (empty). [PROTO] Possible errors: `CH_CLIENT_AUTH_FAILURE` (101, "not activated or wrong client credentials"), `CH_CLIENT_ALREADY_AUTHENTICATED` (103), `CH_OA_CLIENT_NOT_FOUND` (107). [PROTO]
3. Send `ProtoOAGetAccountListByAccessTokenReq { accessToken }` and receive `ProtoOAGetAccountListByAccessTokenRes { accessToken, permissionScope, ctidTraderAccount[] }`. [PROTO] Each `ProtoOACtidTraderAccount` has:
   - `ctidTraderAccountId` (uint64)
   - `isLive`
   - `traderLogin`: display only. [FAQ] says to use the account ID, not the login, in API messages.
   - `lastClosingDealTimestamp`
   - `lastBalanceUpdateTimestamp`
   - `brokerTitleShort`

   Spec: the user **explicitly selects** the account. Filter out `isLive=true` (see 3.1).
4. Send `ProtoOAAccountAuthReq { ctidTraderAccountId, accessToken }` and receive `ProtoOAAccountAuthRes { ctidTraderAccountId }`. [PROTO; AUTH] Possible errors: `OA_AUTH_TOKEN_EXPIRED` (1), `CH_ACCESS_TOKEN_INVALID` (104), `ALREADY_LOGGED_IN` (14), `CH_CTID_TRADER_ACCOUNT_NOT_FOUND` (106), `RET_ACCOUNT_DISABLED` (64). [PROTO] Several accounts can be authorised on one connection. This is implied by `ProtoOAAccountsTokenInvalidatedEvent`, which ends one account's session "but the existing connections with the other trader's accounts are maintained".
5. Send `ProtoOATraderReq { ctidTraderAccountId }` and receive `ProtoOATraderRes { trader: ProtoOATrader }`. This gives balance, `depositAssetId`, `moneyDigits`, `accountType`, `accessRights`, leverage and more (see section 7).
6. Load reference data:
   - `ProtoOAAssetListReq` returns `asset[]` (`assetId`, `name`, `displayName`, `digits`).
   - `ProtoOASymbolsListReq { includeArchivedSymbols? }` returns light symbols (`ProtoOALightSymbol`: `symbolId`, `symbolName`, `enabled`, `baseAssetId`, `quoteAssetId`, `symbolCategoryId`, `description`, `sortingNumber`).
   - `ProtoOASymbolByIdReq { symbolId[] }` returns full `ProtoOASymbol` entities.
   - Optional: `ProtoOAAssetClassListReq` and `ProtoOASymbolCategoryListReq`.
7. Send `ProtoOAReconcileReq { ctidTraderAccountId, returnProtectionOrders? }` and receive `ProtoOAReconcileRes { position[], order[] }` (open positions and pending orders). If `returnProtectionOrders` is true, protection orders are returned separately; otherwise read `position.stopLoss` and `position.takeProfit`. [PROTO]
8. Send `ProtoOASubscribeSpotsReq { symbolId[], subscribeToSpotTimestamp? }` and receive `ProtoOASubscribeSpotsRes { subscribedSymbolId[] }`, then a stream of `ProtoOASpotEvent`. [PROTO]
   - The response only means the request "has been added to queue".
   - A first "technical" spot event with the latest price follows, **even if the market is closed**. [PROTO; FAQ]
   - `bid` and `ask` are each optional, so a spot event may carry only one side. Keep the last known value of each. [SYM]
   - Subscribing twice gives `ALREADY_SUBSCRIBED` (113). Depth and trendbar subscriptions without a spot subscription give `NOT_SUBSCRIBED_TO_SPOTS` (112). [PROTO]
   - After `ProtoOAUnsubscribeSpotsReq`, a few spot events may still arrive. [PROTO]
9. Run the heartbeat loop (3.5) for the life of the connection.

### 5.2 Trading requests (all require `SCOPE_TRADE`) [PROTO]

**`ProtoOANewOrderReq`**

Fields:
- `ctidTraderAccountId`, `symbolId`
- `orderType`: `MARKET` (1), `LIMIT` (2), `STOP` (3), `MARKET_RANGE` (5), `STOP_LIMIT` (6). `STOP_LOSS_TAKE_PROFIT` (4) exists in the enum but is not a request type.
- `tradeSide`: `BUY` (1) or `SELL` (2)
- `volume`: in 0.01 of a unit (see 6.1)
- `limitPrice`: LIMIT only
- `stopPrice`: STOP and STOP_LIMIT
- `timeInForce`: default `GOOD_TILL_CANCEL`. Values: `GOOD_TILL_DATE` (1), `GOOD_TILL_CANCEL` (2), `IMMEDIATE_OR_CANCEL` (3), `FILL_OR_KILL` (4), `MARKET_ON_OPEN` (5).
- `expirationTimestamp`: milliseconds, for GTD
- `stopLoss`, `takeProfit`: absolute doubles. **[PROTO]: "Not supported for the MARKER [sic] orders"**
- `comment`: max 512 chars
- `baseSlippagePrice`, `slippageInPoints`
- `label`: max 100 chars
- `positionId`: to modify or close an existing position (needed on hedged accounts)
- `clientOrderId`: max 50 chars
- `relativeStopLoss`, `relativeTakeProfit`: int64, in 1/100000 of a price unit
- `guaranteedStopLoss`: must be TRUE when `ProtoOATrader.isLimitedRisk`
- `trailingStopLoss`
- `stopTriggerMethod`
- `advancedTakeProfit[]`, `breakEvenProtection`

**Protective stops on MARKET orders.** Absolute `stopLoss`/`takeProfit` are unsupported on MARKET orders, so there are two options:
- (a) Set `relativeStopLoss`/`relativeTakeProfit` on the market order. BUY: `SL = entry - relSL`, `TP = entry + relTP`. SELL: the reverse.
- (b) After the fill, send `ProtoOAAmendPositionSLTPReq`.

Option (a) attaches protection at fill. Option (b) leaves an unprotected window, which spec section 5 ("Attach and manage protective stops") argues against. Prefer (a) and verify the resulting `position.stopLoss` on the fill event. If it is absent, amend immediately; if the amend fails, close the position.
- UNVERIFIED: which entry price the relative offsets use (fill price vs request price). Verify on demo.

Relative-value example: 123000 means 1.23. [PROTO]

**`ProtoOAAmendPositionSLTPReq`**

Fields: `positionId`, `stopLoss`, `takeProfit` (absolute doubles), `guaranteedStopLoss`, `trailingStopLoss`, `stopLossTriggerMethod`, `advancedTakeProfit[]`, `breakEvenProtection`.
- There are no relative fields on this message.
- UNVERIFIED: how to remove an SL/TP. Omitting the field may clear it. Test on demo, and always send both SL and TP explicitly.

**`ProtoOAAmendOrderReq`** (pending orders)

Fields: `orderId`, `volume`, `limitPrice`, `stopPrice`, `expirationTimestamp`, `stopLoss`, `takeProfit`, `slippageInPoints`, `relativeStopLoss`, `relativeTakeProfit`, `guaranteedStopLoss`, `trailingStopLoss`, `stopTriggerMethod`, `advancedTakeProfit[]`, `breakEvenProtection`.

**`ProtoOACancelOrderReq { orderId }`**

**`ProtoOAClosePositionReq { positionId, volume }`**: `volume` is required, in 0.01 units. Partial close is allowed.

**Outcomes.** Each request produces one or more `ProtoOAExecutionEvent`s or a `ProtoOAOrderErrorEvent`. Request-validation failures may instead come as `ProtoOAErrorRes` (UNVERIFIED which one is used when).
- `ProtoOAExecutionEvent` fields: `ctidTraderAccountId`, `executionType`, `position`, `order`, `deal`, `bonusDepositWithdraw`, `depositWithdraw`, `errorCode`, `isServerEvent` (TRUE means server-generated, for example a stop-out).
- `ProtoOAOrderErrorEvent` fields: `ctidTraderAccountId`, `errorCode` (string), `orderId`, `positionId`, `description`.

**Related events:**
- `ProtoOATrailingSLChangedEvent` (2107)
- `ProtoOAMarginChangedEvent` (2141)
- `ProtoOATraderUpdatedEvent` (2123)
- `ProtoOASymbolChangedEvent` (2120): re-fetch those symbols with `SymbolByIdReq`
- Margin-call events (2171, 2172; the trigger event is sent at most once per 10 minutes)
- Break-even execution types are sent only after `ProtoOAv1SubscribeExecutionEventsReq`. [PROTO]

### 5.3 History and reconciliation [PROTO]

- `ProtoOADealListReq { fromTimestamp?, toTimestamp?, maxRows? }` returns `ProtoOADealListRes { deal[], hasMore }`.
  - Timestamps are Unix ms. Bounds: `>= 0` and `<= 2147483646000`.
  - `hasMore=true` means the result was truncated to the server's chunk size.
  - **Paginate by narrowing the time window. There is no cursor.**
  - UNVERIFIED: the maximum allowed time window and the chunk size. [MSG] states no limit. Use small windows (for example 1 day) and handle `INCORRECT_BOUNDARIES` (35).
- `ProtoOAOrderListReq { fromTimestamp?, toTimestamp? }` returns `ProtoOAOrderListRes { order[], hasMore }`.
- Related requests:
  - `ProtoOADealListByPositionIdReq`
  - `ProtoOAOrderListByPositionIdReq`: filtered by `utcLastUpdateTimestamp`, newest first
  - `ProtoOAOrderDetailsReq`: returns the order plus its deals
  - `ProtoOADealOffsetListReq`: which deals closed which
- `ProtoOACashFlowHistoryListReq`: the window must be **at most 604800000 ms (1 week)**.
- `ProtoOATrader.registrationTimestamp` "Should be used as minimal date in historical data requests". [PROTO]
- Recovery procedure (spec security/recovery). After any reconnect, run `ReconcileReq` plus `DealListReq` from the last persisted watermark. Match records by `clientOrderId`, `label` and server IDs before resuming autonomous trading.

### 5.4 Disconnect and invalidation events [PROTO]

| Event | Meaning | Required handling |
|---|---|---|
| `ProtoOAClientDisconnectEvent` (2148) `{ reason }` | The server cancelled the application connection. **All account sessions are terminated.** Example reason: "The application access was blocked by cTrader Administrator." | Halt trading. Reconnect with backoff. If repeated, alert and stay halted. |
| `ProtoOAAccountsTokenInvalidatedEvent` (2147) `{ ctidTraderAccountIds[], reason }` | One or more account sessions ended; other accounts on the connection stay. Triggers: account deleted, cTID deleted, **token refreshed**, token revoked. | Mark the account unauthorised. If we just refreshed, re-send `AccountAuthReq` with the new token. Otherwise try a refresh once; if it fails, enter "re-consent required". |
| `ProtoOAAccountDisconnectEvent` (2164) `{ ctidTraderAccountId }` | The server dropped the account session. "A new session must be authorized for the account." This also completes `ProtoOAAccountLogoutReq`. | Re-run `AccountAuthReq`, then `ReconcileReq`, then re-subscribe to spots. |
| `ProtoErrorRes` (50) / `ProtoOAErrorRes` (2142) | Generic errors (see 8) | Route to the pending request by `clientMsgId` |

## 6. Units and scaling (critical for Decimal accounting)

### 6.1 Volume

- Every trading `volume` is an **int64 in 0.01 of a unit ("cents")**: "1000 in protocol means 10.00 units". [PROTO `ProtoOANewOrderReq.volume`, `ProtoOATradeData.volume`, `ProtoOAOrder.executedVolume`, `ProtoOADeal.volume/filledVolume`, `ProtoOAClosePositionDetail.closedVolume`]
- Therefore: `units = Decimal(volume) / 100` and `volume = int(units * 100)`. Require that the product is an exact integer.
- `ProtoOASymbol.lotSize` is "Lot size of the Symbol (in cents)". So `units_per_lot = Decimal(lotSize) / 100`.
  - UNVERIFIED example: a standard FX lot of 100,000 units would be `lotSize = 10_000_000`. Always read the value from the symbol; never assume it.
- `minVolume`, `maxVolume` and `stepVolume` are all **in cents**. [PROTO `ProtoOASymbol`] Validate every order:
  - `minVolume <= v <= maxVolume`
  - `(v - minVolume) % stepVolume == 0`
  - UNVERIFIED: whether step alignment is measured from 0 or from `minVolume`. Require both to be safe.
- `maxExposure` (uint64) is the maximum exposure per symbol per account; breaching it blocks execution. Error: `MAX_EXPOSURE_REACHED` (119).
  - UNVERIFIED: the unit of `maxExposure`.
- Depth quote `size` is in cents. [PROTO] [SYM] says "dividing it by 100" gives units.
- `ProtoOATrendbar.volume` is "Bar volume in ticks", not trade volume.

### 6.2 Prices

- **Integer-encoded prices** (uint64/int64) are in **1/100000 of a price unit**: 123000 means 1.23, and 53423782 means 534.23782. These are:
  - `ProtoOASpotEvent.bid`, `ask` and `sessionClose`
  - Trendbar `low` and its deltas (open = low + deltaOpen, and so on)
  - Tick data
  - Depth `bid`/`ask`
  - `relativeStopLoss` and `relativeTakeProfit`

  [PROTO; SYM] Convert with `Decimal(raw) / Decimal(100000)`, then quantise to `digits` decimal places. [SYM]
- **Double-encoded prices** use protobuf `double`. These are:
  - `limitPrice`, `stopPrice`, `stopLoss`, `takeProfit`, `baseSlippagePrice`
  - `ProtoOAPosition.price` (VWAP)
  - `ProtoOADeal.executionPrice`, `ProtoOAOrder.executionPrice`
  - `ProtoOAClosePositionDetail.entryPrice`
  - `marginRate`, `quoteToDepositConversionRate`, `baseToUsdConversionRate`

  [PROTO] These fields are unavoidable floats on the wire. **Convert them at the adapter boundary**: parse inbound values via `Decimal(repr(x))` or `Decimal(str(x))` and quantise to the symbol's `digits`. When sending, quantise the Decimal to `digits` and then convert to float. Never do arithmetic on the floats.
- Tick data is delta-encoded: the first tick has an absolute ms timestamp, and later ticks hold the difference from the previous tick. The list is "newest first". [PROTO `ProtoOAGetTickDataRes`] The [PROTO] comment covers timestamps.
  - UNVERIFIED: whether `tick` prices are delta-encoded too. [SYM] implies relative values.
- `digits` is the "Number of price digits to be displayed". `pipPosition` is the "Pip position on digits". [PROTO]
  - Pip size = `10^-pipPosition`. For example, EURUSD: digits=5, pipPosition=4, pip=0.0001. This is the standard interpretation; UNVERIFIED wording.
  - DOC-CONFLICT: [CONV] gives the formula `(relative / 100000.0) / pipPosition`. Dividing by pipPosition (rather than 10^pipPosition) looks like a documentation error. Use `price / 10^-pipPosition` to convert a price distance into pips, and confirm with a known symbol on demo.
- SL/TP minimum distances: `slDistance`, `tpDistance` and `gslDistance` (uint32), with units given by `distanceSetIn`: `SYMBOL_DISTANCE_IN_POINTS` (1, default) or `SYMBOL_DISTANCE_IN_PERCENTAGE` (2). Violations give `PROTECTION_IS_TOO_CLOSE_TO_MARKET` (129) or `TRADING_BAD_STOPS` (126). [PROTO]
  - UNVERIFIED: the size of a "point". It is probably `10^-digits`. Also unverified is how the percentage form is scaled.

### 6.3 Money and moneyDigits

- Monetary int64 fields are scaled by `10^moneyDigits`: "moneyDigits = 8 must be interpret as business value multiplied by 10^8, then real balance would be 10053099944 / 10^8 = 100.53099944". [PROTO] So `amount = Decimal(raw).scaleb(-moneyDigits)`.
- **`moneyDigits` is carried on each entity, and each entity's comment lists exactly which fields it affects.** Always use the `moneyDigits` from the same message.

| Entity | `moneyDigits` scales |
|---|---|
| `ProtoOATrader` | `balance`, `managerBonus`, `ibBonus`, `nonWithdrawableBonus` |
| `ProtoOAPosition` | `swap`, `commission`, `mirroringCommission`, `usedMargin` |
| `ProtoOADeal` | `commission` |
| `ProtoOAClosePositionDetail` | `grossProfit`, `swap`, `commission`, `balance`, `pnlConversionFee` |
| `ProtoOADepositWithdraw` | `balance`, `delta`, `equity` |
| `ProtoOABonusDepositWithdraw` | `managerBonus`, `managerDelta`, `ibBonus`, `ibDelta` |
| `ProtoOAExpectedMarginRes` | `margin.buyMargin`, `margin.sellMargin` |
| `ProtoOAMarginChangedEvent` | `usedMargin` |
| `ProtoOAGetPositionUnrealizedPnLRes` | `grossUnrealizedPnL`, `netUnrealizedPnL` |
| `ProtoOAv1PnLChangeEvent` | gross/net unrealized PnL |

- UNVERIFIED: what to do if `moneyDigits` is absent. The field is `optional` on most entities but `required` on the PnL messages. Safe policy: treat an absent value as an error for accounting purposes, not as 0 or 2.
- Monetary values are in the **account deposit currency** unless stated otherwise. For example, `usedMargin` is "in deposit currency", and unrealized PnL is "denoted in the account deposit currency". [PROTO]
- `ProtoOAAsset.digits` is the "Precision of the asset". [PROTO]
- Realised P&L for a closing deal is in `deal.closePositionDetail`: `grossProfit`, `swap`, `commission`, `pnlConversionFee` and `balance` after the close, plus `balanceVersion`.
  - UNVERIFIED: the exact formula for net realised P&L. A plausible form is `grossProfit + swap + commission - pnlConversionFee`, with sign conventions to be confirmed on demo. A practical check: compare against the change in `balance` between consecutive `balanceVersion`s.
  - Spec accounting: reconcile computed P&L against broker-reported balance changes.
- Unrealized P&L: use `ProtoOAGetPositionUnrealizedPnLReq` (a non-historical request; refresh every 2–3 s [PNL]). Alternatively, subscribe with `ProtoOAv1PnLChangeSubscribeReq` to get `ProtoOAv1PnLChangeEvent`. Without that subscription you get `NOT_SUBSCRIBED_TO_PNL` (137). [PROTO]

### 6.4 Deposit asset and currency conversion [CONV; PROTO]

- The deposit currency is `ProtoOATrader.depositAssetId`. Map it to a name with `ProtoOAAssetListRes`.
- A symbol's base and quote assets are `ProtoOALightSymbol.baseAssetId` and `quoteAssetId`.
- `ProtoOASymbolsForConversionReq { firstAssetId, lastAssetId }` returns a chain of light symbols for converting between two assets, "Use when no direct quote is available". Fetch the chains once and cache them. [CONV]
- Conversion algorithm [CONV]:
  1. Start with `rate = 1` and `current = firstAsset`.
  2. For each symbol in the chain: if `symbol.base == current`, multiply by the bid and set `current = quote`. Otherwise multiply by `1/bid` and set `current = base`.
  3. Use ask instead of bid for short-position P&L.

  This needs spot subscriptions on every chain symbol. UNVERIFIED: the bid/ask choice in [CONV] is a simplification. For risk sizing, prefer the conservative side.
- `ProtoOASymbol.pnlConversionFeeRate`: 1 = 0.01%. It is charged on realised gross profit when the quote asset differs from the deposit asset. [PROTO]
- `ProtoOAClosePositionDetail.quoteToDepositConversionRate` and `ProtoOADeal.baseToUsdConversionRate` hold the broker's rates at execution time. [PROTO]

### 6.5 Swap and commission fields (`ProtoOASymbol`) [PROTO]

**Swap:**
- `swapLong` and `swapShort` are doubles.
- `swapCalculationType`: `PIPS` (0, default), `PERCENTAGE` (1, annual %) or `POINTS` (2).
- `swapRollover3Days`: day of week for triple swap, default MONDAY.
- `swapPeriod` in hours, `swapTime` in minutes from 00:00 UTC.
- `skipSWAPPeriods` and `chargeSwapAtWeekends`.
- Swap-free accounts: `ProtoOATrader.swapFree`. These pay `rolloverCommission` (administrative fee) instead, with `rolloverCommission3Days` and `skipRolloverDays`.

**Commission:**
- Use `preciseTradingCommissionRate`. The `commission` field is deprecated.
  - Non-percentage types are scaled by **10^8**. `PERCENTAGE_OF_VALUE` is scaled by **10^5**.
  - The type comes from `commissionType`: `USD_PER_MILLION_USD` (1, default, typical FX, "e.g. 50 USD per 1M USD volume"), `USD_PER_LOT` (2), `PERCENTAGE_OF_VALUE` (3) or `QUOTE_CCY_PER_LOT` (4).
- `preciseMinCommission` is ×10^8. `minCommission` is deprecated. `minCommissionType` is `CURRENCY` (1) or `QUOTE_CURRENCY` (2). `minCommissionAsset` defaults to "USD".
- Actual charges per trade are on `ProtoOADeal.commission` and `ProtoOAPosition.commission`, both scaled by `moneyDigits`.
  - UNVERIFIED: the sign convention (whether a charge is negative).
- Guaranteed stop loss: `guaranteedStopLoss`, `gslCharge` and `gslScheduleId`. The GSL fee appears as `BALANCE_WITHDRAW_GSL_CHARGE`.

**Pre-trade cost estimation:** compute from the precise rates, but treat the result as an estimate. After the fill, reconcile against the deal's `commission`.

### 6.6 Trading schedule, holidays and trading mode [PROTO]

- `schedule[]` contains `ProtoOAInterval { startSecond, endSecond }`. Seconds are counted from **Sunday 00:00 in `scheduleTimeZone`**. Start is inclusive; end is exclusive.
- `holiday[]` contains `ProtoOAHoliday`:
  - `holidayId`, `name`, `description`, `scheduleTimeZone`
  - `holidayDate`: days since 1970-01-01. Multiply by 86400000 for Unix ms.
  - `isRecurring`: if TRUE, the holiday repeats every year
  - `startSecond`/`endSecond`: seconds from 00:00 of the holiday day
  - Trading on a holiday gives `SYMBOL_HAS_HOLIDAY` (69).
- `tradingMode`:
  - `ENABLED` (0)
  - `DISABLED_WITHOUT_PENDINGS_EXECUTION` (1): close only
  - `DISABLED_WITH_PENDINGS_EXECUTION` (2)
  - `CLOSE_ONLY_MODE` (3): pendings are cancelled

  Only `ENABLED` permits new entries.
- Other fields:
  - `enableShortSelling`: `SHORT_SELLING_NOT_ALLOWED` (136) if false
  - `measurementUnits`
  - `leverageId`: dynamic leverage tiers via `ProtoOAGetDynamicLeverageByIDReq`
- Other errors: `MARKET_CLOSED` (9, common code).
- Architecture note: build the entry gate's "market open" check from `schedule`, `holiday` and `tradingMode`, using an IANA time-zone database. Still treat `MARKET_CLOSED` from the server as authoritative.
  - UNVERIFIED: the format of `scheduleTimeZone` (IANA name vs Windows ID).

## 7. Account model (`ProtoOATrader`) [PROTO]

**Fields:**
- `ctidTraderAccountId`
- `balance` (×10^moneyDigits)
- `balanceVersion`: increments on each balance change; use it to detect missed updates
- `managerBonus`, `ibBonus`, `nonWithdrawableBonus`
- `accessRights`: `FULL_ACCESS` (0), `CLOSE_ONLY` (1), `NO_TRADING` (2), `NO_LOGIN` (3)
- `depositAssetId`
- `swapFree`
- `leverageInCents`: 1:50 is 5000
- `totalMarginCalculationType`: `MAX`/`SUM`/`NET`
- `maxLeverage`
- `traderLogin`
- **`accountType`**: `HEDGED` (0, default), `NETTED` (1) or `SPREAD_BETTING` (2)
- `brokerName`
- `registrationTimestamp`
- `isLimitedRisk`: GSL required on all positions
- `limitedRiskMarginCalculationStrategy`
- `moneyDigits`
- `fairStopOut`
- `stopOutStrategy`
- `accountLifetimeType`
- `frenchRisk`: deprecated

**Netting vs hedging:**
- `HEDGED` "Allows multiple positions on a trading account for a symbol".
- `NETTED` allows "Only one position per symbol".
- Capability discovery (spec section 5) must report this.
  - On a NETTED account, an opposite-side order **reduces or reverses** the existing position.
  - On HEDGED, an opposite-side order **opens a new position**, unless you close by `positionId` with `ClosePositionReq`.
- UltronV2 exits must always use `ProtoOAClosePositionReq { positionId, volume }`, never "opposite order".
- `SPREAD_BETTING` accounts should be reported as unsupported until analysed.
- Access rights: allow new entries only when `accessRights == FULL_ACCESS` and `tradingMode == ENABLED`.
- Leverage: the account may be leveraged (`leverageInCents`), while the original UltronV2 baseline is **unleveraged**. The engine must cap notional exposure to equity (or to the spec's forex risk rules) regardless of the broker's leverage.

## 8. Errors, rate limits and maintenance

- **Rate limits (per connection)** [HOME]:
  - Non-historical requests: at most **50 per second**.
  - Historical requests: at most **5 per second**.
  - [PNL] confirms PnL requests are non-historical.
  - UNVERIFIED: which messages count as historical. Treat these as historical: `GetTrendbarsReq`, `GetTickDataReq`, `DealListReq`, `OrderListReq`, `DealListByPositionIdReq`, `OrderListByPositionIdReq`, `CashFlowHistoryListReq`, `DealOffsetListReq`, `OrderDetailsReq`.
  - Implement two token buckets per connection, with headroom (for example 40/s and 4/s).
- When a rate limit is hit: `ProtoOAErrorRes.errorCode = "BLOCKED_PAYLOAD_TYPE"`, and `retryAfter` (uint64) holds the "amount of seconds until related payload type will be unlocked". [PROTO; MSG] `ProtoOAErrorCode.REQUEST_FREQUENCY_EXCEEDED` (108) also exists. [PROTO] Handle both codes: back off for at least `retryAfter` seconds, per payload type. [FAQ] mentions a 429 response, which applies to the HTTP token endpoint.
- **Error messages** [PROTO]:

  | Message | Fields |
  |---|---|
  | `ProtoErrorRes` (payloadType 50) | `errorCode` (string), `description`, `maintenanceEndTimestamp` (**ms**) |
  | `ProtoOAErrorRes` (2142) | `ctidTraderAccountId`, `errorCode` (string), `description`, `maintenanceEndTimestamp` (**seconds**), `retryAfter` |
  | `ProtoOAOrderErrorEvent` (2132) | `errorCode` (string), `orderId`, `positionId`, `description` |

  - DOC-CONFLICT: `maintenanceEndTimestamp` is in milliseconds on `ProtoErrorRes` but in seconds on `ProtoOAErrorRes`. Detect the magnitude (a value above 10^12 is ms) and log both forms.
- **`errorCode` is a string holding the enum name** (for example `"TRADING_BAD_VOLUME"`), not a number. [PROTO] The two enums `ProtoErrorCode` (common, 1–99) and `ProtoOAErrorCode` have **overlapping numeric values**. Always switch on the string name.
- Key codes for the state machine [PROTO]:

  | Category | Codes |
  |---|---|
  | Auth | `OA_AUTH_TOKEN_EXPIRED`, `CH_ACCESS_TOKEN_INVALID`, `ACCOUNT_NOT_AUTHORIZED`, `CH_CLIENT_NOT_AUTHENTICATED` |
  | Availability | `SERVER_IS_UNDER_MAINTENANCE` (109), `CH_SERVER_NOT_REACHABLE` (105), `CANT_ROUTE_REQUEST` (7), `CHANNEL_IS_BLOCKED` (110), `CONNECTIONS_LIMIT_EXCEEDED` (67) |
  | Trading | `NOT_ENOUGH_MONEY` (118), `TRADING_BAD_VOLUME` (125), `TRADING_BAD_STOPS` (126), `TRADING_BAD_PRICES` (127), `PROTECTION_IS_TOO_CLOSE_TO_MARKET` (129), `PENDING_EXECUTION` (131), `POSITION_LOCKED` (123), `CONCURRENT_MODIFICATION` (10), `TIMEOUT_ERROR` (5, "Deal execution is reached timeout and rejected"), `NO_QUOTES` (117), `TRADING_DISABLED` (132), `TRADING_NOT_ALLOWED` (133), `MARKET_CLOSED` (9), `SYMBOL_HAS_HOLIDAY` (69), `TOO_MANY_POSITIONS` (124), `MAX_EXPOSURE_REACHED` (119), `SHORT_SELLING_NOT_ALLOWED` (136) |

  - `TIMEOUT_ERROR` and connection loss during an order leave the outcome **unknown**. Do not resend. Reconcile first (`ReconcileReq`, then `DealListReq`, then match on `clientOrderId`).
- Maintenance: weekend maintenance and upgrades can make the API unreachable. [FAQ] When an error carries `maintenanceEndTimestamp`, schedule the reconnect for after that time.
- [ERR] situations that produce errors: market closed; incorrect or unsupported message; modifying an order that is being executed; sending after the connection was lost. Recommendations: log errors durably, give the UI a degraded-mode state, and clean up resources.

## 9. Order, position and deal statuses [PROTO]

- `ProtoOAOrderStatus`:

  | Value | Status | Meaning |
  |---|---|---|
  | 1 | `ORDER_STATUS_ACCEPTED` | Order request validated and accepted for execution |
  | 2 | `ORDER_STATUS_FILLED` | Fully filled |
  | 3 | `ORDER_STATUS_REJECTED` | Rejected due to validation |
  | 4 | `ORDER_STATUS_EXPIRED` | Expired (may have partially filled volume) |
  | 5 | `ORDER_STATUS_CANCELLED` | Cancelled (may have partially filled volume) |

- `ProtoOAPositionStatus`: `POSITION_STATUS_OPEN` (1), `POSITION_STATUS_CLOSED` (2), `POSITION_STATUS_CREATED` (3, "Empty position is created for pending order"), `POSITION_STATUS_ERROR` (4).
- `ProtoOADealStatus`:

  | Value | Status | Meaning |
  |---|---|---|
  | 2 | `FILLED` | Filled |
  | 3 | `PARTIALLY_FILLED` | Partially filled |
  | 4 | `REJECTED` | Rejected by the liquidity provider (e.g. no liquidity) |
  | 5 | `INTERNALLY_REJECTED` | Rejected by the server (e.g. no quotes) |
  | 6 | `ERROR` | Rejected by the LP due to an error |
  | 7 | `MISSED` | The LP did not respond in time |

  `ProtoOADeal.rejectReason` gives the rejection reason.
- `ProtoOAExecutionType`:

  | Value | Type |
  |---|---|
  | 2 | `ORDER_ACCEPTED` |
  | 3 | `ORDER_FILLED` |
  | 4 | `ORDER_REPLACED` |
  | 5 | `ORDER_CANCELLED` |
  | 6 | `ORDER_EXPIRED` |
  | 7 | `ORDER_REJECTED` |
  | 8 | `ORDER_CANCEL_REJECTED` |
  | 9 | `SWAP` |
  | 10 | `DEPOSIT_WITHDRAW` |
  | 11 | `ORDER_PARTIAL_FILL` |
  | 12 | `BONUS_DEPOSIT_WITHDRAW` |
  | 13–16 | `BREAK_EVEN_SET`, `BREAK_EVEN_UPDATED`, `BREAK_EVEN_CLEARED`, `BREAK_EVEN_TRIGGERED`; opt-in except, possibly, `BREAK_EVEN_TRIGGERED` (UNVERIFIED) |

- `ProtoOAOrderTriggerMethod`:
  - `TRADE` (1, default): a buy stop is triggered by ask, a sell stop by bid. A buy position's SL is triggered by bid.
  - `OPPOSITE` (2)
  - `DOUBLE_TRADE` (3), `DOUBLE_OPPOSITE` (4): checked after the second consecutive tick.
- `ProtoOAOrder.closingOrder` is TRUE for an order that closes part of a position. `isStopOut` is TRUE when the server stopped the position out.
- Protective SL/TP appear as orders of type `STOP_LOSS_TAKE_PROFIT` (4) when `returnProtectionOrders=true`. [PROTO]
- `ProtoOAOrder.timeInForce` defaults to `IMMEDIATE_OR_CANCEL` in the model, but `ProtoOANewOrderReq.timeInForce` defaults to `GOOD_TILL_CANCEL`. Always set it explicitly.
- Note: [PROTO] says position and order IDs can repeat across brokers: "trader might have two positions with the same id if positions are taken from accounts from different brokers". Key every persisted record by `(environment, ctidTraderAccountId, id)`.
- `symbolId` differs between servers and brokers: "Different servers have different IDs". [PROTO] Never share symbol IDs across accounts. Map by `symbolName` per account.

## 10. Architecture checklist derived from the above

1. Use Protobuf over TLS TCP on `demo.ctraderapi.com:5035`, with a 4-byte big-endian length prefix and a single writer queue. Send a heartbeat every 10 s when idle. Reconnect with exponential backoff and jitter; on reconnect run ApplicationAuth, then AccountAuth, then Trader, then Reconcile, then deal catch-up, then spot re-subscribe.
2. Make the live host unreachable by construction (allow-list of the demo host only). Reject accounts with `isLive=true`.
3. Run OAuth server-side, with a `state` check. Exchange the code within 60 s. Use single-flight refresh with atomic persistence of the rotated pair. After a refresh, expect `AccountsTokenInvalidatedEvent` and re-authorise.
4. Use pure Decimal at the boundary. Volume: `/100`. Integer prices: `/100000`, quantised to `digits`. Money: `scaleb(-moneyDigits)` using the same message's `moneyDigits`. Double prices: `Decimal(str())`, then quantise.
5. Validate orders against `minVolume`/`stepVolume`/`maxVolume`, `tradingMode`, `schedule`/`holiday`, `slDistance`/`tpDistance`, `accessRights` and the token scope. Long-only: BUY only. Always attach protection (relative SL/TP on MARKET orders) and verify it on the fill.
6. Run two rate-limit buckets per connection (50/s and 5/s, with headroom). Honour `retryAfter`.
7. Make capability discovery report `accountType` (hedged/netted), `enableShortSelling`, `guaranteedStopLoss`/`isLimitedRisk`, the order types, and the volume limits and step.
8. Correlate requests by `clientMsgId` and keep a unique `clientOrderId` per order. Treat unknown outcomes (timeout or disconnect) as "reconcile before acting".

## 11. Alternative adapters: extension-point notes only (not implemented)

### 11.1 OANDA v20

- **Eligibility:** you need a v20 trading account, "available to all divisions except OANDA Global Markets and OANDA TMS BROKERS S.A." [https://developer.oanda.com/rest-live-v20/introduction/]
- **Auth:** a personal access token, generated in the Account Management Portal under "My Services", then "Manage API Access". It is valid for the legacy and v20 APIs. [introduction] UNVERIFIED: the header format is presumably `Authorization: Bearer <token>`; see the Authentication page.
- **Base URLs** [https://developer.oanda.com/rest-live-v20/development-guide/]:

  | Environment | REST | Streaming |
  |---|---|---|
  | Practice | `https://api-fxpractice.oanda.com` | `https://stream-fxpractice.oanda.com` |
  | Live | `https://api-fxtrade.oanda.com` | `https://stream-fxtrade.oanda.com` |

- **Limits:** REST 120 requests/s per IP (HTTP 429 on excess); 20 active streams per IP; at most 2 new connections/s. [development-guide]
- **Instrument fields** [https://developer.oanda.com/rest-live-v20/primitives-df/]:
  - `name`, for example `EUR_USD` (base and quote joined by an underscore)
  - `type`: `CURRENCY`, `CFD` or `METAL`
  - `displayName`
  - `pipLocation`: a power of 10, so -4 means 0.0001
  - `displayPrecision`
  - `tradeUnitsPrecision`
  - `minimumTradeSize`
  - `maximumTrailingStopDistance` / `minimumTrailingStopDistance`
  - `minimumGuaranteedStopLossDistance`
  - `maximumPositionSize`
  - `maximumOrderUnits`
  - `marginRate`
  - `commission`: `{commission, unitsTraded, minimumCommission}`
  - `guaranteedStopLossOrderMode`: `DISABLED`, `ALLOWED` or `REQUIRED`
  - `financing`: `{longRate, shortRate, financingDaysOfWeek[]}`
  - `tags`
- **Number representation:** `DecimalNumber` and `AccountUnits` are **decimal strings**, which map naturally to Decimal. `DateTime` is RFC 3339 or Unix seconds with up to 9 decimals, selected via `AcceptDatetimeFormat` (UNIX or RFC3339). [primitives-df]
- **Units:** OANDA trades in **units** (not lots and not cents). `Direction` (LONG/SHORT) "defines whether the units are positive or negative" in an Order or Trade context. [primitives-df] UNVERIFIED on that page: whether positive means long; the usual convention is positive = buy.
- **Mapping to the cTrader model:**

  | OANDA | cTrader equivalent |
  |---|---|
  | `pipLocation` | `-pipPosition` |
  | `displayPrecision` | `digits` |
  | `minimumTradeSize` (units) | `minVolume / 100` |
  | `tradeUnitsPrecision` | step: `10^-tradeUnitsPrecision` |

### 11.2 IG

- Source: https://www.ig.com/za/trading-platforms/trading-apis/how-to-use-ig-api
- **Eligibility:** you need a live account to get API access. The demo account must be registered with the **same email** as the live account, or the API-key application may fail. The retail API is offered through IG Labs; FIX is institutional only.
  - **IG Markets South Africa no longer provides trading accounts for new applications.** New applications are handled by IG International (ig.com/en). Existing accounts are unaffected.
  - The page describes CFD trading, and its risk warning says 71% of retail CFD accounts lose money.
  - Eligibility must be checked per user jurisdiction before the adapter is offered.
- **Access:** generate an API key from a live account. A security/access token is requested and is valid for a limited period. The demo REST host appears in paths as `demo-api.ig.com/gateway/deal/...`, for example `/positions/otc` and `/history/activity/{from}/{to}`. Streaming uses **Lightstreamer**: subscribe to items (markets) and fields (bid/ask).
- **Instruments:** markets are identified by **EPIC**, for example `IX.D.FTSE.CFD.IP`.
- **Docs:** https://labs.ig.com/rest-trading-api-guide, https://labs.ig.com/streaming-api-guide, https://labs.ig.com/apiorders.
  - The labs.ig.com REST guide returned HTTP 500 during this research.
- UNVERIFIED for IG: the live REST base URL, the session headers (commonly `X-IG-API-KEY`, `CST`, `X-SECURITY-TOKEN`, `Version`), token lifetimes, rate limits/allowances, size units (contracts vs amount per point), and the deal-reference confirmation flow.

### 11.3 Common adapter interface (implication)

Capability discovery must abstract over:
- Volume unit: cTrader cents vs OANDA units vs IG size
- Price encoding: cTrader 1/100000 ints and doubles vs OANDA decimal strings
- Pip definition: `pipPosition` vs `pipLocation`
- Account netting: cTrader `accountType` vs OANDA/IG account settings (UNVERIFIED for both)
- Protection support: relative/absolute SL/TP and GSL modes
- Auth model: OAuth with rotating refresh token vs a static personal token vs an IG session token

## 12. Open items to verify on a cTrader demo account

1. Token endpoint: HTTP method and parameter encoding; whether `state` is echoed back.
2. Whether an in-band `RefreshTokenReq` always triggers `AccountsTokenInvalidatedEvent` for live sessions.
3. Relative SL/TP reference price on MARKET orders; how to clear an SL/TP through `AmendPositionSLTPReq`.
4. The pip formula (`10^-pipPosition`) and the size of a "point" for `slDistance` and `tpDistance`.
5. Volume step alignment (from 0 or from `minVolume`); the units of `maxExposure`.
6. Which requests count toward the 5/s historical bucket; the maximum `DealListReq` window and chunk size.
7. The server heartbeat interval and idle-disconnect timeout; the connection limit per app.
8. Whether every execution event carries the originating `clientMsgId`.
9. The sign conventions of `commission`, `swap` and `grossProfit`, and the net realised P&L formula; reconcile against `balance`/`balanceVersion`.
10. The format of `scheduleTimeZone`.
11. JSON transport details (only if JSON is ever used): framing, enum encoding, int64 encoding.
