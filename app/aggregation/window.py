"""UTC window normalization for snapshot aggregation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..tz import UTC_FMT, parse_iso_utc
from .contract import Window


def canonical_utc_timestamp(value: Any) -> str:
    """Normalize a timestamp to second-resolution UTC, preserving invalid input."""
    parsed = parse_iso_utc(str(value or "").strip())
    if parsed is None:
        return str(value or "")
    return parsed.replace(microsecond=0).strftime(UTC_FMT)


def report_bounds(
    snapshots: Sequence[Mapping[str, Any]] | None,
    *,
    window: Window | None = None,
) -> tuple[str, str]:
    """Return requested inclusive bounds or deterministic observed extremes."""
    timestamps = sorted(
        canonical_utc_timestamp(snapshot.get("timestamp"))
        for snapshot in snapshots or []
    )
    start = window.start if window and window.start else (timestamps[0] if timestamps else "-")
    end = window.end if window and window.end else (timestamps[-1] if timestamps else "-")
    return start, end
