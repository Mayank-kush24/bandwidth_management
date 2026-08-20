"""Per-ticket weight including capped staleness multiplier."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.bandwidth.classify import is_milestone_status
from app.bandwidth.config import load_bandwidth_config, work_type_meta
from app.bandwidth.status import (
    bucket_meta,
    status_bucket,
    status_multiplier,
)


@dataclass
class TicketWeight:
    work_type: str
    base_weight: float
    subtask_multiplier: float
    issue_type_multiplier: float
    staleness_multiplier: float
    days_in_status: float
    expected_days: float
    weight: float
    excluded: bool
    exclude_reason: str | None = None
    stuck: bool = False
    status_bucket: str = "active"
    status_multiplier: float = 1.0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def days_in_status(
    *,
    status_changed_at: datetime | None,
    created_at: datetime | None,
    as_of: datetime | None = None,
) -> float:
    as_of = as_of or _utcnow()
    start = status_changed_at or created_at
    if start is None:
        return 0.0
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    delta = (as_of - start).total_seconds() / 86400.0
    return max(0.0, delta)


def staleness_multiplier(
    days: float,
    expected_days: float,
    max_mult: float = 1.5,
) -> float:
    """Rise past expected_days toward max_mult; never exceed it."""
    if expected_days <= 0:
        return 1.0
    if days <= expected_days:
        return 1.0
    # 1 + 0.5 * (days - expected) / expected, capped so max = 1.5 when using default
    ramp = 0.5 * (days - expected_days) / expected_days
    return min(max_mult, 1.0 + ramp)


def compute_ticket_weight(
    *,
    work_type: str,
    is_subtask: bool | None = False,
    issue_type_name: str | None = None,
    status_name: str | None = None,
    status_category_key: str | None = None,
    status_changed_at: datetime | None = None,
    created_at: datetime | None = None,
    assignee_account_id: str | None = None,
    project_dormant: bool = False,
    as_of: datetime | None = None,
    cfg: dict[str, Any] | None = None,
) -> TicketWeight:
    cfg = cfg or load_bandwidth_config()
    exclusions = cfg.get("exclusions") or {}
    meta = work_type_meta(cfg)
    wt_meta = meta.get(work_type) or meta.get("unclassified") or {}
    base = float(wt_meta.get("weight", 2.0))
    expected = float(wt_meta.get("expected_days", 5))
    sub_mult = float(cfg.get("subtask_multiplier", 0.5)) if is_subtask else 1.0
    issue_mult = 1.0
    if not is_subtask and issue_type_name:
        issue_mult = float(
            (cfg.get("issue_type_multipliers") or {}).get(issue_type_name, 1.0)
        )
    max_mult = float((cfg.get("staleness") or {}).get("max_multiplier", 1.5))

    bucket = status_bucket(status_name, cfg)
    bucket_mult = status_multiplier(status_name, cfg)

    days = days_in_status(
        status_changed_at=status_changed_at,
        created_at=created_at,
        as_of=as_of,
    )
    stale_mult = staleness_multiplier(days, expected, max_mult)
    stuck = days > expected

    excluded = False
    reason: str | None = None

    if work_type == "milestone" or is_milestone_status(status_name, cfg):
        excluded = True
        reason = "milestone_status"
    elif exclusions.get("exclude_done", True) and (
        status_category_key == "done" or bucket_meta(bucket, cfg).get("terminal")
    ):
        excluded = True
        reason = "done"
    elif exclusions.get("exclude_unassigned", True) and not assignee_account_id:
        excluded = True
        reason = "unassigned"
    elif project_dormant:
        excluded = True
        reason = "dormant_project"
    elif bucket_mult <= 0:
        # Parked or handed off: still an open ticket, but not load on this person.
        excluded = True
        reason = bucket

    weight = (
        0.0
        if excluded
        else round(base * sub_mult * issue_mult * stale_mult * bucket_mult, 3)
    )

    return TicketWeight(
        work_type=work_type,
        base_weight=base,
        subtask_multiplier=sub_mult,
        issue_type_multiplier=round(issue_mult, 3),
        staleness_multiplier=round(stale_mult, 3),
        days_in_status=round(days, 1),
        expected_days=expected,
        weight=weight,
        excluded=excluded,
        exclude_reason=reason,
        stuck=stuck and not excluded,
        status_bucket=bucket,
        status_multiplier=round(bucket_mult, 3),
    )
