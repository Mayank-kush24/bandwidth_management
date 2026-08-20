"""Generate SCHEMA.md from the live database.

Introspects PostgreSQL rather than reading the model definitions, so the document
reflects what actually exists — including indexes and constraints.

Usage: python -m scripts.gen_schema_doc [--output SCHEMA.md]
"""

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import inspect, text

from app.config import get_settings
from app.db import engine

# Curated context that introspection cannot provide: why each table exists.
TABLE_NOTES: dict[str, str] = {
    "jira_issues": (
        "One row per ticket. Frequently queried fields are promoted to real columns; "
        "`custom_fields` holds every `customfield_*` value and `raw_fields` keeps the "
        "complete API response, so nothing Jira returned is ever lost."
    ),
    "jira_changelog_items": (
        "One row per field change per transition — the full audit trail. This is what "
        "cycle time, time-in-status and reassignment history are computed from."
    ),
    "jira_comments": "Comment bodies flattened to plain text, with the original in `raw`.",
    "jira_worklogs": "Time logged against issues, per user.",
    "jira_attachments": "Attachment metadata. Files themselves stay in Jira; `content_url` points to them.",
    "jira_users": "Everyone seen in any payload, whether as reporter, assignee, author or lead.",
    "jira_projects": "Project metadata, populated as issues are synced.",
    "jira_sprints": "Sprint details parsed from the sprint custom field.",
    "jira_issue_sprints": "Issue-to-sprint membership; an issue can belong to several sprints over time.",
    "jira_issue_links": "Relationships between issues (blocks, relates to, duplicates).",
    "jira_fields": (
        "Field id to name mapping from /rest/api/3/field. Populated by "
        "`scripts.sync_fields`, and what makes `customfield_10035` readable as "
        "'Story Points'."
    ),
    "jira_sync_state": "The incremental cursor per scope. Deleting a row forces a full re-read.",
    "jira_sync_runs": "Audit of every sync run: counts, API cost, duration and errors.",
    "jira_webhook_events": (
        "**Unused.** Left over from an earlier webhook-based design; nothing writes to "
        "it. Safe to drop."
    ),
}

# Logical joins. Most are deliberately not enforced by foreign keys, because rows arrive
# in whatever order Jira returns them and a strict FK would reject a comment whose issue
# has not been stored yet.
RELATIONSHIPS: list[tuple[str, str, str]] = [
    ("jira_issues", "jira_projects", "project_id -> id"),
    ("jira_issues", "jira_users", "reporter/assignee/creator_account_id -> account_id"),
    ("jira_comments", "jira_issues", "issue_id -> id"),
    ("jira_comments", "jira_users", "author_account_id -> account_id"),
    ("jira_changelog_items", "jira_issues", "issue_id -> id"),
    ("jira_changelog_items", "jira_users", "author_account_id -> account_id"),
    ("jira_worklogs", "jira_issues", "issue_id -> id"),
    ("jira_attachments", "jira_issues", "issue_id -> id"),
    ("jira_issue_sprints", "jira_issues", "issue_id -> id (enforced FK, cascades)"),
    ("jira_issue_sprints", "jira_sprints", "sprint_id -> id"),
    ("jira_issue_links", "jira_issues", "inward/outward_issue_key -> key"),
    ("jira_issues", "jira_fields", "custom_fields keys -> id"),
]

