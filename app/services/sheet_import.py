"""Fill gaps the Jira REST token cannot browse, from the webhook spreadsheet.

The rows come from the live Google Sheet when it is configured, and from a downloaded
xlsx otherwise. Both sources produce the same row shape, so only the reader differs.

API-synced rows (anything whose last_event_type is not `sheet.import`) are never
overwritten. Sheet-owned rows are inserted or refreshed on every import.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import JiraIssue, JiraProject, JiraUser
from app.services.upserts import upsert
from app.utils import parse_date, parse_dt, to_float, to_int

logger = logging.getLogger(__name__)

SHEET_EVENT = "sheet.import"
_DONE_CATS = {"complete", "done", "closed", "deployed"}
_NEW_CATS = {"new", "to do", "to-do", "backlog"}


def resolve_sheet_path(explicit: str | Path | None = None) -> Path | None:
    """Return the xlsx to import, or None if nothing is configured/found."""
    if explicit:
        path = Path(explicit)
        return path if path.exists() else None
    settings = get_settings()
    configured = (settings.sheet_import_path or "").strip()
    if configured:
        path = Path(configured)
        return path if path.exists() else None
    candidates = sorted(
        Path(".").glob("Jira Capture*.xlsx"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _as_aware(value) -> datetime | None:
    parsed = parse_dt(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def _status_category(status: str | None, category: str | None) -> tuple[str | None, str | None]:
    raw = (category or status or "").strip()
    lower = raw.lower()
    if lower in _DONE_CATS or (status or "").lower() in {"done", "closed", "complete"}:
        return "done", category or "Done"
    if lower in _NEW_CATS:
        return "new", category or "To Do"
    if not raw:
        return None, None
    return "indeterminate", category or status


def _slug(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "unknown"


def _hours_to_seconds(value) -> int | None:
    hours = to_float(value)
    if hours is None:
        return None
    return int(hours * 3600)


def _split_labels(value) -> list[str] | None:
    if value is None or str(value).strip() == "":
        return None
    parts = [p.strip() for p in str(value).split(",") if p.strip()]
    return parts or None


def load_master_rows(path: Path) -> list[dict]:
    wb = load_workbook(path, read_only=True, data_only=True)
    if "Issue_Master" not in wb.sheetnames:
        raise ValueError(f"No Issue_Master sheet in {path}")
    ws = wb["Issue_Master"]
    rows = ws.iter_rows(values_only=True)
    header = [str(h).strip() if h else "" for h in next(rows)]
    idx = {name: i for i, name in enumerate(header)}

    def cell(row, name):
        i = idx.get(name)
        if i is None or i >= len(row):
            return None
        return row[i]

    out = []
    for row in rows:
        if not row:
            continue
        key = cell(row, "Issue_Key")
        if not key:
            continue
        out.append(
            {
                "key": str(key).strip(),
                "id": to_int(cell(row, "Issue_ID")),
                "project_key": (
                    str(cell(row, "Project_Key")).strip()
                    if cell(row, "Project_Key")
                    else None
                ),
                "project_name": cell(row, "Project_Name"),
                "issue_type_name": cell(row, "Issue_Type"),
                "priority_name": cell(row, "Priority"),
                "summary": cell(row, "Summary"),
                "assignee": cell(row, "Assignee"),
                "reporter": cell(row, "Reporter"),
                "creator": cell(row, "Creator"),
                "status_name": cell(row, "Status"),
                "status_category": cell(row, "Status_Category"),
                "labels": _split_labels(cell(row, "Labels")),
                "original_estimate_seconds": _hours_to_seconds(
                    cell(row, "Original_Estimate_Hours")
                ),
                "remaining_estimate_seconds": _hours_to_seconds(
                    cell(row, "Remaining_Estimate_Hours")
                ),
                "time_spent_seconds": _hours_to_seconds(cell(row, "Time_Spent_Hours")),
                "jira_created_at": _as_aware(cell(row, "Issue_Created_At")),
                "jira_updated_at": _as_aware(cell(row, "Issue_Updated_At")),
                "due_date": parse_date(cell(row, "Due_Date")),
                "resolution_name": cell(row, "Resolution"),
                "resolved_at": _as_aware(cell(row, "Resolution_Date")),
                "self_url": cell(row, "Issue_URL"),
            }
        )
    wb.close()
    return out


def ensure_user(session: Session, name: str | None, cache: dict[str, str]) -> str | None:
    if not name or str(name).strip() in {"", "Unassigned"}:
        return None
    display = str(name).strip()
    key = display.lower()
    if key in cache:
        return cache[key]
    existing = session.execute(
        select(JiraUser).where(func.lower(JiraUser.display_name) == key)
    ).scalar_one_or_none()
    if existing:
        cache[key] = existing.account_id
        return existing.account_id
    account_id = f"sheet:{_slug(display)}"
    upsert(
        session,
        JiraUser,
        {
            "account_id": account_id,
            "display_name": display,
            "active": True,
            "account_type": "atlassian",
        },
        ["account_id"],
        skip_none_update=True,
    )
    cache[key] = account_id
    return account_id


def _issue_values(row: dict, issue_id: int, assignee_id, reporter_id, creator_id) -> dict:
    cat_key, cat_name = _status_category(row["status_name"], row["status_category"])
    type_name = row["issue_type_name"]
    return {
        "id": issue_id,
        "key": row["key"],
        "self_url": row["self_url"],
        "project_key": row["project_key"],
        "issue_type_name": type_name,
        "is_subtask": bool(type_name and "sub" in str(type_name).lower()),
        "summary": row["summary"],
        "status_name": row["status_name"],
        "status_category_key": cat_key,
        "status_category_name": cat_name,
        "priority_name": row["priority_name"],
        "resolution_name": row["resolution_name"],
        "reporter_account_id": reporter_id,
        "assignee_account_id": assignee_id,
        "creator_account_id": creator_id,
        "labels": row["labels"],
        "original_estimate_seconds": row["original_estimate_seconds"],
        "remaining_estimate_seconds": row["remaining_estimate_seconds"],
        "time_spent_seconds": row["time_spent_seconds"],
        "due_date": row["due_date"],
        "jira_created_at": row["jira_created_at"],
        "jira_updated_at": row["jira_updated_at"],
        "resolved_at": row["resolved_at"],
        "deleted_at": None,
        "last_event_type": SHEET_EVENT,
        "last_event_at": datetime.now(timezone.utc),
    }


def import_master(path: Path, session: Session) -> dict[str, int]:
    return import_rows(load_master_rows(path), session)


def import_rows(rows: list[dict], session: Session) -> dict[str, int]:
    stats = {
        "seen": len(rows),
        "skipped_api": 0,
        "inserted": 0,
        "updated": 0,
        "projects": 0,
        "users": 0,
    }

    existing = {
        issue.key: issue
        for issue in session.execute(select(JiraIssue)).scalars().all()
        if issue.key
    }
    existing_ids = {issue.id for issue in existing.values()}
    next_id = (max(existing_ids) + 1) if existing_ids else 1

    user_cache: dict[str, str] = {
        (u.display_name or "").strip().lower(): u.account_id
        for u in session.execute(select(JiraUser)).scalars().all()
        if u.display_name
    }
    project_ids = {
        p.key: p.id
        for p in session.execute(select(JiraProject)).scalars().all()
        if p.key
    }
    next_project_id = (max(project_ids.values()) + 1) if project_ids else 1

    for row in rows:
        stored = existing.get(row["key"])
        if stored is not None and stored.last_event_type != SHEET_EVENT:
            stats["skipped_api"] += 1
            continue

        assignee_id = ensure_user(session, row["assignee"], user_cache)
        reporter_id = ensure_user(session, row["reporter"], user_cache)
        creator_id = ensure_user(session, row["creator"], user_cache)

        if row["project_key"] and row["project_key"] not in project_ids:
            pid = next_project_id
            next_project_id += 1
            upsert(
                session,
                JiraProject,
                {"id": pid, "key": row["project_key"], "name": row["project_name"]},
                ["id"],
                skip_none_update=True,
            )
            project_ids[row["project_key"]] = pid
            stats["projects"] += 1

        if stored is not None:
            issue_id = stored.id
            stats["updated"] += 1
        else:
            issue_id = row["id"]
            if issue_id is None or issue_id in existing_ids:
                while next_id in existing_ids:
                    next_id += 1
                issue_id = next_id
                next_id += 1
            existing_ids.add(issue_id)
            if issue_id >= next_id:
                next_id = issue_id + 1
            stats["inserted"] += 1

        upsert(
            session,
            JiraIssue,
            _issue_values(row, issue_id, assignee_id, reporter_id, creator_id),
            ["id"],
        )
        # Keep the in-memory map current so duplicate keys in the sheet update once.
        if stored is None:
            existing[row["key"]] = JiraIssue(id=issue_id, key=row["key"], last_event_type=SHEET_EVENT)

    stats["users"] = sum(1 for aid in user_cache.values() if str(aid).startswith("sheet:"))
    return stats


def import_google_sheet() -> dict[str, Any]:
    """Import the webhook sheet straight from the Google Sheets API."""
    from app.db import session_scope
    from app.services.google_sheet import fetch_master_rows

    settings = get_settings()
    logger.info(
        "Importing Google Sheet %s tab %s",
        settings.google_sheet_id, settings.google_sheet_tab,
    )
    rows = fetch_master_rows()
    with session_scope() as session:
        stats: dict[str, Any] = import_rows(rows, session)
    stats["source"] = "google_sheet"
    logger.info("Google Sheet import done: %s", stats)
    return stats


def import_xlsx_if_present(path: str | Path | None = None) -> dict[str, Any] | None:
    """Import a downloaded xlsx export. Returns None when no file is available."""
    resolved = resolve_sheet_path(path)
    if resolved is None:
        logger.info("Sheet import skipped: no Jira Capture xlsx found")
        return None
    from app.db import session_scope

    logger.info("Importing webhook sheet %s", resolved)
    with session_scope() as session:
        stats: dict[str, Any] = import_master(resolved, session)
    stats["source"] = f"xlsx:{resolved.name}"
    logger.info("Sheet import done: %s", stats)
    return stats


def import_sheet_if_present(path: str | Path | None = None) -> dict[str, Any] | None:
    """Import the webhook sheet from whichever source is available.

    The live Google Sheet wins when it is configured, because an xlsx on disk is only
    ever a stale hand-made copy of it. An explicit path forces the file.
    """
    settings = get_settings()
    if path is None and settings.google_sheet_configured:
        return import_google_sheet()
    return import_xlsx_if_present(path)
