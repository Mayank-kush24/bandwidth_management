"""Current load, personal baseline, bandwidth % and colour bands."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.bandwidth.classify import classify_issue
from app.bandwidth.config import (
    is_hidden_person,
    load_bandwidth_config,
    team_label,
    work_type_meta,
)
from app.bandwidth.status import terminal_names
from app.bandwidth.weights import TicketWeight, compute_ticket_weight
from app.models import (
    BwEmployee,
    BwIssueClass,
    BwLoadSnapshot,
    JiraIssue,
    JiraProject,
    JiraUser,
)


NO_PROJECT_KEY = "__no_project__"
NO_PROJECT_LABEL = "No project"


@dataclass
class ScoredTicket:
    issue_id: int
    issue_key: str
    summary: str | None
    project_key: str | None
    project_name: str | None
    status_name: str | None
    assignee_account_id: str | None
    work_type: str
    work_type_label: str
    weight_detail: TicketWeight
    classification_source: str
    team_key: str | None = None
    team_label: str | None = None
    assignee_name: str | None = None
    issue_type_name: str | None = None
    is_subtask: bool = False
    status_category_key: str | None = None
    updated_at: datetime | None = None


@dataclass
class PersonBandwidth:
    account_id: str
    display_name: str | None
    team_key: str | None
    team_label: str | None
    current_load: float
    baseline: float
    bandwidth_pct: float
    band: str  # green | amber | red
    provisional: bool
    ticket_count: int
    stuck_count: int
    tickets: list[ScoredTicket] = field(default_factory=list)
    sparkline: list[float] = field(default_factory=list)
    work_type_mix: dict[str, float] = field(default_factory=dict)
    project_mix: dict[str, float] = field(default_factory=dict)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def colour_band(pct: float, cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_bandwidth_config()
    bands = cfg.get("bands") or {}
    green_max = float(bands.get("green_max", 60))
    amber_max = float(bands.get("amber_max", 90))
    if pct < green_max:
        return "green"
    if pct < amber_max:
        return "amber"
    return "red"


def trimmed_mean(values: list[float], trim: bool = True) -> float | None:
    if not values:
        return None
    data = sorted(values)
    if trim and len(data) >= 4:
        data = data[1:-1]
    return sum(data) / len(data)


def dormant_project_keys(session: Session, cfg: dict[str, Any] | None = None) -> set[str]:
    cfg = cfg or load_bandwidth_config()
    days = int((cfg.get("exclusions") or {}).get("dormant_project_days", 45))
    cutoff = _utcnow() - timedelta(days=days)
    rows = session.execute(
        select(JiraIssue.project_key, func.max(JiraIssue.jira_updated_at))
        .where(JiraIssue.deleted_at.is_(None), JiraIssue.project_key.is_not(None))
        .group_by(JiraIssue.project_key)
    ).all()
    dormant: set[str] = set()
    for key, last in rows:
        if last is None or last < cutoff:
            dormant.add(key)
    return dormant


def _employee_map(session: Session) -> dict[str, BwEmployee]:
    return {
        e.account_id: e
        for e in session.execute(select(BwEmployee)).scalars().all()
        if e.active
    }


def _hidden_account_ids(session: Session, cfg: dict[str, Any]) -> set[str]:
    """Account ids that should not appear on the roster."""
    hidden: set[str] = set()
    for e in session.execute(select(BwEmployee)).scalars().all():
        if not e.active or is_hidden_person(
            display_name=e.display_name, account_id=e.account_id, cfg=cfg
        ):
            hidden.add(e.account_id)
    for u in session.execute(select(JiraUser)).scalars().all():
        if is_hidden_person(
            display_name=u.display_name, account_id=u.account_id, cfg=cfg
        ):
            hidden.add(u.account_id)
    return hidden


def _class_map(session: Session) -> dict[int, BwIssueClass]:
    return {
        c.issue_id: c
        for c in session.execute(select(BwIssueClass)).scalars().all()
    }


def _terminal_status_names(session: Session, cfg: dict[str, Any]) -> list[str]:
    """Status names in the database that mean the ticket is finished or dead.

    Jira's `done` category misses some of them — `Dropped` is filed as
    `indeterminate` — so the open-ticket query needs the name list too.
    """
    names = session.execute(
        select(JiraIssue.status_name)
        .where(JiraIssue.status_name.is_not(None))
        .distinct()
    ).scalars().all()
    return terminal_names(list(names), cfg)


def _user_name_map(session: Session) -> dict[str, str]:
    return {
        u.account_id: u.display_name or u.account_id
        for u in session.execute(select(JiraUser)).scalars().all()
    }


def project_name_map(session: Session) -> dict[str, str]:
    """Project key to the human name Jira returned for it.

    The API sends `fields.project.name` with every issue and the sync stores it
    on `jira_projects`, so the readable programme name costs one small query
    rather than another call out to Jira.
    """
    return {
        key: name
        for key, name in session.execute(
            select(JiraProject.key, JiraProject.name).where(
                JiraProject.key.is_not(None)
            )
        ).all()
        if name
    }


def score_open_tickets(
    session: Session,
    *,
    assignee: str | None = None,
    include_excluded: bool = False,
    cfg: dict[str, Any] | None = None,
    as_of: datetime | None = None,
    resolve_names: bool = False,
) -> list[ScoredTicket]:
    cfg = cfg or load_bandwidth_config()
    as_of = as_of or _utcnow()
    dormant = dormant_project_keys(session, cfg)
    employees = _employee_map(session)
    classes = _class_map(session)
    meta = work_type_meta(cfg)
    names = _user_name_map(session) if resolve_names else {}
    project_names = project_name_map(session)

    stmt: Select[Any] = select(JiraIssue).where(
        JiraIssue.deleted_at.is_(None),
        JiraIssue.status_category_key != "done",
    )
    dead = _terminal_status_names(session, cfg)
    if dead:
        stmt = stmt.where(
            or_(
                JiraIssue.status_name.is_(None),
                JiraIssue.status_name.notin_(dead),
            )
        )
    if assignee:
        stmt = stmt.where(JiraIssue.assignee_account_id == assignee)

    scored: list[ScoredTicket] = []
    for issue in session.execute(stmt).scalars().all():
        emp = employees.get(issue.assignee_account_id or "")
        team_key = emp.team_key if emp else None
        cached = classes.get(issue.id)
        # Prefer the stored class when present and not overridden, so scoring
        # stays consistent with the last bw_classify pass. Only fall through to
        # the rules engine when there is nothing cached to trust.
        if cached and not cached.manual_override:
            work_type = cached.work_type
            source = cached.source
        else:
            classification = classify_issue(
                summary=issue.summary,
                status_name=issue.status_name,
                team_key=team_key,
                manual_work_type=cached.work_type if cached else None,
                cfg=cfg,
            )
            work_type = classification.work_type
            source = classification.source

        project_dormant = bool(
            issue.project_key and issue.project_key in dormant
        )
        detail = compute_ticket_weight(
            work_type=work_type,
            is_subtask=issue.is_subtask,
            issue_type_name=issue.issue_type_name,
            status_name=issue.status_name,
            status_category_key=issue.status_category_key,
            status_changed_at=issue.status_category_changed_at,
            created_at=issue.jira_created_at,
            assignee_account_id=issue.assignee_account_id,
            project_dormant=project_dormant,
            as_of=as_of,
            cfg=cfg,
        )
        if detail.excluded and not include_excluded:
            continue

        label = (meta.get(work_type) or {}).get("label") or work_type.replace(
            "_", " "
        ).title()
        scored.append(
            ScoredTicket(
                issue_id=issue.id,
                issue_key=issue.key,
                summary=issue.summary,
                project_key=issue.project_key,
                project_name=project_names.get(issue.project_key or "")
                or issue.project_key,
                status_name=issue.status_name,
                assignee_account_id=issue.assignee_account_id,
                work_type=work_type,
                work_type_label=label,
                weight_detail=detail,
                classification_source=source,
                team_key=team_key,
                team_label=(emp.team_label if emp and emp.team_label else None)
                or team_label(team_key, cfg),
                assignee_name=names.get(issue.assignee_account_id or ""),
                issue_type_name=issue.issue_type_name,
                is_subtask=bool(issue.is_subtask),
                status_category_key=issue.status_category_key,
                updated_at=issue.jira_updated_at,
            )
        )
    return scored


def _baseline_for(
    session: Session,
    account_id: str,
    team_key: str | None,
    cfg: dict[str, Any],
) -> tuple[float, bool, list[float]]:
    """Return (baseline, provisional, sparkline weekly loads newest-last)."""
    bl = cfg.get("baseline") or {}
    weeks = int(bl.get("weeks", 8))
    min_weeks = int(bl.get("min_weeks", 4))
    floor = float(bl.get("floor", 2.0))
    trim = bool(bl.get("trim", True))

    cutoff = date.today() - timedelta(weeks=weeks + 1)
    rows = session.execute(
        select(BwLoadSnapshot)
        .where(
            BwLoadSnapshot.account_id == account_id,
            BwLoadSnapshot.as_of_date >= cutoff,
        )
        .order_by(BwLoadSnapshot.as_of_date)
    ).scalars().all()

    loads = [float(r.load_points) for r in rows]
    sparkline = loads[-weeks:] if loads else []

    personal = trimmed_mean(loads[-weeks:], trim=trim) if loads else None
    usable = len(loads[-weeks:])
    provisional = usable < min_weeks or personal is None or personal < floor

    if personal is not None and not provisional:
        return max(personal, floor), False, sparkline

    # Team median fallback
    team_baseline: float | None = None
    if team_key:
        team_ids = [
            e.account_id
            for e in session.execute(
                select(BwEmployee).where(BwEmployee.team_key == team_key)
            ).scalars().all()
            if e.account_id != account_id
        ]
        if team_ids:
            team_rows = session.execute(
                select(BwLoadSnapshot.account_id, BwLoadSnapshot.load_points)
                .where(
                    BwLoadSnapshot.account_id.in_(team_ids),
                    BwLoadSnapshot.as_of_date >= cutoff,
                )
            ).all()
            by_user: dict[str, list[float]] = {}
            for aid, pts in team_rows:
                by_user.setdefault(aid, []).append(float(pts))
            means = [
                m
                for vals in by_user.values()
                if (m := trimmed_mean(vals[-weeks:], trim=trim)) is not None
            ]
            if means:
                means.sort()
                team_baseline = means[len(means) // 2]

    baseline = team_baseline if team_baseline is not None else (personal or floor)
    return max(float(baseline), floor), True, sparkline


def _baselines_for_many(
    session: Session,
    team_of: dict[str, str | None],
    employees: dict[str, BwEmployee],
    cfg: dict[str, Any],
) -> dict[str, tuple[float, bool, list[float]]]:
    """`_baseline_for` for a whole roster, using one snapshot query instead of
    two or three per person."""
    bl = cfg.get("baseline") or {}
    weeks = int(bl.get("weeks", 8))
    min_weeks = int(bl.get("min_weeks", 4))
    floor = float(bl.get("floor", 2.0))
    trim = bool(bl.get("trim", True))
    cutoff = date.today() - timedelta(weeks=weeks + 1)

    loads_by_account: dict[str, list[float]] = {}
    for account_id, _as_of, points in session.execute(
        select(
            BwLoadSnapshot.account_id,
            BwLoadSnapshot.as_of_date,
            BwLoadSnapshot.load_points,
        )
        .where(BwLoadSnapshot.as_of_date >= cutoff)
        .order_by(BwLoadSnapshot.account_id, BwLoadSnapshot.as_of_date)
    ).all():
        loads_by_account.setdefault(account_id, []).append(float(points))

    # Everyone's own mean, including people we were not asked about: they still
    # count toward their team's median.
    mean_of: dict[str, float | None] = {
        account_id: trimmed_mean(loads[-weeks:], trim=trim)
        for account_id, loads in loads_by_account.items()
    }
    members_of_team: dict[str, list[str]] = {}
    for account_id, emp in employees.items():
        if emp.team_key:
            members_of_team.setdefault(emp.team_key, []).append(account_id)

    out: dict[str, tuple[float, bool, list[float]]] = {}
    for account_id, team_key in team_of.items():
        loads = loads_by_account.get(account_id, [])
        window = loads[-weeks:]
        personal = mean_of.get(account_id)
        provisional = (
            len(window) < min_weeks or personal is None or personal < floor
        )
        if personal is not None and not provisional:
            out[account_id] = (max(personal, floor), False, window)
            continue

        team_baseline: float | None = None
        if team_key:
            peers = [
                mean
                for peer in members_of_team.get(team_key, [])
                if peer != account_id and (mean := mean_of.get(peer)) is not None
            ]
            if peers:
                peers.sort()
                team_baseline = peers[len(peers) // 2]

        baseline = team_baseline if team_baseline is not None else (personal or floor)
        out[account_id] = (max(float(baseline), floor), True, window)
    return out


def people_from_tickets(
    session: Session,
    tickets: list[ScoredTicket],
    *,
    cfg: dict[str, Any] | None = None,
    team: str | None = None,
) -> list[PersonBandwidth]:
    """Build the roster from an already-scored ticket list.

    Everything here is grouping over `tickets` plus two lookup queries, so the
    cost does not grow with headcount the way per-person scoring did.
    """
    cfg = cfg or load_bandwidth_config()
    employees = _employee_map(session)
    users = {
        u.account_id: u for u in session.execute(select(JiraUser)).scalars().all()
    }
    hidden_ids = _hidden_account_ids(session, cfg)

    counted_of: dict[str, list[ScoredTicket]] = {}
    assignees: set[str] = set()
    for t in tickets:
        if not t.assignee_account_id or t.assignee_account_id in hidden_ids:
            continue
        assignees.add(t.assignee_account_id)
        if not t.weight_detail.excluded:
            counted_of.setdefault(t.assignee_account_id, []).append(t)

    if team:
        ids = {aid for aid, emp in employees.items() if emp.team_key == team}
    else:
        ids = set(employees) | assignees
    ids -= hidden_ids
    # A person with neither a Jira user nor an employee row cannot be described.
    ids = {aid for aid in ids if aid in employees or aid in users}

    team_of = {
        aid: (employees[aid].team_key if aid in employees else None) for aid in ids
    }
    baselines = _baselines_for_many(session, team_of, employees, cfg)

    people: list[PersonBandwidth] = []
    for account_id in ids:
        emp = employees.get(account_id)
        user = users.get(account_id)
        team_key = team_of[account_id]
        owned = counted_of.get(account_id, [])
        current = round(sum(t.weight_detail.weight for t in owned), 3)
        mix: dict[str, float] = {}
        projects: dict[str, float] = {}
        for t in owned:
            mix[t.work_type] = round(
                mix.get(t.work_type, 0.0) + t.weight_detail.weight, 3
            )
            pkey = t.project_key or NO_PROJECT_KEY
            projects[pkey] = round(
                projects.get(pkey, 0.0) + t.weight_detail.weight, 3
            )

        baseline, provisional, sparkline = baselines[account_id]
        pct = round((current / baseline) * 100.0, 1) if baseline > 0 else 0.0
        people.append(
            PersonBandwidth(
                account_id=account_id,
                display_name=(emp.display_name if emp and emp.display_name else None)
                or (user.display_name if user else account_id),
                team_key=team_key,
                team_label=(emp.team_label if emp and emp.team_label else None)
                or team_label(team_key, cfg),
                current_load=current,
                baseline=round(baseline, 3),
                bandwidth_pct=pct,
                band=colour_band(pct, cfg),
                provisional=provisional,
                ticket_count=len(owned),
                stuck_count=sum(1 for t in owned if t.weight_detail.stuck),
                tickets=owned,
                sparkline=[round(x, 2) for x in sparkline],
                work_type_mix=mix,
                project_mix=projects,
            )
        )

    people.sort(key=lambda p: (-p.bandwidth_pct, p.display_name or ""))
    return people


def compute_person_bandwidth(
    session: Session,
    account_id: str,
    *,
    cfg: dict[str, Any] | None = None,
    include_tickets: bool = True,
) -> PersonBandwidth | None:
    cfg = cfg or load_bandwidth_config()
    user = session.get(JiraUser, account_id)
    emp = session.get(BwEmployee, account_id)
    if user is None and emp is None:
        return None

    display = (emp.display_name if emp and emp.display_name else None) or (
        user.display_name if user else account_id
    )
    team_key = emp.team_key if emp else None
    t_label = (
        (emp.team_label if emp and emp.team_label else None)
        or team_label(team_key, cfg)
    )

    tickets = score_open_tickets(
        session, assignee=account_id, include_excluded=False, cfg=cfg
    )
    current = round(sum(t.weight_detail.weight for t in tickets), 3)
    stuck = sum(1 for t in tickets if t.weight_detail.stuck)
    mix: dict[str, float] = {}
    projects: dict[str, float] = {}
    for t in tickets:
        mix[t.work_type] = round(mix.get(t.work_type, 0.0) + t.weight_detail.weight, 3)
        pkey = t.project_key or NO_PROJECT_KEY
        projects[pkey] = round(projects.get(pkey, 0.0) + t.weight_detail.weight, 3)

    baseline, provisional, sparkline = _baseline_for(
        session, account_id, team_key, cfg
    )
    pct = round((current / baseline) * 100.0, 1) if baseline > 0 else 0.0
    band = colour_band(pct, cfg)

    return PersonBandwidth(
        account_id=account_id,
        display_name=display,
        team_key=team_key,
        team_label=t_label,
        current_load=current,
        baseline=round(baseline, 3),
        bandwidth_pct=pct,
        band=band,
        provisional=provisional,
        ticket_count=len(tickets),
        stuck_count=stuck,
        tickets=tickets if include_tickets else [],
        sparkline=[round(x, 2) for x in sparkline],
        work_type_mix=mix,
        project_mix=projects,
    )


def list_bandwidth(
    session: Session,
    *,
    team: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> list[PersonBandwidth]:
    cfg = cfg or load_bandwidth_config()
    tickets = score_open_tickets(session, include_excluded=True, cfg=cfg)
    people = people_from_tickets(session, tickets, cfg=cfg, team=team)
    for person in people:
        person.tickets = []
    return people


def triage_tickets(session: Session, cfg: dict[str, Any] | None = None) -> dict[str, list[ScoredTicket]]:
    """Excluded open tickets grouped for the Needs Triage page."""
    cfg = cfg or load_bandwidth_config()
    all_scored = score_open_tickets(
        session, include_excluded=True, cfg=cfg
    )
    groups: dict[str, list[ScoredTicket]] = {
        "dormant_project": [],
        "milestone_status": [],
        "unassigned": [],
        "parked": [],
        "handed_off": [],
        "other_excluded": [],
    }
    for t in all_scored:
        if not t.weight_detail.excluded:
            continue
        reason = t.weight_detail.exclude_reason or "other_excluded"
        if reason not in groups:
            groups["other_excluded"].append(t)
        else:
            groups[reason].append(t)
    return groups


UNTEAMED_KEY = "__unteamed__"
UNTEAMED_LABEL = "No team"


@dataclass
class TypeSlice:
    """One work type's share of the open-ticket pool."""

    key: str
    label: str
    open_count: int
    counted_count: int
    excluded_count: int
    stuck_count: int
    load: float
    count_share: float
    load_share: float
    avg_age_days: float


