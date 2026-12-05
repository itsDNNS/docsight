"""Local maintainer notices for DOCSight.

Notices in this module are bundled with the installed release and evaluated
locally. They never fetch remote content, execute remote HTML, or report
telemetry when displayed or dismissed.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlparse

SEVERITY_ORDER = {"critical": 0, "warning": 1, "info": 2}
ALLOWED_SEVERITIES = frozenset(SEVERITY_ORDER)
ALLOWED_LOCATIONS = frozenset({"dashboard", "settings"})
PLAIN_TEXT_FIELDS = ("title", "body", "link_label")
NOTICE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,80}$")
MAX_DISMISSED_NOTICE_IDS = 200

LOCAL_NOTICES: tuple[dict[str, Any], ...] = (
    {
        "id": "docsight-local-notices-2026-05",
        "severity": "info",
        "title": "Maintainer notices are now local-first",
        "body": (
            "DOCSight can show bundled project notices without contacting a remote "
            "feed or sending telemetry. Dismissals are stored only in your local "
            "DOCSight configuration."
        ),
        "locations": ("dashboard", "settings"),
        "link_label": "View release notes",
        "link_url": "https://github.com/itsDNNS/docsight/releases",
    },
)


class NoticeValidationError(ValueError):
    """Raised when a bundled notice violates the local notice contract."""


def is_valid_notice_id(value: str) -> bool:
    """Return True when value is safe as a stable notice identifier."""
    return bool(NOTICE_ID_PATTERN.fullmatch(value))


def _is_plain_text(value: str) -> bool:
    return "<" not in value and ">" not in value


def _is_safe_link(value: str | None) -> bool:
    if not value:
        return True
    if not isinstance(value, str):
        return False
    if value.startswith("/") and not value.startswith("//"):
        return True
    parsed = urlparse(value)
    return parsed.scheme == "https" and bool(parsed.netloc)


def validate_notice_schema(notice: dict[str, Any]) -> None:
    """Validate the strict local-only notice schema."""
    if not isinstance(notice, dict):
        raise NoticeValidationError("Notice must be a mapping")

    notice_id = notice.get("id")
    if not isinstance(notice_id, str) or not is_valid_notice_id(notice_id):
        raise NoticeValidationError("Notice requires a stable safe string id")

    severity = notice.get("severity", "info")
    if severity not in ALLOWED_SEVERITIES:
        raise NoticeValidationError(f"Unsupported notice severity: {severity}")

    title = notice.get("title")
    body = notice.get("body")
    if not isinstance(title, str) or not title.strip():
        raise NoticeValidationError("Notice requires a plain-text title")
    if not isinstance(body, str) or not body.strip():
        raise NoticeValidationError("Notice requires a plain-text body")

    for field in PLAIN_TEXT_FIELDS:
        value = notice.get(field)
        if value is not None:
            if not isinstance(value, str):
                raise NoticeValidationError(f"Notice field {field} must be text")
            if not _is_plain_text(value):
                raise NoticeValidationError(f"Notice field {field} must not contain HTML")

    locations = notice.get("locations", ("dashboard", "settings"))
    if not isinstance(locations, (list, tuple, set)) or not locations:
        raise NoticeValidationError("Notice requires at least one location")
    if not all(isinstance(location, str) for location in locations):
        raise NoticeValidationError("Notice locations must be text")
    unknown = set(locations) - ALLOWED_LOCATIONS
    if unknown:
        raise NoticeValidationError(f"Unsupported notice locations: {', '.join(sorted(unknown))}")

    if not _is_safe_link(notice.get("link_url")):
        raise NoticeValidationError("Notice links must be relative or HTTPS URLs")


def coerce_dismissed_notice_ids(dismissed_ids: Any) -> list[str]:
    """Normalize persisted dismissal values into bounded stable IDs."""
    if not dismissed_ids:
        return []
    if isinstance(dismissed_ids, str):
        values = [item.strip() for item in dismissed_ids.split(",")]
    elif isinstance(dismissed_ids, (list, tuple, set)):
        values = [str(item).strip() for item in dismissed_ids]
    else:
        return []

    normalized = list(dict.fromkeys(item for item in values if item and is_valid_notice_id(item)))
    return normalized[-MAX_DISMISSED_NOTICE_IDS:]


def _matches_location(notice: dict[str, Any], location: str | None) -> bool:
    locations = set(notice.get("locations", ("dashboard", "settings")))
    return location is None or location in locations


def serialize_notice(notice: dict[str, Any]) -> dict[str, Any]:
    """Return the public notice fields safe for APIs and templates."""
    validate_notice_schema(notice)
    data = {
        "id": notice["id"],
        "severity": notice.get("severity", "info"),
        "title": notice["title"],
        "body": notice["body"],
    }
    for key in ("link_label", "link_url"):
        if notice.get(key):
            data[key] = notice[key]
    return data


def _serialize_valid(notices) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(public fields, notice) for every notice that passes validation."""
    valid = []
    for notice in notices:
        try:
            valid.append((serialize_notice(notice), notice))
        except (AttributeError, TypeError, ValueError):
            # Notices must never block the local dashboard/settings surfaces.
            # Invalid bundled entries are treated as inactive instead of
            # turning core pages into 500s.
            continue
    return valid


_local_notices_cache: tuple[Any, list[tuple[dict[str, Any], dict[str, Any]]]] | None = None


def _valid_notices(notices) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """The bundled notices are validated once, until LOCAL_NOTICES is replaced."""
    global _local_notices_cache
    if notices is not None:
        return _serialize_valid(notices)
    cache = _local_notices_cache
    if cache is None or cache[0] is not LOCAL_NOTICES:
        cache = _local_notices_cache = (LOCAL_NOTICES, _serialize_valid(LOCAL_NOTICES))
    return cache[1]


def get_notice_center(
    dismissed_ids: Any = None,
    *,
    notices: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Every valid bundled notice for the notice center, unread first.

    Dismissed notices stay listed as read, so they remain reachable.
    """
    dismissed = set(coerce_dismissed_notice_ids(dismissed_ids))
    center = [{**data, "read": data["id"] in dismissed} for data, _ in _valid_notices(notices)]
    center.sort(key=lambda item: (item["read"], SEVERITY_ORDER[item["severity"]], item["id"]))
    return center


def get_active_notices(
    dismissed_ids: Any = None,
    location: str | None = None,
    *,
    notices: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return active bundled notices after local filtering and dismissal."""
    if location is not None and location not in ALLOWED_LOCATIONS:
        return []

    dismissed = set(coerce_dismissed_notice_ids(dismissed_ids))
    active = [
        dict(data) for data, notice in _valid_notices(notices)
        if data["id"] not in dismissed and _matches_location(notice, location)
    ]
    active.sort(key=lambda item: (SEVERITY_ORDER[item["severity"]], item["id"]))
    return active
