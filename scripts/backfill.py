"""Load existing issues via the Jira REST API.

Webhooks only deliver changes from the moment they are registered, so run this once
to seed history. Requires JIRA_BASE_URL / JIRA_EMAIL / JIRA_API_TOKEN in .env.

Usage:
  python -m scripts.backfill --jql "project = ABC ORDER BY created DESC"
  python -m scripts.backfill --project ABC
"""

import argparse
import sys
from datetime import datetime, timezone

from app.db import session_scope
from app.services.jira_client import JiraClient
from app.services.upserts import upsert_issue


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jql", help="raw JQL to backfill")
    parser.add_argument("--project", help="shorthand for: project = <KEY>")
    parser.add_argument("--batch-size", type=int, default=100)
    args = parser.parse_args()

    if not args.jql and not args.project:
        parser.error("provide --jql or --project")
    jql = args.jql or f"project = {args.project} ORDER BY created ASC"

    now = datetime.now(timezone.utc)
    count = 0
    with JiraClient() as client, session_scope() as session:
        for issue in client.search(jql, page_size=args.batch_size):
            upsert_issue(session, issue, event_type="backfill", event_at=now)
            count += 1
            if count % 100 == 0:
                session.commit()
                print(f"  {count} issues stored")
    print(f"Backfilled {count} issues")
    return 0


if __name__ == "__main__":
    sys.exit(main())