@dataclass
class GroupSlice:
    """A generic count/load rollup for teams, projects, statuses, issue types."""

    key: str
    label: str
    open_count: int
    counted_count: int
    load: float
    count_share: float


@dataclass
class ProjectContributor:
    """One person's slice of a single project's load."""

    account_id: str
    display_name: str
    load: float
    ticket_count: int
    stuck_count: int
    share_of_project: float  # % of the project's load this person carries
    share_of_person: float  # % of this person's own load spent here
    bandwidth_pct: float  # their overall utilisation, for context
    band: str


@dataclass
class ProjectBandwidth:
    """A project's claim on the org's bandwidth."""

    project_key: str
    project_name: str
    open_count: int
    counted_count: int
    excluded_count: int
    stuck_count: int
    load: float
    load_share: float  # % of all counted load points
    count_share: float
    people_count: int
    top_work_type: str | None
    top_work_type_label: str | None
    work_type_mix: list[dict[str, Any]] = field(default_factory=list)
    contributors: list[ProjectContributor] = field(default_factory=list)


@dataclass
class MatrixRow:
    team_key: str
    team_label: str
    cells: list[dict[str, Any]]
    total_open: int
    total_load: float


@dataclass
class TicketStats:
    total_open: int
    counted_open: int
    excluded_open: int
    unassigned_open: int
    stuck_open: int
    subtask_open: int
    total_load: float
    by_work_type: list[TypeSlice]
    by_issue_type: list[GroupSlice]
    by_team: list[GroupSlice]
    by_project: list[GroupSlice]
    by_status: list[GroupSlice]
    excluded_by_reason: dict[str, int]
    matrix_types: list[TypeSlice]
    matrix_rows: list[MatrixRow]
    recent: list[ScoredTicket]


