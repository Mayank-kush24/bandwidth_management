from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func, or_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.models import (
    JiraAttachment,
    JiraChangelogItem,
    JiraComment,
    JiraIssue,
    JiraIssueLink,
    JiraIssueSprint,
    JiraProject,
    JiraSprint,
    JiraUser,
    JiraWorklog,
)
from app.services.field_map import get_field_map
from app.utils import (
    adf_to_text,
    parse_date,
    parse_dt,
    parse_sprint_value,
    to_float,
    to_int,
)


def upsert(
    session: Session,
    model: type,
    values: dict[str, Any],
    keys: list[str],
    *,
    skip_none_update: bool = False,
    no_update: frozenset[str] = frozenset(),
    where: Any = None,
) -> None:
    """Insert a row, or update it on primary-key conflict.

    The INSERT always carries every value, so a first sighting is stored in full.
    `skip_none_update` then narrows only the UPDATE, which is what lets an abbreviated
    payload add what it knows without blanking columns it simply did not include.
    """
    stmt = pg_insert(model).values(**values)
    updates = {
        key: getattr(stmt.excluded, key)
        for key, value in values.items()
        if key not in keys
        and key not in no_update
        and not (skip_none_update and value is None)
    }
    if not updates:
        session.execute(stmt.on_conflict_do_nothing(index_elements=keys))
        return
    updates["row_updated_at"] = func.now()
    session.execute(
        stmt.on_conflict_do_update(index_elements=keys, set_=updates, where=where)
    )


def upsert_user(session: Session, user: dict[str, Any] | None) -> str | None:
    """Store a user reference. Partial payloads never wipe richer existing data."""
    if not user:
        return None
    account_id = user.get("accountId") or user.get("key") or user.get("name")
    if not account_id:
        return None
    upsert(
        session,
        JiraUser,
        {
            "account_id": account_id,
            "display_name": user.get("displayName"),
            "email_address": user.get("emailAddress"),
            "active": user.get("active"),
            "account_type": user.get("accountType"),
            "time_zone": user.get("timeZone"),
            "locale": user.get("locale"),
            "avatar_urls": user.get("avatarUrls"),
            "raw": user,
        },
        ["account_id"],
        skip_none_update=True,
    )
    return account_id


def upsert_project(session: Session, project: dict[str, Any] | None) -> None:
    project_id = to_int((project or {}).get("id"))
    if project_id is None:
        return
    upsert(
        session,
        JiraProject,
        {
            "id": project_id,
            "key": project.get("key"),
            "name": project.get("name"),
            "project_type_key": project.get("projectTypeKey"),
            "simplified": project.get("simplified"),
            "lead_account_id": upsert_user(session, project.get("lead")),
            "avatar_urls": project.get("avatarUrls"),
            "raw": project,
        },
        ["id"],
        skip_none_update=True,
    )


def upsert_sprint(session: Session, sprint: dict[str, Any]) -> int | None:
    sprint_id = sprint.get("id")
    if sprint_id is None:
        return None
    upsert(
        session,
        JiraSprint,
        {
            "id": sprint_id,
            "name": sprint.get("name"),
            "state": sprint.get("state"),
            "board_id": sprint.get("board_id"),
            "goal": sprint.get("goal"),
            "start_at": parse_dt(sprint.get("startDate")),
            "end_at": parse_dt(sprint.get("endDate")),
            "complete_at": parse_dt(sprint.get("completeDate")),
            "raw": sprint.get("raw"),
        },
        ["id"],
        skip_none_update=True,
    )
    return sprint_id