# Column-level context, keyed by (table, column). Only for columns whose name does not
# already explain them.
COLUMN_NOTES: dict[tuple[str, str], str] = {
    ("jira_issues", "key"): "human ticket id, e.g. `GDGOC-8`",
    ("jira_issues", "custom_fields"): "every `customfield_*` value; join `jira_fields` for names",
    ("jira_issues", "raw_fields"): "the untouched `fields` object from the API",
    ("jira_issues", "description"): "ADF flattened to plain text; original in `raw_fields`",
    ("jira_issues", "story_points"): "resolved from whichever custom field holds points",
    ("jira_issues", "sprints"): "denormalised copy; `jira_issue_sprints` is the queryable form",
    ("jira_issues", "is_subtask"): "true when the issue type is a subtask",
    ("jira_issues", "epic_key"): "parent epic, from the epic-link field or `parent`",
    ("jira_issues", "last_event_at"): "when the sync last wrote this row",
    ("jira_issues", "last_event_type"): "what triggered that write, e.g. `api.sync`",
    ("jira_issues", "deleted_at"): "set when the issue disappears from Jira; soft delete",
    ("jira_changelog_items", "changelog_id"): "groups items changed in the same transition",
    ("jira_changelog_items", "field"): "field that changed, e.g. `status`, `assignee`",
    ("jira_changelog_items", "from_string"): "previous value as displayed",
    ("jira_changelog_items", "to_string"): "new value as displayed",
    ("jira_comments", "body"): "ADF flattened to plain text",
    ("jira_comments", "is_internal"): "true for Jira Service Management internal notes",
    ("jira_worklogs", "started_at"): "when the work happened, not when it was logged",
    ("jira_attachments", "content_url"): "authenticated download URL; the file stays in Jira",
    ("jira_fields", "id"): "e.g. `customfield_10035` or a system name like `summary`",
    ("jira_fields", "clause_names"): "aliases usable in JQL",
    ("jira_sync_state", "scope"): "identifies the sync target, e.g. `project:GDGOC`",
    ("jira_sync_state", "updated_cursor"): "newest `fields.updated` stored; the resume point",
    ("jira_sync_runs", "mode"): "`incremental`, `full` or `backfill`",
    ("jira_sync_runs", "api_requests"): "Jira calls made; useful for rate-limit budgeting",
    ("jira_sync_runs", "status"): "`running`, `success` or `failed`",
}

GROUPS: list[tuple[str, list[str]]] = [
    ("Core ticket data", ["jira_issues", "jira_comments", "jira_changelog_items"]),
    ("Time and files", ["jira_worklogs", "jira_attachments"]),
    ("Reference data", ["jira_users", "jira_projects", "jira_fields"]),
    ("Agile", ["jira_sprints", "jira_issue_sprints"]),
    ("Relationships", ["jira_issue_links"]),
    ("Sync bookkeeping", ["jira_sync_state", "jira_sync_runs"]),
    ("Deprecated", ["jira_webhook_events"]),
]


def render_type(column: dict) -> str:
    """Render the PostgreSQL type as a reader would write it in DDL.

    SQLAlchemy prints ARRAY without its element type, and prints timezone-aware columns
    as plain TIMESTAMP, which hides a distinction that matters to anyone querying them.
    """
    type_ = column["type"]
    item_type = getattr(type_, "item_type", None)
    if item_type is not None:
        return f"{item_type}[]"
    rendered = str(type_)
    if rendered.startswith("TIMESTAMP") and getattr(type_, "timezone", False):
        return "TIMESTAMPTZ"
    return rendered


