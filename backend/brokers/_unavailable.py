"""Shared base for documented-interface-only adapters.

These adapters exist so the provider-neutral layer and capability-driven
provider selection can be designed against them (spec section 5 "Alternative
adapters"), but they are **not implemented** in this build. They never open a
connection and never report success: ``availability()`` says unavailable and
every operation raises :class:`BrokerUnavailableError`. Because
``select_account`` always raises, no :class:`BrokerAccountSession` is ever
handed out for them.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import NoReturn

from backend.brokers.base import (
    AdapterAvailability,
    BrokerAccountRef,
    BrokerAccountSession,
    BrokerAdapter,
    BrokerEventHandler,
)
from backend.core.enums import BrokerEnvironment, Provider
from backend.core.errors import BrokerUnavailableError

__all__ = ["UnavailableAdapter"]


class UnavailableAdapter(BrokerAdapter):
    """Adapter that is deliberately unavailable. Subclasses set ``provider`` and
    ``_reason``."""

    provider: Provider
    _reason: str = "not implemented in this build"

    def __init__(self, environment: BrokerEnvironment = BrokerEnvironment.DEMO) -> None:
        self.environment = environment

    def availability(self) -> AdapterAvailability:
        return AdapterAvailability(
            provider=self.provider, available=False, reason=self._reason, eligibility_confirmed=False
        )

    def _fail(self) -> NoReturn:
        raise BrokerUnavailableError(f"{self.provider} adapter unavailable: {self._reason}")

    async def connect(self) -> None:
        self._fail()

    async def close(self) -> None:
        return None  # nothing was ever opened

    def set_event_handler(self, handler: BrokerEventHandler | None) -> None:
        self._fail()

    async def discover_accounts(self) -> Sequence[BrokerAccountRef]:
        self._fail()

    async def select_account(self, account_id: str) -> BrokerAccountSession:
        self._fail()