def _share(part: float, whole: float) -> float:
    return round((part / whole) * 100.0, 1) if whole else 0.0


def _rollup(
    tickets: list[ScoredTicket],
    key_of,
    label_of,
    *,
    total: int,
    limit: int | None = None,
) -> list[GroupSlice]:
    buckets: dict[str, dict[str, Any]] = {}
    for t in tickets:
        key = key_of(t)
        if key is None:
            continue
        b = buckets.setdefault(
            key,
            {"label": label_of(t), "open": 0, "counted": 0, "load": 0.0},
        )
        b["open"] += 1
        if not t.weight_detail.excluded:
            b["counted"] += 1
            b["load"] += t.weight_detail.weight
    out = [
        GroupSlice(
            key=key,
            label=b["label"],
            open_count=b["open"],
            counted_count=b["counted"],
            load=round(b["load"], 2),
            count_share=_share(b["open"], total),
        )
        for key, b in buckets.items()
    ]
    out.sort(key=lambda g: (-g.open_count, g.label))
    return out[:limit] if limit else out


def projects_from_tickets(
    tickets: list[ScoredTicket],
    people: list[PersonBandwidth],
    *,
    team: str | None = None,
) -> list[ProjectBandwidth]:
    """Load points per project, and who inside each project is carrying them.

    Shares are of load points, not ticket counts: a project holding two stale
    bugs takes more bandwidth than one holding five fresh social posts, and the
    whole point of the weights is to say so.
    """
    if team:
        tickets = [t for t in tickets if t.team_key == team]
    person_of = {p.account_id: p for p in people}
    total_load = round(
        sum(t.weight_detail.weight for t in tickets if not t.weight_detail.excluded), 3
    )
    total_open = len(tickets)

    buckets: dict[str, dict[str, Any]] = {}
    for t in tickets:
        key = t.project_key or NO_PROJECT_KEY
        bucket = buckets.setdefault(
            key,
            {
                "name": t.project_name or t.project_key or NO_PROJECT_LABEL,
                "open": 0,
                "counted": 0,
                "excluded": 0,
                "stuck": 0,
                "load": 0.0,
                "work_types": {},
                "people": {},
            },
        )
        bucket["open"] += 1
        if t.weight_detail.excluded:
            bucket["excluded"] += 1
            continue
        weight = t.weight_detail.weight
        bucket["counted"] += 1
        bucket["load"] += weight
        if t.weight_detail.stuck:
            bucket["stuck"] += 1

        wt = bucket["work_types"].setdefault(
            t.work_type, {"label": t.work_type_label, "load": 0.0, "count": 0}
        )
        wt["load"] += weight
        wt["count"] += 1

        if not t.assignee_account_id:
            continue
        who = bucket["people"].setdefault(
            t.assignee_account_id,
            {"name": t.assignee_name or t.assignee_account_id, "load": 0.0, "count": 0, "stuck": 0},
        )
        who["load"] += weight
        who["count"] += 1
        if t.weight_detail.stuck:
            who["stuck"] += 1

    out: list[ProjectBandwidth] = []
    for key, bucket in buckets.items():
        load = round(bucket["load"], 2)
        mix = sorted(
            (
                {
                    "key": wt_key,
                    "label": wt["label"] or wt_key.replace("_", " ").title(),
                    "load": round(wt["load"], 2),
                    "count": wt["count"],
                    "share": _share(wt["load"], bucket["load"]),
                }
                for wt_key, wt in bucket["work_types"].items()
            ),
            key=lambda row: -row["load"],
        )
        contributors: list[ProjectContributor] = []
        for account_id, who in bucket["people"].items():
            person = person_of.get(account_id)
            contributors.append(
                ProjectContributor(
                    account_id=account_id,
                    display_name=(person.display_name if person else None)
                    or who["name"],
                    load=round(who["load"], 2),
                    ticket_count=who["count"],
                    stuck_count=who["stuck"],
                    share_of_project=_share(who["load"], bucket["load"]),
                    share_of_person=_share(
                        who["load"], person.current_load if person else 0.0
                    ),
                    bandwidth_pct=person.bandwidth_pct if person else 0.0,
                    band=person.band if person else "green",
                )
            )
        contributors.sort(key=lambda c: (-c.load, c.display_name))
        out.append(
            ProjectBandwidth(
                project_key=key,
                project_name=bucket["name"],
                open_count=bucket["open"],
                counted_count=bucket["counted"],
                excluded_count=bucket["excluded"],
                stuck_count=bucket["stuck"],
                load=load,
                load_share=_share(bucket["load"], total_load),
                count_share=_share(bucket["open"], total_open),
                people_count=len(contributors),
                top_work_type=mix[0]["key"] if mix else None,
                top_work_type_label=mix[0]["label"] if mix else None,
                work_type_mix=mix,
                contributors=contributors,
            )
        )
    out.sort(key=lambda p: (-p.load, -p.open_count, p.project_name))
    return out


