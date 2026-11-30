"""Core primitives shared by every package: Decimal money, enums, clock,
state machine contract, safety switches, ids and cross-cutting ports.

This package is a frozen contract. Other packages may only *add* modules
elsewhere; changes here must be requested from the architect.
"""

from backend.core.clock import Clock, ManualClock, SystemClock, ensure_utc
from backend.core.enums import (
    AccountPositionMode,
    BrokerEnvironment,
    Direction,
    MarketType,
    Mode,
    Ownership,
    PositionStatus,
    Provider,
    SessionState,
    TradingStyle,
)
from backend.core.money import Money, to_decimal

__all__ = [
    "Clock",
    "ManualClock",
    "SystemClock",
    "ensure_utc",
    "AccountPositionMode",
    "BrokerEnvironment",
    "Direction",
    "MarketType",
    "Mode",
    "Ownership",
    "PositionStatus",
    "Provider",
    "SessionState",
    "TradingStyle",
    "Money",
    "to_decimal",
]
