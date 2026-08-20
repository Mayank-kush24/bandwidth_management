"""Prove the snapshot cache is both cheap and honest.

Cheap: repeated reads must not hit the database. Honest: an explicit
invalidation, or an edit to the bandwidth config, must produce a fresh build.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import event  # noqa: E402

from app.bandwidth import snapshot as snap  # noqa: E402
from app.bandwidth.config import CONFIG_PATH  # noqa: E402
from app.db import engine, session_scope  # noqa: E402

queries = 0


@event.listens_for(engine, "before_cursor_execute")
def _count(conn, cursor, statement, params, context, executemany):  # noqa: ANN001
    global queries
    queries += 1


def measure(label: str, fn) -> object:
    global queries
    queries = 0
    started = time.perf_counter()
    result = fn()
    print(
        f"{label:<44} {(time.perf_counter() - started) * 1000:7.1f} ms  "
        f"{queries:3d} queries"
    )
    return result


def main() -> int:
    failures = []
    with session_scope() as session:
        first = measure("cold build", lambda: snap.get_snapshot(session))
        second = measure("read again (inside recheck window)", lambda: snap.get_snapshot(session))
        if second is not first:
            failures.append("rebuilt inside the recheck window")

        global queries
        queries = 0
        for _ in range(20):
            snap.get_snapshot(session)
        print(f"{'20 reads in a row':<44} {'':>7}     {queries:3d} queries")
        if queries:
            failures.append("cached reads still queried the database")

        print(f"\nwaiting {snap.RECHECK_SECONDS:.0f}s for the freshness check…")
        time.sleep(snap.RECHECK_SECONDS + 0.5)
        third = measure("read after window (data unchanged)", lambda: snap.get_snapshot(session))
        if third is not first:
            failures.append("rebuilt even though nothing changed")

        fourth = measure("read after invalidate()", lambda: (snap.invalidate(), snap.get_snapshot(session))[1])
        if fourth is first:
            failures.append("invalidate() did not force a rebuild")

        # Touching the config must be noticed: weights live there.
        os.utime(CONFIG_PATH, None)
        time.sleep(snap.RECHECK_SECONDS + 0.5)
        fifth = measure("read after touching bandwidth.yml", lambda: snap.get_snapshot(session))
        if fifth is fourth:
            failures.append("config edit did not invalidate the snapshot")

        print(
            f"\nsnapshot: {fifth.total_open} open tickets, {len(fifth.people)} people, "
            f"built in {fifth.build_ms} ms"
        )

    for problem in failures:
        print(f"FAIL {problem}")
    print("all good" if not failures else f"{len(failures)} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