def project_to_dict(
    project: ProjectBandwidth, *, with_detail: bool = False
) -> dict[str, Any]:
    data = {
        "project_key": project.project_key,
        "project_name": project.project_name,
        "open_count": project.open_count,
        "counted_count": project.counted_count,
        "excluded_count": project.excluded_count,
        "stuck_count": project.stuck_count,
        "load_points": project.load,
        "load_share": project.load_share,
        "count_share": project.count_share,
        "people_count": project.people_count,
        "top_work_type": project.top_work_type,
    }
    if with_detail:
        data["work_type_mix"] = project.work_type_mix
        data["contributors"] = [asdict(c) for c in project.contributors]
    return data


def ticket_stats(
    session: Session,
    *,
    team: str | None = None,
    cfg: dict[str, Any] | None = None,
    matrix_columns: int = 7,
    recent_limit: int = 8,
) -> TicketStats:
    """Org-wide open-ticket counts and their breakdown by work type.

    Counts every open ticket, including the ones excluded from bandwidth
    scoring, so the headline number matches what people see in Jira.
    """
    cfg = cfg or load_bandwidth_config()
    return ticket_stats_from_tickets(
        score_open_tickets(
            session, include_excluded=True, cfg=cfg, resolve_names=True
        ),
        team=team,
        cfg=cfg,
        matrix_columns=matrix_columns,
        recent_limit=recent_limit,
    )


