"""Pull Jira data into Postgres via the REST API.

The normal mode is incremental: it asks Jira for everything changed since the last
successful run and stores it. Run it on a schedule (Task Scheduler / cron).

Usage:
  python -m scripts.sync                          # incremental, scope from .env
  python -m scripts.sync --full                   # re-read the whole scope
  python -m scripts.sync --since 2026-01-01       # from a specific point
  python -m scripts.sync --project BW             # limit to one project
  python -m scripts.sync --jql "project = BW AND issuetype = Bug"
  python -m scripts.sync --reconcile-deletes      # also flag issues removed in Jira
  python -m scripts.sync --status                 # show cursors and recent runs
"""

import argparse
import json
import logging
import sys
from datetime import datetime, timezone

from app.config import get_settings
from app.services.sync import DEFAULT_SCOPE, sync_issues, sync_status


def _parse_since(value: str) -> datetime:
    from app.utils import parse_dt

    parsed = parse_dt(value)
    if parsed is None:
        raise argparse.ArgumentTypeError(
            f"Could not read '{value}' as a date. Try 2026-01-31 or 2026-01-31T14:00"
        )
    return parsed


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--full", action="store_true", help="ignore the stored cursor")
    parser.add_argument("--since", type=_parse_since, help="sync changes at/after this time")
    parser.add_argument("--project", help="shorthand for: project = <KEY>")
    parser.add_argument("--jql", help="explicit JQL scope")
    parser.add_argument("--scope", default=DEFAULT_SCOPE, help="cursor name to advance")
    parser.add_argument(
        "--reconcile-deletes",
        action="store_true",
        help="flag stored issues Jira no longer returns (costs a key scan of the scope)",
    )
    parser.add_argument("--max-issues", type=int, help="stop after this many issues")
    parser.add_argument("--status", action="store_true", help="print sync state and exit")
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    args = parser.parse_args()

    settings = get_settings()
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else settings.log_level.upper(),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    if args.status:
        print(json.dumps(sync_status(), indent=2, default=str))
        return 0

    if not settings.jira_api_configured:
        print(
            "Jira API is not configured. Set these in .env:\n"
            "  JIRA_BASE_URL=https://your-domain.atlassian.net\n"
            "  JIRA_EMAIL=you@example.com\n"
            "  JIRA_API_TOKEN=<token from id.atlassian.com/manage-profile/security/api-tokens>",
            file=sys.stderr,
        )
        return 2

    jql = args.jql
    if jql is None and args.project:
        jql = f"project = {args.project}"

    started = datetime.now(timezone.utc)
    try:
        result = sync_issues(
            scope=args.scope,
            full=args.full,
            since=args.since,
            jql=jql,
            reconcile_deletes=args.reconcile_deletes,
            max_issues=args.max_issues,
        )
    except Exception as exc:
        print(f"Sync failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    elapsed = (datetime.now(timezone.utc) - started).total_seconds()
    print(
        f"{result.mode} sync of '{result.scope}' finished in {elapsed:.1f}s\n"
        f"  issues          : {result.issues}\n"
        f"  comments        : {result.comments}\n"
        f"  worklogs        : {result.worklogs}\n"
        f"  changelog items : {result.changelog_items}\n"
        f"  deletes flagged : {result.deletes}\n"
        f"  API requests    : {result.api_requests}\n"
        f"  cursor          : {result.cursor_before} -> {result.cursor_after}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
