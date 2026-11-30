"""cTrader Open API constants (docs/research/ctrader-open-api.md).

Only the DEMO host is connectable. The live host string is deliberately absent
from every connectable code path (ARCHITECTURE section 20); a LIVE request
raises before any socket is opened.
"""

from __future__ import annotations

from backend.core.enums import BrokerEnvironment
from backend.core.errors import LiveTradingDisabledError
from backend.core.safety import assert_environment_permitted

__all__ = ["DEMO_HOST", "PROTOBUF_PORT", "AUTH_URL", "TOKEN_URL", "host_for", "HEARTBEAT_SECONDS",
           "LIVENESS_SECONDS", "MAX_FRAME", "REQUEST_TIMEOUT_SECONDS"]

DEMO_HOST = "demo.ctraderapi.com"
PROTOBUF_PORT = 5035
AUTH_URL = "https://id.ctrader.com/my/settings/openapi/grantingaccess/"
TOKEN_URL = "https://openapi.ctrader.com/apps/token"
HEARTBEAT_SECONDS = 10  # send when idle this long (research 3.5)
LIVENESS_SECONDS = 30  # no inbound traffic for this long -> reconnect (UNVERIFIED server interval)
MAX_FRAME = 15_000_000
REQUEST_TIMEOUT_SECONDS = 10


def host_for(environment: BrokerEnvironment) -> str:
    if environment is BrokerEnvironment.LIVE:
        raise LiveTradingDisabledError("cTrader live is disabled in this build")
    assert_environment_permitted(environment)
    if environment is not BrokerEnvironment.DEMO:
        raise ValueError(f"no cTrader host for {environment}")
    return DEMO_HOST
