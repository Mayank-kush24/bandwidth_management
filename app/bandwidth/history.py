"""Replay changelog to reconstruct weekly historical loads."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.bandwidth.classify import classify_issue, is_milestone_status
from app.bandwidth.config import load_bandwidth_config
from app.bandwidth.status import is_terminal_status
from app.bandwidth.weights import compute_ticket_weight
from app.models import (
    BwEmployee,
    BwIssueClass,
    BwLoadSnapshot,
    JiraChangelogItem,
    JiraIssue,
)


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def week_ending_dates(weeks: int, *, end: date | None = None) -> list[date]:
    """Return the last `weeks` Sundays (or today if mid-week), oldest first."""
    end = end or date.today()
    # Align to the most recent completed week ending on Sunday-ish: use end itself
    # as the newest as_of, then step back 7 days.
    dates = []
    cursor = end
    for _ in range(weeks):
        dates.append(cursor)
        cursor = cursor - timedelta(days=7)
    dates.reverse()
    return dates


def _build_issue_timeline(
    session: Session,
) -> dict[int, dict[str, Any]]:
    """For each issue: created, assignee history, status history, static fields."""
    issues = session.execute(
        select(JiraIssue).where(JiraIssue.deleted_at.is_(None))
    ).scalars().all()

    timelines: dict[int, dict[str, Any]] = {}
    for issue in issues:
        timelines[issue.id] = {
            "issue": issue,
            "assignee_events": [],  # (changed_at, to_account_id or None)
            "status_events": [],    # (changed_at, to_status_string)
            "status_cat_events": [],
        }

    # Assignee changelog: to_value is account id when present; to_string is display name.
    # Jira stores account id in to_value for assignee field.
    changelog = session.execute(
        select(JiraChangelogItem)
        .where(JiraChangelogItem.field.in_(["assignee", "status"]))
        .order_by(JiraChangelogItem.changed_at)
    ).scalars().all()

    for item in changelog:
        if item.issue_id not in timelines or item.changed_at is None:
            continue
        entry = timelines[item.issue_id]
        changed = _as_utc(item.changed_at)
        if item.field == "assignee":
            # Empty to_value / to_string means unassigned.
            account = item.to_value or None
            if account == "":
                account = None
            entry["assignee_events"].append((changed, account))
        elif item.field == "status":
            entry["status_events"].append((changed, item.to_string))

    return timelines


def _state_at(
    events: list[tuple[datetime, Any]],
    as_of: datetime,
    default: Any,
) -> Any:
    value = default
    for when, new_val in events:
        if when is not None and when <= as_of:
            value = new_val
        else:
            break
    return value


def _status_category_for_name(name: str | None, cfg: dict[str, Any] | None = None) -> str:
    if not name:
        return "new"
    if is_terminal_status(name, cfg):
        return "done"
    return "indeterminate"


def load_at_date(
    session: Session,
    as_of: date,
    *,
    cfg: dict[str, Any] | None = None,
    timelines: dict[int, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Reconstruct per-assignee load on as_of (end of day UTC).

    Returns {account_id: {load_points, ticket_count, breakdown}}.
    """
    cfg = cfg or load_bandwidth_config()
    as_of_dt = datetime(
        as_of.year, as_of.month, as_of.day, 23, 59, 59, tzinfo=timezone.utc
    )
    timelines = timelines or _build_issue_timeline(session)
    employees = {
        e.account_id: e
        for e in session.execute(select(BwEmployee)).scalars().all()
    }
    classes = {
        c.issue_id: c
        for c in session.execute(select(BwIssueClass)).scalars().all()
    }

    # Project last activity as of as_of (approximate: use current max updated,
    # but treat projects whose last update is after as_of as active then).
    # For historical dormant detection, use issue created/updated <= as_of.
    project_last: dict[str, datetime] = {}
    for entry in timelines.values():
        issue: JiraIssue = entry["issue"]
        created = _as_utc(issue.jira_created_at)
        if created and created > as_of_dt:
            continue
        key = issue.project_key
        if not key:
            continue
        updated = _as_utc(issue.jira_updated_at) or created
        if updated and updated > as_of_dt:
            updated = as_of_dt
        prev = project_last.get(key)
        if updated and (prev is None or updated > prev):
            project_last[key] = updated

    dormant_days = int((cfg.get("exclusions") or {}).get("dormant_project_days", 45))
    dormant_cutoff = as_of_dt - timedelta(days=dormant_days)
    dormant_projects = {
        k for k, last in project_last.items() if last < dormant_cutoff
    }

    loads: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"load_points": 0.0, "ticket_count": 0, "breakdown": defaultdict(float)}
    )

    for issue_id, entry in timelines.items():
        issue: JiraIssue = entry["issue"]
        created = _as_utc(issue.jira_created_at)
        if created is None or created > as_of_dt:
            continue

        # Resolve assignee at as_of: walk changelog; default to current if no events.
        default_assignee = issue.assignee_account_id
        # If there are assignee events, the state before the first event is unknown;
        # use the from-side by treating initial as whatever was set at creation —
        # approximate with current assignee if never changed, else None until first assign.
        assignee_events = entry["assignee_events"]
        if assignee_events:
            # Before first event, assume unassigned unless issue was created assigned
            # and never changed before as_of — use first event's prior by checking
            # whether any event is after as_of only.
            assignee = _state_at(assignee_events, as_of_dt, default_assignee)
            # If the first event is after as_of, current default may be wrong historically;
            # keep default_assignee as best effort (changelog incomplete for early state).
            if assignee_events[0][0] > as_of_dt:
                assignee = default_assignee
        else:
            assignee = default_assignee

        if not assignee:
            continue

        status_events = entry["status_events"]
        if status_events:
            status_name = _state_at(status_events, as_of_dt, issue.status_name)
            # Find when current status was entered
            status_since = created
            for when, to_status in status_events:
                if when <= as_of_dt:
                    status_since = when
                    status_name = to_status
                else:
                    break
        else:
            status_name = issue.status_name
            status_since = _as_utc(issue.status_category_changed_at) or created

        status_cat = _status_category_for_name(status_name, cfg)
        # Also treat resolved_at before as_of as done
        resolved = _as_utc(issue.resolved_at)
        if resolved and resolved <= as_of_dt:
            status_cat = "done"

        if status_cat == "done":
            continue
        if is_milestone_status(status_name, cfg):
            continue

        emp = employees.get(assignee)
        team_key = emp.team_key if emp else None
        cached = classes.get(issue_id)
        manual = cached.work_type if cached and cached.manual_override else None
        if cached and not cached.manual_override:
            work_type = cached.work_type
        else:
            work_type = classify_issue(
                summary=issue.summary,
                status_name=status_name,
                team_key=team_key,
                manual_work_type=manual,
                cfg=cfg,
            ).work_type

        project_dormant = bool(
            issue.project_key and issue.project_key in dormant_projects
        )
        detail = compute_ticket_weight(
            work_type=work_type,
            is_subtask=issue.is_subtask,
            issue_type_name=issue.issue_type_name,
            status_name=status_name,
            status_category_key=status_cat,
            status_changed_at=status_since,
            created_at=created,
            assignee_account_id=assignee,
            project_dormant=project_dormant,
            as_of=as_of_dt,
            cfg=cfg,
        )
        if detail.excluded:
            continue

        bucket = loads[assignee]
        bucket["load_points"] = round(bucket["load_points"] + detail.weight, 3)
        bucket["ticket_count"] += 1
        bucket["breakdown"][work_type] = round(
            bucket["breakdown"][work_type] + detail.weight, 3
        )

    # Convert nested defaultdicts
    result: dict[str, dict[str, Any]] = {}
    for aid, data in loads.items():
        result[aid] = {
            "load_points": data["load_points"],
            "ticket_count": data["ticket_count"],
            "breakdown": dict(data["breakdown"]),
        }
    return result


