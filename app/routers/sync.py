import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, status

from app.config import get_settings
from app.services import refresh as refresh_service
from app.services.sync import DEFAULT_SCOPE, sync_issues, sync_status

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/sync", tags=["sync"])


@router.get("/status")
def status_() -> dict[str, Any]:
    """Cursor position per scope plus the last ten runs."""
    return sync_status()


@router.post("/run", status_code=status.HTTP_202_ACCEPTED)
def run_sync(
    background_tasks: BackgroundTasks,
    full: bool = False,
    jql: str | None = None,
    scope: str = DEFAULT_SCOPE,
    reconcile_deletes: bool = False,
    max_issues: int | None = None,
) -> dict[str, Any]:
    """Trigger a sync in the background.

    Returns immediately; progress and the outcome are recorded in `jira_sync_runs` and
    visible via GET /api/sync/status.
    """
    if not get_settings().jira_api_configured:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Jira API not configured: set JIRA_BASE_URL, JIRA_EMAIL, JIRA_API_TOKEN",
        )

    def task() -> None:
        try:
            sync_issues(
                scope=scope,
                full=full,
                jql=jql,
                reconcile_deletes=reconcile_deletes,
                max_issues=max_issues,
            )
        except Exception:
            # Already recorded on the run row; swallow so the worker thread stays clean.
            logger.exception("Background sync failed")

    background_tasks.add_task(task)
    return {
        "status": "started",
        "scope": scope,
        "mode": "full" if full else "incremental",
    }


@router.post("/refresh", status_code=status.HTTP_202_ACCEPTED)
def run_refresh(full: bool = False) -> dict[str, Any]:
    """Sync the Jira API and the Google Sheet, then rescore bandwidth.

    Returns immediately; poll GET /api/sync/progress for the outcome.
    """
    try:
        refresh_service.start(full=full)
    except refresh_service.RefreshBusy as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from exc
    return {"status": "started", "mode": "full" if full else "incremental"}


@router.get("/progress")
def progress() -> dict[str, Any]:
    """State of the most recent refresh started by this process."""
    return refresh_service.get_state().as_dict()
