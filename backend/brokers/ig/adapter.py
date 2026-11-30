"""IG adapter stub. Reports unavailable; never fakes a connection."""

from __future__ import annotations

from backend.brokers._unavailable import UnavailableAdapter
from backend.core.enums import Provider

__all__ = ["IgAdapter"]


class IgAdapter(UnavailableAdapter):
    """Documented interface only. See package docstring for the integration notes."""

    provider = Provider.IG
    _reason = (
        "IG adapter is a documented extension point only in this build; "
        "API access requires a live IG account and jurisdiction eligibility is unconfirmed"
    )
