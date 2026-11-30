"""WP-E: cTrader adapter against a fake Open API server on loopback (MOCKED -
not an observed demo test), plus OAuth/token rotation. T3, S13."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import httpx
import pytest
from cryptography.fernet import Fernet

from backend.brokers.base import OrderRequest, ProtectionSpec
from backend.brokers.ctrader import codec
from backend.brokers.ctrader.adapter import CTraderAdapter
from backend.brokers.ctrader.oauth import CONNECTION_ID, CTraderOAuth
from backend.brokers.ctrader.proto import OpenApiCommonMessages_pb2 as C
from backend.brokers.ctrader.proto import OpenApiMessages_pb2 as M
from backend.brokers.ctrader.proto import OpenApiModelMessages_pb2 as Mo
from backend.brokers.ctrader.token_store import RotationState, TokenStore
from backend.brokers.ctrader.transport import MESSAGE_BY_TYPE, Transport, payload_type
from backend.core.enums import BrokerEnvironment, Direction, Mode, OrderIntent, OrderOutcome, OrderType, Provider
from backend.core.errors import BrokerEnvironmentError, LiveTradingDisabledError, ReauthorisationRequiredError
from backend.core.safety import assert_execution_route
from backend.persistence.sqlite_store import make_store_engine
from backend.security.credentials import CredentialVault
from backend.security.secrets import Secret, SecretBox

NOW_MS = 1_764_500_000_000


class FakeServer:
    """Speaks the length-prefixed ProtoMessage protocol on 127.0.0.1."""

    def __init__(self) -> None:
        self.received: list = []
        self.positions: dict[int, Mo.ProtoOAPosition] = {}
        self.orders: list = []
        self.next_id = 500

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self.server.close()
        await self.server.wait_closed()

    async def _send(self, w, msg, cid=None):
        w.write(codec.frame(codec.wrap(payload_type(msg), msg, cid)))
        await w.drain()

    async def _client(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        fr = codec.FrameReader()
        try:
            while True:
                data = await r.read(65536)
                if not data:
                    return
                for pm in fr.feed(data):
                    cls = MESSAGE_BY_TYPE.get(pm.payloadType)
                    if cls is None:
                        continue
                    msg = codec.unwrap_payload(pm, cls)
                    self.received.append(msg)
                    cid = pm.clientMsgId if pm.HasField("clientMsgId") else None
                    await self._handle(w, msg, cid)
        except ConnectionError:
            return
        finally:
            w.close()

    async def _handle(self, w, msg, cid) -> None:
        if isinstance(msg, M.ProtoOAApplicationAuthReq):
            await self._send(w, M.ProtoOAApplicationAuthRes(), cid)
        elif isinstance(msg, M.ProtoOAGetAccountListByAccessTokenReq):
            await self._send(w, M.ProtoOAGetAccountListByAccessTokenRes(accessToken=msg.accessToken, permissionScope=1, ctidTraderAccount=[
                Mo.ProtoOACtidTraderAccount(ctidTraderAccountId=111, isLive=False, traderLogin=9001, brokerTitleShort="DemoBroker"),
                Mo.ProtoOACtidTraderAccount(ctidTraderAccountId=222, isLive=True, traderLogin=9002, brokerTitleShort="DemoBroker")]), cid)
        elif isinstance(msg, M.ProtoOAAccountAuthReq):
            await self._send(w, M.ProtoOAAccountAuthRes(ctidTraderAccountId=msg.ctidTraderAccountId), cid)
        elif isinstance(msg, M.ProtoOATraderReq):
            await self._send(w, M.ProtoOATraderRes(ctidTraderAccountId=msg.ctidTraderAccountId, trader=Mo.ProtoOATrader(
                ctidTraderAccountId=msg.ctidTraderAccountId, balance=500000, balanceVersion=1, depositAssetId=1,
                accessRights=0, accountType=0, leverageInCents=3000, moneyDigits=2)), cid)
        elif isinstance(msg, M.ProtoOAAssetListReq):
            await self._send(w, M.ProtoOAAssetListRes(ctidTraderAccountId=msg.ctidTraderAccountId, asset=[
                Mo.ProtoOAAsset(assetId=1, name="USD"), Mo.ProtoOAAsset(assetId=2, name="EUR")]), cid)
        elif isinstance(msg, M.ProtoOASymbolsListReq):
            await self._send(w, M.ProtoOASymbolsListRes(ctidTraderAccountId=msg.ctidTraderAccountId, symbol=[
                Mo.ProtoOALightSymbol(symbolId=1, symbolName="EURUSD", enabled=True, baseAssetId=2, quoteAssetId=1)]), cid)
        elif isinstance(msg, M.ProtoOASymbolByIdReq):
            await self._send(w, M.ProtoOASymbolByIdRes(ctidTraderAccountId=msg.ctidTraderAccountId, symbol=[Mo.ProtoOASymbol(
                symbolId=1, digits=5, pipPosition=4, lotSize=10_000_000, minVolume=100_000, maxVolume=10_000_000_000,
                stepVolume=100_000, scheduleTimeZone="UTC", tradingMode=0, enableShortSelling=True, commissionType=1,
                preciseTradingCommissionRate=3_500_000_000, preciseMinCommission=1_000_000, slDistance=10, tpDistance=10,
                swapLong=-0.6, swapShort=0.2, swapTime=1260, swapRollover3Days=3,
                schedule=[Mo.ProtoOAInterval(startSecond=0, endSecond=7 * 86400)])]), cid)
        elif isinstance(msg, M.ProtoOASubscribeSpotsReq):
            await self._send(w, M.ProtoOASubscribeSpotsRes(ctidTraderAccountId=msg.ctidTraderAccountId), cid)
            await self._send(w, M.ProtoOASpotEvent(ctidTraderAccountId=msg.ctidTraderAccountId, symbolId=1, bid=108000, ask=108010))
        elif isinstance(msg, M.ProtoOANewOrderReq):
            self.next_id += 1
            pid = self.next_id
            td = Mo.ProtoOATradeData(symbolId=1, volume=msg.volume, tradeSide=msg.tradeSide, openTimestamp=NOW_MS, label=msg.label)
            sl = 1.0801 - msg.relativeStopLoss / 100000 if msg.tradeSide == 1 else 1.0800 + msg.relativeStopLoss / 100000
            pos = Mo.ProtoOAPosition(positionId=pid, tradeData=td, positionStatus=1, price=1.0801, stopLoss=round(sl, 5),
                                     swap=0, commission=-4, moneyDigits=2, usedMargin=3600)
            self.positions[pid] = pos
            order = Mo.ProtoOAOrder(orderId=pid + 1000, tradeData=td, orderType=1, orderStatus=2, executionPrice=1.0801,
                                    executedVolume=msg.volume, utcLastUpdateTimestamp=NOW_MS, clientOrderId=msg.clientOrderId,
                                    positionId=pid)
            self.orders.append(order)
            deal = Mo.ProtoOADeal(dealId=pid + 2000, orderId=pid + 1000, positionId=pid, volume=msg.volume, filledVolume=msg.volume,
                                  symbolId=1, createTimestamp=NOW_MS, executionTimestamp=NOW_MS, executionPrice=1.0801,
                                  tradeSide=msg.tradeSide, dealStatus=2, commission=-4, moneyDigits=2)
            await self._send(w, M.ProtoOAExecutionEvent(ctidTraderAccountId=msg.ctidTraderAccountId,
                                                         executionType=Mo.ProtoOAExecutionType.Value("ORDER_FILLED"),
                                                         position=pos, order=order, deal=deal), cid)
        elif isinstance(msg, M.ProtoOAClosePositionReq):
            pos = self.positions.pop(msg.positionId)
            closed = Mo.ProtoOAPosition()
            closed.CopyFrom(pos)
            closed.positionStatus = 2
            cpd = Mo.ProtoOAClosePositionDetail(entryPrice=1.0801, grossProfit=150, swap=0, commission=-8, balance=500138,
                                                closedVolume=msg.volume, moneyDigits=2)
            deal = Mo.ProtoOADeal(dealId=msg.positionId + 3000, orderId=msg.positionId + 4000, positionId=msg.positionId,
                                  volume=msg.volume, filledVolume=msg.volume, symbolId=1, createTimestamp=NOW_MS,
                                  executionTimestamp=NOW_MS, executionPrice=1.0816, tradeSide=2, dealStatus=2, commission=-4,
                                  moneyDigits=2, closePositionDetail=cpd)
            await self._send(w, M.ProtoOAExecutionEvent(ctidTraderAccountId=msg.ctidTraderAccountId,
                                                         executionType=Mo.ProtoOAExecutionType.Value("ORDER_FILLED"),
                                                         position=closed, deal=deal), cid)
        elif isinstance(msg, M.ProtoOAReconcileReq):
            await self._send(w, M.ProtoOAReconcileRes(ctidTraderAccountId=msg.ctidTraderAccountId,
                                                      position=list(self.positions.values())), cid)
        elif isinstance(msg, M.ProtoOAOrderListReq):
            await self._send(w, M.ProtoOAOrderListRes(ctidTraderAccountId=msg.ctidTraderAccountId, order=self.orders, hasMore=False), cid)
        elif isinstance(msg, M.ProtoOADealListReq):
            await self._send(w, M.ProtoOADealListRes(ctidTraderAccountId=msg.ctidTraderAccountId, hasMore=False), cid)
        elif isinstance(msg, M.ProtoOAGetPositionUnrealizedPnLReq):
            await self._send(w, M.ProtoOAGetPositionUnrealizedPnLRes(ctidTraderAccountId=msg.ctidTraderAccountId, moneyDigits=2), cid)


class StubOAuth:
    def client_id(self) -> Secret:
        return Secret("cid")

    def client_secret(self) -> Secret:
        return Secret("csecret")

    async def access_token(self) -> Secret:
        return Secret("access-1")


@pytest.fixture
async def server():
    s = FakeServer()
    port = await s.start()
    yield s, port
    await s.stop()


async def _adapter(port: int) -> CTraderAdapter:
    ad = CTraderAdapter(BrokerEnvironment.DEMO, oauth=StubOAuth(), host="127.0.0.1", port=port, ssl_context=False,
                        _allow_loopback_for_tests=True)
    await ad.connect()
    return ad


@pytest.mark.acceptance(3)
async def test_t3_demo_and_live_accounts_cannot_be_mixed(server) -> None:
    s, port = server
    ad = await _adapter(port)
    accounts = await ad.discover_accounts()
    demo = next(a for a in accounts if a.account_id == "111")
    live = next(a for a in accounts if a.account_id == "222")
    assert demo.environment is BrokerEnvironment.DEMO and demo.selectable and demo.can_trade
    assert live.environment is BrokerEnvironment.LIVE and not live.selectable and not live.can_trade
    with pytest.raises(BrokerEnvironmentError):
        await ad.select_account("222")
    assert not any(isinstance(m, M.ProtoOAAccountAuthReq) and m.ctidTraderAccountId == 222 for m in s.received)
    with pytest.raises(LiveTradingDisabledError):
        CTraderAdapter(BrokerEnvironment.LIVE, oauth=StubOAuth())
    await ad.close()


@pytest.mark.scenario(13)
def test_s13_demo_credentials_cannot_reach_a_live_route() -> None:
    with pytest.raises(LiveTradingDisabledError):
        CTraderAdapter(BrokerEnvironment.LIVE, oauth=StubOAuth())
    with pytest.raises(BrokerEnvironmentError):
        Transport(host="live.ctraderapi.com")
    with pytest.raises(Exception):
        assert_execution_route(Mode.BROKER_DEMO, BrokerEnvironment.LIVE)
    with pytest.raises(Exception):
        assert_execution_route(Mode.PAPER, BrokerEnvironment.DEMO)  # simulator-only modes never reach a broker


async def test_order_lifecycle_units_and_protection(server) -> None:
    s, port = server
    events = []

    async def h(ev):
        events.append(ev)

    ad = await _adapter(port)
    ad.set_event_handler(h)
    acct = await ad.select_account("111")
    assert acct.currency == "USD"
    caps = await acct.capabilities()
    assert caps.trading_permitted and caps.protection.relative_protection_only_on_market
    specs = await acct.resolve_instruments(["EURUSD"])
    spec = specs["EURUSD"]
    assert spec.min_quantity == Decimal(1000) and spec.quantity_step == Decimal(1000)
    assert spec.contract_size == Decimal(100000) and spec.pip_size == Decimal("0.0001")
    assert spec.commission.rate == Decimal(35) and spec.commission.minimum.amount == Decimal("0.01")
    await acct.subscribe_quotes([spec.broker_instrument_id])
    for _ in range(50):
        if acct.last_quote("1"):
            break
        await asyncio.sleep(0.02)
    q = acct.last_quote("1")
    assert q.bid == Decimal("1.08000") and q.ask == Decimal("1.08010")
    req = OrderRequest(client_order_id="U2-0123456789ab-1-abcdef", session_id="s", account_id="111", instrument_id="1",
                       canonical_symbol="EURUSD", intent=OrderIntent.OPEN, direction=Direction.LONG,
                       order_type=OrderType.MARKET, quantity=Decimal(1000), created_at=datetime.now(timezone.utc),
                       label="ultronv2:s", protection=ProtectionSpec(stop_loss_distance=Decimal("0.001003")))
    r = await acct.place_order(req)
    sent = next(m for m in s.received if isinstance(m, M.ProtoOANewOrderReq))
    assert sent.volume == 100_000 and sent.relativeStopLoss == 101  # rounded UP to the tick: 0.00101
    assert not sent.HasField("stopLoss")  # absolute SL is never sent on MARKET
    assert r.outcome is OrderOutcome.FILLED and r.protection_confirmed and r.position_id
    fill = next(e for e in events if getattr(e, "deal", None) is not None)
    assert fill.deal.commission.amount == Decimal("0.04")  # normalised to a positive charge
    (pos,) = await acct.open_positions()
    bad = await acct.close_position(pos.position_id, pos.quantity, expected_position_quantity=Decimal(5000), local_ref="x")
    assert bad.outcome is OrderOutcome.REJECTED and not bad.sent_to_broker
    c = await acct.close_position(pos.position_id, pos.quantity, expected_position_quantity=pos.quantity, local_ref="x")
    assert c.outcome is OrderOutcome.FILLED
    closing = [e for e in events if getattr(e, "deal", None) is not None and e.deal.is_closing][-1]
    assert closing.deal.broker_reported_pnl.amount == Decimal("1.50") and closing.deal.direction is Direction.LONG
    snap = await acct.reconcile(datetime.now(timezone.utc) - timedelta(days=1))
    assert snap.complete and not snap.positions
    assert any(o.client_order_id == "U2-0123456789ab-1-abcdef" for o in snap.orders_since)
    await ad.close()


# ------------------------------------------------------------------ oauth
class TokenEndpoint:
    def __init__(self) -> None:
        self.calls = 0
        self.fail_with: str | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.fail_with:
            return httpx.Response(200, json={"errorCode": self.fail_with, "description": "x"})
        return httpx.Response(200, json={"accessToken": f"acc-{self.calls}", "refreshToken": f"ref-{self.calls}",
                                         "expiresIn": 2628000, "tokenType": "bearer"})


@pytest.fixture
def oauth_env(tmp_path):
    engine = make_store_engine(f"sqlite+pysqlite:///{(tmp_path / 't.db').as_posix()}")
    box = SecretBox(Fernet.generate_key())
    vault = CredentialVault(engine, box)
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    for n, v in (("client_id", "cid"), ("client_secret", "csec"), ("redirect_uri", "http://127.0.0.1:8000/api/oauth/ctrader/callback")):
        vault.put(Provider.CTRADER, BrokerEnvironment.DEMO, n, v, now)
    tokens = TokenStore(engine, box)
    ep = TokenEndpoint()
    clock = {"now": now}
    oauth = CTraderOAuth(vault=vault, tokens=tokens, clock=lambda: clock["now"], transport=httpx.MockTransport(ep))
    return oauth, tokens, ep, clock


async def test_oauth_exchange_state_and_single_flight_rotation(oauth_env) -> None:
    oauth, tokens, ep, clock = oauth_env
    start = await oauth.start(BrokerEnvironment.DEMO)
    assert "scope=trading" in start["authorization_url"] and "csec" not in start["authorization_url"]
    state = start["authorization_url"].split("state=")[1]
    with pytest.raises(Exception):
        await oauth.complete("code", "forged-state")
    rec = await oauth.complete("code", state)
    assert rec.access_token.reveal() == "acc-1" and rec.rotation_state == RotationState.OK
    clock["now"] += timedelta(days=29)  # within the refresh horizon
    results = await asyncio.gather(*(oauth.access_token() for _ in range(5)))
    assert ep.calls == 2  # exactly one refresh for five concurrent callers
    assert {r.reveal() for r in results} == {"acc-2"}
    assert tokens.get(CONNECTION_ID).version == rec.version + 1


async def test_crash_mid_rotation_then_invalid_grant_requires_reconnect(oauth_env) -> None:
    oauth, tokens, ep, clock = oauth_env
    st = (await oauth.start(BrokerEnvironment.DEMO))["authorization_url"].split("state=")[1]
    rec = await oauth.complete("code", st)
    assert tokens.mark_refreshing(rec, clock["now"])  # crash after marking, before the endpoint call
    assert tokens.get(CONNECTION_ID).rotation_state == RotationState.REFRESHING
    tok = await oauth.access_token()  # restart: retried once with the stored refresh token
    assert tok.reveal() == "acc-2"
    clock["now"] += timedelta(days=29)
    ep.fail_with = "INVALID_GRANT"
    with pytest.raises(ReauthorisationRequiredError):
        await oauth.access_token()
    assert tokens.get(CONNECTION_ID).rotation_state == RotationState.REAUTH_REQUIRED
    assert TokenStore.status_for(tokens._engine, CONNECTION_ID)[0] == "REAUTH_REQUIRED"  # noqa: SLF001


def test_codec_scaling_and_payload_table() -> None:
    assert codec.units_from_volume(100_000) == Decimal(1000)
    assert codec.volume_from_units(Decimal("10.00")) == 1000
    with pytest.raises(ValueError):
        codec.volume_from_units(Decimal("0.001"))
    assert codec.price_from_int(53423782, 5) == Decimal("534.23782")
    assert codec.money_from_raw(10053099944, 8, "USD").amount == Decimal("100.53099944")
    with pytest.raises(ValueError):
        codec.money_from_raw(1, None, "USD")
    assert MESSAGE_BY_TYPE[payload_type(M.ProtoOANewOrderReq())] is M.ProtoOANewOrderReq
    assert payload_type(C.ProtoHeartbeatEvent()) in MESSAGE_BY_TYPE
