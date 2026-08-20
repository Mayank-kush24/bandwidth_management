"""Time the queries the dashboard leans on, so tuning has a baseline."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import text  # noqa: E402

from app.db import engine  # noqa: E402

OPEN = "deleted_at is null and status_category_key != 'done'"

QUERIES: dict[str, str] = {
    "count all issues": "select count(*) from jira_issues",
    "count open issues": f"select count(*) from jira_issues where {OPEN}",
    "load open issues": f"select * from jira_issues where {OPEN}",
    "count bw_issue_class": "select count(*) from bw_issue_class",
    "count jira_users": "select count(*) from jira_users",
    "count snapshots": "select count(*) from bw_load_snapshots",
    "max row_updated_at": "select max(row_updated_at) from jira_issues",
    "fingerprint": f"""
        select
          (select count(*) from jira_issues where {OPEN}),
          (select max(jira_updated_at) from jira_issues),
          (select count(*) from bw_issue_class),
          (select max(row_updated_at) from bw_issue_class),
          (select count(*) from bw_employees),
          (select max(row_updated_at) from bw_employees),
          (select count(*) from bw_load_snapshots)
    """,
}


def main() -> None:
    with engine.connect() as conn:
        conn.execute(text("select 1"))  # warm the connection
        for label, sql in QUERIES.items():
            best = float("inf")
            rows = 0
            for _ in range(3):
                start = time.perf_counter()
                result = conn.execute(text(sql)).all()
                best = min(best, time.perf_counter() - start)
                rows = len(result)
            head = result[0][:4] if rows == 1 else f"{rows} rows"
            print(f"{label:<22} {best * 1000:8.1f} ms   {head}")


if __name__ == "__main__":
    main()
