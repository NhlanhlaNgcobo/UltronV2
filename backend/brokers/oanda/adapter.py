"""OANDA v20 adapter stub. Reports unavailable; never fakes a connection."""

from __future__ import annotations

from backend.brokers._unavailable import UnavailableAdapter
from backend.core.enums import Provider

__all__ = ["OandaAdapter"]


class OandaAdapter(UnavailableAdapter):
    """Documented interface only. See package docstring for the integration notes."""

    provider = Provider.OANDA
    _reason = (
        "OANDA v20 adapter is a documented extension point only in this build; "
        "division eligibility has not been confirmed"
    )
