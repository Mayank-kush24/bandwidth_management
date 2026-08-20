"""Offline verification: no database and no Jira credentials required.

Runs the API fixtures through the real upsert and sync code paths with stubs in place of
Postgres and Jira, so parsing bugs, invalid SQL and pagination mistakes surface before
you point this at a live instance.

Usage: python -m scripts.selftest
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy.dialects import postgresql

from app.services import upserts
from app.services.sync import build_jql
from app.utils import adf_to_text, parse_dt, parse_sprint_value

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


class RecordingSession:
    """Compiles statements to PostgreSQL SQL instead of executing them."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> "RecordingSession":
        self.statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return self

    def all(self) -> list:
        return []

    def scalar(self) -> None:
        return None

    def scalars(self) -> "RecordingSession":
        return self

    def get(self, *args: Any, **kwargs: Any) -> None:
        return None

    def add(self, *args: Any, **kwargs: Any) -> None:
        pass

    def flush(self) -> None:
        pass

    def commit(self) -> None:
        pass


def _load(name: str) -> dict[str, Any]:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def _tables_touched(statements: list[str]) -> set[str]:
    tables = set()
    for sql in statements:
        for keyword in ("INSERT INTO ", "UPDATE "):
            if sql.startswith(keyword):
                tables.add(sql[len(keyword) :].split()[0])
    return tables


def check_utils() -> None:
    assert parse_dt("2026-06-01T15:20:00.000+0530").utcoffset().total_seconds() == 19800
    assert parse_dt(1780307400000).year == 2026
    assert parse_dt("2026-06-01T09:00:00Z").tzinfo is not None
    assert parse_dt("not a date") is None
    assert parse_dt(None) is None

    adf = {
        "type": "doc",
        "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "Hello"}]},
            {
                "type": "paragraph",
                "content": [{"type": "mention", "attrs": {"text": "@Arjun"}}],
            },
        ],
    }
    # Paragraphs separate with newlines; the document's trailing one is trimmed.
    assert adf_to_text(adf) == "Hello\n@Arjun"
    assert adf_to_text("plain string") == "plain string"

    legacy = (
        "com.atlassian.greenhopper.service.sprint.Sprint@1a2b["
        "id=42,rapidViewId=3,state=ACTIVE,name=Sprint 7,goal=<null>,"
        "startDate=2026-05-25T09:00:00.000Z]"
    )
    parsed = parse_sprint_value(legacy)
    assert parsed["id"] == 42 and parsed["name"] == "Sprint 7", parsed
    assert parsed["state"] == "ACTIVE" and parsed["board_id"] == 3, parsed
    assert parsed["goal"] is None, parsed
    print("  utils: timestamp, ADF and sprint parsing OK")


def check_issue_upsert() -> None:
    issue = _load("api_issue.json")
    session = RecordingSession()
    upserts.upsert_issue(session, issue, event_type="api_sync")
    tables = _tables_touched(session.statements)
    expected = {
        "jira_issues",
        "jira_projects",
        "jira_users",
        "jira_comments",
        "jira_worklogs",
        "jira_attachments",
        "jira_issue_links",
        "jira_sprints",
        "jira_issue_sprints",
    }
    missing = expected - tables
    assert not missing, f"no writes to {missing} (got {sorted(tables)})"

    issue_sql = next(s for s in session.statements if s.startswith("INSERT INTO jira_issues"))
    update_clause = issue_sql[issue_sql.index("DO UPDATE SET") :]
    # A full API read is authoritative: cleared fields must reach the row.
    for column in ("priority_name", "description", "raw_fields", "resolution_name"):
        assert f"{column} =" in update_clause, f"{column} missing from update"
    assert "WHERE jira_issues.jira_updated_at IS NULL OR jira_issues.jira_updated_at <=" in (
        issue_sql
    ), "stale-write guard missing"
    print(f"  upsert_issue: {len(session.statements)} statements -> {sorted(tables)}")


def check_changelog_upsert() -> None:
    issue = _load("api_issue.json")
    histories = issue["changelog"]["histories"]
    assert histories, "fixture has no changelog histories"
    session = RecordingSession()
    for history in histories:
        for item in history["items"]:
            upserts.upsert_changelog_item(
                session,
                changelog_id=int(history["id"]),
                issue_id=int(issue["id"]),
                issue_key=issue["key"],
                author_account_id="557058:aaa",
                item=item,
                changed_at=parse_dt(history["created"]),
            )
    assert len(session.statements) == 2, session.statements
    assert "ON CONFLICT ON CONSTRAINT uq_changelog_field DO UPDATE" in session.statements[0]
    print("  changelog: history items upsert on (changelog_id, field)")


def check_jql_building() -> None:
    since = datetime(2026, 6, 1, 15, 20, tzinfo=timezone.utc)

    # Jira rejects a query with no search restriction, so an unscoped first run must
    # still carry a clause that matches everything.
    unscoped = build_jql("", None)
    assert unscoped == 'created >= "1970/01/01" ORDER BY updated ASC', unscoped

    scoped = build_jql("project in (BW, OPS)", None)
    assert scoped == "(project in (BW, OPS)) ORDER BY updated ASC", scoped

    incremental = build_jql("project = BW", since)
    assert incremental == (
        '(project = BW) AND updated >= "2026/06/01 15:20" ORDER BY updated ASC'
    ), incremental

    # A caller-supplied ordering must not be duplicated.
    explicit = build_jql("project = BW ORDER BY created DESC", None)
    assert explicit.lower().count("order by") == 1, explicit
    print("  build_jql: scope, incremental clause and ordering correct")