def upsert_issue(
    session: Session,
    issue: dict[str, Any],
    *,
    event_type: str | None = None,
    event_at: datetime | None = None,
    partial: bool = False,
) -> int | None:
    """Normalize an issue payload into `jira_issues` (plus related rows).

    Set `partial` for the abbreviated issue object attached to comment, worklog and
    attachment events: it holds only a handful of fields, so absent values mean
    "not included" rather than "cleared" and must not overwrite what we already have.
    A full `jira:issue_*` payload is authoritative, where a null genuinely means cleared.

    Stale-event guard: an update only lands if its `fields.updated` is at least as
    recent as what we already stored, so out-of-order deliveries cannot regress state.
    """
    issue_id = to_int(issue.get("id"))
    if issue_id is None:
        return None

    fields: dict[str, Any] = issue.get("fields") or {}
    project = fields.get("project") or {}
    issue_type = fields.get("issuetype") or fields.get("issueType") or {}
    status = fields.get("status") or {}
    status_category = status.get("statusCategory") or {}
    priority = fields.get("priority") or {}
    resolution = fields.get("resolution") or {}
    parent = fields.get("parent") or {}
    time_tracking = fields.get("timetracking") or {}
    field_map = get_field_map(session)

    upsert_project(session, project)

    custom_fields = {
        key: value for key, value in fields.items() if key.startswith("customfield_")
    }

    sprints_raw = field_map.first_value(fields, field_map.sprint_ids)
    if sprints_raw is None:
        sprints_raw = _detect_sprint_values(custom_fields)
    sprints = [
        s
        for s in (
            parse_sprint_value(v)
            for v in (sprints_raw if isinstance(sprints_raw, list) else [sprints_raw])
        )
        if s
    ]

    epic_key = field_map.first_value(fields, field_map.epic_link_ids)
    if not isinstance(epic_key, str):
        epic_key = None
    if not epic_key and (parent.get("fields") or {}).get("issuetype", {}).get(
        "name"
    ) == "Epic":
        epic_key = parent.get("key")

    values = {
        "id": issue_id,
        "key": issue.get("key"),
        "self_url": issue.get("self"),
        "project_id": to_int(project.get("id")),
        "project_key": project.get("key"),
        "issue_type_id": issue_type.get("id"),
        "issue_type_name": issue_type.get("name"),
        "is_subtask": issue_type.get("subtask"),
        "summary": fields.get("summary"),
        "description": adf_to_text(fields.get("description")),
        "environment": adf_to_text(fields.get("environment")),
        "status_id": status.get("id"),
        "status_name": status.get("name"),
        "status_category_key": status_category.get("key"),
        "status_category_name": status_category.get("name"),
        "priority_id": priority.get("id"),
        "priority_name": priority.get("name"),
        "resolution_id": resolution.get("id"),
        "resolution_name": resolution.get("name"),
        "reporter_account_id": upsert_user(session, fields.get("reporter")),
        "assignee_account_id": upsert_user(session, fields.get("assignee")),
        "creator_account_id": upsert_user(session, fields.get("creator")),
        "parent_id": to_int(parent.get("id")),
        "parent_key": parent.get("key"),
        "epic_key": epic_key,
        "labels": fields.get("labels") if partial else (fields.get("labels") or []),
        "components": fields.get("components"),
        "fix_versions": fields.get("fixVersions"),
        "affected_versions": fields.get("versions"),
        "story_points": to_float(field_map.first_value(fields, field_map.story_point_ids)),
        "sprints": sprints or None,
        "original_estimate_seconds": to_int(
            fields.get("timeoriginalestimate") or time_tracking.get("originalEstimateSeconds")
        ),
        "remaining_estimate_seconds": to_int(
            fields.get("timeestimate") or time_tracking.get("remainingEstimateSeconds")
        ),
        "time_spent_seconds": to_int(
            fields.get("timespent") or time_tracking.get("timeSpentSeconds")
        ),
        "votes": to_int((fields.get("votes") or {}).get("votes")),
        "watches": to_int((fields.get("watches") or {}).get("watchCount")),
        "due_date": parse_date(fields.get("duedate")),
        "jira_created_at": parse_dt(fields.get("created")),
        "jira_updated_at": parse_dt(fields.get("updated")),
        "resolved_at": parse_dt(fields.get("resolutiondate")),
        "status_category_changed_at": parse_dt(fields.get("statuscategorychangedate")),
        "custom_fields": custom_fields or None,
        "raw_fields": fields,
        "last_event_at": event_at,
        "last_event_type": event_type,
        "deleted_at": None,
    }

    incoming_updated = values["jira_updated_at"]
    guard = None
    if incoming_updated is not None:
        guard = or_(
            JiraIssue.jira_updated_at.is_(None),
            JiraIssue.jira_updated_at <= incoming_updated,
        )

    upsert(
        session,
        JiraIssue,
        values,
        ["id"],
        skip_none_update=partial,
        # A sparse payload's JSONB copies are poorer than what a full event already
        # stored, so keep the existing ones rather than replacing them.
        no_update=frozenset({"raw_fields", "custom_fields"}) if partial else frozenset(),
        where=guard,
    )

    for sprint in sprints:
        sprint_id = upsert_sprint(session, sprint)
        if sprint_id is not None:
            upsert(
                session,
                JiraIssueSprint,
                {"issue_id": issue_id, "sprint_id": sprint_id},
                ["issue_id", "sprint_id"],
            )

    for link in fields.get("issuelinks") or []:
        _upsert_issue_link(session, link, issue.get("key"))

    for attachment in fields.get("attachment") or []:
        upsert_attachment(session, attachment, issue_id, issue.get("key"))

    comment_container = fields.get("comment") or {}
    for comment in comment_container.get("comments") or []:
        upsert_comment(session, comment, issue_id, issue.get("key"))

    worklog_container = fields.get("worklog") or {}
    for worklog in worklog_container.get("worklogs") or []:
        upsert_worklog(session, worklog, issue_id, issue.get("key"))

    return issue_id


def _detect_sprint_values(custom_fields: dict[str, Any]) -> Any:
    """Locate the sprint field by shape when field metadata has not been synced."""
    for value in custom_fields.values():
        if isinstance(value, list) and value:
            first = value[0]
            if isinstance(first, str) and "greenhopper.service.sprint.Sprint" in first:
                return value
            if isinstance(first, dict) and "id" in first and (
                "state" in first or "boardId" in first
            ):
                return value
    return None