def ticket_stats_from_tickets(
    tickets: list[ScoredTicket],
    *,
    team: str | None = None,
    cfg: dict[str, Any] | None = None,
    matrix_columns: int = 7,
    recent_limit: int = 8,
) -> TicketStats:
    """The aggregation half of `ticket_stats`, for callers that already scored."""
    cfg = cfg or load_bandwidth_config()
    meta = work_type_meta(cfg)
    if team:
        tickets = [t for t in tickets if t.team_key == team]

    total = len(tickets)
    counted = [t for t in tickets if not t.weight_detail.excluded]
    total_load = round(sum(t.weight_detail.weight for t in counted), 2)

    excluded_by_reason: dict[str, int] = {}
    for t in tickets:
        if t.weight_detail.excluded:
            reason = t.weight_detail.exclude_reason or "other"
            excluded_by_reason[reason] = excluded_by_reason.get(reason, 0) + 1

    # --- work-type bifurcation -------------------------------------------
    buckets: dict[str, dict[str, Any]] = {}
    for t in tickets:
        b = buckets.setdefault(
            t.work_type,
            {
                "label": t.work_type_label,
                "open": 0,
                "counted": 0,
                "excluded": 0,
                "stuck": 0,
                "load": 0.0,
                "age": 0.0,
            },
        )
        b["open"] += 1
        b["age"] += t.weight_detail.days_in_status
        if t.weight_detail.excluded:
            b["excluded"] += 1
        else:
            b["counted"] += 1
            b["load"] += t.weight_detail.weight
            if t.weight_detail.stuck:
                b["stuck"] += 1

    by_work_type = [
        TypeSlice(
            key=key,
            label=b["label"]
            or (meta.get(key) or {}).get("label")
            or key.replace("_", " ").title(),
            open_count=b["open"],
            counted_count=b["counted"],
            excluded_count=b["excluded"],
            stuck_count=b["stuck"],
            load=round(b["load"], 2),
            count_share=_share(b["open"], total),
            load_share=_share(b["load"], total_load),
            avg_age_days=round(b["age"] / b["open"], 1) if b["open"] else 0.0,
        )
        for key, b in buckets.items()
    ]
    by_work_type.sort(key=lambda s: (-s.open_count, s.label))

    # --- other rollups ----------------------------------------------------
    by_issue_type = _rollup(
        tickets,
        lambda t: t.issue_type_name or "Unknown",
        lambda t: t.issue_type_name or "Unknown",
        total=total,
    )
    by_team = _rollup(
        tickets,
        lambda t: t.team_key or UNTEAMED_KEY,
        lambda t: t.team_label or UNTEAMED_LABEL,
        total=total,
    )
    by_project = _rollup(
        tickets,
        lambda t: t.project_key or NO_PROJECT_KEY,
        lambda t: t.project_name or t.project_key or NO_PROJECT_LABEL,
        total=total,
        limit=8,
    )
    by_status = _rollup(
        tickets,
        lambda t: t.status_name or "Unknown",
        lambda t: t.status_name or "Unknown",
        total=total,
        limit=8,
    )

    # --- team x work-type heatmap ----------------------------------------
    matrix_types = by_work_type[:matrix_columns]
    column_keys = [s.key for s in matrix_types]
    grid: dict[str, dict[str, dict[str, Any]]] = {}
    labels: dict[str, str] = {}
    for t in tickets:
        tkey = t.team_key or UNTEAMED_KEY
        labels.setdefault(tkey, t.team_label or UNTEAMED_LABEL)
        row = grid.setdefault(tkey, {})
        cell = row.setdefault(t.work_type, {"open": 0, "load": 0.0})
        cell["open"] += 1
        if not t.weight_detail.excluded:
            cell["load"] += t.weight_detail.weight

    peak = max(
        (c["open"] for row in grid.values() for c in row.values()),
        default=0,
    )
    matrix_rows: list[MatrixRow] = []
    for tkey, row in grid.items():
        cells = []
        for col in column_keys:
            cell = row.get(col) or {"open": 0, "load": 0.0}
            count = cell["open"]
            heat = 0 if not count or not peak else min(4, int((count / peak) * 4) + 1)
            cells.append(
                {
                    "work_type": col,
                    "open_count": count,
                    "load": round(cell["load"], 1),
                    "heat": heat,
                }
            )
        matrix_rows.append(
            MatrixRow(
                team_key=tkey,
                team_label=labels.get(tkey, tkey),
                cells=cells,
                total_open=sum(c["open"] for c in row.values()),
                total_load=round(sum(c["load"] for c in row.values()), 1),
            )
        )
    matrix_rows.sort(key=lambda r: (r.team_key == UNTEAMED_KEY, -r.total_open))

    recent = sorted(
        [t for t in tickets if t.updated_at is not None],
        key=lambda t: t.updated_at,
        reverse=True,
    )[:recent_limit]

    return TicketStats(
        total_open=total,
        counted_open=len(counted),
        excluded_open=total - len(counted),
        unassigned_open=sum(1 for t in tickets if not t.assignee_account_id),
        stuck_open=sum(1 for t in counted if t.weight_detail.stuck),
        subtask_open=sum(1 for t in tickets if t.is_subtask),
        total_load=total_load,
        by_work_type=by_work_type,
        by_issue_type=by_issue_type,
        by_team=by_team,
        by_project=by_project,
        by_status=by_status,
        excluded_by_reason=excluded_by_reason,
        matrix_types=matrix_types,
        matrix_rows=matrix_rows,
        recent=recent,
    )


