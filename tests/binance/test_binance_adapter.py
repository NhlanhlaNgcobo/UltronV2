"""Binance Spot Testnet adapter against a mocked exchange (httpx.MockTransport).
These are MOCKED tests, reported separately from observed testnet checks."""

from __future__ import annotations

import hashlib
import hmac
from decimal import Decimal
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from backend.brokers.base import OrderRequest, ProtectionAmendment
from backend.brokers.binance.adapter import BinanceSpotAdapter
from backend.core.enums import (
    BrokerEnvironment,
    Direction,
    ExecutionEventKind,
    OrderIntent,
    OrderOutcome,
    OrderType,
)
from backend.core.errors import BrokerEnvironmentError, LiveTradingDisabledError
from backend.security.secrets import Secret

KEY, SECRET = "k" * 64, "s" * 64


class FakeExchange:
    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.next_id = 100
        self.timeout_next_order = False
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = urlsplit(str(request.url))
        q = dict(parse_qsl(url.query))
        if "signature" in q:
            payload = url.query.rsplit("&signature=", 1)[0]
            good = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
            assert q["signature"] == good and request.headers["X-MBX-APIKEY"] == KEY
        path = url.path
        if path == "/api/v3/time":
            return httpx.Response(200, json={"serverTime": 1_764_000_000_000})
        if path == "/api/v3/exchangeInfo":
            return httpx.Response(200, json={"symbols": [{
                "symbol": "BTCUSDT", "status": "TRADING", "baseAsset": "BTC", "quoteAsset": "USDT",
                "isSpotTradingAllowed": True, "filters": [
                    {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                    {"filterType": "LOT_SIZE", "minQty": "0.00001000", "maxQty": "9000", "stepSize": "0.00001000"},
                    {"filterType": "NOTIONAL", "minNotional": "5.00000000"}]}]})
        if path == "/api/v3/account":
            return httpx.Response(200, json={"canTrade": True, "commissionRates": {"taker": "0.00100000"},
                                             "balances": [{"asset": "USDT", "free": "1000", "locked": "0"}]})
        if path == "/api/v3/ticker/bookTicker":
            return httpx.Response(200, json=[{"symbol": "BTCUSDT", "bidPrice": "65000.00", "bidQty": "1",
                                              "askPrice": "65001.00", "askQty": "1"}])
        if path == "/api/v3/order" and request.method == "POST":
            coid = q["newClientOrderId"]
            self.next_id += 1
            o = {"symbol": q["symbol"], "orderId": self.next_id, "clientOrderId": coid, "side": q["side"],
                 "origQty": q["quantity"], "transactTime": 1_764_000_000_000, "time": 1_764_000_000_000}
            if q["type"] == "MARKET":
                price = "65001.00" if q["side"] == "BUY" else "65000.00"
                o.update(status="FILLED", executedQty=q["quantity"],
                         fills=[{"price": price, "qty": q["quantity"], "commission": "0.06",
                                 "commissionAsset": "USDT", "tradeId": self.next_id}])
            else:
                o.update(status="NEW", executedQty="0", fills=[])
            self.orders[coid] = o
            if self.timeout_next_order:
                self.timeout_next_order = False
                return httpx.Response(503, json={"code": -1007, "msg": "Timeout waiting for response"})
            return httpx.Response(200, json=o)
        if path == "/api/v3/order" and request.method == "GET":
            o = self.orders.get(q.get("origClientOrderId", ""))
            if o is None:
                return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})
            return httpx.Response(200, json={k: v for k, v in o.items() if k != "fills"} |
                                  {"cummulativeQuoteQty": str(Decimal(o["executedQty"]) * Decimal("65001"))})
        if path == "/api/v3/order" and request.method == "DELETE":
            o = self.orders.get(q.get("origClientOrderId", ""))
            if o is None:
                return httpx.Response(400, json={"code": -2013, "msg": "Order does not exist."})
            o["status"] = "CANCELED"
            return httpx.Response(200, json=o)
        if path == "/api/v3/myTrades":
            o = next(x for x in self.orders.values() if x["orderId"] == int(q["orderId"]))
            return httpx.Response(200, json=[{"id": o["orderId"], "price": "65001.00", "qty": o["executedQty"],
                                              "commission": "0.06", "commissionAsset": "USDT"}])
        if path == "/api/v3/openOrders":
            return httpx.Response(200, json=[])
        return httpx.Response(404, json={"code": -1, "msg": path})


