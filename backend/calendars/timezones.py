"""Broker timezone ids -> IANA names (spec section 8: timezone-aware
calendars; cTrader ``scheduleTimeZone`` format is UNVERIFIED).

Unmappable ids return ``None``; the instrument is then blocked
(``SCHEDULE_UNMAPPABLE``) instead of guessing an offset.
"""

from __future__ import annotations

from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["to_iana", "WINDOWS_TO_IANA"]

#: Subset of the CLDR windowsZones mapping (territory 001) relevant to FX venues.
WINDOWS_TO_IANA: dict[str, str] = {
    "UTC": "UTC",
    "Coordinated Universal Time": "UTC",
    "GMT Standard Time": "Europe/London",
    "Greenwich Standard Time": "Atlantic/Reykjavik",
    "W. Europe Standard Time": "Europe/Berlin",
    "Central Europe Standard Time": "Europe/Budapest",
    "Romance Standard Time": "Europe/Paris",
    "E. Europe Standard Time": "Europe/Chisinau",
    "FLE Standard Time": "Europe/Kiev",
    "GTB Standard Time": "Europe/Bucharest",
    "South Africa Standard Time": "Africa/Johannesburg",
    "Eastern Standard Time": "America/New_York",
    "Central Standard Time": "America/Chicago",
    "Pacific Standard Time": "America/Los_Angeles",
    "Tokyo Standard Time": "Asia/Tokyo",
    "Singapore Standard Time": "Asia/Singapore",
    "China Standard Time": "Asia/Shanghai",
    "AUS Eastern Standard Time": "Australia/Sydney",
    "Arabian Standard Time": "Asia/Dubai",
    "Israel Standard Time": "Asia/Jerusalem",
    "Cyprus Standard Time": "Asia/Nicosia",
}


def to_iana(tz_id: str | None) -> str | None:
    if not tz_id:
        return None
    candidate = WINDOWS_TO_IANA.get(tz_id.strip(), tz_id.strip())
    try:
        ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return candidate