def ticket_stats_to_dict(stats: TicketStats) -> dict[str, Any]:
    return {
        "totals": {
            "open": stats.total_open,
            "counted": stats.counted_open,
            "excluded": stats.excluded_open,
            "unassigned": stats.unassigned_open,
            "stuck": stats.stuck_open,
            "subtasks": stats.subtask_open,
            "load_points": stats.total_load,
        },
        "excluded_by_reason": stats.excluded_by_reason,
        "by_work_type": [asdict(s) for s in stats.by_work_type],
        "by_issue_type": [asdict(s) for s in stats.by_issue_type],
        "by_team": [asdict(s) for s in stats.by_team],
        "by_project": [asdict(s) for s in stats.by_project],
        "by_status": [asdict(s) for s in stats.by_status],
    }


def person_to_dict(p: PersonBandwidth, *, with_tickets: bool = False) -> dict[str, Any]:
    data = {
        "account_id": p.account_id,
        "display_name": p.display_name,
        "team_key": p.team_key,
        "team_label": p.team_label,
        "current_load": p.current_load,
        "baseline": p.baseline,
        "bandwidth_pct": p.bandwidth_pct,
        "band": p.band,
        "provisional": p.provisional,
        "ticket_count": p.ticket_count,
        "stuck_count": p.stuck_count,
        "sparkline": p.sparkline,
        "work_type_mix": p.work_type_mix,
        "project_mix": p.project_mix,
    }
    if with_tickets:
        data["tickets"] = [
            {
                "issue_id": t.issue_id,
                "issue_key": t.issue_key,
                "summary": t.summary,
                "project_key": t.project_key,
                "project_name": t.project_name,
                "status_name": t.status_name,
                "work_type": t.work_type,
                "work_type_label": t.work_type_label,
                "weight": t.weight_detail.weight,
                "base_weight": t.weight_detail.base_weight,
                "issue_type_multiplier": t.weight_detail.issue_type_multiplier,
                "staleness_multiplier": t.weight_detail.staleness_multiplier,
                "days_in_status": t.weight_detail.days_in_status,
                "expected_days": t.weight_detail.expected_days,
                "stuck": t.weight_detail.stuck,
                "excluded": t.weight_detail.excluded,
                "exclude_reason": t.weight_detail.exclude_reason,
                "classification_source": t.classification_source,
            }
            for t in p.tickets
        ]
    return data


def scored_ticket_to_dict(t: ScoredTicket) -> dict[str, Any]:
    return {
        "issue_id": t.issue_id,
        "issue_key": t.issue_key,
        "summary": t.summary,
        "project_key": t.project_key,
        "project_name": t.project_name,
        "status_name": t.status_name,
        "assignee_account_id": t.assignee_account_id,
        "assignee_name": t.assignee_name,
        "team_key": t.team_key,
        "team_label": t.team_label,
        "issue_type_name": t.issue_type_name,
        "is_subtask": t.is_subtask,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
        "work_type": t.work_type,
        "work_type_label": t.work_type_label,
        "weight": t.weight_detail.weight,
        "days_in_status": t.weight_detail.days_in_status,
        "stuck": t.weight_detail.stuck,
        "excluded": t.weight_detail.excluded,
        "exclude_reason": t.weight_detail.exclude_reason,
        "classification_source": t.classification_source,
        "weight_detail": asdict(t.weight_detail),
    }
