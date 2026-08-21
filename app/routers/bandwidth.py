"""JSON API for bandwidth scoring."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.bandwidth.config import (
    is_hidden_person,
    load_bandwidth_config,
    reload_bandwidth_config,
    team_label,
)
from app.bandwidth.engine import (
    compute_person_bandwidth,
    list_bandwidth,
    person_to_dict,
    project_to_dict,
    scored_ticket_to_dict,
    ticket_stats_to_dict,
)
from app.bandwidth.snapshot import get_snapshot, invalidate
from app.db import session_scope
from app.models import BwEmployee, BwIssueClass, JiraIssue, JiraUser

router = APIRouter(prefix="/api/bandwidth", tags=["bandwidth"])


class OverrideBody(BaseModel):
    work_type: str = Field(..., min_length=1, max_length=64)
    notes: str | None = None


class EmployeeTeamBody(BaseModel):
    team_key: str | None = None
    display_name: str | None = None
    active: bool | None = None


@router.get("/overview")
def overview(team: str | None = None) -> dict[str, Any]:
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        return {
            "generated_at": snapshot.built_at.isoformat(),
            "bands": cfg.get("bands"),
            "teams": cfg.get("teams"),
            "people": [person_to_dict(p) for p in snapshot.roster(team=team)],
        }


@router.get("/people/{account_id}")
def person_detail(account_id: str) -> dict[str, Any]:
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        person = snapshot.person(account_id) or compute_person_bandwidth(
            session, account_id, cfg=cfg, include_tickets=True
        )
        if person is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="person not found")
        return person_to_dict(person, with_tickets=True)


@router.get("/projects")
def projects(team: str | None = None) -> dict[str, Any]:
    """Load points per project, as a share of the org's total."""
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        items = snapshot.projects(team=team)
        return {
            "generated_at": snapshot.built_at.isoformat(),
            "team": team,
            "total_load_points": round(sum(p.load for p in items), 2),
            "items": [project_to_dict(p) for p in items],
        }


@router.get("/projects/{project_key}")
def project_detail(project_key: str) -> dict[str, Any]:
    """One project, including whose bandwidth it consumes."""
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        project = snapshot.project(project_key)
        if project is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="project not found")
        return project_to_dict(project, with_detail=True)


@router.get("/tickets/stats")
def tickets_stats(team: str | None = None) -> dict[str, Any]:
    """Open ticket counts and their bifurcation by work type, team and project."""
    cfg = load_bandwidth_config()
    with session_scope() as session:
        snapshot = get_snapshot(session, cfg=cfg)
        return {
            "generated_at": snapshot.built_at.isoformat(),
            "team": team,
            **ticket_stats_to_dict(snapshot.stats(team=team)),
        }


@router.get("/triage")
def triage() -> dict[str, Any]:
    cfg = load_bandwidth_config()
    with session_scope() as session:
        groups = get_snapshot(session, cfg=cfg).triage()
        return {
            key: [scored_ticket_to_dict(t) for t in tickets]
            for key, tickets in groups.items()
        }


@router.get("/config")
def get_config() -> dict[str, Any]:
    return reload_bandwidth_config()


class ScoringConfigBody(BaseModel):
    work_types: dict[str, dict[str, float]] | None = None
    bands: dict[str, float] | None = None
    subtask_multiplier: float | None = None
    issue_type_multipliers: dict[str, float] | None = None


@router.put("/config/scoring")
def put_scoring_config(body: ScoringConfigBody) -> dict[str, Any]:
    """Update load weights, stuck thresholds, bands, and issue-type multipliers."""
    from app.bandwidth.config import update_scoring_config

    cfg = update_scoring_config(
        work_type_scores=body.work_types,
        bands=body.bands,
        subtask_multiplier=body.subtask_multiplier,
        issue_type_multipliers=body.issue_type_multipliers,
    )
    invalidate()
    return {
        "ok": True,
        "bands": cfg.get("bands"),
        "subtask_multiplier": cfg.get("subtask_multiplier"),
        "issue_type_multipliers": cfg.get("issue_type_multipliers"),
        "work_types": {
            key: {
                "label": meta.get("label"),
                "weight": meta.get("weight"),
                "expected_days": meta.get("expected_days"),
            }
            for key, meta in (cfg.get("work_types") or {}).items()
        },
    }


