"""Timezone utilities — single source of truth for all timestamp operations.

All internal timestamps use UTC with Z-suffix: "YYYY-MM-DDTHH:MM:SSZ"
Conversion to local time happens only at the display boundary (web/charts/reports).
"""

import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# Canonical UTC format used throughout the application
UTC_FMT = "%Y-%m-%dT%H:%M:%SZ"
_LOCAL_FMT = "%Y-%m-%dT%H:%M:%S"


def utc_now():
    """Return current UTC time as 'YYYY-MM-DDTHH:MM:SSZ'."""
    return datetime.now(timezone.utc).strftime(UTC_FMT)


def utc_cutoff(days=0, hours=0, minutes=0):
    """Return UTC timestamp N days/hours/minutes in the past as 'YYYY-MM-DDTHH:MM:SSZ'."""
    dt = datetime.now(timezone.utc) - timedelta(days=days, hours=hours, minutes=minutes)
    return dt.strftime(UTC_FMT)


def to_local(utc_ts, tz_name):
    """Convert UTC timestamp string to local time string (no Z suffix).

    Args:
        utc_ts: UTC timestamp like '2026-01-15T14:30:00Z' or '2026-01-15T14:30:00'
        tz_name: IANA timezone name like 'Europe/Berlin'

    Returns:
        Local time string like '2026-01-15T15:30:00'
    """
    return to_local_display(utc_ts, tz_name, _LOCAL_FMT)


def to_local_display(utc_ts, tz_name, fmt="%Y-%m-%d %H:%M:%S"):
    """Convert UTC timestamp to a formatted local display string.

    Args:
        utc_ts: UTC timestamp string
        tz_name: IANA timezone name
        fmt: strftime format string

    Returns:
        Formatted local time string
    """
    if not utc_ts or not tz_name:
        return (utc_ts or "").rstrip("Z")
    dt = parse_utc(utc_ts)
    local_dt = dt.astimezone(ZoneInfo(tz_name))
    return local_dt.strftime(fmt)


def local_to_utc(local_ts, tz_name):
    """Convert a naive local timestamp string to UTC with Z-suffix.

    Uses ZoneInfo for correct DST handling. For ambiguous times during
    fall-back (fold), assumes the first occurrence (summer time / fold=0).

    Args:
        local_ts: Local time string like '2026-06-15T14:30:00'
        tz_name: IANA timezone name

    Returns:
        UTC string like '2026-06-15T12:30:00Z'
    """
    if not local_ts or not tz_name:
        # No timezone info: assume already UTC, just add Z
        if not local_ts:
            return ""
        return local_ts if local_ts.endswith("Z") else local_ts + "Z"
    local_dt = parse_utc(local_ts).replace(tzinfo=ZoneInfo(tz_name))
    return local_dt.astimezone(timezone.utc).strftime(UTC_FMT)


def epoch_to_utc(value):
    """Format a Unix epoch as 'YYYY-MM-DDTHH:MM:SSZ'; None stays None."""
    if value is None:
        return None
    return datetime.fromtimestamp(float(value), tz=timezone.utc).strftime(UTC_FMT)



def local_now(tz_name):
    """Return the current time in the user's timezone (UTC when none is known)."""
    return datetime.now(ZoneInfo(tz_name) if tz_name else timezone.utc)


def local_today(tz_name):
    """Return today's date (YYYY-MM-DD) in the user's timezone."""
    return local_now(tz_name).strftime("%Y-%m-%d")


def local_date_to_utc_range(date_str, tz_name):
    """Convert a local date (YYYY-MM-DD) to a UTC start/end range.

    Returns (start_utc, end_utc) covering the full local day in UTC.
    E.g. for 'Europe/Berlin' (UTC+1): '2026-01-15' →
         ('2026-01-14T23:00:00Z', '2026-01-15T22:59:59Z')
    """
    if not tz_name:
        return (f"{date_str}T00:00:00Z", f"{date_str}T23:59:59Z")
    start_utc = local_to_utc(f"{date_str}T00:00:00", tz_name)
    # End of day: 23:59:59 local
    end_utc = local_to_utc(f"{date_str}T23:59:59", tz_name)
    return (start_utc, end_utc)