def render_default(default: str) -> str:
    """Shorten sequence defaults, which are long and identical in every table."""
    if "nextval" in default:
        return "sequence"
    return f"`{default}`"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="SCHEMA.md")
    args = parser.parse_args()

    settings = get_settings()
    insp = inspect(engine)
    tables = sorted(insp.get_table_names())
    if not tables:
        print("No tables found. Run: python -m scripts.init_db", file=sys.stderr)
        return 1

    counts: dict[str, int] = {}
    with engine.connect() as conn:
        version = conn.execute(text("SHOW server_version")).scalar()
        for table in tables:
            counts[table] = conn.execute(
                text(f'SELECT count(*) FROM "{table}"')
            ).scalar_one()

    out: list[str] = []
    add = out.append

    add("# Database Schema")
    add("")
    add(
        "Reference for the PostgreSQL schema populated by the Jira sync service. "
        "Generated by `python -m scripts.gen_schema_doc` from the live database — "
        "re-run it after any schema change."
    )
    add("")
    add(f"- **Database:** `{settings.db_name}` on PostgreSQL {version}")
    add(f"- **Tables:** {len(tables)}")
    add(
        f"- **Generated:** {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} "
        f"(row counts are a snapshot from that moment)"
    )
    add("")

    add("## Conventions")
    add("")
    add(
        "- **Primary keys are Jira's own ids**, not surrogate keys. Every write is an "
        "`INSERT ... ON CONFLICT (id) DO UPDATE`, which is what makes re-syncing "
        "idempotent."
    )
    add(
        "- **`jira_*_at` columns are Jira's timestamps**; `row_created_at` and "
        "`row_updated_at` are this database's own, so you can tell when a ticket changed "
        "in Jira versus when we last wrote it."
    )
    add(
        "- **Deletes are soft.** A `deleted_at` timestamp marks removal, so history "
        "survives. Filter with `WHERE deleted_at IS NULL` for current data."
    )
    add(
        "- **Foreign keys are mostly logical, not enforced.** Rows arrive in whatever "
        "order Jira returns them, so a strict constraint would reject a comment whose "
        "issue has not been stored yet. `jira_issue_sprints` is the exception."
    )
    add(
        "- **JSONB columns keep the original payload** (`raw_fields`, `raw`, "
        "`custom_fields`). Anything not promoted to a column is still queryable: "
        "`raw_fields -> 'customfield_10038'`."
    )
    add(
        "- **`nextval(...)` defaults on id columns are vestigial.** PostgreSQL created a "
        "sequence for each bigint primary key, but every insert supplies Jira's own id, "
        "so the sequence is never consumed. `jira_changelog_items.id` is the one that "
        "genuinely uses it."
    )
    add("")

    add("## Tables at a glance")
    add("")
    add("| Table | Rows | Purpose |")
    add("| --- | --- | --- |")
    for group_name, group_tables in GROUPS:
        present = [t for t in group_tables if t in tables]
        if not present:
            continue
        add(f"| **{group_name}** | | |")
        for table in present:
            note = TABLE_NOTES.get(table, "")
            first_sentence = note.split(". ")[0].rstrip(".") + "." if note else ""
            add(f"| `{table}` | {counts[table]:,} | {first_sentence} |")
    extra = [t for t in tables if not any(t in g for _, g in GROUPS)]
    for table in extra:
        add(f"| `{table}` | {counts[table]:,} | |")
    add("")

    add("## Relationships")
    add("")
    add("```mermaid")
    add("erDiagram")
    add("    jira_projects ||--o{ jira_issues : contains")
    add("    jira_issues ||--o{ jira_comments : has")
    add("    jira_issues ||--o{ jira_changelog_items : has")
    add("    jira_issues ||--o{ jira_worklogs : has")
    add("    jira_issues ||--o{ jira_attachments : has")
    add("    jira_issues ||--o{ jira_issue_sprints : in")
    add("    jira_sprints ||--o{ jira_issue_sprints : holds")
    add("    jira_issues ||--o{ jira_issue_links : links")
    add("    jira_users ||--o{ jira_issues : assigned")
    add("    jira_users ||--o{ jira_comments : wrote")
    add("    jira_users ||--o{ jira_worklogs : logged")
    add("    jira_users ||--o{ jira_changelog_items : changed")
    add("```")
    add("")
    add("Join keys:")
    add("")
    add("| From | To | On |")
    add("| --- | --- | --- |")
    for source, target, on in RELATIONSHIPS:
        if source in tables and target in tables:
            add(f"| `{source}` | `{target}` | `{on}` |")
    add("")

    add("## Table details")
    add("")
    ordered = [t for _, group in GROUPS for t in group if t in tables]
    ordered += [t for t in tables if t not in ordered]

    for table in ordered:
        add(f"### `{table}`")
        add("")
        if table in TABLE_NOTES:
            add(TABLE_NOTES[table])
            add("")
        add(f"Rows at generation time: **{counts[table]:,}**")
        add("")

        pk = set((insp.get_pk_constraint(table).get("constrained_columns") or []))
        columns = insp.get_columns(table)
        add("| Column | Type | Null | Notes |")
        add("| --- | --- | --- | --- |")
        for column in columns:
            name = column["name"]
            type_name = render_type(column)
            nullable = "yes" if column["nullable"] else "no"
            notes = []
            if name in pk:
                notes.append("**PK**")
            default = column.get("default")
            if default is not None:
                notes.append(f"default {render_default(str(default))}")
            described = COLUMN_NOTES.get((table, name))
            if described:
                notes.append(described)
            add(f"| `{name}` | `{type_name}` | {nullable} | {' — '.join(notes)} |")
        add("")

        indexes = insp.get_indexes(table)
        uniques = insp.get_unique_constraints(table)
        fks = insp.get_foreign_keys(table)
        if indexes or uniques or fks:
            lines = []
            # A unique constraint is backed by an index of the same name; report it once.
            unique_names = {u["name"] for u in uniques}
            for index in indexes:
                if index["name"] in unique_names:
                    continue
                cols = ", ".join(index["column_names"])
                unique = " (unique)" if index.get("unique") else ""
                lines.append(f"- Index `{index['name']}` on ({cols}){unique}")
            for unique in uniques:
                cols = ", ".join(unique["column_names"])
                lines.append(
                    f"- Unique constraint `{unique['name']}` on ({cols}) "
                    "— the upsert conflict target"
                )
            for fk in fks:
                cols = ", ".join(fk["constrained_columns"])
                ref = fk["referred_table"]
                ref_cols = ", ".join(fk["referred_columns"])
                lines.append(f"- Foreign key ({cols}) -> `{ref}`({ref_cols})")
            add("\n".join(lines))
            add("")

    add("## Query recipes")
    add("")
    add("```sql")
    add("-- Current state of a ticket, with people resolved to names")
    add("SELECT i.key, i.summary, i.status_name,")
    add("       r.display_name AS reporter, a.display_name AS assignee")
    add("FROM jira_issues i")
    add("LEFT JOIN jira_users r ON r.account_id = i.reporter_account_id")
    add("LEFT JOIN jira_users a ON a.account_id = i.assignee_account_id")
    add("WHERE i.key = 'GDGOC-8';")
    add("")
    add("-- Cycle time per ticket, from the changelog")
    add("SELECT issue_key,")
    add("       min(changed_at) FILTER (WHERE to_string = 'In Progress') AS started,")
    add("       min(changed_at) FILTER (WHERE to_string = 'Done')        AS finished")
    add("FROM jira_changelog_items")
    add("WHERE field = 'status'")
    add("GROUP BY issue_key;")
    add("")
    add("-- Who reassigns work most often")
    add("SELECT u.display_name, count(*) AS reassignments")
    add("FROM jira_changelog_items c")
    add("JOIN jira_users u ON u.account_id = c.author_account_id")
    add("WHERE c.field = 'assignee'")
    add("GROUP BY u.display_name ORDER BY reassignments DESC;")
    add("")
    add("-- Open work per assignee")
    add("SELECT u.display_name, count(*) AS open_issues, sum(i.story_points) AS points")
    add("FROM jira_issues i")
    add("JOIN jira_users u ON u.account_id = i.assignee_account_id")
    add("WHERE i.status_category_key <> 'done' AND i.deleted_at IS NULL")
    add("GROUP BY u.display_name ORDER BY open_issues DESC;")
    add("")
    add("-- A custom field by its human name, via the field map. This instance stores")
    add("-- points in 'Story point estimate' (customfield_10016), not 'Story Points'.")
    add("SELECT i.key, f.name, i.custom_fields -> f.id AS value")
    add("FROM jira_issues i")
    add("JOIN jira_fields f ON i.custom_fields ? f.id")
    add("WHERE f.name = 'Story point estimate'")
    add("  AND i.custom_fields -> f.id <> 'null'::jsonb;")
    add("")
    add("-- Issues carrying a label (labels is a text[])")
    add("SELECT key, summary FROM jira_issues WHERE labels @> ARRAY['backend'];")
    add("")
    add("-- Health of the sync itself")
    add("SELECT mode, status, issues_seen, api_requests,")
    add("       finished_at - started_at AS duration, error")
    add("FROM jira_sync_runs ORDER BY id DESC LIMIT 10;")
    add("```")
    add("")

    Path(args.output).write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"Wrote {args.output}: {len(tables)} tables, {sum(counts.values()):,} total rows")
    return 0


if __name__ == "__main__":
    sys.exit(main())
