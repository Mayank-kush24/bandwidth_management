"""Hit every page and API route, and sanity-check what came back.

Guards the snapshot cache: a stale or half-built snapshot shows up here as a
missing marker or a wrong count rather than a 500.

Every path below needs a CDI portal session, so run the app with
H2S_CDI_AUTH_DISABLED=true or these all come back as redirects to the portal.
"""

from __future__ import annotations

import re
import sys
import time
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8021"

# path -> substrings that must appear in the response
CHECKS: list[tuple[str, tuple[str, ...]]] = [
    ("/dashboard", ("Open tickets", "Team capacity", "work type")),
    ("/dashboard/capacity", ("Team capacity", "capacity-results", "capacity-chips")),
    ("/dashboard/tickets", ("Open tickets", "match-count", "chip-row", "All people")),
    ("/dashboard/tickets?work_type=data_request", ("Data Request",)),
    ("/dashboard/tickets?state=stuck", ("stuck",)),
    ("/dashboard/tickets?q=chennai", ("Chennai",)),
    (
        "/dashboard/projects",
        ("Project bandwidth", "project-results", "Share of total bandwidth"),
    ),
    ("/dashboard/triage", ("Needs triage", "Dormant project")),
    ("/dashboard/tuning", ("Tuning", "Task type load", "Ticket type multipliers")),
    ("/api/bandwidth/overview", ('"people"', '"bandwidth_pct"')),
    ("/api/bandwidth/tickets/stats", ('"by_work_type"', '"totals"')),
    ("/api/bandwidth/projects", ('"project_name"', '"load_share"')),
    ("/api/bandwidth/triage", ("dormant_project",)),
    ("/api/bandwidth/employees", ('"items"',)),
]


def fetch(path: str, htmx: bool = False) -> tuple[int, str, float]:
    request = urllib.request.Request(BASE + path)
    if htmx:
        request.add_header("HX-Request", "true")
    started = time.perf_counter()
    with urllib.request.urlopen(request, timeout=120) as response:
        body = response.read().decode("utf-8", "replace")
        return response.status, body, (time.perf_counter() - started) * 1000


def project_checks() -> list[tuple[str, tuple[str, ...]]]:
    """Drill-down paths, which only exist if some project has open work."""
    try:
        body = fetch("/api/bandwidth/projects")[1]
    except Exception:  # noqa: BLE001 - the list check above already reports this
        return []
    key = re.search(r'"project_key":\s*"([^"]+)"', body)
    if key is None:
        return []
    return [
        (
            f"/dashboard/projects/{key.group(1)}",
            ("Whose bandwidth this project uses", "Of their load"),
        ),
        (f"/api/bandwidth/projects/{key.group(1)}", ('"contributors"', '"work_type_mix"')),
    ]


def main() -> int:
    failures = 0
    for path, markers in CHECKS + project_checks():
        try:
            status, body, ms = fetch(path)
        except Exception as exc:  # noqa: BLE001 - report and keep going
            print(f"FAIL {path}\n     {exc}")
            failures += 1
            continue
        missing = [m for m in markers if m.lower() not in body.lower()]
        flag = "ok  " if status == 200 and not missing else "FAIL"
        failures += flag == "FAIL"
        note = f"  missing={missing}" if missing else ""
        print(f"{flag} {ms:6.0f} ms  {len(body) / 1024:6.1f} KB  {path}{note}")

    # The partial must carry the out-of-band count and stay far smaller.
    status, partial, ms = fetch("/dashboard/tickets?q=chennai", htmx=True)
    full = fetch("/dashboard/tickets?q=chennai")[1]
    count = re.search(r'id="match-count"[^>]*>(\d+)<', partial)
    ok = (
        status == 200
        and 'hx-swap-oob="true"' in partial
        and count is not None
        and len(partial) < len(full)
    )
    failures += not ok
    print(
        f"{'ok  ' if ok else 'FAIL'} {ms:6.0f} ms  {len(partial) / 1024:6.1f} KB  "
        f"htmx partial (count={count.group(1) if count else '?'}, "
        f"full page was {len(full) / 1024:.1f} KB)"
    )

    print("\nall good" if not failures else f"\n{failures} failures")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