@router.get("/unclassified")
def unclassified(
    limit: int = Query(100, ge=1, le=500),
    open_only: bool = True,
) -> dict[str, Any]:
    with session_scope() as session:
        stmt = (
            select(BwIssueClass, JiraIssue)
            .join(JiraIssue, JiraIssue.id == BwIssueClass.issue_id)
            .where(
                BwIssueClass.work_type == "unclassified",
                JiraIssue.deleted_at.is_(None),
            )
            .order_by(JiraIssue.jira_updated_at.desc())
            .limit(limit)
        )
        if open_only:
            stmt = stmt.where(JiraIssue.status_category_key != "done")
        rows = session.execute(stmt).all()
        items = []
        for klass, issue in rows:
            items.append(
                {
                    "issue_id": issue.id,
                    "issue_key": issue.key,
                    "summary": issue.summary,
                    "project_key": issue.project_key,
                    "status_name": issue.status_name,
                    "assignee_account_id": issue.assignee_account_id,
                    "work_type": klass.work_type,
                    "confidence": float(klass.confidence) if klass.confidence else None,
                }
            )
        return {"total": len(items), "items": items}


@router.post("/issues/{issue_id}/override")
def override_issue(issue_id: int, body: OverrideBody) -> dict[str, Any]:
    cfg = load_bandwidth_config()
    if body.work_type not in (cfg.get("work_types") or {}) and body.work_type != "milestone":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"unknown work_type: {body.work_type}",
        )
    with session_scope() as session:
        issue = session.get(JiraIssue, issue_id)
        if issue is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="issue not found")
        stmt = insert(BwIssueClass).values(
            issue_id=issue_id,
            issue_key=issue.key,
            work_type=body.work_type,
            confidence=1.0,
            matched_rule="manual_override",
            source="manual",
            manual_override=True,
            notes=body.notes,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["issue_id"],
            set_={
                "work_type": body.work_type,
                "confidence": 1.0,
                "matched_rule": "manual_override",
                "source": "manual",
                "manual_override": True,
                "notes": body.notes,
                "row_updated_at": datetime.now(timezone.utc),
            },
        )
        session.execute(stmt)
    invalidate()
    return {"ok": True, "issue_id": issue_id, "work_type": body.work_type}


@router.get("/employees")
def list_employees() -> dict[str, Any]:
    cfg = load_bandwidth_config()
    with session_scope() as session:
        rows = session.execute(select(BwEmployee).order_by(BwEmployee.display_name)).scalars().all()
        return {
            "teams": cfg.get("teams"),
            "items": [
                {
                    "account_id": e.account_id,
                    "display_name": e.display_name,
                    "team_key": e.team_key,
                    "team_label": e.team_label or team_label(e.team_key, cfg),
                    "active": e.active,
                }
                for e in rows
                if e.active
                and not is_hidden_person(
                    display_name=e.display_name, account_id=e.account_id, cfg=cfg
                )
            ],
        }


@router.patch("/employees/{account_id}")
def update_employee(account_id: str, body: EmployeeTeamBody) -> dict[str, Any]:
    cfg = load_bandwidth_config()
    with session_scope() as session:
        emp = session.get(BwEmployee, account_id)
        user = session.get(JiraUser, account_id)
        if emp is None:
            if user is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="unknown account")
            emp = BwEmployee(
                account_id=account_id,
                display_name=user.display_name,
                active=bool(user.active),
            )
            session.add(emp)
        if body.team_key is not None:
            emp.team_key = body.team_key or None
            emp.team_label = team_label(emp.team_key, cfg)
        if body.display_name is not None:
            emp.display_name = body.display_name
        if body.active is not None:
            emp.active = body.active
        session.flush()
        payload = {
            "account_id": emp.account_id,
            "display_name": emp.display_name,
            "team_key": emp.team_key,
            "team_label": emp.team_label,
            "active": emp.active,
        }
    invalidate()
    return payload


@router.get("/preview")
def preview_weights() -> dict[str, Any]:
    """Recompute overview live from current config (no DB write)."""
    cfg = reload_bandwidth_config()
    with session_scope() as session:
        people = list_bandwidth(session, cfg=cfg)
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "people": [
                {
                    "account_id": p.account_id,
                    "display_name": p.display_name,
                    "bandwidth_pct": p.bandwidth_pct,
                    "band": p.band,
                    "current_load": p.current_load,
                    "baseline": p.baseline,
                    "ticket_count": p.ticket_count,
                    "provisional": p.provisional,
                }
                for p in people
                if p.ticket_count or p.current_load
            ],
        }
