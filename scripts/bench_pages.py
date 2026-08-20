"""Time every dashboard page end to end, so regressions are obvious.

    python scripts/bench_pages.py [base_url] [runs]
"""

from __future__ import annotations

import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:4008"
RUNS = int(sys.argv[2]) if len(sys.argv) > 2 else 4

PAGES: list[tuple[str, str]] = [
    ("dashboard", "/dashboard"),
    ("capacity", "/dashboard/capacity"),
    ("capacity search", "/dashboard/capacity?q=an"),
    ("tickets", "/dashboard/tickets"),
    ("tickets search", "/dashboard/tickets?q=data"),
    ("tickets by type", "/dashboard/tickets?work_type=data_request"),
    ("triage", "/dashboard/triage"),
    ("tuning", "/dashboard/tuning"),
    ("api overview", "/api/bandwidth/overview"),
    ("api ticket stats", "/api/bandwidth/tickets/stats"),
]


def timed(url: str, htmx: bool = False) -> tuple[float, int, int]:
    request = urllib.request.Request(url)
    if htmx:
        request.add_header("HX-Request", "true")
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=300) as response:
        body = response.read()
        return (time.perf_counter() - started) * 1000, response.status, len(body)


def main() -> None:
    print(f"{BASE}  ({RUNS} runs each)\n")
    rows = [*PAGES, ("tickets search (htmx)", "/dashboard/tickets?q=data")]
    for name, path in rows:
        htmx = name.endswith("(htmx)")
        times: list[float] = []
        status = size = 0
        for _ in range(RUNS):
            try:
                ms, status, size = timed(BASE + path, htmx=htmx)
            except Exception as exc:  # noqa: BLE001 - report and continue
                print(f"{name:<22} FAILED  {exc}")
                times = []
                break
            times.append(ms)
        if not times:
            continue
        print(
            f"{name:<22} {status}  best={min(times):7.0f} ms  "
            f"avg={sum(times) / len(times):7.0f} ms  {size / 1024:6.1f} KB"
        )


if __name__ == "__main__":
    main()
