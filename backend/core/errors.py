"""Exception hierarchy shared by every UltronV2 package."""

from __future__ import annotations

__all__ = [
    "UltronError",
    "FloatNotAllowedError",
    "CurrencyMismatchError",
    "LiveTradingDisabledError",
    "ConfigurationError",
    "CapabilityUnavailableError",
    "BrokerUnavailableError",
    "BrokerEnvironmentError",
    "ReconciliationRequiredError",
    "ConversionUnavailableError",
    "InvalidStateTransitionError",
    "ReauthorisationRequiredError",
    "LeaseLostError",
    "EvidenceGateError",
]


class UltronError(Exception):
    """Base class for all domain errors."""


class FloatNotAllowedError(UltronError, TypeError):
    """A binary float was supplied where an exact Decimal amount is required."""


class CurrencyMismatchError(UltronError, ValueError):
    """Arithmetic or comparison attempted between different currencies."""


class LiveTradingDisabledError(UltronError):
    """Raised whenever any code path would enable or reach Live trading.

    Live is hard-disabled in this build (spec section 20 step 13 is out of scope).
    """


class ConfigurationError(UltronError, ValueError):
    """Invalid or incomplete session/application configuration."""


class CapabilityUnavailableError(UltronError):
    """A broker capability required by a strategy/operation is not available."""


class BrokerUnavailableError(UltronError):
    """The adapter is a documented interface only, or is not connected/eligible."""


class BrokerEnvironmentError(UltronError):
    """Demo/live (or paper) environments would be mixed, or a live host would be used."""


class ReconciliationRequiredError(UltronError):
    """Order outcome or position ownership is unknown; entries are blocked until reconciled."""


class ConversionUnavailableError(UltronError):
    """No trustworthy rate exists to convert between two currencies."""


class InvalidStateTransitionError(UltronError):
    """A session state transition not present in the allowed transition table."""


class ReauthorisationRequiredError(UltronError):
    """Broker credentials are lost/invalid and the user must re-consent (OAuth)."""


class LeaseLostError(UltronError):
    """The caller does not (or no longer) hold the current, unexpired
    execution lease / fencing token (v1.3 section 5)."""


class EvidenceGateError(UltronError):
    """An operational entry was attempted without an approved, in-scope
    validation record (v1.3 section 3)."""
