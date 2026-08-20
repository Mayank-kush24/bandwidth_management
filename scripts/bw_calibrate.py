"""Print classification coverage and bandwidth distribution for calibration."""

from __future__ import annotations

import logging
from collections import Counter

from sqlalchemy import func, select

from app.bandwidth.config import reload_bandwidth_config
from app.bandwidth.engine import list_bandwidth, score_open_tickets
from app.db import create_all, session_scope
from app.models import BwIssueClass, JiraIssue

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("bw_calibrate")


def main() -> None:
    create_all()
    cfg = reload_bandwidth_config()

    with session_scope() as session:
        total_issues = session.execute(
            select(func.count()).select_from(JiraIssue).where(JiraIssue.deleted_at.is_(None))
        ).scalar_one()
        class_rows = session.execute(select(BwIssueClass)).scalars().all()
        by_type = Counter(c.work_type for c in class_rows)
        classified = sum(v for k, v in by_type.items() if k not in {"unclassified"})
        coverage = (classified / total_issues * 100) if total_issues else 0

        print("=" * 72)
        print("CLASSIFICATION")
        print("=" * 72)
        print(f"Issues: {total_issues}  classified rows: {len(class_rows)}")
        print(f"Coverage (non-unclassified): {coverage:.1f}%")
        for wt, n in by_type.most_common():
            print(f"  {wt:20s} {n:5d}")

        open_scored = score_open_tickets(session, include_excluded=False, cfg=cfg)
        open_all = score_open_tickets(session, include_excluded=True, cfg=cfg)
        excluded = [t for t in open_all if t.weight_detail.excluded]
        print()
        print("=" * 72)
        print("OPEN LOAD")
        print("=" * 72)
        print(f"Counted in load: {len(open_scored)}")
        print(f"Excluded open:   {len(excluded)}")
        reasons = Counter(t.weight_detail.exclude_reason for t in excluded)
        for reason, n in reasons.most_common():
            print(f"  exclude:{reason:20s} {n:5d}")

        people = list_bandwidth(session, cfg=cfg)
        bands = Counter(p.band for p in people)
        print()
        print("=" * 72)
        print("BANDWIDTH DISTRIBUTION")
        print("=" * 72)
        print(f"People: {len(people)}")
        print(f"Bands: green={bands.get('green', 0)}  amber={bands.get('amber', 0)}  red={bands.get('red', 0)}")
        provisional = sum(1 for p in people if p.provisional)
        print(f"Provisional: {provisional}")
        print()
        print(f"{'name':24s} {'team':22s} {'load':>7s} {'base':>7s} {'pct':>7s} {'band':>6s} {'n':>3s} {'prov'}")
        print("-" * 90)
        for p in people:
            if p.ticket_count == 0 and p.current_load == 0:
                continue
            print(
                f"{(p.display_name or '')[:24]:24s} "
                f"{(p.team_label or p.team_key or '-')[:22]:22s} "
                f"{p.current_load:7.1f} {p.baseline:7.1f} {p.bandwidth_pct:6.1f}% "
                f"{p.band:>6s} {p.ticket_count:3d} {'yes' if p.provisional else ''}"
            )


if __name__ == "__main__":
    main()
