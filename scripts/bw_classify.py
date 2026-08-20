"""Classify all issues into bw_issue_class using the YAML rules engine."""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.bandwidth.classify import classify_issue
from app.bandwidth.config import (
    is_hidden_person,
    load_bandwidth_config,
    reload_bandwidth_config,
)
from app.db import create_all, session_scope
from app.models import BwEmployee, BwIssueClass, JiraIssue, JiraUser

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("bw_classify")


def seed_employees() -> int:
    """Upsert employees from config/bandwidth.yml into bw_employees."""
    cfg = load_bandwidth_config()
    teams = cfg.get("teams") or {}
    seeded = 0
    with session_scope() as session:
        users_by_name = {
            (u.display_name or "").strip().lower(): u
            for u in session.execute(select(JiraUser)).scalars().all()
        }
        for entry in cfg.get("employees") or []:
            account_id = entry.get("account_id")
            display = entry.get("display_name")
            team_key = entry.get("team")
            if not account_id and display:
                user = users_by_name.get(display.strip().lower())
                if user:
                    account_id = user.account_id
            if not account_id:
                logger.warning("Skipping employee with no account_id: %s", entry)
                continue
            user = session.get(JiraUser, account_id)
            label = (teams.get(team_key) or {}).get("label") if team_key else None
            stmt = insert(BwEmployee).values(
                account_id=account_id,
                display_name=display or (user.display_name if user else None),
                team_key=team_key,
                team_label=label,
                active=True if user is None else bool(user.active),
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["account_id"],
                set_={
                    "display_name": stmt.excluded.display_name,
                    "team_key": stmt.excluded.team_key,
                    "team_label": stmt.excluded.team_label,
                    "row_updated_at": datetime.now(timezone.utc),
                },
            )
            session.execute(stmt)
            seeded += 1

        for emp in session.execute(select(BwEmployee)).scalars().all():
            if is_hidden_person(
                display_name=emp.display_name,
                account_id=emp.account_id,
                cfg=cfg,
            ):
                emp.active = False
    return seeded


def classify_all(*, force: bool = False) -> dict[str, int]:
    cfg = reload_bandwidth_config()
    stats = {"classified": 0, "skipped_manual": 0, "unclassified": 0, "milestone": 0}
    with session_scope() as session:
        employees = {
            e.account_id: e
            for e in session.execute(select(BwEmployee)).scalars().all()
        }
        existing = {
            c.issue_id: c
            for c in session.execute(select(BwIssueClass)).scalars().all()
        }
        issues = session.execute(
            select(JiraIssue).where(JiraIssue.deleted_at.is_(None))
        ).scalars().all()

        for issue in issues:
            cached = existing.get(issue.id)
            if cached and cached.manual_override and not force:
                stats["skipped_manual"] += 1
                continue
            emp = employees.get(issue.assignee_account_id or "")
            team_key = emp.team_key if emp else None
            result = classify_issue(
                summary=issue.summary,
                status_name=issue.status_name,
                team_key=team_key,
                cfg=cfg,
            )
            if result.work_type == "unclassified":
                stats["unclassified"] += 1
            elif result.work_type == "milestone":
                stats["milestone"] += 1

            stmt = insert(BwIssueClass).values(
                issue_id=issue.id,
                issue_key=issue.key,
                work_type=result.work_type,
                confidence=result.confidence,
                matched_rule=result.matched_rule,
                source=result.source,
                manual_override=False if force or not cached else bool(
                    cached.manual_override
                ),
            )
            if cached and cached.manual_override and not force:
                continue
            stmt = stmt.on_conflict_do_update(
                index_elements=["issue_id"],
                set_={
                    "issue_key": stmt.excluded.issue_key,
                    "work_type": stmt.excluded.work_type,
                    "confidence": stmt.excluded.confidence,
                    "matched_rule": stmt.excluded.matched_rule,
                    "source": stmt.excluded.source,
                    "manual_override": False,
                    "row_updated_at": datetime.now(timezone.utc),
                },
            )
            session.execute(stmt)
            stats["classified"] += 1
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description="Classify Jira issues for bandwidth")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite manual overrides as well",
    )
    parser.add_argument(
        "--seed-only",
        action="store_true",
        help="Only seed bw_employees from YAML",
    )
    args = parser.parse_args()

    create_all()
    n = seed_employees()
    logger.info("Seeded %s employees", n)
    if args.seed_only:
        return
    stats = classify_all(force=args.force)
    logger.info("Classification done: %s", stats)


if __name__ == "__main__":
    main()
