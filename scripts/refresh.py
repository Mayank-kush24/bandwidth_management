"""API sync, then the webhook sheet, then bandwidth scores.

Usage:
  python -m scripts.refresh
  python -m scripts.refresh --full
  python -m scripts.refresh --sheet-only
"""

from __future__ import annotations

import argparse
import logging
import sys

from app.db import create_all
from app.services.refresh import run_refresh

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)
logger = logging.getLogger("refresh")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--full", action="store_true", help="full Jira API re-read")
    parser.add_argument("--sheet-only", action="store_true", help="skip the API sync")
    parser.add_argument(
        "--sheet", help="xlsx path; forces the file instead of the live Google Sheet"
    )
    parser.add_argument("--no-bandwidth", action="store_true", help="skip classify/snapshot")
    args = parser.parse_args()

    create_all()
    state = run_refresh(
        full=args.full,
        include_api=not args.sheet_only,
        include_bandwidth=not args.no_bandwidth,
        sheet_path=args.sheet,
    )

    for step in ("api", "sheet", "bandwidth"):
        print(f"{step}: {state.results.get(step, 'not run')}")
    if state.status != "success":
        print(f"Refresh failed during {state.step}: {state.error}", file=sys.stderr)
        return 1
    print(f"Refresh finished in {state.duration_seconds}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
