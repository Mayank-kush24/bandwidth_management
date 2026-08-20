import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import session_scope
from app.models import JiraIssue, SyncRun, SyncState
from app.services import upserts
from app.services.jira_client import JiraClient
from app.utils import parse_dt, to_int

logger = logging.getLogger(__name__)

DEFAULT_SCOPE = "default"


@dataclass
class SyncResult:
    scope: str
    mode: str
    jql: str
    cursor_before: datetime | None = None
    cursor_after: datetime | None = None
    issues: int = 0
    comments: int = 0
    worklogs: int = 0
    changelog_items: int = 0
    deletes: int = 0
    api_requests: int = 0
    status: str = "running"
    error: str | None = None
    keys: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        data = {
            "scope": self.scope,
            "mode": self.mode,
            "jql": self.jql,
            "cursor_before": self.cursor_before,
            "cursor_after": self.cursor_after,
            "issues": self.issues,
            "comments": self.comments,
            "worklogs": self.worklogs,
            "changelog_items": self.changelog_items,
            "deletes": self.deletes,
            "api_requests": self.api_requests,
            "status": self.status,
            "error": self.error,
        }
        return data


# Jira Cloud rejects a query with no search restriction ("Unbounded JQL queries are not
# allowed here"), so an unscoped first run needs a clause that still matches everything.
_MATCH_ALL_CLAUSE = 'created >= "1970/01/01"'


def build_jql(base_jql: str, since: datetime | None) -> str:
    """Compose the incremental query.

    JQL's `updated` comparison has minute granularity and is evaluated in the Jira
    account's timezone, so `since` is formatted as an offset-free local timestamp and
    the caller applies an overlap window to absorb the rounding.
    """
    clauses = []
    if base_jql:
        clauses.append(f"({base_jql})")
    if since is not None:
        clauses.append(f'updated >= "{since.strftime("%Y/%m/%d %H:%M")}"')
    if not clauses:
        clauses.append(_MATCH_ALL_CLAUSE)
    jql = " AND ".join(clauses)
    if "order by" not in jql.lower():
        jql += " ORDER BY updated ASC"
    return jql


def _get_state(session: Session, scope: str) -> SyncState | None:
    return session.get(SyncState, scope)


def _sub_resource_totals(fields: dict[str, Any]) -> tuple[bool, bool]:
    """Whether the search response truncated comments or worklogs.

    A search response embeds only the first page of each. Missing this is how a sync
    silently loses the 21st comment on a ticket.
    """
    comment = fields.get("comment") or {}
    worklog = fields.get("worklog") or {}
    comments_truncated = to_int(comment.get("total")) is not None and to_int(
        comment.get("total")
    ) > len(comment.get("comments") or [])
    worklogs_truncated = to_int(worklog.get("total")) is not None and to_int(
        worklog.get("total")
    ) > len(worklog.get("worklogs") or [])
    return comments_truncated, worklogs_truncated


def _store_changelog(
    session: Session,
    histories: Iterable[dict[str, Any]],
    issue_id: int | None,
    issue_key: str | None,
) -> int:
    stored = 0
    for history in histories:
        author = upserts.upsert_user(session, history.get("author"))
        changed_at = parse_dt(history.get("created"))
        history_id = to_int(history.get("id"))
        for item in history.get("items") or []:
            upserts.upsert_changelog_item(
                session,
                changelog_id=history_id,
                issue_id=issue_id,
                issue_key=issue_key,
                author_account_id=author,
                item=item,
                changed_at=changed_at,
            )
            stored += 1
    return stored


