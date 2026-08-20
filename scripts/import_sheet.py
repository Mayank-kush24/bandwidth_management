"""Import issues the Jira API token cannot see from the webhook spreadsheet.

Reads the live Google Sheet when one is configured, or an xlsx export otherwise.
API-synced rows are left untouched. Sheet-owned rows are inserted or refreshed.

Usage:
  python -m scripts.import_sheet
  python -m scripts.import_sheet "Jira Capture (1).xlsx"
"""

from __future__ import annotations

import argparse
import logging

from app.db import create_all
from app.services.sheet_import import import_sheet_if_present

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path",
        nargs="?",
        default=None,
        help="xlsx path; forces the file instead of the configured Google Sheet",
    )
    args = parser.parse_args()
    create_all()
    stats = import_sheet_if_present(args.path)
    if stats is None:
        raise SystemExit(
            "No spreadsheet found. Set GOOGLE_SHEET_ID in .env, drop a "
            "'Jira Capture*.xlsx' in the project folder, or pass the path explicitly."
        )
    print(
        f"{stats['source']}: seen={stats['seen']} inserted={stats['inserted']} "
        f"updated={stats['updated']} skipped_api={stats['skipped_api']}"
    )


if __name__ == "__main__":
    main()