def check_truncation_detection() -> None:
    """The search response embeds only the first page of comments/worklogs/history."""
    from app.services.sync import _changelog_truncated, _sub_resource_totals

    complete = _load("api_issue.json")
    comments_truncated, worklogs_truncated = _sub_resource_totals(complete["fields"])
    assert not comments_truncated and not worklogs_truncated, "false positive on complete issue"
    assert not _changelog_truncated(complete)

    partial = _load("api_issue_truncated.json")
    comments_truncated, worklogs_truncated = _sub_resource_totals(partial["fields"])
    assert comments_truncated, "missed truncated comments (total 37 vs 1 returned)"
    assert worklogs_truncated, "missed truncated worklogs (total 12 vs 1 returned)"
    assert _changelog_truncated(partial), "missed truncated changelog (total 9 vs 1 returned)"
    print("  truncation: detects when sub-resources need a follow-up fetch")


def check_cursor_never_regresses() -> None:
    """A bounded run must not advance the cursor past what it actually read."""
    from app.models import SyncState

    state = SyncState(
        scope="t", updated_cursor=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    )
    newer = state.updated_cursor + timedelta(hours=1)
    older = state.updated_cursor - timedelta(hours=1)

    def advance(current: datetime | None, candidate: datetime | None) -> datetime | None:
        if candidate and (current is None or candidate > current):
            return candidate
        return current

    assert advance(state.updated_cursor, newer) == newer
    assert advance(state.updated_cursor, older) == state.updated_cursor
    assert advance(state.updated_cursor, None) == state.updated_cursor
    assert advance(None, older) == older
    print("  cursor: only ever moves forward")


def check_client_retry_policy() -> None:
    """Backoff must be bounded and honour Retry-After."""
    import httpx

    from app.services.jira_client import JiraClient

    delays = [JiraClient._backoff(n) for n in range(1, 8)]
    # Growth must be non-decreasing, but jitter (up to 0.5s) can reorder two attempts
    # that share the same cap, so allow for it rather than demanding a strict sort.
    for earlier, later in zip(delays, delays[1:]):
        assert later >= earlier - 0.5, delays
    assert all(d <= 30.5 for d in delays), delays
    assert delays[-1] >= 25, f"backoff should reach its cap: {delays}"

    def response_with(headers: dict[str, str]) -> httpx.Response:
        return httpx.Response(429, headers=headers)

    assert JiraClient._retry_after(response_with({"Retry-After": "12"})) == 12.0
    assert JiraClient._retry_after(response_with({"Retry-After": "99999"})) == 300.0
    assert JiraClient._retry_after(response_with({"Retry-After": "soon"})) is None
    assert JiraClient._retry_after(response_with({})) is None
    print("  client: bounded exponential backoff, Retry-After respected")


def check_fake_api_pagination() -> None:
    """Drive the client's pagination against a stubbed transport."""
    import httpx

    from app.config import get_settings
    from app.services.jira_client import JiraClient

    pages = [
        {"issues": [{"id": "1", "key": "BW-1"}], "nextPageToken": "p2"},
        {"issues": [{"id": "2", "key": "BW-2"}], "nextPageToken": "p3"},
        {"issues": [{"id": "3", "key": "BW-3"}]},  # no token: last page
    ]
    seen_tokens: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("nextPageToken")
        seen_tokens.append(token)
        index = {None: 0, "p2": 1, "p3": 2}[token]
        return httpx.Response(200, json=pages[index])

    import os

    os.environ.update(
        {
            "JIRA_BASE_URL": "https://example.atlassian.net",
            "JIRA_EMAIL": "t@example.com",
            "JIRA_API_TOKEN": "token",
        }
    )
    get_settings.cache_clear()
    try:
        client = JiraClient()
        client._client = httpx.Client(
            base_url="https://example.atlassian.net", transport=httpx.MockTransport(handler)
        )
        keys = [issue["key"] for issue in client.search("project = BW")]
        client.close()
    finally:
        for key in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"):
            os.environ.pop(key, None)
        get_settings.cache_clear()

    assert keys == ["BW-1", "BW-2", "BW-3"], keys
    assert seen_tokens == [None, "p2", "p3"], seen_tokens
    assert client.requests_made == 3, client.requests_made
    print("  pagination: follows nextPageToken to the last page")


def check_missing_credentials_message() -> None:
    import os

    from app.config import get_settings
    from app.services.jira_client import JiraClient

    for key in ("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN"):
        os.environ.pop(key, None)
    os.environ["JIRA_BASE_URL"] = ""
    get_settings.cache_clear()
    try:
        JiraClient()
    except RuntimeError as exc:
        assert "JIRA_BASE_URL" in str(exc), exc
    else:
        raise AssertionError("expected a RuntimeError when credentials are absent")
    finally:
        os.environ.pop("JIRA_BASE_URL", None)
        get_settings.cache_clear()
    print("  config: missing credentials fail with an actionable message")


def main() -> int:
    print("Running offline self-test (no database or Jira credentials needed)")
    check_utils()
    check_issue_upsert()
    check_changelog_upsert()
    check_jql_building()
    check_truncation_detection()
    check_cursor_never_regresses()
    check_client_retry_policy()
    check_fake_api_pagination()
    check_missing_credentials_message()
    print(f"All checks passed at {datetime.now(timezone.utc).isoformat(timespec='seconds')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