def persist_snapshots(
    session: Session,
    as_of_dates: list[date],
    *,
    cfg: dict[str, Any] | None = None,
) -> int:
    """Compute and upsert load snapshots for each date. Returns rows written."""
    cfg = cfg or load_bandwidth_config()
    timelines = _build_issue_timeline(session)
    written = 0
    for as_of in as_of_dates:
        loads = load_at_date(session, as_of, cfg=cfg, timelines=timelines)
        for account_id, data in loads.items():
            stmt = insert(BwLoadSnapshot).values(
                as_of_date=as_of,
                account_id=account_id,
                load_points=data["load_points"],
                ticket_count=data["ticket_count"],
                breakdown=data["breakdown"],
            )
            stmt = stmt.on_conflict_do_update(
                constraint="uq_bw_snapshot_date_user",
                set_={
                    "load_points": stmt.excluded.load_points,
                    "ticket_count": stmt.excluded.ticket_count,
                    "breakdown": stmt.excluded.breakdown,
                    "row_updated_at": datetime.now(timezone.utc),
                },
            )
            session.execute(stmt)
            written += 1
        # Also ensure people with zero load that week still get a row if they
        # are seeded employees (keeps baseline math honest).
        employees = session.execute(select(BwEmployee)).scalars().all()
        for emp in employees:
            if emp.account_id in loads:
                continue
            stmt = insert(BwLoadSnapshot).values(
                as_of_date=as_of,
                account_id=emp.account_id,
                load_points=0,
                ticket_count=0,
                breakdown={},
            )
            stmt = stmt.on_conflict_do_update(
                constraint="uq_bw_snapshot_date_user",
                set_={
                    "load_points": 0,
                    "ticket_count": 0,
                    "breakdown": {},
                    "row_updated_at": datetime.now(timezone.utc),
                },
            )
            session.execute(stmt)
            written += 1
    return written
