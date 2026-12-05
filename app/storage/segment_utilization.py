"""Segment utilization storage (standalone, not a core mixin)."""

from app.storage.migrations import SEGMENT_MIGRATIONS, run_migrations
from app.storage.sqlite import bulk_write, open_read, write_transaction
from datetime import datetime, timedelta, timezone

from app.tz import UTC_FMT, normalize_range_ts, parse_utc_strict, utc_cutoff, utc_now


EVENT_DEFAULT_THRESHOLD = 80
EVENT_DEFAULT_MIN_MINUTES = 3


def _parse_ts(ts):
    """Parse DOCSight's ISO timestamp strings into aware UTC datetimes."""
    if not ts:
        return None
    try:
        dt = parse_utc_strict(ts) if ts.endswith("Z") else datetime.fromisoformat(ts)
    except (ValueError, TypeError):
        return None
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _bucket_start(dt, bucket_minutes):
    return dt.replace(minute=dt.minute // bucket_minutes * bucket_minutes, second=0, microsecond=0)


def _minutes_between(start_dt, end_dt):
    """Whole minutes between two aware datetimes (rounded to nearest)."""
    return int(round((end_dt - start_dt).total_seconds() / 60.0))


class SegmentUtilizationStorage:
    """Standalone storage for cable segment utilization data.

    Uses the shared core DB (same db_path), creates its own table.
    Writes go through write_transaction, which serializes every writer of the file.
    """

    def __init__(self, db_path):
        self.db_path = db_path
        self._ensure_table()

    def _ensure_table(self):
        run_migrations(self.db_path, SEGMENT_MIGRATIONS)

    def save(self, ds_total, us_total, ds_own, us_own):
        """Store a utilization sample with the current UTC timestamp."""
        ts = utc_now()
        self.save_at(ts, ds_total, us_total, ds_own, us_own)

    def save_at(self, ts, ds_total, us_total, ds_own, us_own):
        """Store a utilization sample at a specific timestamp (ISO format). Skips duplicates."""
        with write_transaction(self.db_path) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO segment_utilization (timestamp, ds_total, us_total, ds_own, us_own) VALUES (?, ?, ?, ?, ?)",
                (ts, ds_total, us_total, ds_own, us_own),
            )

    def save_batch(self, rows):
        """Store (timestamp, ds_total, us_total, ds_own, us_own) samples in one transaction.

        Skips duplicates; returns the number of inserted rows.
        """
        return bulk_write(
            self.db_path,
            "INSERT OR IGNORE INTO segment_utilization (timestamp, ds_total, us_total, ds_own, us_own) VALUES (?, ?, ?, ?, ?)",
            rows,
        )

    def get_range(self, start_ts, end_ts):
        """Return records within a time range, sorted by timestamp ascending."""
        start_ts = normalize_range_ts(start_ts, "T")
        end_ts = normalize_range_ts(end_ts, "T")
        with open_read(self.db_path) as conn:
            rows = conn.execute(
                "SELECT timestamp, ds_total, us_total, ds_own, us_own FROM segment_utilization WHERE timestamp >= ? AND timestamp <= ? ORDER BY timestamp",
                (start_ts, end_ts),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_latest(self, n=1):
        """Return the N most recent records, most recent first."""
        with open_read(self.db_path) as conn:
            rows = conn.execute(
                "SELECT timestamp, ds_total, us_total, ds_own, us_own FROM segment_utilization ORDER BY timestamp DESC LIMIT ?",
                (n,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_stats(self, start_ts, end_ts):
        """Return min/max/avg statistics for the given time range."""
        start_ts = normalize_range_ts(start_ts, "T")
        end_ts = normalize_range_ts(end_ts, "T")
        with open_read(self.db_path) as conn:
            row = conn.execute(
                """SELECT
                    COUNT(*) as count,
                    AVG(ds_total) as ds_total_avg,
                    MIN(ds_total) as ds_total_min,
                    MAX(ds_total) as ds_total_max,
                    AVG(us_total) as us_total_avg,
                    MIN(us_total) as us_total_min,
                    MAX(us_total) as us_total_max
                FROM segment_utilization
                WHERE timestamp >= ? AND timestamp <= ?""",
                (start_ts, end_ts),
            ).fetchone()
            return dict(row)

    def downsample(self, fine_after_days=7, fine_bucket_min=5, coarse_after_days=30, coarse_bucket_min=15):
        """Aggregate old samples into time-bucketed averages.

        - Samples older than fine_after_days (default 7): averaged into fine_bucket_min (5-min) buckets
        - Samples older than coarse_after_days (default 30): averaged into coarse_bucket_min (15-min) buckets

        Before data is downsampled, materialize saturation events at default
        parameters (threshold=80%, min_minutes=3) so that peaks are preserved
        for the long-term events view even after sample averaging. The fine
        cutoff moves back to the bucket where an event it runs through starts,
        so that event stays raw until it is stored whole on a later run.

        Returns total number of rows removed by aggregation.
        """
        now = datetime.now(timezone.utc)
        cutoff = _bucket_start(now - timedelta(days=fine_after_days), fine_bucket_min)
        events = self._detect_events()
        for ev in sorted(events, key=lambda e: e["start"], reverse=True):
            if ev["start"] < cutoff.strftime(UTC_FMT) <= ev["end"]:
                cutoff = _bucket_start(_parse_ts(ev["start"]), fine_bucket_min)
        fine_cutoff = cutoff.strftime(UTC_FMT)
        # Materialize events BEFORE we lose raw peaks to averaging.
        self.materialize_events_before(fine_cutoff, events=events)

        coarse_cutoff = (now - timedelta(days=coarse_after_days)).strftime(UTC_FMT)
        removed = self._downsample_range(coarse_cutoff, coarse_bucket_min)  # coarse first (older data)
        return removed + self._downsample_range(fine_cutoff, fine_bucket_min)

    def materialize_events_before(self, before_ts,
                                  threshold=EVENT_DEFAULT_THRESHOLD,
                                  min_minutes=EVENT_DEFAULT_MIN_MINUTES, events=None):
        """Detect saturation events ending before ``before_ts`` and persist them.

        Invoked ahead of downsampling so peak samples drive event records that
        survive future aggregation. Idempotent via a UNIQUE index on
        (direction, start_ts, threshold, min_minutes).

        Returns the number of newly inserted event rows.
        """
        before_ts = normalize_range_ts(before_ts, "T")
        if events is None:
            # All samples, so a run that goes on past ``before_ts`` is seen with its true end.
            events = self._detect_events(threshold=threshold, min_minutes=min_minutes)
        # Only materialize runs that are fully inside the historical window.
        # Ongoing runs that extend past ``before_ts`` are still visible via
        # live detection on raw data and would just be duplicates here.
        events = [e for e in events if e["end"] < before_ts]
        if not events:
            return 0

        inserted = 0
        with write_transaction(self.db_path) as conn:
            for ev in events:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO segment_utilization_events "
                    "(direction, start_ts, end_ts, duration_minutes, peak_total, peak_own, "
                    " peak_neighbor_load, confidence, threshold, min_minutes) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ev["direction"], ev["start"], ev["end"], ev["duration_minutes"],
                        ev["peak_total"], ev["peak_own"], ev["peak_neighbor_load"],
                        ev["confidence"], threshold, min_minutes,
                    ),
                )
                if cur.rowcount:
                    inserted += 1
        return inserted

    def _load_materialized_events(self, start_ts, end_ts, threshold, min_minutes):
        """Return materialized events that fall within the requested range."""
        start_ts = normalize_range_ts(start_ts, "T")
        end_ts = normalize_range_ts(end_ts, "T")
        with open_read(self.db_path) as conn:
            rows = conn.execute(
                "SELECT direction, start_ts, end_ts, duration_minutes, peak_total, peak_own, "
                "peak_neighbor_load, confidence "
                "FROM segment_utilization_events "
                "WHERE threshold = ? AND min_minutes = ? "
                "AND start_ts >= ? AND start_ts <= ? "
                "ORDER BY start_ts",
                (threshold, min_minutes, start_ts, end_ts),
            ).fetchall()
            return [
                {
                    "direction": r["direction"],
                    "start": r["start_ts"],
                    "end": r["end_ts"],
                    "duration_minutes": r["duration_minutes"],
                    "peak_total": r["peak_total"],
                    "peak_own": r["peak_own"],
                    "peak_neighbor_load": r["peak_neighbor_load"],
                    "confidence": r["confidence"],
                }
                for r in rows
            ]

    def _downsample_range(self, before_ts, bucket_minutes):
        """Aggregate all samples before before_ts into bucket_minutes-wide averages."""
        # Only whole buckets: a bucket cut at the cutoff would be averaged twice.
        before_ts = _bucket_start(parse_utc_strict(before_ts), bucket_minutes).strftime(UTC_FMT)
        with write_transaction(self.db_path) as conn:
            # Bucket key: floor minute to nearest bucket boundary
            # timestamp format: 2025-03-02T14:23:45Z
            # substr(timestamp,1,14) = "2025-03-02T14:"
            # substr(timestamp,15,2) = "23" (minutes)
            bucket_expr = (
                "substr(timestamp,1,14) || "
                f"printf('%02d', (CAST(substr(timestamp,15,2) AS INTEGER) / {bucket_minutes}) * {bucket_minutes}) || "
                "':00Z'"
            )

            # Find buckets with >1 sample (only those need aggregation)
            rows = conn.execute(
                f"SELECT {bucket_expr} as bucket_ts, "
                "AVG(ds_total) as ds_total, AVG(us_total) as us_total, "
                "AVG(ds_own) as ds_own, AVG(us_own) as us_own, "
                "COUNT(*) as cnt "
                "FROM segment_utilization "
                "WHERE timestamp < ? "
                f"GROUP BY bucket_ts HAVING cnt > 1",
                (before_ts,),
            ).fetchall()

            if not rows:
                return 0

            # Delete all rows in affected buckets, then insert averages
            removed = 0
            for row in rows:
                bucket_ts = row["bucket_ts"]
                next_bucket_ts = (parse_utc_strict(bucket_ts) + timedelta(minutes=bucket_minutes)).strftime(UTC_FMT)
                conn.execute(
                    "DELETE FROM segment_utilization WHERE timestamp >= ? AND timestamp < ?",
                    (bucket_ts, next_bucket_ts),
                )
                deleted = conn.execute("SELECT changes()").fetchone()[0]
                conn.execute(
                    "INSERT OR IGNORE INTO segment_utilization "
                    "(timestamp, ds_total, us_total, ds_own, us_own) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (bucket_ts, row["ds_total"], row["us_total"], row["ds_own"], row["us_own"]),
                )
                removed += deleted - 1  # -1 because we re-inserted one averaged row

            return removed

    def get_events(self, start_ts, end_ts, threshold=EVENT_DEFAULT_THRESHOLD,
                   min_minutes=EVENT_DEFAULT_MIN_MINUTES):
        """Return segment saturation events within a time range.

        Combines live detection on raw samples (``get_range`` -> ``_detect_runs``)
        with records previously materialized by ``materialize_events_before``.
        Materialized events are preferred because they were computed from raw
        peaks before downsampling averaged them away. Live detection catches
        events in still-raw data (not yet materialized) as well as events with
        non-default thresholds. Dedupe key is (direction, start).

        An event is a window where ds_total or us_total stayed at or above
        ``threshold`` for at least ``min_minutes`` consecutive minute-spaced
        samples. A gap greater than ~90s between adjacent samples breaks a
        raw run.
        """
        detected = self._detect_events(start_ts, end_ts, threshold, min_minutes)
        stored = self._load_materialized_events(start_ts, end_ts, threshold, min_minutes)

        merged = {}
        for ev in detected:
            merged[(ev["direction"], ev["start"])] = ev
        # Stored records win — they were computed on pre-downsample data.
        for ev in stored:
            merged[(ev["direction"], ev["start"])] = ev

        return sorted(merged.values(), key=lambda e: (e["start"], e["direction"]))

    def _detect_events(self, start_ts="2000-01-01T00:00:00Z", end_ts="9999-12-31T23:59:59Z",
                       threshold=EVENT_DEFAULT_THRESHOLD, min_minutes=EVENT_DEFAULT_MIN_MINUTES):
        """Downstream and upstream runs in the samples from start_ts to end_ts."""
        rows = self.get_range(start_ts, end_ts)
        return [
            *self._detect_runs(rows, "ds_total", "ds_own", "downstream", threshold, min_minutes),
            *self._detect_runs(rows, "us_total", "us_own", "upstream", threshold, min_minutes),
        ]

    @staticmethod
    def _detect_runs(rows, total_key, own_key, direction, threshold, min_minutes):
        """Walk rows once, emitting one event per qualifying consecutive run."""
        detected = []
        run = []  # list of (ts_str, parsed_dt, total, own)
        prev_dt = None

        def flush():
            if len(run) >= min_minutes:
                peak_total = max(r[2] for r in run)
                peak_idx = max(range(len(run)), key=lambda i: run[i][2])
                peak_own = run[peak_idx][3] if run[peak_idx][3] is not None else 0.0
                peak_neighbor = max(
                    r[2] - (r[3] if r[3] is not None else 0.0) for r in run
                )
                duration = _minutes_between(run[0][1], run[-1][1]) + 1
                detected.append({
                    "direction": direction,
                    "start": run[0][0],
                    "end": run[-1][0],
                    "duration_minutes": duration,
                    "peak_total": peak_total,
                    "peak_own": peak_own,
                    "peak_neighbor_load": peak_neighbor,
                    "confidence": "high",
                })

        for row in rows:
            total = row.get(total_key)
            ts_str = row["timestamp"]
            dt = _parse_ts(ts_str)
            if total is None or dt is None:
                flush()
                run = []
                prev_dt = None
                continue
            if total < threshold:
                flush()
                run = []
                prev_dt = dt
                continue
            # Above threshold. Break run if gap from previous raw step > ~90s.
            if prev_dt is not None and run:
                gap = (dt - prev_dt).total_seconds()
                if gap > 90:
                    flush()
                    run = []
            run.append((ts_str, dt, total, row.get(own_key)))
            prev_dt = dt

        flush()
        return detected

    def cleanup(self, days=365):
        """Delete records older than the given number of days. Returns count deleted."""
        cutoff = utc_cutoff(days=days)
        with write_transaction(self.db_path) as conn:
            cursor = conn.execute(
                "DELETE FROM segment_utilization WHERE timestamp < ?", (cutoff,)
            )
            deleted = cursor.rowcount
            conn.execute("DELETE FROM segment_utilization_events WHERE end_ts < ?", (cutoff,))
            return deleted
