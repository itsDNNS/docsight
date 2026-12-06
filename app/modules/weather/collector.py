"""Weather collector — fetches outdoor temperature from Open-Meteo API."""

import logging
from datetime import datetime, timedelta, timezone

import requests

from app.collectors.base import Collector, CollectorResult
from .client import OpenMeteoClient
from .storage import WeatherStorage

log = logging.getLogger("docsis.collector.weather")


def _error_text(error):
    """Request errors name the URL and coordinate errors the value, so only their type is reported."""
    return type(error).__name__ if isinstance(error, (requests.RequestException, ValueError)) else str(error)


class WeatherCollector(Collector):
    """Fetches outdoor temperature data and caches it locally.

    On first run, backfills historical data to match the existing signal
    history window. Subsequent polls fetch only the latest hourly data.
    """

    name = "weather"

    def __init__(self, config_mgr, storage, web, poll_interval=3600):
        super().__init__(poll_interval)
        self._config_mgr = config_mgr
        self._storage = storage
        self._weather_storage = WeatherStorage(storage.db_path)
        self._web = web
        self._client = None
        self._last_coords = None

    def is_enabled(self) -> bool:
        return self._config_mgr.is_weather_configured()

    def _ensure_client(self):
        """Re-initialize client if configured coordinates changed."""
        lat = self._config_mgr.get("weather_latitude")
        lon = self._config_mgr.get("weather_longitude")
        coords = (lat, lon)
        if coords != self._last_coords:
            if self._client is not None:
                self._client.session.close()
            self._client = OpenMeteoClient(lat, lon)
            self._last_coords = coords
            log.info("Weather client configured")

    def collect(self) -> CollectorResult:
        try:
            self._ensure_client()

            # Backfill history while the table awaits it; a failed backfill stays
            # pending and is retried on the next poll.
            if self._weather_storage.backfill_pending():
                self._backfill()

            # Fetch recent data; hours after the current UTC hour are forecasts.
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:00:00Z")
            records = [r for r in self._client.get_current() if r["timestamp"] <= now_utc]
            if records:
                self._web.update_state(weather_latest={
                    "timestamp": records[-1]["timestamp"],
                    "temperature": records[-1]["temperature"],
                })
                self._weather_storage.save_weather_data(records)
                log.debug("Weather: saved %d hourly records", len(records))

            return CollectorResult(source=self.name, data=records[-1] if records else None)
        except Exception as e:
            return CollectorResult(source=self.name, success=False, error=_error_text(e))

    def _backfill(self):
        """Fetch historical temperature data to match existing signal history."""
        try:
            # Default: 90 days of history (Open-Meteo archive supports years back)
            now = datetime.now(timezone.utc)
            end_date = now.strftime("%Y-%m-%d")
            start_date = (now - timedelta(days=90)).strftime("%Y-%m-%d")

            records = self._client.get_historical(start_date, end_date)
            if records:
                self._weather_storage.save_weather_data(records)
                log.info("Weather backfill: saved %d records (%s to %s)",
                         len(records), start_date, end_date)
            self._weather_storage.finish_backfill()
        except Exception as e:
            log.warning("Weather backfill failed: %s", _error_text(e))
