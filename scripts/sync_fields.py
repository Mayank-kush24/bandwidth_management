"""Sync Jira field metadata so customfield_* ids resolve to readable names.

Run once after setup, and again whenever custom fields change.
Usage: python -m scripts.sync_fields
"""

import sys

from app.db import session_scope
from app.models import JiraField
from app.services.field_map import invalidate
from app.services.jira_client import JiraClient
from app.services.upserts import upsert


def main() -> int:
    with JiraClient() as client:
        fields = client.fields()

    with session_scope() as session:
        for field in fields:
            schema = field.get("schema") or {}
            upsert(
                session,
                JiraField,
                {
                    "id": field["id"],
                    "name": field.get("name"),
                    "custom": field.get("custom"),
                    "navigable": field.get("navigable"),
                    "searchable": field.get("searchable"),
                    "schema_type": schema.get("type"),
                    "schema_custom": schema.get("custom"),
                    "clause_names": field.get("clauseNames"),
                    "raw": field,
                },
                ["id"],
            )
    invalidate()
    print(f"Synced {len(fields)} field definitions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