def _adapter(fx: FakeExchange) -> BinanceSpotAdapter:
    return BinanceSpotAdapter(BrokerEnvironment.DEMO, Secret(KEY), Secret(SECRET), transport=httpx.MockTransport(fx))


def _req(acct, coid: str = "U2-0123456789ab-1-abcdef") -> OrderRequest:
    from datetime import datetime, timezone
    return OrderRequest(client_order_id=coid, session_id="s", account_id=acct.account.account_id,
                        instrument_id="BTCUSDT", canonical_symbol="BTCUSDT", intent=OrderIntent.OPEN,
                        direction=Direction.LONG, order_type=OrderType.MARKET, quantity=Decimal("0.0010"),
                        created_at=datetime.now(timezone.utc), label="ultronv2:s")


def test_live_and_foreign_hosts_are_refused() -> None:
    with pytest.raises(LiveTradingDisabledError):
        BinanceSpotAdapter(BrokerEnvironment.LIVE, Secret(KEY), Secret(SECRET))
    with pytest.raises(BrokerEnvironmentError):
        BinanceSpotAdapter(BrokerEnvironment.DEMO, Secret(KEY), Secret(SECRET), base_url="https://api.binance.com")


async def test_buy_protect_and_close_flow() -> None:
    fx = FakeExchange()
    ad = _adapter(fx)
    events = []

    async def h(ev):
        events.append(ev)

    ad.set_event_handler(h)
    await ad.connect()
    (ref,) = await ad.discover_accounts()
    assert ref.can_trade and ref.environment is BrokerEnvironment.DEMO
    acct = await ad.select_account("spot")
    specs = await acct.resolve_instruments(["BTCUSDT"])
    assert specs["BTCUSDT"].quantity_step == Decimal("0.00001") and specs["BTCUSDT"].margin is None
    await acct.subscribe_quotes(["BTCUSDT"])
    assert acct.last_quote("BTCUSDT").ask == Decimal("65001.00")
    short = _req(acct)
    from dataclasses import replace
    r_short = await acct.place_order(replace(short, direction=Direction.SHORT))
    assert r_short.outcome is OrderOutcome.REJECTED and not r_short.sent_to_broker
    r = await acct.place_order(_req(acct))
    assert r.outcome is OrderOutcome.FILLED and r.position_id
    fills = [e for e in events if getattr(e, "kind", None) is ExecutionEventKind.ORDER_FILLED]
    assert fills and fills[0].deal.commission.amount == Decimal("0.06")
    prot = await acct.amend_protection(r.position_id, ProtectionAmendment(stop_loss=Decimal("64000.004")))
    assert prot.outcome is OrderOutcome.ACCEPTED and prot.stop_loss == Decimal("64000.00")
    (pos,) = await acct.open_positions()
    c = await acct.close_position(pos.position_id, pos.quantity, expected_position_quantity=pos.quantity, local_ref="x")
    assert c.outcome is OrderOutcome.FILLED
    assert not await acct.open_positions()
    assert any(getattr(e, "kind", None) is ExecutionEventKind.POSITION_CLOSED for e in events)
    assert fx.orders[f"{r.position_id}-SL"]["status"] == "CANCELED"  # stop released before selling
    await ad.close()


async def test_timeout_is_unknown_and_reconcile_finds_the_order() -> None:
    fx = FakeExchange()
    ad = _adapter(fx)
    await ad.connect()
    acct = await ad.select_account("spot")
    await acct.resolve_instruments(["BTCUSDT"])
    fx.timeout_next_order = True
    r = await acct.place_order(_req(acct, "U2-0123456789ab-2-zzzzzz"))
    assert r.outcome is OrderOutcome.UNKNOWN  # -1007: never treated as a rejection
    posts_before = sum(1 for q in fx.requests if q.method == "POST")
    snap = await acct.reconcile(None)
    assert snap.complete and any(o.client_order_id == "U2-0123456789ab-2-zzzzzz" for o in snap.orders_since)
    assert len(snap.positions) == 1
    assert sum(1 for q in fx.requests if q.method == "POST") == posts_before  # no duplicate entry
    await ad.close()


async def test_secrets_never_appear_in_errors() -> None:
    fx = FakeExchange()
    ad = _adapter(fx)
    acct = await ad.select_account("spot")
    with pytest.raises(Exception) as ei:
        await acct.rest.request("GET", "/api/v3/nope", signed=True)
    assert KEY not in str(ei.value) and SECRET not in str(ei.value)
    await ad.close()