def _upsert_issue_link(
    session: Session, link: dict[str, Any], current_key: str | None
) -> None:
    link_id = to_int(link.get("id"))
    if link_id is None:
        return
    link_type = link.get("type") or {}
    inward = (link.get("inwardIssue") or {}).get("key")
    outward = (link.get("outwardIssue") or {}).get("key")
    upsert(
        session,
        JiraIssueLink,
        {
            "id": link_id,
            "link_type_id": link_type.get("id"),
            "link_type_name": link_type.get("name"),
            "inward_issue_key": inward or current_key,
            "outward_issue_key": outward or current_key,
            "raw": link,
        },
        ["id"],
    )


def upsert_changelog_item(
    session: Session,
    *,
    changelog_id: int | None,
    issue_id: int | None,
    issue_key: str | None,
    author_account_id: str | None,
    item: dict[str, Any],
    changed_at: datetime | None,
) -> None:
    """Store one field change from an issue's history.

    Keyed on (changelog_id, field) so re-reading an issue's history — which happens on
    every full sync — updates rather than duplicates.
    """
    values = {
        "changelog_id": changelog_id,
        "issue_id": issue_id,
        "issue_key": issue_key,
        "author_account_id": author_account_id,
        "field": item.get("field"),
        "field_id": item.get("fieldId"),
        "field_type": item.get("fieldtype"),
        "from_value": _as_text(item.get("from")),
        "from_string": _as_text(item.get("fromString")),
        "to_value": _as_text(item.get("to")),
        "to_string": _as_text(item.get("toString")),
        "changed_at": changed_at,
    }
    stmt = pg_insert(JiraChangelogItem).values(**values)
    if changelog_id is None:
        # Without a history id there is nothing stable to deduplicate on.
        session.execute(stmt)
        return
    session.execute(
        stmt.on_conflict_do_update(
            constraint="uq_changelog_field",
            set_={
                key: getattr(stmt.excluded, key)
                for key in values
                if key not in ("changelog_id", "field")
            },
        )
    )


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    return value if isinstance(value, str) else str(value)


def upsert_comment(
    session: Session,
    comment: dict[str, Any],
    issue_id: int | None,
    issue_key: str | None,
) -> None:
    comment_id = to_int(comment.get("id"))
    if comment_id is None:
        return
    upsert(
        session,
        JiraComment,
        {
            "id": comment_id,
            "issue_id": issue_id,
            "issue_key": issue_key,
            "author_account_id": upsert_user(session, comment.get("author")),
            "update_author_account_id": upsert_user(session, comment.get("updateAuthor")),
            "body": adf_to_text(comment.get("body")),
            "is_internal": comment.get("jsdPublic") is False,
            "visibility": comment.get("visibility"),
            "jira_created_at": parse_dt(comment.get("created")),
            "jira_updated_at": parse_dt(comment.get("updated")),
            "raw": comment,
            "deleted_at": None,
        },
        ["id"],
    )


def upsert_worklog(
    session: Session,
    worklog: dict[str, Any],
    issue_id: int | None,
    issue_key: str | None,
) -> None:
    worklog_id = to_int(worklog.get("id"))
    if worklog_id is None:
        return
    upsert(
        session,
        JiraWorklog,
        {
            "id": worklog_id,
            "issue_id": issue_id or to_int(worklog.get("issueId")),
            "issue_key": issue_key,
            "author_account_id": upsert_user(session, worklog.get("author")),
            "comment": adf_to_text(worklog.get("comment")),
            "time_spent_seconds": to_int(worklog.get("timeSpentSeconds")),
            "started_at": parse_dt(worklog.get("started")),
            "jira_created_at": parse_dt(worklog.get("created")),
            "jira_updated_at": parse_dt(worklog.get("updated")),
            "raw": worklog,
            "deleted_at": None,
        },
        ["id"],
    )


def upsert_attachment(
    session: Session,
    attachment: dict[str, Any],
    issue_id: int | None,
    issue_key: str | None,
) -> None:
    attachment_id = to_int(attachment.get("id"))
    if attachment_id is None:
        return
    upsert(
        session,
        JiraAttachment,
        {
            "id": attachment_id,
            "issue_id": issue_id,
            "issue_key": issue_key,
            "filename": attachment.get("filename"),
            "mime_type": attachment.get("mimeType"),
            "size_bytes": to_int(attachment.get("size")),
            "author_account_id": upsert_user(session, attachment.get("author")),
            "content_url": attachment.get("content"),
            "jira_created_at": parse_dt(attachment.get("created")),
            "raw": attachment,
            "deleted_at": None,
        },
        ["id"],
    )


def soft_delete(session: Session, model: type, row_id: int | None) -> None:
    if row_id is None:
        return
    session.execute(
        update(model)
        .where(model.id == row_id)
        .values(deleted_at=datetime.now(timezone.utc))
    )
