from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    row_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    row_updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class SyncState(Base, TimestampMixin):
    """Where the incremental sync got to, per scope.

    `updated_cursor` is the newest `fields.updated` successfully stored. The next run
    asks Jira for everything changed at or after it (minus a small overlap), which is
    what makes the sync resumable and cheap.
    """

    __tablename__ = "jira_sync_state"

    scope: Mapped[str] = mapped_column(String(200), primary_key=True)
    jql: Mapped[str | None] = mapped_column(Text)
    updated_cursor: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issues_synced_total: Mapped[int] = mapped_column(BigInteger, default=0, nullable=False)


class SyncRun(Base, TimestampMixin):
    """One row per sync execution: an audit trail of what was fetched and any failure."""

    __tablename__ = "jira_sync_runs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    scope: Mapped[str | None] = mapped_column(String(200), index=True)
    mode: Mapped[str | None] = mapped_column(String(32))
    jql: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issues_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    comments_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    worklogs_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    changelog_items_seen: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    deletes_detected: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    api_requests: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="running", nullable=False)
    error: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (Index("ix_sync_runs_started", "started_at"),)


class JiraUser(Base, TimestampMixin):
    __tablename__ = "jira_users"

    account_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(255))
    email_address: Mapped[str | None] = mapped_column(String(320))
    active: Mapped[bool | None] = mapped_column(Boolean)
    account_type: Mapped[str | None] = mapped_column(String(50))
    time_zone: Mapped[str | None] = mapped_column(String(100))
    locale: Mapped[str | None] = mapped_column(String(50))
    avatar_urls: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class JiraProject(Base, TimestampMixin):
    __tablename__ = "jira_projects"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str | None] = mapped_column(String(64), index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    project_type_key: Mapped[str | None] = mapped_column(String(50))
    simplified: Mapped[bool | None] = mapped_column(Boolean)
    lead_account_id: Mapped[str | None] = mapped_column(String(128))
    avatar_urls: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class JiraField(Base, TimestampMixin):
    """Field metadata from /rest/api/3/field so customfield_* ids get human names."""

    __tablename__ = "jira_fields"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    custom: Mapped[bool | None] = mapped_column(Boolean)
    navigable: Mapped[bool | None] = mapped_column(Boolean)
    searchable: Mapped[bool | None] = mapped_column(Boolean)
    schema_type: Mapped[str | None] = mapped_column(String(100))
    schema_custom: Mapped[str | None] = mapped_column(String(255))
    clause_names: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class JiraIssue(Base, TimestampMixin):
    __tablename__ = "jira_issues"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    self_url: Mapped[str | None] = mapped_column(Text)

    project_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    project_key: Mapped[str | None] = mapped_column(String(64), index=True)

    issue_type_id: Mapped[str | None] = mapped_column(String(64))
    issue_type_name: Mapped[str | None] = mapped_column(String(128))
    is_subtask: Mapped[bool | None] = mapped_column(Boolean)

    summary: Mapped[str | None] = mapped_column(Text)
    description: Mapped[str | None] = mapped_column(Text)
    environment: Mapped[str | None] = mapped_column(Text)

    status_id: Mapped[str | None] = mapped_column(String(64))
    status_name: Mapped[str | None] = mapped_column(String(128), index=True)
    status_category_key: Mapped[str | None] = mapped_column(String(64))
    status_category_name: Mapped[str | None] = mapped_column(String(128))

    priority_id: Mapped[str | None] = mapped_column(String(64))
    priority_name: Mapped[str | None] = mapped_column(String(128))
    resolution_id: Mapped[str | None] = mapped_column(String(64))
    resolution_name: Mapped[str | None] = mapped_column(String(128))

    reporter_account_id: Mapped[str | None] = mapped_column(String(128), index=True)
    assignee_account_id: Mapped[str | None] = mapped_column(String(128), index=True)
    creator_account_id: Mapped[str | None] = mapped_column(String(128))

    parent_id: Mapped[int | None] = mapped_column(BigInteger)
    parent_key: Mapped[str | None] = mapped_column(String(64), index=True)
    epic_key: Mapped[str | None] = mapped_column(String(64), index=True)

    labels: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    components: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    fix_versions: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    affected_versions: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)

    story_points: Mapped[float | None] = mapped_column(Numeric(12, 3))
    sprints: Mapped[list[Any] | None] = mapped_column(JSONB)

    original_estimate_seconds: Mapped[int | None] = mapped_column(BigInteger)
    remaining_estimate_seconds: Mapped[int | None] = mapped_column(BigInteger)
    time_spent_seconds: Mapped[int | None] = mapped_column(BigInteger)

    votes: Mapped[int | None] = mapped_column(Integer)
    watches: Mapped[int | None] = mapped_column(Integer)

    due_date: Mapped[date | None] = mapped_column(Date)
    jira_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    jira_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_category_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    custom_fields: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    raw_fields: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_event_type: Mapped[str | None] = mapped_column(String(100))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JiraComment(Base, TimestampMixin):
    __tablename__ = "jira_comments"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    issue_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    author_account_id: Mapped[str | None] = mapped_column(String(128))
    update_author_account_id: Mapped[str | None] = mapped_column(String(128))
    body: Mapped[str | None] = mapped_column(Text)
    is_internal: Mapped[bool | None] = mapped_column(Boolean)
    visibility: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    jira_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    jira_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JiraChangelogItem(Base, TimestampMixin):
    """One row per changed field per transition — the issue's audit history."""

    __tablename__ = "jira_changelog_items"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    changelog_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    issue_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    author_account_id: Mapped[str | None] = mapped_column(String(128))
    field: Mapped[str | None] = mapped_column(String(255))
    field_id: Mapped[str | None] = mapped_column(String(128))
    field_type: Mapped[str | None] = mapped_column(String(64))
    from_value: Mapped[str | None] = mapped_column(Text)
    from_string: Mapped[str | None] = mapped_column(Text)
    to_value: Mapped[str | None] = mapped_column(Text)
    to_string: Mapped[str | None] = mapped_column(Text)
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("changelog_id", "field", name="uq_changelog_field"),
        Index("ix_changelog_issue_changed", "issue_id", "changed_at"),
    )