def sync_issues(
    scope: str = DEFAULT_SCOPE,
    *,
    full: bool = False,
    since: datetime | None = None,
    jql: str | None = None,
    reconcile_deletes: bool = False,
    max_issues: int | None = None,
    import_sheet: bool | None = None,
) -> SyncResult:
    """Pull everything that changed since the last run and store it.

    `full` ignores the stored cursor and re-reads the whole scope. Because every write
    is an idempotent upsert, a full run repairs any drift without duplicating rows.

    `import_sheet` controls the webhook-sheet fallback after a successful API sync.
    `None` follows `SHEET_IMPORT_ENABLED`; refresh passes `False` because it runs the
    sheet as its own step.
    """
    settings = get_settings()
    base_jql = jql if jql is not None else settings.base_jql()
    limit = settings.sync_max_issues if max_issues is None else max_issues

    with session_scope() as session:
        state = _get_state(session, scope)
        cursor_before = None if full else (since or (state.updated_cursor if state else None))

    effective_since = cursor_before
    if effective_since is not None and settings.sync_overlap_minutes:
        effective_since -= timedelta(minutes=settings.sync_overlap_minutes)

    query = build_jql(base_jql, effective_since)
    result = SyncResult(
        scope=scope,
        mode="full" if full else "incremental",
        jql=query,
        cursor_before=cursor_before,
    )
    run_id = _start_run(result)
    logger.info("Sync %s starting: %s", scope, query)

    newest_updated = cursor_before
    try:
        with JiraClient() as client:
            for issue in client.search(query, page_size=settings.sync_page_size):
                with session_scope() as session:
                    issue_id = upserts.upsert_issue(
                        session, issue, event_type="api_sync", event_at=_now()
                    )
                    issue_key = issue.get("key")
                    fields = issue.get("fields") or {}

                    histories = (issue.get("changelog") or {}).get("histories") or []
                    result.changelog_items += _store_changelog(
                        session, histories, issue_id, issue_key
                    )

                    comments_truncated, worklogs_truncated = _sub_resource_totals(fields)
                    result.comments += len((fields.get("comment") or {}).get("comments") or [])
                    result.worklogs += len((fields.get("worklog") or {}).get("worklogs") or [])

                if issue_key and (
                    comments_truncated or worklogs_truncated or _changelog_truncated(issue)
                ):
                    result.comments += _top_up_comments(
                        client, issue_key, issue_id, comments_truncated
                    )
                    result.worklogs += _top_up_worklogs(
                        client, issue_key, issue_id, worklogs_truncated
                    )
                    if _changelog_truncated(issue):
                        with session_scope() as session:
                            result.changelog_items += _store_changelog(
                                session, client.changelog(issue_key), issue_id, issue_key
                            )

                result.issues += 1
                updated = parse_dt(fields.get("updated"))
                if updated and (newest_updated is None or updated > newest_updated):
                    newest_updated = updated

                if result.issues % 50 == 0:
                    logger.info("  %s issues synced", result.issues)
                if limit and result.issues >= limit:
                    logger.info("Reached max_issues limit of %s", limit)
                    break

            if reconcile_deletes:
                result.deletes = _reconcile_deletes(client, base_jql)

            result.api_requests = client.requests_made

        result.cursor_after = newest_updated
        result.status = "success"
    except Exception as exc:
        result.status = "failed"
        result.error = f"{type(exc).__name__}: {exc}"[:4000]
        logger.exception("Sync %s failed", scope)
        _finish_run(run_id, result)
        raise
    else:
        _save_state(scope, query, newest_updated, result.issues)
        _finish_run(run_id, result)
        logger.info(
            "Sync %s done: %s issues, %s comments, %s changelog items, %s API calls",
            scope, result.issues, result.comments, result.changelog_items, result.api_requests,
        )
        do_sheet = (
            settings.sheet_import_enabled if import_sheet is None else import_sheet
        )
        if do_sheet:
            try:
                from app.services.sheet_import import import_sheet_if_present

                import_sheet_if_present()
            except Exception:
                logger.exception("Webhook sheet import failed; API sync was kept")
    return result


def _changelog_truncated(issue: dict[str, Any]) -> bool:
    changelog = issue.get("changelog") or {}
    total = to_int(changelog.get("total"))
    return total is not None and total > len(changelog.get("histories") or [])


def _top_up_comments(
    client: JiraClient, issue_key: str, issue_id: int | None, truncated: bool
) -> int:
    if not truncated:
        return 0
    stored = 0
    with session_scope() as session:
        for comment in client.comments(issue_key):
            upserts.upsert_comment(session, comment, issue_id, issue_key)
            stored += 1
    return stored


