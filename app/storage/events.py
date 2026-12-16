"""Event log mixin."""

from __future__ import annotations

import json

from ..types import EventDict
from ..tz import utc_cutoff
from .sqlite import bulk_write


def decode_details(raw):
    """Parsed ``details`` JSON, or the stored text when it is empty or not JSON. Bytes are read as UTF-8 text."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not raw:
        return raw
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def _decode_events(rows) -> list[dict]:
    return [{**r, "details": decode_details(r["details"])} for r in rows]


def _like_prefix(prefix):
    """A LIKE pattern matching ``prefix`` literally; use with ESCAPE '\\'."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class EventMethods:

    def save_event(self, timestamp: str, severity: str, event_type: str, message: str, details: dict | None = None) -> int:
        """Save a single event. Returns the new event id."""
        with self._write() as conn:
            cur = conn.execute(
                "INSERT INTO events (timestamp, severity, event_type, message, details) "
                "VALUES (?, ?, ?, ?, ?)",
                (timestamp, severity, event_type, message,
                 json.dumps(details) if details else None),
            )
            return cur.lastrowid

    def save_events(self, events_list: list[EventDict], is_demo: bool = False) -> int:
        """Bulk insert events. Returns count of inserted rows."""
        if not events_list:
            return 0
        bulk_write(
            self.db_path,
            "INSERT INTO events (timestamp, severity, event_type, message, details, is_demo) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (e["timestamp"], e["severity"], e["event_type"], e["message"],
                 json.dumps(e.get("details")) if e.get("details") else None,
                 int(is_demo))
                for e in events_list
            ],
        )
        return len(events_list)

    def save_events_with_ids(self, events_list: list[EventDict], is_demo: bool = False) -> list[int]:
        """Insert events individually and return list of row IDs.

        Unlike save_events() (bulk executemany, returns count), this method
        inserts one-by-one within a single transaction so each row ID is
        captured. Each event dict is annotated with '_id' in-place.

        Used by Smart Capture to correlate executions to source events.
        """
        if not events_list:
            return []
        ids = []
        with self._write() as conn:
            for e in events_list:
                cur = conn.execute(
                    "INSERT INTO events (timestamp, severity, event_type, message, details, is_demo) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (e["timestamp"], e["severity"], e["event_type"], e["message"],
                     json.dumps(e.get("details")) if e.get("details") else None,
                     int(is_demo)),
                )
                row_id = cur.lastrowid
                ids.append(row_id)
                e["_id"] = row_id
        return ids

    @staticmethod
    def _events_query(severity: str | None = None, event_type: str | None = None, acknowledged: bool | None = None, exclude_operational: bool = False, event_prefix: str | None = None) -> tuple[str, list]:
        query = "SELECT id, timestamp, severity, event_type, message, details, acknowledged FROM events"
        conditions = []
        params = []
        if severity:
            conditions.append("severity = ?")
            params.append(severity)
        if event_type:
            conditions.append("event_type = ?")
            params.append(event_type)
        if acknowledged is not None:
            conditions.append("acknowledged = ?")
            params.append(int(acknowledged))
        if exclude_operational:
            conditions.append("event_type NOT IN ('monitoring_started', 'monitoring_stopped')")
        if event_prefix:
            conditions.append("event_type LIKE ? ESCAPE '\\'")
            params.append(_like_prefix(event_prefix))
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        return query + " ORDER BY timestamp DESC, id DESC", params

    def get_events(self, limit: int = 200, offset: int = 0, severity: str | None = None, event_type: str | None = None, acknowledged: bool | None = None, exclude_operational: bool = False, event_prefix: str | None = None) -> list[dict]:
        """Return list of event dicts, newest first, with optional filters."""
        query, params = self._events_query(severity, event_type, acknowledged, exclude_operational, event_prefix)
        with self._read() as conn:
            rows = conn.execute(query + " LIMIT ? OFFSET ?", [*params, limit, offset]).fetchall()
        return _decode_events(rows)

    def iter_event_batches(self, batch_size: int, **filters):
        """Yield matching event batches, newest first, from one read cursor."""
        query, params = self._events_query(**filters)
        with self._read() as conn:
            cursor = conn.execute(query, params)
            while rows := cursor.fetchmany(batch_size):
                yield _decode_events(rows)

    def get_event_count(self, acknowledged=None, exclude_operational: bool = False, event_prefix: str | None = None, severity: str | None = None, severities: tuple[str, ...] | None = None, since: str | None = None, event_type: str | None = None):
        """Return event count, optionally filtered by status, type, severity or a UTC lower time bound."""
        query = "SELECT COUNT(*) FROM events"
        conditions = []
        params = []
        if severities:
            conditions.append("severity IN (" + ", ".join("?" * len(severities)) + ")")
            params.extend(severities)
        if since:
            conditions.append("timestamp >= ?")
            params.append(since)
        if acknowledged is not None:
            conditions.append("acknowledged = ?")
            params.append(int(acknowledged))
        if exclude_operational:
            conditions.append("event_type NOT IN ('monitoring_started', 'monitoring_stopped')")
        if event_prefix:
            conditions.append("event_type LIKE ? ESCAPE '\\'")
            params.append(_like_prefix(event_prefix))
        if severity:
            conditions.append("severity = ?")
            params.append(severity)
        if event_type:
            conditions.append("event_type = ?")
            params.append(event_type)

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        with self._read() as conn:
            row = conn.execute(query, params).fetchone()
        return row[0] if row else 0

    def acknowledge_event(self, event_id):
        """Acknowledge a single event. Returns True if found."""
        with self._write() as conn:
            rowcount = conn.execute(
                "UPDATE events SET acknowledged = 1 WHERE id = ?", (event_id,)
            ).rowcount
        return rowcount > 0

    def set_events_acknowledged(self, event_ids, acknowledged: bool) -> int:
        """Acknowledge the given events, or undo that. Returns how many changed."""
        ids = list(event_ids)
        if not ids:
            return 0
        with self._write() as conn:
            rowcount = conn.execute(
                "UPDATE events SET acknowledged = ? WHERE acknowledged = ? AND id IN ("
                + ", ".join("?" * len(ids)) + ")",
                [int(acknowledged), int(not acknowledged), *ids],
            ).rowcount
        return rowcount

    def acknowledge_all_events(self):
        """Acknowledge all unacknowledged events. Returns rows affected."""
        with self._write() as conn:
            rowcount = conn.execute(
                "UPDATE events SET acknowledged = 1 WHERE acknowledged = 0"
            ).rowcount
        return rowcount

    def get_recent_events(self, hours: int = 48) -> list[dict]:
        """Return events from the last N hours, newest first."""
        cutoff = utc_cutoff(hours=hours)
        with self._read() as conn:
            rows = conn.execute(
                "SELECT id, timestamp, severity, event_type, message, details, acknowledged "
                "FROM events WHERE timestamp >= ? ORDER BY timestamp DESC",
                (cutoff,),
            ).fetchall()
        return _decode_events(rows)

    def get_latest_spike_timestamp(self):
        """Return timestamp of the most recent error_spike event, or None."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT timestamp FROM events WHERE event_type = 'error_spike' "
                "ORDER BY timestamp DESC LIMIT 1"
            ).fetchone()
        return row[0] if row else None