class JiraWorklog(Base, TimestampMixin):
    __tablename__ = "jira_worklogs"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    issue_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    author_account_id: Mapped[str | None] = mapped_column(String(128))
    comment: Mapped[str | None] = mapped_column(Text)
    time_spent_seconds: Mapped[int | None] = mapped_column(BigInteger)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    jira_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    jira_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JiraAttachment(Base, TimestampMixin):
    __tablename__ = "jira_attachments"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    issue_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    filename: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str | None] = mapped_column(String(255))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    author_account_id: Mapped[str | None] = mapped_column(String(128))
    content_url: Mapped[str | None] = mapped_column(Text)
    jira_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JiraIssueLink(Base, TimestampMixin):
    __tablename__ = "jira_issue_links"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    link_type_id: Mapped[str | None] = mapped_column(String(64))
    link_type_name: Mapped[str | None] = mapped_column(String(128))
    inward_issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    outward_issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class JiraSprint(Base, TimestampMixin):
    __tablename__ = "jira_sprints"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    name: Mapped[str | None] = mapped_column(String(255))
    state: Mapped[str | None] = mapped_column(String(50))
    board_id: Mapped[int | None] = mapped_column(BigInteger)
    goal: Mapped[str | None] = mapped_column(Text)
    start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    complete_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    raw: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class JiraIssueSprint(Base, TimestampMixin):
    """Issue-to-sprint membership, derived from the sprint custom field."""

    __tablename__ = "jira_issue_sprints"

    issue_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("jira_issues.id", ondelete="CASCADE"), primary_key=True
    )
    sprint_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)


# ---------------------------------------------------------------------------
# Bandwidth dashboard tables
# ---------------------------------------------------------------------------


class BwEmployee(Base, TimestampMixin):
    """Person tracked for bandwidth, with optional team assignment."""

    __tablename__ = "bw_employees"

    account_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    display_name: Mapped[str | None] = mapped_column(String(255))
    team_key: Mapped[str | None] = mapped_column(String(64), index=True)
    team_label: Mapped[str | None] = mapped_column(String(128))
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)


class BwIssueClass(Base, TimestampMixin):
    """Cached work-type classification for an issue (rules engine + overrides)."""

    __tablename__ = "bw_issue_class"

    issue_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    issue_key: Mapped[str | None] = mapped_column(String(64), index=True)
    work_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    confidence: Mapped[float | None] = mapped_column(Numeric(5, 3))
    matched_rule: Mapped[str | None] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(
        String(32), default="rules", nullable=False
    )  # rules | manual | seed
    manual_override: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    overridden_by: Mapped[str | None] = mapped_column(String(128))
    notes: Mapped[str | None] = mapped_column(Text)


class BwLoadSnapshot(Base, TimestampMixin):
    """Historical weekly load per person, used for personal baselines."""

    __tablename__ = "bw_load_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    account_id: Mapped[str] = mapped_column(String(128), nullable=False)
    load_points: Mapped[float] = mapped_column(Numeric(12, 3), nullable=False, default=0)
    ticket_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    breakdown: Mapped[dict[str, Any] | None] = mapped_column(JSONB)

    __table_args__ = (
        UniqueConstraint("as_of_date", "account_id", name="uq_bw_snapshot_date_user"),
        Index("ix_bw_snapshots_account_date", "account_id", "as_of_date"),
    )
