"""One scored view of the world, cached in the process and shared by every page.

Scoring the open backlog is pure computation over data that only changes when a
sync (or an override) writes to Postgres. Rebuilding it per request meant every
page paid for the whole backlog again, so instead we build it once and hand the
same object to each request until the underlying rows move.

Freshness is checked with `_fingerprint`, a single round trip of counts and
`max(updated)` timestamps. That check is itself throttled to `RECHECK_SECONDS`,
so a burst of requests (a user typing in the search box) touches the database
zero times. Writers that need their change reflected immediately call
`invalidate()`.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.bandwidth.config import (
    config_fingerprint,
    is_hidden_person,
    load_bandwidth_config,
)
from app.bandwidth.engine import (
    NO_PROJECT_KEY,
    NO_PROJECT_LABEL,
    PersonBandwidth,
    ProjectBandwidth,
    ScoredTicket,
    TicketStats,
    people_from_tickets,
    projects_from_tickets,
    score_open_tickets,
    ticket_stats_from_tickets,
)

# How long a snapshot is trusted before we ask the database whether it moved.
RECHECK_SECONDS = 5.0

UNASSIGNED = "__unassigned__"

_FINGERPRINT_SQL = text(
    """
    select
      (select count(*) from jira_issues
        where deleted_at is null and status_category_key != 'done'),
      (select max(jira_updated_at) from jira_issues),
      (select max(row_updated_at) from jira_issues),
      (select count(*) from bw_issue_class),
      (select max(row_updated_at) from bw_issue_class),
      (select count(*) from bw_employees),
      (select max(row_updated_at) from bw_employees),
      (select count(*) from bw_load_snapshots),
      (select max(as_of_date) from bw_load_snapshots)
    """
)


@dataclass
class Facet:
    key: str
    label: str
    count: int


@dataclass
class Snapshot:
    """Everything the dashboard needs, already scored.

    `tickets` holds every open ticket including the ones excluded from load,
    newest first, so pages only ever filter and slice.
    """

    fingerprint: tuple[Any, ...]
    built_at: datetime
    build_ms: float
    tickets: list[ScoredTicket]
    people: list[PersonBandwidth]
    search_blobs: list[str]
    work_type_facets: list[Facet]
    assignee_facets: list[Facet]
    project_facets: list[Facet]
    names: dict[str, str]
    _stats: dict[str | None, TicketStats] = field(default_factory=dict)
    _projects: dict[str | None, list[ProjectBandwidth]] = field(default_factory=dict)
    _triage: dict[str, list[ScoredTicket]] | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def total_open(self) -> int:
        return len(self.tickets)

    @property
    def person_of(self) -> dict[str, PersonBandwidth]:
        return {p.account_id: p for p in self.people}

    def person(self, account_id: str) -> PersonBandwidth | None:
        for person in self.people:
            if person.account_id == account_id:
                return person
        return None

    def roster(self, *, team: str | None = None) -> list[PersonBandwidth]:
        if not team:
            return self.people
        return [p for p in self.people if p.team_key == team]

    def stats(self, *, team: str | None = None) -> TicketStats:
        with self._lock:
            cached = self._stats.get(team)
            if cached is None:
                cached = ticket_stats_from_tickets(self.tickets, team=team)
                self._stats[team] = cached
            return cached

    def projects(self, *, team: str | None = None) -> list[ProjectBandwidth]:
        with self._lock:
            cached = self._projects.get(team)
            if cached is None:
                cached = projects_from_tickets(self.tickets, self.people, team=team)
                self._projects[team] = cached
            return cached

    def project(self, project_key: str) -> ProjectBandwidth | None:
        for project in self.projects():
            if project.project_key == project_key:
                return project
        return None

    def triage(self) -> dict[str, list[ScoredTicket]]:
        with self._lock:
            if self._triage is None:
                groups: dict[str, list[ScoredTicket]] = {
                    "dormant_project": [],
                    "milestone_status": [],
                    "unassigned": [],
                    "other_excluded": [],
                }
                for t in self.tickets:
                    if not t.weight_detail.excluded:
                        continue
                    reason = t.weight_detail.exclude_reason or "other_excluded"
                    groups.get(reason, groups["other_excluded"]).append(t)
                self._triage = groups
            return self._triage

    def search(
        self,
        *,
        work_type: str | None = None,
        team: str | None = None,
        project: str | None = None,
        assignee: str | None = None,
        state: str = "all",
        q: str | None = None,
    ) -> list[ScoredTicket]:
        """Filter the pre-sorted ticket list. Pure in-memory work."""
        needle = (q or "").strip().lower()
        out: list[ScoredTicket] = []
        for ticket, blob in zip(self.tickets, self.search_blobs):
            detail = ticket.weight_detail
            if work_type and ticket.work_type != work_type:
                continue
            if team and ticket.team_key != team:
                continue
            if project == NO_PROJECT_KEY:
                if ticket.project_key:
                    continue
            elif project and ticket.project_key != project:
                continue
            if assignee == UNASSIGNED:
                if ticket.assignee_account_id:
                    continue
            elif assignee and ticket.assignee_account_id != assignee:
                continue
            if state == "counted" and detail.excluded:
                continue
            if state == "excluded" and not detail.excluded:
                continue
            if state == "stuck" and (not detail.stuck or detail.excluded):
                continue
            if needle and needle not in blob:
                continue
            out.append(ticket)
        return out


_cache: Snapshot | None = None
_checked_at: float = 0.0
_build_lock = threading.Lock()


def _fingerprint(session: Session) -> tuple[Any, ...]:
    row = session.execute(_FINGERPRINT_SQL).one()
    return tuple(row) + config_fingerprint()


def _build(
    session: Session, fingerprint: tuple[Any, ...], cfg: dict[str, Any]
) -> Snapshot:
    started = time.perf_counter()
    tickets = score_open_tickets(
        session, include_excluded=True, cfg=cfg, resolve_names=True
    )
    tickets = [
        t
        for t in tickets
        if not is_hidden_person(
            display_name=t.assignee_name,
            account_id=t.assignee_account_id,
            cfg=cfg,
        )
    ]
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    tickets.sort(key=lambda t: t.updated_at or epoch, reverse=True)
    people = people_from_tickets(session, tickets, cfg=cfg)

    work_types: dict[str, Facet] = {}
    assignees: dict[str, Facet] = {}
    projects: dict[str, Facet] = {}
    names: dict[str, str] = {}
    blobs: list[str] = []
    for t in tickets:
        blobs.append(f"{t.issue_key or ''} {t.summary or ''}".lower())
        project_key = t.project_key or NO_PROJECT_KEY
        project = projects.get(project_key)
        if project is None:
            projects[project_key] = Facet(
                project_key,
                t.project_name or t.project_key or NO_PROJECT_LABEL,
                1,
            )
        else:
            project.count += 1
        facet = work_types.get(t.work_type)
        if facet is None:
            work_types[t.work_type] = Facet(t.work_type, t.work_type_label, 1)
        else:
            facet.count += 1

        key = t.assignee_account_id or UNASSIGNED
        if t.assignee_account_id and t.assignee_name:
            names[t.assignee_account_id] = t.assignee_name
        person = assignees.get(key)
        if person is None:
            assignees[key] = Facet(
                key,
                t.assignee_name or t.assignee_account_id or "Unassigned",
                1,
            )
        else:
            person.count += 1

    return Snapshot(
        fingerprint=fingerprint,
        built_at=datetime.now(timezone.utc),
        build_ms=round((time.perf_counter() - started) * 1000, 1),
        tickets=tickets,
        people=people,
        search_blobs=blobs,
        work_type_facets=sorted(
            work_types.values(), key=lambda f: (-f.count, f.label)
        ),
        assignee_facets=sorted(
            assignees.values(),
            key=lambda f: (f.key == UNASSIGNED, f.label.lower()),
        ),
        project_facets=sorted(
            projects.values(),
            key=lambda f: (f.key == NO_PROJECT_KEY, f.label.lower()),
        ),
        names=names,
    )


def get_snapshot(session: Session, *, cfg: dict[str, Any] | None = None) -> Snapshot:
    """Current snapshot, rebuilt only when the underlying data changed."""
    global _cache, _checked_at

    cached = _cache
    if cached is not None and (time.monotonic() - _checked_at) < RECHECK_SECONDS:
        return cached

    fingerprint = _fingerprint(session)
    with _build_lock:
        cached = _cache
        if cached is not None and cached.fingerprint == fingerprint:
            _checked_at = time.monotonic()
            return cached
        snapshot = _build(session, fingerprint, cfg or load_bandwidth_config())
        _cache = snapshot
        _checked_at = time.monotonic()
        return snapshot


def invalidate() -> None:
    """Drop the cache so the next request rebuilds. Call after writing."""
    global _cache, _checked_at
    with _build_lock:
        _cache = None
        _checked_at = 0.0


def peek_built_at() -> datetime | None:
    """Return the cached snapshot's built_at without touching the database."""
    cached = _cache
    return cached.built_at if cached is not None else None
