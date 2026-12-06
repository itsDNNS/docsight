"""Segment utilization collector for FritzBox cable modems."""

import logging
import math
import time

import requests

from app import fritzbox as fb
from app.collectors.base import Collector, CollectorResult
from app.storage.segment_utilization import SegmentUtilizationStorage
from app.tz import epoch_to_utc

log = logging.getLogger("docsis.collector.segment_utilization")

MAINTENANCE_INTERVAL = 86400  # Run downsample + cleanup once per day


def _last_non_null(values):
    """Return the last non-None value from a list, or None if all are None/empty."""
    for v in reversed(values):
        if v is not None:
            return v
    return None


def _positive_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


class SegmentUtilizationCollector(Collector):
    """Polls FritzBox /api/v0/monitor/segment/0 for cable segment utilization."""

    def __init__(self, config_mgr, storage, web=None, **kwargs):
        super().__init__(poll_interval_seconds=300)
        self._config = config_mgr
        self._storage = SegmentUtilizationStorage(storage.db_path)
        self._web = web
        self._last_maintenance: float = 0.0
        self._sid: str | None = None
        self._sid_key: tuple[str, object, object] | None = None
        self._sid_last_used: float = 0.0

    @property
    def name(self):
        return "segment_utilization"

    def is_enabled(self):
        return self._config.get("modem_type") == "fritzbox" and self._config.is_segment_utilization_enabled()

    def collect(self):
        url = (self._config.get("modem_url") or "").rstrip("/")
        user = self._config.get("modem_user")
        password = self._config.get("modem_password")
        cred_key = (url, user, password)
        now = time.monotonic()
        try:
            fresh = (
                self._sid_key == cred_key
                and bool(self._sid)
                and (now - self._sid_last_used) < fb.SID_MAX_IDLE_SECONDS
                and fb.is_session_valid(url, self._sid)
            )
            if not fresh:
                self._sid = fb.login(url, user, password)
                self._sid_key = cred_key
            self._sid_last_used = time.monotonic()
        except Exception as e:
            return CollectorResult(source=self.name, success=False, error=str(e))

        try:
            resp = requests.get(
                f"{url}/api/v0/monitor/segment/0",
                headers={"AUTHORIZATION": f"AVM-SID {self._sid}"},
                timeout=15,
            )
            if resp.status_code in (401, 403):
                self._sid = None
                self._sid = fb.login(url, user, password)
                self._sid_key = cred_key
                self._sid_last_used = time.monotonic()
                resp = requests.get(
                    f"{url}/api/v0/monitor/segment/0",
                    headers={"AUTHORIZATION": f"AVM-SID {self._sid}"},
                    timeout=15,
                )
            resp.raise_for_status()
            self._sid_last_used = time.monotonic()
        except Exception as e:
            return CollectorResult(source=self.name, success=False, error=f"API request failed: {e}")

        try:
            body = resp.json()
            data_items = body["data"]
            own = next(d for d in data_items if d["type"] == "own")
            total = next(d for d in data_items if d["type"] == "total")

            last_sample_time = body.get("lastSampleTime")
            sample_interval_ms = body.get("sampleInterval", 60000)
            if not _positive_number(last_sample_time) or not _positive_number(sample_interval_ms):
                return CollectorResult(
                    source=self.name, success=False,
                    error=f"Invalid sample timing: lastSampleTime={last_sample_time!r}, sampleInterval={sample_interval_ms!r}",
                )
            sample_interval_s = sample_interval_ms / 1000
            n_samples = len(total["downstream"])

            rows = []
            for i in range(n_samples):
                ds_t = total["downstream"][i]
                us_t = total["upstream"][i]
                ds_o = own["downstream"][i]
                us_o = own["upstream"][i]
                if ds_t is None and us_t is None:
                    continue
                sample_epoch = last_sample_time - (n_samples - 1 - i) * sample_interval_s
                rows.append((epoch_to_utc(sample_epoch), ds_t, us_t, ds_o, us_o))
            saved = self._storage.save_batch(rows)

            ds_total = _last_non_null(total["downstream"])
            us_total = _last_non_null(total["upstream"])
            ds_own = _last_non_null(own["downstream"])
            us_own = _last_non_null(own["upstream"])

            log.info(
                "Segment utilization: DS %.1f%% (own %.2f%%), US %.1f%% (own %.2f%%) [%d samples stored]",
                ds_total or 0, ds_own or 0, us_total or 0, us_own or 0, saved,
            )

            self._run_maintenance()

            return CollectorResult(
                source=self.name,
                data={"ds_total": ds_total, "us_total": us_total, "ds_own": ds_own, "us_own": us_own},
            )
        except Exception as e:
            return CollectorResult(source=self.name, success=False, error=f"Parse failed: {e}")

    def _run_maintenance(self):
        """Run downsample + cleanup once per day."""
        now = time.time()
        if (now - self._last_maintenance) < MAINTENANCE_INTERVAL:
            return
        self._last_maintenance = now
        try:
            removed = self._storage.downsample()
            if removed:
                log.info("Downsampled segment utilization: %d rows aggregated", removed)
            deleted = self._storage.cleanup()
            if deleted:
                log.info("Cleaned up segment utilization: %d old rows deleted", deleted)
        except Exception as e:
            log.warning("Segment utilization maintenance failed: %s", e)
