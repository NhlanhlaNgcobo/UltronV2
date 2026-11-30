"""Exact JSON codec for the frozen contract types (WP-F).

Encodes dataclasses, pydantic models, enums, ``Decimal`` (as strings - never
floats), ``Money``, aware datetimes (ISO-8601 UTC), dates, times,
timedeltas (seconds as a decimal string), tuples, frozensets and mappings.
Decoding is driven by the target type's annotations, so a stored record
round-trips to the identical frozen object.
"""

from __future__ import annotations

import dataclasses
import json
import types
import typing
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

from backend.core.money import Money

__all__ = ["encode", "decode", "dumps", "loads"]


def encode(obj: Any) -> Any:
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        raise TypeError("floats are never persisted")
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, Money):
        return {"amount": str(obj.amount), "currency": obj.currency}
    if isinstance(obj, datetime):
        if obj.tzinfo is None:
            raise ValueError("naive datetime cannot be persisted")
        return obj.astimezone(timezone.utc).isoformat()
    if isinstance(obj, date):
        return obj.isoformat()
    if isinstance(obj, time):
        return obj.isoformat()
    if isinstance(obj, timedelta):
        return str(Decimal(obj.days * 86400 + obj.seconds) + Decimal(obj.microseconds) / Decimal(1_000_000))
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json")
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: encode(getattr(obj, f.name)) for f in dataclasses.fields(obj)}
    if isinstance(obj, Mapping):
        return {str(encode(k)): encode(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [encode(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted((encode(v) for v in obj), key=lambda x: json.dumps(x, sort_keys=True))
    raise TypeError(f"cannot encode {type(obj).__name__}")


@lru_cache(maxsize=None)
def _hints(cls: type) -> dict[str, Any]:
    module = __import__(cls.__module__, fromlist=["_"])
    return typing.get_type_hints(cls, globalns=vars(module), include_extras=False)


def decode(tp: Any, data: Any) -> Any:  # noqa: C901 - a type switch
    if tp is Any:
        return data
    origin = get_origin(tp)
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(tp) if a is not type(None)]
        if data is None:
            return None
        last_exc: Exception | None = None
        for a in args:
            try:
                return decode(a, data)
            except Exception as exc:  # try the next member
                last_exc = exc
        raise ValueError(f"no union member of {tp} accepts {data!r}") from last_exc
    if data is None:
        return None
    if origin is typing.Annotated:
        return decode(get_args(tp)[0], data)
    if origin in (tuple,):
        args = get_args(tp)
        if len(args) == 2 and args[1] is Ellipsis:
            return tuple(decode(args[0], v) for v in data)
        return tuple(decode(a, v) for a, v in zip(args, data))
    if origin in (list,):
        (a,) = get_args(tp) or (Any,)
        return [decode(a, v) for v in data]
    if origin in (frozenset, set):
        (a,) = get_args(tp) or (Any,)
        return (frozenset if origin is frozenset else set)(decode(a, v) for v in data)
    if origin in (dict, Mapping, typing.Mapping) or (origin is not None and isinstance(origin, type)
                                                    and issubclass(origin, Mapping)):
        kt, vt = get_args(tp) or (Any, Any)
        return {decode(kt, k): decode(vt, v) for k, v in data.items()}
    if isinstance(tp, str):
        raise TypeError(f"unresolved forward reference {tp!r}")
    if tp in (str, bool):
        return data
    if tp is int:
        return int(data)
    if tp is Decimal:
        return Decimal(str(data))
    if tp is datetime:
        dt = datetime.fromisoformat(data)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    if tp is date:
        return date.fromisoformat(data)
    if tp is time:
        return time.fromisoformat(data)
    if tp is timedelta:
        return timedelta(microseconds=int(Decimal(str(data)) * 1_000_000))
    if tp is Money:
        return Money(Decimal(data["amount"]), data["currency"])
    if isinstance(tp, type) and issubclass(tp, Enum):
        return tp(data)
    if isinstance(tp, type) and issubclass(tp, BaseModel):
        return tp.model_validate(data)
    if dataclasses.is_dataclass(tp):
        hints = _hints(tp)
        kwargs = {}
        for f in dataclasses.fields(tp):
            if f.name in data:
                kwargs[f.name] = decode(hints[f.name], data[f.name])
        return tp(**kwargs)
    return data


def dumps(obj: Any) -> str:
    return json.dumps(encode(obj), sort_keys=True, separators=(",", ":"))


def loads(tp: Any, text: str) -> Any:
    return decode(tp, json.loads(text))
