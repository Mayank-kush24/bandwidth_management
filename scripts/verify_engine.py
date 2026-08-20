"""Check the batched roster against the original per-person computation.

`list_bandwidth` now derives everyone from a single scoring pass; this compares
it person by person with `compute_person_bandwidth`, which still does the slow,
one-query-at-a-time version.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.bandwidth.config import load_bandwidth_config  # noqa: E402
from app.bandwidth.engine import (  # noqa: E402
    compute_person_bandwidth,
    list_bandwidth,
)
from app.db import session_scope  # noqa: E402

FIELDS = (
    "display_name",
    "team_key",
    "team_label",
    "current_load",
    "baseline",
    "bandwidth_pct",
    "band",
    "provisional",
    "ticket_count",
    "stuck_count",
    "work_type_mix",
    "sparkline",
)


def main() -> int:
    cfg = load_bandwidth_config()
    mismatches = 0
    with session_scope() as session:
        people = list_bandwidth(session, cfg=cfg)
        print(f"comparing {len(people)} people")
        for fast in people:
            slow = compute_person_bandwidth(
                session, fast.account_id, cfg=cfg, include_tickets=False
            )
            if slow is None:
                print(f"MISSING  {fast.account_id} not returned by the slow path")
                mismatches += 1
                continue
            for field in FIELDS:
                a, b = getattr(fast, field), getattr(slow, field)
                if a != b:
                    mismatches += 1
                    print(f"DIFF     {fast.display_name} .{field}: fast={a!r} slow={b!r}")

    print("OK: identical" if not mismatches else f"{mismatches} mismatches")
    return 1 if mismatches else 0


if __name__ == "__main__":
    raise SystemExit(main())
