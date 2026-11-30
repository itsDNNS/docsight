"""Gaming Quality Index - rates connection quality for online gaming.

A heuristic summary of one complete Speedtest result. It does not measure
performance to game servers or predict compatibility with individual games.
"""

from __future__ import annotations

from math import isfinite

from .types import GamingIndex


def _score_latency(ping_ms):
    """Score latency: lower is better for gaming."""
    if ping_ms < 20:
        return 100
    if ping_ms <= 50:
        return 80
    if ping_ms <= 80:
        return 60
    if ping_ms <= 120:
        return 30
    return 0


def _score_jitter(jitter_ms):
    """Score jitter: lower is better for gaming."""
    if jitter_ms < 5:
        return 100
    if jitter_ms <= 15:
        return 80
    if jitter_ms <= 30:
        return 60
    if jitter_ms <= 50:
        return 30
    return 0


def _score_packet_loss(loss_pct):
    """Score packet loss: lower is better for gaming."""
    if loss_pct == 0:
        return 100
    if loss_pct < 0.5:
        return 80
    if loss_pct < 1:
        return 60
    if loss_pct < 2:
        return 30
    return 0


def _grade(score):
    """Convert numeric score to letter grade."""
    if score >= 90:
        return "A"
    if score >= 75:
        return "B"
    if score >= 50:
        return "C"
    if score >= 25:
        return "D"
    return "F"


_COMPONENTS = (
    ("latency", "ping_ms", "ms", _score_latency),
    ("jitter", "jitter_ms", "ms", _score_jitter),
    ("packet_loss", "packet_loss_pct", "%", _score_packet_loss),
)


def _measured(speedtest: dict, name: str, field: str) -> float | None:
    """The component's value, or None when it is missing or not a plausible measurement."""
    value = speedtest.get(field)
    if value is None or isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(value) or value < 0 or (name == "packet_loss" and value > 100):
        return None
    return value


def _values(speedtest: dict | None) -> dict[str, float | None]:
    return {name: _measured(speedtest, name, field) for name, field, _, _ in _COMPONENTS} if speedtest else {}


def missing_gaming_measurements(speedtest: dict | None) -> list[str]:
    """Names of the components a Speedtest result lacks; empty when there is no result at all."""
    return [name for name, value in _values(speedtest).items() if value is None]


def compute_gaming_index(speedtest: dict | None) -> GamingIndex | None:
    """Score complete measured latency data; missing values never imply zero."""
    values = _values(speedtest)
    if not values or None in values.values():
        return None

    components = {
        name: {"score": scorer(values[name]), "value": values[name], "unit": unit}
        for name, _, unit, scorer in _COMPONENTS
    }

    # Good latency cannot compensate for packet loss or unstable response times.
    score = min(component["score"] for component in components.values())
    return {
        "score": score,
        "grade": _grade(score),
        "components": components,
        "has_speedtest": True,
    }
