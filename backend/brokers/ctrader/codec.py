"""Wire codec: 4-byte big-endian length framing around ``ProtoMessage`` and
Decimal scaling helpers (research sections 3.3, 6).

* volume: int64 in 0.01 units -> ``units = raw / 100`` (must be exact)
* integer prices (spot bid/ask, relative SL/TP): ``raw / 100000`` quantised
* money: ``Decimal(raw).scaleb(-moneyDigits)`` with the SAME message's digits
* doubles enter only via ``decimal_from_wire_double``
"""

from __future__ import annotations

import struct
from decimal import ROUND_UP, Decimal

from backend.brokers.ctrader.config import MAX_FRAME
from backend.brokers.ctrader.proto import OpenApiCommonMessages_pb2 as common
from backend.core.money import Money, quantize_to_digits

__all__ = ["frame", "FrameReader", "wrap", "unwrap_payload", "units_from_volume", "volume_from_units",
           "price_from_int", "relative_from_distance", "money_from_raw"]

_PRICE_SCALE = Decimal(100000)


def wrap(payload_type: int, message, client_msg_id: str | None = None) -> bytes:
    pm = common.ProtoMessage(payloadType=payload_type, payload=message.SerializeToString())
    if client_msg_id is not None:
        pm.clientMsgId = client_msg_id
    return pm.SerializeToString()


def frame(data: bytes) -> bytes:
    if len(data) > MAX_FRAME:
        raise ValueError("frame too large")
    return struct.pack(">I", len(data)) + data


class FrameReader:
    """Incremental decoder for the length-prefixed stream."""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[common.ProtoMessage]:
        self._buf.extend(data)
        out = []
        while len(self._buf) >= 4:
            (n,) = struct.unpack(">I", self._buf[:4])
            if n > MAX_FRAME:
                raise ValueError("inbound frame too large")
            if len(self._buf) < 4 + n:
                break
            body = bytes(self._buf[4:4 + n])
            del self._buf[:4 + n]
            pm = common.ProtoMessage()
            pm.ParseFromString(body)
            out.append(pm)
        return out


def unwrap_payload(pm: common.ProtoMessage, message_cls):
    m = message_cls()
    m.ParseFromString(pm.payload)
    return m


def units_from_volume(raw: int) -> Decimal:
    return Decimal(raw) / 100


def volume_from_units(units: Decimal) -> int:
    v = units * 100
    if v != v.to_integral_value():
        raise ValueError(f"{units} is not representable in 0.01-unit volume")
    return int(v)


def price_from_int(raw: int, digits: int) -> Decimal:
    return quantize_to_digits(Decimal(raw) / _PRICE_SCALE, digits)


def relative_from_distance(distance: Decimal, digits: int) -> int:
    """Absolute price distance -> relative int (1/100000), rounded UP to the
    tick so a stop is never shrunk."""
    tick = Decimal(1).scaleb(-digits)
    d = (distance / tick).to_integral_value(rounding=ROUND_UP) * tick
    return int((d * _PRICE_SCALE).to_integral_value(rounding=ROUND_UP))


def money_from_raw(raw: int, money_digits: int | None, currency: str) -> Money:
    if money_digits is None:
        raise ValueError("moneyDigits missing: refusing to guess the scale")
    return Money(Decimal(raw).scaleb(-money_digits), currency)
