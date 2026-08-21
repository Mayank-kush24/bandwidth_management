"""Background refresh loop for the dashboard process.

Keeps Jira / sheet / bandwidth data fresh without relying on an external cron.
One daemon thread per process; overlapping runs are skipped via RefreshBusy.
"""

from __future__ import annotations

import logging
import threading
import time

from app.services import refresh as refresh_service

logger = logging.getLogger(__name__)

_started = False
_started_lock = threading.Lock()


def start_auto_refresh(
    *,
    interval_minutes: int = 60,
    initial_delay_seconds: int = 60,
) -> None:
    """Start the hourly (or configured) refresh loop once per process."""
    global _started

    if interval_minutes <= 0:
        logger.info("Auto-refresh disabled (interval_minutes=%s)", interval_minutes)
        return

    with _started_lock:
        if _started:
            return
        _started = True

    interval_seconds = max(60, int(interval_minutes * 60))
    delay = max(0, int(initial_delay_seconds))

    def _loop() -> None:
        if delay:
            logger.info(
                "Auto-refresh armed: first run in %ss, then every %s min",
                delay,
                interval_minutes,
            )
            time.sleep(delay)
        else:
            logger.info("Auto-refresh every %s min", interval_minutes)

        while True:
            try:
                refresh_service.start()
                logger.info("Scheduled refresh started")
            except refresh_service.RefreshBusy:
                logger.info("Scheduled refresh skipped: a run is already in progress")
            except Exception:
                logger.exception("Scheduled refresh failed to start")
            time.sleep(interval_seconds)

    threading.Thread(target=_loop, name="auto-refresh", daemon=True).start()
