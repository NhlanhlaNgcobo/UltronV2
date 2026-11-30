"""Redaction for logs, audit details and error reports (v1.3 section 8)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from backend.core.ports import REDACTED

__all__ = ["redact_mapping", "redact_text", "SENSITIVE_KEYS"]

SENSITIVE_KEYS = (
    "secret", "token", "password", "api_key", "apikey", "access", "refresh", "authorization", "code",
    "client_secret", "private_key", "signature", "seed", "mnemonic",
)
_QUERY_SECRET = re.compile(r"(?i)((?:access_token|refresh_token|client_secret|code|signature|apikey|api_key)=)[^&\s]+")
_BEARER = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*")


def _sensitive(key: str) -> bool:
    k = key.lower()
    return any(s in k for s in SENSITIVE_KEYS)


def redact_text(text: str) -> str:
    return _BEARER.sub(r"\1" + REDACTED, _QUERY_SECRET.sub(r"\1" + REDACTED, text))


def redact_mapping(data: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in data.items():
        if _sensitive(str(k)):
            out[k] = REDACTED
        elif isinstance(v, Mapping):
            out[k] = redact_mapping(v)
        elif isinstance(v, str):
            out[k] = redact_text(v)
        else:
            out[k] = v
    return out