def get_tz_name(config_manager=None):
    """Return the configured IANA timezone name or a best-effort system guess.

    Keeping this accessor in app.tz avoids importing private web helpers from
    feature modules that only need timezone conversion semantics.
    """
    if config_manager:
        tz = _valid_iana_timezone(config_manager.get("timezone"))
        if tz:
            return tz
    return guess_iana_timezone()


def _valid_iana_timezone(value):
    """Return a normalized, loadable ZoneInfo key or an empty string."""
    if not isinstance(value, str):
        return ""
    candidate = value.strip()
    if candidate.startswith(":"):
        candidate = candidate[1:]
    if not candidate:
        return ""
    try:
        ZoneInfo(candidate)
    except (OSError, ValueError, ZoneInfoNotFoundError):
        return ""
    return candidate


def guess_iana_timezone():
    """Best-effort guess of the current IANA timezone from the system.

    Returns an IANA name like 'Europe/Berlin' or '' if detection fails.
    No Flask dependency — safe to call from main.py or storage.py.
    """
    tz_env = _valid_iana_timezone(os.environ.get("TZ", ""))
    if tz_env:
        return tz_env

    try:
        link = os.readlink("/etc/localtime")
        if "/zoneinfo/" in link:
            localtime_tz = _valid_iana_timezone(link.split("/zoneinfo/", 1)[1])
            if localtime_tz:
                return localtime_tz
    except (OSError, ValueError):
        pass

    try:
        with open("/etc/timezone", encoding="utf-8") as timezone_file:
            timezone_tz = _valid_iana_timezone(timezone_file.read())
            if timezone_tz:
                return timezone_tz
    except (OSError, UnicodeError):
        pass
    return ""


def parse_utc(ts):
    """Parse a UTC timestamp string into a timezone-aware datetime.

    Handles: '2026-01-15T14:30:00Z', '2026-01-15T14:30:00',
             '2026-01-15T14:30:00.123Z'
    """
    ts_clean = ts.rstrip("Z")
    if "." in ts_clean:
        ts_clean = ts_clean.split(".")[0]
    naive = datetime.strptime(ts_clean, _LOCAL_FMT)
    return naive.replace(tzinfo=timezone.utc)


def normalize_range_ts(ts, separator):
    """Accept either ISO 'T' or legacy space-separated timestamps for queries."""
    if not ts or len(ts) < 19:
        return ts
    if ts[10] not in ("T", " "):
        return ts
    return ts[:10] + separator + ts[11:]


def parse_utc_strict(ts):
    """Parse with strptime(UTC_FMT); None when that fails.

    Unlike parse_utc, a missing 'Z' or fractional seconds are rejected. strptime
    itself still accepts unpadded fields and lower-case 't'/'z'
    ('2026-1-5t4:3:0z'); existing rows may rely on that.
    """
    try:
        return datetime.strptime(ts, UTC_FMT).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def parse_iso_utc(value):
    """Parse an ISO-8601 string (Z/offset/naive=UTC) into an aware UTC datetime; None if invalid."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value[:-1] + "+00:00" if value[-1] in "Zz" else value)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def valid_date(date_str):
    """Validate date string format AND actual calendar validity."""
    if not date_str or not _DATE_RE.match(date_str):
        return False
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def localize_timestamps(data, tz_name, keys=("timestamp", "created_at", "updated_at", "last_used_at")):
    """Convert UTC timestamps to local time in-place for API responses.

    Works on dicts and lists of dicts. Modifies data in-place and returns it.
    """
    if not tz_name:
        return data
    items = data if isinstance(data, list) else [data]
    for item in items:
        if isinstance(item, dict):
            for k in keys:
                if k in item and item[k] and isinstance(item[k], str) and item[k].endswith("Z"):
                    item[k] = to_local(item[k], tz_name)
    return data
