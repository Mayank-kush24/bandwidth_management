"""HTML dashboard pages (Jinja + HTMX)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

from fastapi import APIRouter, Form, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from app.bandwidth.config import (
    is_hidden_person,
    load_bandwidth_config,
    reload_bandwidth_config,
    team_label,
    update_scoring_config,
)
from app.bandwidth.engine import compute_person_bandwidth
from app.bandwidth.snapshot import UNASSIGNED, Snapshot, get_snapshot, invalidate
from app.db import session_scope
from app.models import BwEmployee, BwIssueClass, JiraIssue, JiraUser
from app.services import refresh as refresh_service

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter(tags=["dashboard"])

# Stable colour per work type so the same category reads the same everywhere.
WORK_TYPE_COLORS: dict[str, str] = {
    "paid_ads": "#c8102e",
    "creative": "#7c3aed",
    "video": "#ea580c",
    "bug_fix": "#dc2626",
    "web_product": "#2563eb",
    "data_request": "#0891b2",
    "evaluation": "#0d9488",
    "comms_email": "#ca8a04",
    "social_post": "#db2777",
    "outreach": "#16a34a",
    "event_ops": "#4f46e5",
    "report_doc": "#64748b",
    "milestone": "#a16207",
    "unclassified": "#9aa3b0",
}
_FALLBACK_COLORS = ["#0e7490", "#9333ea", "#b45309", "#1d4ed8", "#be123c", "#047857"]

BAND_WORD = {"green": "available", "amber": "busy", "red": "overloaded"}
EXCLUDE_REASON_LABELS = {
    "dormant_project": "Dormant project",
    "milestone_status": "Milestone / program goal",
    "unassigned": "Unassigned",
    "done": "Already done",
    "parked": "Parked / shelved",
    "handed_off": "Handed off (QA / review)",
    "other": "Other",
}


def work_type_color(key: str | None) -> str:
    if not key:
        return "#9aa3b0"
    if key in WORK_TYPE_COLORS:
        return WORK_TYPE_COLORS[key]
    return _FALLBACK_COLORS[hash(key) % len(_FALLBACK_COLORS)]


def initials(name: str | None) -> str:
    parts = [p for p in (name or "").replace(".", " ").split() if p]
    if not parts:
        return "??"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[-1][0]).upper()


def relative_time(value: datetime | None) -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    seconds = (datetime.now(timezone.utc) - value).total_seconds()
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    if seconds < 86400 * 30:
        return f"{int(seconds // 86400)}d ago"
    return value.strftime("%d %b")


def work_type_label(key: str | None) -> str:
    if not key:
        return "—"
    meta = (load_bandwidth_config().get("work_types") or {}).get(key) or {}
    return meta.get("label") or key.replace("_", " ").title()


def top_work_type(mix: dict[str, float]) -> str | None:
    return max(mix, key=mix.get) if mix else None


def query_string(filters: dict[str, Any], **overrides: Any) -> str:
    """Rebuild the ticket filter query string with a few keys swapped out."""
    merged = {**filters, **overrides}
    parts = [
        f"{key}={quote_plus(str(value))}"
        for key, value in merged.items()
        if value and value != "all"
    ]
    return "?" + "&".join(parts) if parts else ""


templates.env.globals.update(
    {
        "work_type_color": work_type_color,
        "work_type_label": work_type_label,
        "top_work_type": top_work_type,
        "qs": query_string,
        "initials": initials,
        "relative_time": relative_time,
        "band_word": lambda band: BAND_WORD.get(band, band),
        "exclude_reason_label": lambda key: EXCLUDE_REASON_LABELS.get(
            key, key.replace("_", " ").title()
        ),
        # A global keeps the topbar panel self-contained: every page includes it, and
        # none of them should have to carry sync state through their own context.
        "sync_state": refresh_service.get_state,
    }
)


def _nav(snapshot: Snapshot) -> dict[str, Any]:
    """Sidebar context. Read straight off the snapshot: no query."""
    return {
        "open_tickets": snapshot.total_open,
        "generated_at": snapshot.built_at.astimezone().strftime("%d %b, %H:%M"),
    }


def _is_htmx(request: Request) -> bool:
    return request.headers.get("hx-request") == "true"


def _sync_url(path: str, filters: dict[str, Any]) -> dict[str, str]:
    """Keep the address bar shareable during live filtering.

    Replacing rather than pushing: type-ahead would otherwise stack a history
    entry per keystroke. Also tidier than the raw form serialisation htmx sends,
    which carries every empty field.
    """
    return {"HX-Replace-Url": f"{path}{query_string(filters)}"}


@router.get("/", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_home(request: Request, team: str | None = None):
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        stats = snapshot.stats(team=team)
        people = [
            p
            for p in snapshot.roster(team=team)
            if p.ticket_count > 0 or p.current_load > 0
        ]
        counts = {
            band: sum(1 for p in people if p.band == band)
            for band in ("green", "amber", "red")
        }
        avg_pct = round(sum(p.bandwidth_pct for p in people) / len(people), 1) if people else 0.0
        return templates.TemplateResponse(
            request,
            "overview.html",
            {
                "nav": _nav(snapshot),
                "stats": stats,
                "people": people,
                "counts": counts,
                "avg_pct": avg_pct,
                "alerts": [p for p in people if p.band == "red"][:5],
                "teams": cfg.get("teams") or {},
                "selected_team": team,
                "bands": cfg.get("bands") or {},
            },
        )


@router.post("/dashboard/sync", response_class=HTMLResponse)
def start_sync(request: Request, full: bool = False):
    """Trigger a refresh from the topbar button and hand back the live panel."""
    try:
        refresh_service.start(full=full)
    except refresh_service.RefreshBusy:
        # Someone beat us to it; the panel below reports the run already in flight.
        pass
    return templates.TemplateResponse(request, "partials/sync_status.html", {})


@router.get("/dashboard/sync-status", response_class=HTMLResponse)
def sync_status_panel(request: Request, watching: bool = False):
    """Poll target for the topbar panel while a refresh is running."""
    state = refresh_service.get_state()
    headers = {}
    if watching and state.status == "success":
        # This poller watched the run finish, so the page around it is now stale.
        headers["HX-Refresh"] = "true"
    return templates.TemplateResponse(
        request, "partials/sync_status.html", {}, headers=headers
    )


@router.get("/dashboard/capacity", response_class=HTMLResponse)
def capacity_page(
    request: Request,
    team: str | None = None,
    band: str | None = None,
    q: str | None = None,
):
    """Full page, or just the rows when HTMX asks (live search and filters)."""
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        people = _filter_people(snapshot.roster(team=team), band=band, q=q)
        context = {
            "nav": _nav(snapshot),
            "people": people,
            "teams": cfg.get("teams") or {},
            "selected_team": team,
            "selected_band": band,
            "q": q or "",
            "counts": {
                b: sum(1 for p in people if p.band == b)
                for b in ("green", "amber", "red")
            },
            "oob": True,
        }
        if not _is_htmx(request):
            return templates.TemplateResponse(request, "capacity.html", context)
        return templates.TemplateResponse(
            request,
            "partials/capacity_results.html",
            context,
            headers=_sync_url(
                "/dashboard/capacity", {"team": team, "band": band, "q": q}
            ),
        )


def _filter_people(people, *, band: str | None, q: str | None):
    out = [p for p in people if p.ticket_count > 0 or p.current_load > 0]
    if band:
        out = [p for p in out if p.band == band]
    if q:
        needle = q.strip().lower()
        out = [p for p in out if needle in (p.display_name or "").lower()]
    return out


@router.get("/dashboard/tickets", response_class=HTMLResponse)
def tickets_page(
    request: Request,
    work_type: str | None = None,
    team: str | None = None,
    project: str | None = None,
    assignee: str | None = None,
    state: str = "all",
    q: str | None = None,
    limit: int = Query(150, ge=25, le=500),
):
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        tickets = snapshot.search(
            work_type=work_type,
            team=team,
            project=project,
            assignee=assignee,
            state=state,
            q=q,
        )
        matched = len(tickets)
        context = {
            "nav": _nav(snapshot),
            "total_open": snapshot.total_open,
            "facets": snapshot.work_type_facets,
            "projects": snapshot.projects,
            "people": snapshot.assignee_facets,
            "unassigned_key": UNASSIGNED,
            "tickets": tickets[:limit],
            "matched": matched,
            "shown": min(matched, limit),
            "work_types": cfg.get("work_types") or {},
            "teams": cfg.get("teams") or {},
            "filters": {
                "work_type": work_type or "",
                "team": team or "",
                "project": project or "",
                "assignee": assignee or "",
                "state": state,
                "q": q or "",
            },
            "oob": True,
        }
        if not _is_htmx(request):
            return templates.TemplateResponse(request, "tickets.html", context)
        return templates.TemplateResponse(
            request,
            "partials/ticket_results.html",
            context,
            headers=_sync_url("/dashboard/tickets", context["filters"]),
        )


@router.get("/dashboard/person/{account_id}", response_class=HTMLResponse)
def person_page(request: Request, account_id: str):
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        # Roster covers anyone with open work or an employee row; fall back for
        # people outside it (no open tickets and never seeded).
        person = snapshot.person(account_id) or compute_person_bandwidth(
            session, account_id, cfg=cfg, include_tickets=True
        )
        if person is None:
            return HTMLResponse("Person not found", status_code=404)
        mix_rows = sorted(
            (
                {
                    "key": key,
                    "label": next(
                        (t.work_type_label for t in person.tickets if t.work_type == key),
                        key,
                    ),
                    "load": load,
                    "count": sum(1 for t in person.tickets if t.work_type == key),
                    "share": round((load / person.current_load) * 100, 1)
                    if person.current_load
                    else 0.0,
                }
                for key, load in person.work_type_mix.items()
            ),
            key=lambda r: -r["load"],
        )
        return templates.TemplateResponse(
            request,
            "person.html",
            {
                "nav": _nav(snapshot),
                "person": person,
                "mix_rows": mix_rows,
                "bands": cfg.get("bands") or {},
            },
        )


@router.get("/dashboard/triage", response_class=HTMLResponse)
def triage_page(request: Request):
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        groups = snapshot.triage()
        return templates.TemplateResponse(
            request,
            "triage.html",
            {
                "nav": _nav(snapshot),
                "groups": groups,
                "names": snapshot.names,
                "total": sum(len(v) for v in groups.values()),
            },
        )


@router.get("/dashboard/tuning", response_class=HTMLResponse)
def tuning_page(request: Request, saved: int | None = Query(None)):
    cfg = reload_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        employees = [
            e
            for e in session.execute(
                select(BwEmployee).order_by(BwEmployee.display_name)
            ).scalars().all()
            if e.active
            and not is_hidden_person(
                display_name=e.display_name, account_id=e.account_id, cfg=cfg
            )
        ]
        stmt = (
            select(BwIssueClass, JiraIssue)
            .join(JiraIssue, JiraIssue.id == BwIssueClass.issue_id)
            .where(
                BwIssueClass.work_type == "unclassified",
                JiraIssue.deleted_at.is_(None),
                JiraIssue.status_category_key != "done",
            )
            .order_by(JiraIssue.jira_updated_at.desc())
            .limit(80)
        )
        unclassified = session.execute(stmt).all()
        work_types = cfg.get("work_types") or {}
        configured_types = {
            str(k): float(v)
            for k, v in (cfg.get("issue_type_multipliers") or {}).items()
        }
        db_types = session.execute(
            select(JiraIssue.issue_type_name)
            .where(
                JiraIssue.deleted_at.is_(None),
                JiraIssue.issue_type_name.is_not(None),
            )
            .distinct()
            .order_by(JiraIssue.issue_type_name)
        ).scalars().all()
        issue_types: dict[str, float] = {}
        for name in list(configured_types) + [n for n in db_types if n]:
            if not name or name in issue_types:
                continue
            # Sub-tasks are governed by subtask_multiplier, not this map.
            if "sub" in name.lower() and "task" in name.lower():
                continue
            issue_types[name] = configured_types.get(name, 1.0)
        bands = cfg.get("bands") or {}
        return templates.TemplateResponse(
            request,
            "tuning.html",
            {
                "nav": _nav(snapshot),
                "employees": employees,
                "teams": cfg.get("teams") or {},
                "work_types": work_types,
                "unclassified": unclassified,
                "weights": {k: v.get("weight") for k, v in work_types.items()},
                "bands": bands,
                "subtask_multiplier": float(cfg.get("subtask_multiplier", 0.5)),
                "issue_types": issue_types,
                "saved": bool(saved),
            },
        )


@router.post("/dashboard/tuning/scores", response_class=HTMLResponse)
async def tuning_scores(request: Request):
    form = await request.form()
    cfg = load_bandwidth_config()
    work_types = cfg.get("work_types") or {}

    work_type_scores: dict[str, dict[str, float]] = {}
    for key in work_types:
        weight_raw = form.get(f"wt_weight_{key}")
        expected_raw = form.get(f"wt_expected_{key}")
        fields: dict[str, float] = {}
        if weight_raw not in (None, ""):
            fields["weight"] = max(0.0, float(weight_raw))
        if expected_raw not in (None, ""):
            fields["expected_days"] = max(0.0, float(expected_raw))
        if fields:
            work_type_scores[key] = fields

    bands: dict[str, float] = {}
    green_raw = form.get("green_max")
    amber_raw = form.get("amber_max")
    if green_raw not in (None, ""):
        bands["green_max"] = max(1.0, float(green_raw))
    if amber_raw not in (None, ""):
        bands["amber_max"] = max(1.0, float(amber_raw))
    if bands.get("green_max") is not None and bands.get("amber_max") is not None:
        if bands["amber_max"] < bands["green_max"]:
            bands["amber_max"] = bands["green_max"]

    subtask_raw = form.get("subtask_multiplier")
    subtask_multiplier = (
        max(0.0, float(subtask_raw)) if subtask_raw not in (None, "") else None
    )

    issue_keys = form.getlist("issue_type_key")
    issue_vals = form.getlist("issue_type_mult")
    issue_type_multipliers: dict[str, float] = {}
    for key, raw in zip(issue_keys, issue_vals):
        name = str(key or "").strip()
        if not name or raw in (None, ""):
            continue
        issue_type_multipliers[name] = max(0.0, float(raw))

    update_scoring_config(
        work_type_scores=work_type_scores or None,
        bands=bands or None,
        subtask_multiplier=subtask_multiplier,
        issue_type_multipliers=issue_type_multipliers or None,
    )
    invalidate()
    return RedirectResponse("/dashboard/tuning?saved=1", status_code=303)


@router.post("/dashboard/tuning/override", response_class=HTMLResponse)
def tuning_override(
    request: Request,
    issue_id: int = Form(...),
    work_type: str = Form(...),
):
    from sqlalchemy.dialects.postgresql import insert

    with session_scope() as session:
        issue = session.get(JiraIssue, issue_id)
        if issue:
            stmt = insert(BwIssueClass).values(
                issue_id=issue_id,
                issue_key=issue.key,
                work_type=work_type,
                confidence=1.0,
                matched_rule="manual_override",
                source="manual",
                manual_override=True,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["issue_id"],
                set_={
                    "work_type": work_type,
                    "confidence": 1.0,
                    "matched_rule": "manual_override",
                    "source": "manual",
                    "manual_override": True,
                    "row_updated_at": datetime.now(timezone.utc),
                },
            )
            session.execute(stmt)
    invalidate()
    return RedirectResponse("/dashboard/tuning", status_code=303)


@router.post("/dashboard/tuning/employee", response_class=HTMLResponse)
def tuning_employee(
    request: Request,
    account_id: str = Form(...),
    team_key: str = Form(""),
):
    cfg = load_bandwidth_config()
    with session_scope() as session:
        emp = session.get(BwEmployee, account_id)
        if emp is None:
            user = session.get(JiraUser, account_id)
            emp = BwEmployee(
                account_id=account_id,
                display_name=user.display_name if user else account_id,
                active=True,
            )
            session.add(emp)
        emp.team_key = team_key or None
        emp.team_label = team_label(emp.team_key, cfg)
    invalidate()
    return RedirectResponse("/dashboard/tuning", status_code=303)