def _top_up_worklogs(
    client: JiraClient, issue_key: str, issue_id: int | None, truncated: bool
) -> int:
    if not truncated:
        return 0
    stored = 0
    with session_scope() as session:
        for worklog in client.worklogs(issue_key):
            upserts.upsert_worklog(session, worklog, issue_id, issue_key)
            stored += 1
    return stored


def _reconcile_deletes(client: JiraClient, base_jql: str) -> int:
    """Mark issues that Jira no longer returns as deleted.

    Polling cannot observe a deletion directly: the issue simply stops appearing. This
    compares the full set of keys in scope against what we have stored, so it costs a
    key-only scan of the scope and should run occasionally, not every sync.
    """
    live_keys = set(client.issue_keys(base_jql or "order by updated ASC"))
    if not live_keys:
        logger.warning("Deletion reconciliation skipped: Jira returned no keys for scope")
        return 0

    with session_scope() as session:
        stmt = select(JiraIssue.id, JiraIssue.key).where(JiraIssue.deleted_at.is_(None))
        stored = session.execute(stmt).all()
        missing = [row.id for row in stored if row.key not in live_keys]
        if not missing:
            return 0
        session.execute(
            update(JiraIssue)
            .where(JiraIssue.id.in_(missing))
            .values(deleted_at=_now(), last_event_type="api_sync_delete")
        )
    logger.info("Marked %s issue(s) as deleted", len(missing))
    return len(missing)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _start_run(result: SyncResult) -> int:
    with session_scope() as session:
        run = SyncRun(
            scope=result.scope,
            mode=result.mode,
            jql=result.jql,
            started_at=_now(),
            cursor_before=result.cursor_before,
            status="running",
        )
        session.add(run)
        session.flush()
        return run.id


def _finish_run(run_id: int, result: SyncResult) -> None:
    with session_scope() as session:
        session.execute(
            update(SyncRun)
            .where(SyncRun.id == run_id)
            .values(
                finished_at=_now(),
                cursor_after=result.cursor_after,
                issues_seen=result.issues,
                comments_seen=result.comments,
                worklogs_seen=result.worklogs,
                changelog_items_seen=result.changelog_items,
                deletes_detected=result.deletes,
                api_requests=result.api_requests,
                status=result.status,
                error=result.error,
            )
        )


def _save_state(
    scope: str, jql: str, cursor: datetime | None, issues_synced: int
) -> None:
    with session_scope() as session:
        state = session.get(SyncState, scope)
        now = _now()
        if state is None:
            session.add(
                SyncState(
                    scope=scope,
                    jql=jql,
                    updated_cursor=cursor,
                    last_run_at=now,
                    last_success_at=now,
                    issues_synced_total=issues_synced,
                )
            )
            return
        state.jql = jql
        state.last_run_at = now
        state.last_success_at = now
        state.issues_synced_total = (state.issues_synced_total or 0) + issues_synced
        # Never move the cursor backwards; a bounded or filtered run must not cause the
        # next incremental sync to skip changes it never looked at.
        if cursor and (state.updated_cursor is None or cursor > state.updated_cursor):
            state.updated_cursor = cursor


def sync_status() -> dict[str, Any]:
    with session_scope() as session:
        states = session.execute(select(SyncState)).scalars().all()
        recent = (
            session.execute(select(SyncRun).order_by(SyncRun.id.desc()).limit(10))
            .scalars()
            .all()
        )
        issue_count = session.execute(
            select(func.count()).select_from(JiraIssue).where(JiraIssue.deleted_at.is_(None))
        ).scalar_one()
        return {
            "issues_stored": issue_count,
            "scopes": [
                {
                    "scope": s.scope,
                    "jql": s.jql,
                    "updated_cursor": s.updated_cursor,
                    "last_success_at": s.last_success_at,
                    "issues_synced_total": s.issues_synced_total,
                }
                for s in states
            ],
            "recent_runs": [
                {
                    "id": r.id,
                    "mode": r.mode,
                    "status": r.status,
                    "started_at": r.started_at,
                    "finished_at": r.finished_at,
                    "issues_seen": r.issues_seen,
                    "api_requests": r.api_requests,
                    "error": r.error,
                }
                for r in recent
            ],
        }
