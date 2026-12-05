"""Scheduled backup collector."""

import logging
import time
from datetime import datetime

from app.collectors.base import Collector, CollectorResult
from .backup import configured_backup_dir, positive_int

log = logging.getLogger("docsis.collector.backup")


class BackupCollector(Collector):
    """Collector that creates scheduled backups."""

    name = "backup"

    def __init__(self, config_mgr, poll_interval=86400, **kwargs):
        self._config_mgr = config_mgr
        interval_hours = positive_int(config_mgr, "backup_interval_hours", poll_interval // 3600)
        super().__init__(interval_hours * 3600)
        self._seed_last_poll()

    def _seed_last_poll(self):
        """Set _last_poll from newest backup on disk to survive container restarts.

        Seeds from the newest file regardless of source (scheduled or manual).
        This means a manual backup can shift the automatic schedule after a
        restart, which is acceptable: the guarantee is "at least one backup
        every <interval>", not "backups at a fixed time of day".
        """
        from .backup import list_backups
        try:
            backup_path = configured_backup_dir(self._config_mgr)
        except ValueError as e:
            log.warning("Backup path rejected: %s", e)
            return
        backups = list_backups(backup_path)
        if not backups:
            return
        self._last_poll = datetime.fromisoformat(backups[0]["modified"]).timestamp()
        age_hours = (time.time() - self._last_poll) / 3600
        log.info("Backup schedule seeded from disk — newest backup is %.1fh old", age_hours)

    def is_enabled(self):
        return self._config_mgr.is_backup_configured()

    def collect(self):
        from .backup import create_backup_to_file, cleanup_old_backups
        data_dir = self._config_mgr.data_dir
        retention = positive_int(self._config_mgr, "backup_retention", 5)

        try:
            backup_path = configured_backup_dir(self._config_mgr)
        except ValueError as e:
            log.error("Scheduled backup skipped, backup path rejected: %s", e)
            return CollectorResult(source=self.name, success=False, error=str(e))
        try:
            filename = create_backup_to_file(data_dir, backup_path)
            cleanup_old_backups(backup_path, keep=retention)
            log.info("Scheduled backup created: %s", filename)
            return CollectorResult(source=self.name, data={"filename": filename})
        except Exception as e:
            log.error("Scheduled backup failed: %s", e)
            return CollectorResult(source=self.name, success=False, error=str(e))
