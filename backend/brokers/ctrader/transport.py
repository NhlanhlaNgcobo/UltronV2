"""TLS TCP transport for the cTrader Protobuf API (research 3.2-3.5, 8).

* One connection per environment; a single writer task serialises sends.
* ``request`` correlates by ``clientMsgId`` with a deadline; on timeout the
  caller gets ``TimeoutError`` (order outcomes then become UNKNOWN - never
  resent).
* Heartbeat (payloadType from ``ProtoHeartbeatEvent``) when idle 10 s;
  liveness: no inbound traffic for 30 s -> the connection is dropped and the
  owner reconnects.
* Rate limits: two token buckets per connection (~40/s and ~4/s historical).
* The payload-type -> message-class table is derived from the generated
  modules (each message's ``payloadType`` default), never hand-copied.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable

from backend.brokers.ctrader.codec import FrameReader, frame, unwrap_payload, wrap
from backend.brokers.ctrader.config import DEMO_HOST, HEARTBEAT_SECONDS, LIVENESS_SECONDS, PROTOBUF_PORT, REQUEST_TIMEOUT_SECONDS
from backend.brokers.ctrader.proto import OpenApiCommonMessages_pb2 as common
from backend.brokers.ctrader.proto import OpenApiMessages_pb2 as msgs
from backend.core.errors import BrokerEnvironmentError

__all__ = ["Transport", "MESSAGE_BY_TYPE", "payload_type", "CTraderError"]


def _build_table() -> dict[int, type]:
    out: dict[int, type] = {}
    for mod in (msgs, common):
        for name in dir(mod):
            cls = getattr(mod, name)
            desc = getattr(cls, "DESCRIPTOR", None)
            if desc is None or not hasattr(desc, "fields_by_name") or "payloadType" not in desc.fields_by_name:
                continue
            if name == "ProtoMessage":
                continue
            default = desc.fields_by_name["payloadType"].default_value
            if default:
                out[int(default)] = cls
    return out


MESSAGE_BY_TYPE: dict[int, type] = _build_table()


def payload_type(message) -> int:
    return int(message.DESCRIPTOR.fields_by_name["payloadType"].default_value)


HEARTBEAT_TYPE = payload_type(common.ProtoHeartbeatEvent())
ERROR_TYPES = {payload_type(common.ProtoErrorRes()), payload_type(msgs.ProtoOAErrorRes())}
ORDER_ERROR_TYPE = payload_type(msgs.ProtoOAOrderErrorEvent())
EXECUTION_TYPE = payload_type(msgs.ProtoOAExecutionEvent())
_HISTORICAL = {payload_type(c()) for c in (msgs.ProtoOADealListReq, msgs.ProtoOAOrderListReq, msgs.ProtoOAGetTrendbarsReq,
                                            msgs.ProtoOAGetTickDataReq, msgs.ProtoOADealListByPositionIdReq,
                                            msgs.ProtoOAOrderListByPositionIdReq, msgs.ProtoOACashFlowHistoryListReq,
                                            msgs.ProtoOADealOffsetListReq, msgs.ProtoOAOrderDetailsReq)}


class CTraderError(Exception):
    def __init__(self, code: str, description: str = "", retry_after: int | None = None,
                 maintenance_end: float | None = None) -> None:
        super().__init__(f"{code}: {description}")
        self.code, self.description, self.retry_after, self.maintenance_end = code, description, retry_after, maintenance_end


class _Bucket:
    def __init__(self, rate: float) -> None:
        self.rate, self.tokens, self.t = rate, rate, time.monotonic()

    async def take(self) -> None:
        while True:
            now = time.monotonic()
            self.tokens = min(self.rate, self.tokens + (now - self.t) * self.rate)
            self.t = now
            if self.tokens >= 1:
                self.tokens -= 1
                return
            await asyncio.sleep((1 - self.tokens) / self.rate)


EventCallback = Callable[[int, object], Awaitable[None]]


class Transport:
    def __init__(self, *, host: str = DEMO_HOST, port: int = PROTOBUF_PORT, on_event: EventCallback | None = None,
                 ssl_context: ssl.SSLContext | None | bool = None, _allow_loopback_for_tests: bool = False) -> None:
        if host != DEMO_HOST and not (_allow_loopback_for_tests and host in ("127.0.0.1", "localhost")):
            raise BrokerEnvironmentError(f"host {host} is not the allowed cTrader DEMO host")
        self.host, self.port = host, port
        self._ssl = ssl.create_default_context() if ssl_context is None else (ssl_context or None)
        self._on_event = on_event
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._pending: dict[str, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self._last_sent = self._last_recv = time.monotonic()
        self._fast, self._hist = _Bucket(40), _Bucket(4)
        self.connected = asyncio.Event()
        self.closed_reason: str | None = None

    async def open(self) -> None:
        self._reader, self._writer = await asyncio.open_connection(
            self.host, self.port, ssl=self._ssl, server_hostname=self.host if self._ssl else None)
        self._last_sent = self._last_recv = time.monotonic()
        self.closed_reason = None
        self._tasks = [asyncio.create_task(self._read_loop()), asyncio.create_task(self._write_loop()),
                       asyncio.create_task(self._heartbeat_loop())]
        self.connected.set()

    async def close(self, reason: str = "closed") -> None:
        self.connected.clear()
        self.closed_reason = reason
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        self._tasks = []
        if self._writer is not None:
            with contextlib.suppress(Exception):
                self._writer.close()
                await self._writer.wait_closed()
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError(f"connection closed: {reason}"))
        self._pending.clear()

    async def send(self, message, client_msg_id: str | None = None) -> None:
        if not self.connected.is_set():
            raise ConnectionError("not connected")
        pt = payload_type(message)
        await (self._hist if pt in _HISTORICAL else self._fast).take()
        await self._queue.put(frame(wrap(pt, message, client_msg_id)))

    async def request(self, message, *, expect: tuple[type, ...], timeout: float = REQUEST_TIMEOUT_SECONDS):
        """Send and wait for the response carrying our clientMsgId."""
        cid = uuid.uuid4().hex
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[cid] = fut
        try:
            await self.send(message, cid)
            pt, msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(cid, None)
        if pt in ERROR_TYPES or pt == ORDER_ERROR_TYPE:
            me = getattr(msg, "maintenanceEndTimestamp", 0) or None
            raise CTraderError(getattr(msg, "errorCode", "ERROR"), getattr(msg, "description", ""),
                               getattr(msg, "retryAfter", None) or None, me)
        if expect and not isinstance(msg, expect):
            raise CTraderError("UNEXPECTED_RESPONSE", type(msg).__name__)
        return msg

    async def _write_loop(self) -> None:
        assert self._writer is not None
        while True:
            data = await self._queue.get()
            self._writer.write(data)
            await self._writer.drain()
            self._last_sent = time.monotonic()

    async def _read_loop(self) -> None:
        assert self._reader is not None
        fr = FrameReader()
        try:
            while True:
                chunk = await self._reader.read(65536)
                if not chunk:
                    raise ConnectionError("server closed the connection")
                self._last_recv = time.monotonic()
                for pm in fr.feed(chunk):
                    cls = MESSAGE_BY_TYPE.get(pm.payloadType)
                    if cls is None:
                        continue
                    msg = unwrap_payload(pm, cls)
                    cid = pm.clientMsgId if pm.HasField("clientMsgId") else None
                    fut = self._pending.get(cid) if cid else None
                    if fut is not None and not fut.done():
                        fut.set_result((pm.payloadType, msg))
                    if pm.payloadType != HEARTBEAT_TYPE and self._on_event is not None and (
                            fut is None or pm.payloadType == EXECUTION_TYPE):
                        await self._on_event(pm.payloadType, msg)
        except (ConnectionError, asyncio.IncompleteReadError, OSError) as exc:
            asyncio.create_task(self.close(f"read failed: {type(exc).__name__}"))

    async def _heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if now - self._last_recv > LIVENESS_SECONDS:
                asyncio.create_task(self.close("liveness timeout"))
                return
            if now - self._last_sent >= HEARTBEAT_SECONDS:
                await self._queue.put(frame(wrap(HEARTBEAT_TYPE, common.ProtoHeartbeatEvent())))
                self._last_sent = now
