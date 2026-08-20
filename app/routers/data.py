from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import desc, func, select

from app.db import session_scope
from app.models import (
    JiraAttachment,
    JiraChangelogItem,
    JiraComment,
    JiraIssue,
    JiraWorklog,
    SyncRun,
)

router = APIRouter(prefix="/api", tags=["data"])


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {
        column.name: getattr(row, column.name) for column in row.__table__.columns
    }


@router.get("/issues")
def list_issues(
    project_key: str | None = None,
    status_name: str | None = None,
    assignee: str | None = None,
    include_deleted: bool = False,
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    stmt = select(JiraIssue).order_by(desc(JiraIssue.jira_updated_at))
    if project_key:
        stmt = stmt.where(JiraIssue.project_key == project_key)
    if status_name:
        stmt = stmt.where(JiraIssue.status_name == status_name)
    if assignee:
        stmt = stmt.where(JiraIssue.assignee_account_id == assignee)
    if not include_deleted:
        stmt = stmt.where(JiraIssue.deleted_at.is_(None))

    with session_scope() as session:
        total = session.execute(
            select(func.count()).select_from(stmt.subquery())
        ).scalar_one()
        rows = session.execute(stmt.limit(limit).offset(offset)).scalars().all()
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [_row_to_dict(row) for row in rows],
        }


@router.get("/issues/{issue_key}")
def get_issue(issue_key: str) -> dict[str, Any]:
    with session_scope() as session:
        issue = session.execute(
            select(JiraIssue).where(JiraIssue.key == issue_key.upper())
        ).scalar_one_or_none()
        if issue is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=f"{issue_key} not found"
            )
        comments = (
            session.execute(
                select(JiraComment)
                .where(JiraComment.issue_id == issue.id, JiraComment.deleted_at.is_(None))
                .order_by(JiraComment.jira_created_at)
            )
            .scalars()
            .all()
        )
        history = (
            session.execute(
                select(JiraChangelogItem)
                .where(JiraChangelogItem.issue_id == issue.id)
                .order_by(desc(JiraChangelogItem.changed_at))
            )
            .scalars()
            .all()
        )
        worklogs = (
            session.execute(
                select(JiraWorklog)
                .where(JiraWorklog.issue_id == issue.id, JiraWorklog.deleted_at.is_(None))
                .order_by(JiraWorklog.started_at)
            )
            .scalars()
            .all()
        )
        attachments = (
            session.execute(
                select(JiraAttachment).where(
                    JiraAttachment.issue_id == issue.id,
                    JiraAttachment.deleted_at.is_(None),
                )
            )
            .scalars()
            .all()
        )
        return {
            "issue": _row_to_dict(issue),
            "comments": [_row_to_dict(row) for row in comments],
            "changelog": [_row_to_dict(row) for row in history],
            "worklogs": [_row_to_dict(row) for row in worklogs],
            "attachments": [_row_to_dict(row) for row in attachments],
        }


@router.get("/stats")
def stats() -> dict[str, Any]:
    with session_scope() as session:
        by_status = session.execute(
            select(JiraIssue.status_name, func.count())
            .where(JiraIssue.deleted_at.is_(None))
            .group_by(JiraIssue.status_name)
            .order_by(desc(func.count()))
        ).all()
        last_run = session.execute(
            select(SyncRun).order_by(desc(SyncRun.id)).limit(1)
        ).scalar_one_or_none()
        return {
            "issues": session.execute(
                select(func.count()).select_from(JiraIssue).where(JiraIssue.deleted_at.is_(None))
            ).scalar_one(),
            "issues_deleted": session.execute(
                select(func.count())
                .select_from(JiraIssue)
                .where(JiraIssue.deleted_at.isnot(None))
            ).scalar_one(),
            "comments": session.execute(
                select(func.count()).select_from(JiraComment)
            ).scalar_one(),
            "changelog_items": session.execute(
                select(func.count()).select_from(JiraChangelogItem)
            ).scalar_one(),
            "issues_by_status": {name or "unknown": count for name, count in by_status},
            "last_sync": {
                "status": last_run.status,
                "mode": last_run.mode,
                "finished_at": last_run.finished_at,
                "issues_seen": last_run.issues_seen,
                "error": last_run.error,
            }
            if last_run
            else None,
        }
