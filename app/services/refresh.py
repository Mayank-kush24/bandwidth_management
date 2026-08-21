"""One button's worth of work: Jira API, then the sheet, then bandwidth scores.

Kept as a service rather than living in the router so the CLI and the HTTP endpoint
run exactly the same pipeline. Progress is held in memory because a refresh belongs to
the process running it: a restart mid-run should read as "no run in progress", not as
a job wedged in `running` forever.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from app.config import get_settings

logger = logging.getLogger(__name__)

STEPS = ("api", "sheet", "bandwidth")
STEP_LABELS = {
    "api": "Syncing Jira API",
    "sheet": "Reading Google Sheet",
    "bandwidth": "Scoring bandwidth",
}


class RefreshBusy(RuntimeError):
    """Raised when a refresh is asked for while one is already running."""


@dataclass
class RefreshState:
    status: str = "idle"  # idle | running | success | failed
    step: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    errors: list[str] = field(default_factory=list)
    results: dict[str, Any] = field(default_factory=dict)

    @property
    def error(self) -> str | None:
        return "; ".join(self.errors) if self.errors else None

    @property
    def label(self) -> str:
        if self.status == "running":
            return STEP_LABELS.get(self.step or "", "Syncing")
        return {"success": "Synced", "failed": "Sync failed"}.get(self.status, "Live")

    @property
    def summary(self) -> str:
        """A one-line result for the dashboard, e.g. "12 from Jira, 4 from sheet"."""
        parts = []
        api = self.results.get("api") or {}
        sheet = self.results.get("sheet") or {}
        if api.get("issues") is not None:
            parts.append(f"{api['issues']} from Jira")
        if sheet.get("inserted") is not None:
            parts.append(f"{sheet['inserted'] + sheet.get('updated', 0)} from sheet")
        return ", ".join(parts)

    @property
    def duration_seconds(self) -> float | None:
        if self.started_at is None:
            return None
        end = self.finished_at or datetime.now(timezone.utc)
        return round((end - self.started_at).total_seconds(), 1)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "step": self.step,
            "label": self.label,
            "summary": self.summary,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": self.duration_seconds,
            "error": self.error,
            "results": self.results,
        }


_lock = threading.Lock()
_state = RefreshState()


def get_state() -> RefreshState:
    return _state


def is_running() -> bool:
    return _state.status == "running"


def last_updated_at() -> datetime | None:
    """Best-effort timestamp for the topbar 'Last updated' label.

    Prefers the most recent completed refresh in this process; falls back to the
    in-memory bandwidth snapshot so a restart still shows when data was last built
    (once any page has warmed the cache).
    """
    candidates: list[datetime] = []
    if _state.finished_at is not None:
        candidates.append(_state.finished_at)
    try:
        from app.bandwidth.snapshot import peek_built_at

        built = peek_built_at()
        if built is not None:
            candidates.append(built)
    except Exception:
        logger.debug(
            "Could not read snapshot built_at for last-updated label", exc_info=True
        )
    if not candidates:
        return None
    return max(candidates)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _sync_api(state: RefreshState, *, full: bool) -> None:
    from app.services.sync import DEFAULT_SCOPE, sync_issues

    if not get_settings().jira_api_configured:
        state.results["api"] = {"skipped": "Jira API is not configured"}
        logger.warning("Refresh: skipping API sync, Jira credentials are missing")
        return
    # import_sheet=False: the sheet is a separate, individually reported step here.
    result = sync_issues(scope=DEFAULT_SCOPE, full=full, import_sheet=False)
    state.results["api"] = {
        "issues": result.issues,
        "comments": result.comments,
        "changelog_items": result.changelog_items,
        "api_requests": result.api_requests,
        "mode": result.mode,
    }


def _sync_sheet(state: RefreshState, sheet_path: str | None = None) -> None:
    from app.services.sheet_import import import_sheet_if_present

    stats = import_sheet_if_present(sheet_path)
    if stats is None:
        state.results["sheet"] = {"skipped": "No Google Sheet configured and no xlsx found"}
        return
    state.results["sheet"] = stats


def _score_bandwidth(state: RefreshState) -> None:
    from app.bandwidth.config import reload_bandwidth_config
    from app.bandwidth.history import persist_snapshots, week_ending_dates
    from app.db import session_scope
    from scripts.bw_classify import classify_all, seed_employees

    seeded = seed_employees()
    classified = classify_all()
    cfg = reload_bandwidth_config()
    weeks = int((cfg.get("baseline") or {}).get("weeks", 8)) + 4
    with session_scope() as session:
        written = persist_snapshots(session, week_ending_dates(weeks), cfg=cfg)
    state.results["bandwidth"] = {
        "employees_seeded": seeded,
        "snapshots": written,
        **classified,
    }


def _begin() -> RefreshState:
    """Claim the single refresh slot and publish a running state.

    Claiming happens on the caller's thread so that a UI polling immediately after the
    trigger sees `running` rather than a stale `idle`.
    """
    global _state

    if not _lock.acquire(blocking=False):
        raise RefreshBusy("A refresh is already running")
    _state = RefreshState(status="running", started_at=_now(), step="api")
    return _state


def start(**options: Any) -> RefreshState:
    """Kick off a refresh on a worker thread and return its running state."""
    state = _begin()
    # Daemon: a refresh is repeatable work, so it must never hold up shutdown.
    threading.Thread(
        target=_execute, args=(state,), kwargs=options, name="refresh", daemon=True
    ).start()
    return state


def run_refresh(**options: Any) -> RefreshState:
    """Run the whole pipeline and wait for it. Raises RefreshBusy if one is in flight."""
    state = _begin()
    _execute(state, **options)
    return state


def _step(state: RefreshState, name: str, work) -> None:
    """Run one step, recording a failure instead of raising.

    The steps are independent sources, so one being down is not a reason to skip the
    others: a Jira outage should still let the sheet through, and vice versa.
    """
    state.step = name
    try:
        work()
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        state.results[name] = {"error": message[:500]}
        state.errors.append(f"{STEP_LABELS[name]}: {message}"[:500])
        logger.exception("Refresh step %s failed", name)


def _execute(
    state: RefreshState,
    *,
    full: bool = False,
    include_api: bool = True,
    include_bandwidth: bool = True,
    sheet_path: str | None = None,
) -> None:
    logger.info("Refresh starting (full=%s)", full)
    try:
        if include_api:
            _step(state, "api", lambda: _sync_api(state, full=full))
        else:
            state.results["api"] = {"skipped": "Not requested"}

        _step(state, "sheet", lambda: _sync_sheet(state, sheet_path))

        if include_bandwidth:
            _step(state, "bandwidth", lambda: _score_bandwidth(state))
        else:
            state.results["bandwidth"] = {"skipped": "Not requested"}

        # The dashboard reads a cached snapshot; without this the new rows stay hidden.
        from app.bandwidth.snapshot import invalidate

        invalidate()

        state.status = "failed" if state.errors else "success"
        state.step = None
        logger.info(
            "Refresh %s in %ss: %s", state.status, state.duration_seconds, state.results
        )
    except Exception as exc:
        state.status = "failed"
        state.errors.append(f"{type(exc).__name__}: {exc}"[:500])
        logger.exception("Refresh failed outside a step")
    finally:
        state.finished_at = _now()
        _lock.release()
