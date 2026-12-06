"""Shared UI time-range normalization helpers."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from app.tz import local_to_utc, parse_utc

_LOCAL_TIME_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2})(?::([0-9]{2})(?:\.[0-9]+)?)?")

NORMALIZED_TIME_RANGE_HOURS: dict[str, int] = {
    "1h": 1,
    "6h": 6,
    "1d": 24,
    "2d": 48,
    "3d": 72,
    "7d": 168,
    "30d": 720,
    "90d": 2160,
}

LEGACY_TREND_RANGE_HOURS: dict[str, int] = {
    "day": 24,
    "week": 168,
    "month": 720,
}


def parse_time_range_hours(
    value: str | None,
    *,
    default: str = "1d",
    allow_legacy: bool = False,
) -> int | None:
    """Return a normalized range as hours, or None when unsupported."""
    normalized = (value or default).strip().lower()
    if normalized in NORMALIZED_TIME_RANGE_HOURS:
        return NORMALIZED_TIME_RANGE_HOURS[normalized]
    if allow_legacy and normalized in LEGACY_TREND_RANGE_HOURS:
        return LEGACY_TREND_RANGE_HOURS[normalized]
    return None


def parse_window_end(value: str | None, tz_name: str | None) -> datetime | None | bool:
    """End of a window in the past as an aware UTC datetime.

    ``value`` is wall-clock time in the configured zone, as the charts show it
    (``YYYY-MM-DDTHH:MM`` or with seconds). Returns None for no end or an end
    that is not in the past (the window ends now), and False when the value
    cannot be read.
    """
    value = (value or "").strip()
    if not value:
        return None
    local = parse_local_time(value)
    if local is None:
        return False
    end = parse_utc(local_to_utc(local.strftime("%Y-%m-%dT%H:%M:%S"), tz_name))
    return end if end < datetime.now(timezone.utc) else None


def parse_local_time(value: str | None) -> datetime | None:
    """Naive wall-clock time from exactly ``YYYY-MM-DDTHH:MM`` or ``YYYY-MM-DDTHH:MM:SS[.fff]``, else None.

    Fractional seconds are dropped; any other suffix is rejected.
    """
    match = _LOCAL_TIME_RE.fullmatch(value or "")
    if not match:
        return None
    try:
        minute = datetime.strptime(match.group(1), "%Y-%m-%dT%H:%M")
        return minute.replace(second=int(match.group(2) or 0))
    except ValueError:
        return None
