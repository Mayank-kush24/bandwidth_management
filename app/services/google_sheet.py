"""Read the Jira Capture webhook spreadsheet live over the Google Sheets API.

This is the same data the xlsx fallback carries, without anyone having to download
an export first. Two things about the sheet shape the code below:

* The tab is an append-only webhook log, so one issue appears once per event. Only
  the newest row per issue key is returned.
* Cells are read as serial numbers rather than formatted text. The sheet's locale is
  day-first, so "03/02/2026" is ambiguous to a parser but the serial never is.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from app.config import get_settings

logger = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

# Sheets counts days from this date, in the spreadsheet's own timezone.
_SERIAL_EPOCH = datetime(1899, 12, 30)
_SECONDS_PER_DAY = 86400

REQUIRED_COLUMNS = ("Issue_Key",)


class GoogleSheetError(RuntimeError):
    """Raised when the sheet cannot be read or is not shaped as expected."""


def _service():
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    settings = get_settings()
    try:
        credentials = Credentials.from_service_account_file(
            settings.google_credentials_path, scopes=SCOPES
        )
    except (OSError, ValueError) as exc:
        raise GoogleSheetError(
            f"Cannot load service account {settings.google_credentials_path!r}: {exc}"
        ) from exc
    # cache_discovery needs a writable disk cache we do not want to depend on.
    return build("sheets", "v4", credentials=credentials, cache_discovery=False)


def _sheet_timezone(service, spreadsheet_id: str) -> ZoneInfo:
    meta = (
        service.spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="properties.timeZone")
        .execute()
    )
    name = (meta.get("properties") or {}).get("timeZone") or "UTC"
    try:
        return ZoneInfo(name)
    except Exception:
        logger.warning("Unknown spreadsheet timezone %r; reading times as UTC", name)
        return ZoneInfo("UTC")


def _serial_to_utc(value: Any, tz: ZoneInfo) -> datetime | None:
    """Convert one cell into an aware UTC datetime.

    A serial is wall-clock time in the spreadsheet's timezone, so the offset has to be
    applied before the value means anything absolute. Rounding to the second keeps the
    float noise inherent in a fractional-day representation out of the database.
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        local = _SERIAL_EPOCH + timedelta(seconds=round(float(value) * _SECONDS_PER_DAY))
        return local.replace(tzinfo=tz).astimezone(timezone.utc)
    # A cell typed as text rather than a date still has to be readable.
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=tz).astimezone(timezone.utc)
        except ValueError:
            continue
    from app.utils import parse_dt

    return parse_dt(text)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _hours_to_seconds(value: Any) -> int | None:
    from app.utils import to_float

    hours = to_float(value)
    return None if hours is None else int(hours * 3600)


def _split_labels(value: Any) -> list[str] | None:
    if value is None or str(value).strip() == "":
        return None
    parts = [part.strip() for part in str(value).split(",") if part.strip()]
    return parts or None


def _row_to_record(row: list[Any], idx: dict[str, int], tz: ZoneInfo) -> dict | None:
    def cell(name: str) -> Any:
        position = idx.get(name)
        if position is None or position >= len(row):
            return None
        return row[position]

    key = _text(cell("Issue_Key"))
    if not key:
        return None

    from app.utils import to_int

    due = _serial_to_utc(cell("Due_Date"), tz)
    return {
        "key": key,
        "id": to_int(cell("Issue_ID")),
        "project_key": _text(cell("Project_Key")),
        "project_name": _text(cell("Project_Name")),
        "issue_type_name": _text(cell("Issue_Type")),
        "priority_name": _text(cell("Priority")),
        "summary": _text(cell("Summary")),
        "assignee": _text(cell("Assignee")),
        "reporter": _text(cell("Reporter")),
        "creator": _text(cell("Creator")),
        "status_name": _text(cell("Status")),
        "status_category": _text(cell("Status_Category")),
        "labels": _split_labels(cell("Labels")),
        "original_estimate_seconds": _hours_to_seconds(cell("Original_Estimate_Hours")),
        "remaining_estimate_seconds": _hours_to_seconds(cell("Remaining_Estimate_Hours")),
        "time_spent_seconds": _hours_to_seconds(cell("Time_Spent_Hours")),
        "jira_created_at": _serial_to_utc(cell("Issue_Created_At"), tz),
        "jira_updated_at": _serial_to_utc(cell("Issue_Updated_At"), tz),
        "due_date": due.date() if due else None,
        "resolution_name": _text(cell("Resolution")),
        "resolved_at": _serial_to_utc(cell("Resolution_Date"), tz),
        "self_url": _text(cell("Issue_URL")),
        "_received_at": _serial_to_utc(cell("Webhook_Received_At"), tz),
    }


def _collapse_events(records: list[dict]) -> list[dict]:
    """Reduce the event log to one current record per issue.

    Some webhook events land as fragments — no timestamps, no reporter, no creator —
    so a row without `Issue_Updated_At` is an incomplete payload rather than an issue
    whose fields were cleared. Complete rows therefore win outright and the most
    recently updated of them is the issue's state. Fragments are only merged, newest
    value first, when an issue was never captured in full.
    """
    by_key: dict[str, list[dict]] = {}
    for record in records:
        by_key.setdefault(record["key"], []).append(record)

    collapsed = []
    for group in by_key.values():
        complete = [row for row in group if row["jira_updated_at"] is not None]
        if complete:
            current = complete[0]
            for candidate in complete[1:]:
                if candidate["jira_updated_at"] >= current["jira_updated_at"]:
                    current = candidate
        else:
            current = dict(group[-1])
            for earlier in reversed(group[:-1]):
                for name, value in earlier.items():
                    if current.get(name) is None and value is not None:
                        current[name] = value
        current.pop("_received_at", None)
        collapsed.append(current)
    return collapsed


def fetch_master_rows() -> list[dict]:
    """Return the latest row per issue, shaped like `sheet_import.load_master_rows`."""
    settings = get_settings()
    if not settings.google_sheet_id:
        raise GoogleSheetError("GOOGLE_SHEET_ID is not set")

    service = _service()
    tz = _sheet_timezone(service, settings.google_sheet_id)
    tab = settings.google_sheet_tab or "Tasks"

    from googleapiclient.errors import HttpError

    try:
        response = (
            service.spreadsheets()
            .values()
            .get(
                spreadsheetId=settings.google_sheet_id,
                range=tab,
                valueRenderOption="UNFORMATTED_VALUE",
                dateTimeRenderOption="SERIAL_NUMBER",
            )
            .execute()
        )
    except HttpError as exc:
        raise GoogleSheetError(
            f"Google Sheets read failed for tab {tab!r}: {exc}. Confirm the sheet is "
            "shared with the service account and the tab name matches."
        ) from exc

    values = response.get("values") or []
    if len(values) < 2:
        logger.info("Google Sheet %s tab %s has no data rows", settings.google_sheet_id, tab)
        return []

    header = [str(name).strip() if name is not None else "" for name in values[0]]
    idx = {name: position for position, name in enumerate(header) if name}
    missing = [name for name in REQUIRED_COLUMNS if name not in idx]
    if missing:
        raise GoogleSheetError(
            f"Tab {tab!r} is missing required column(s): {', '.join(missing)}"
        )

    records = [
        record
        for record in (_row_to_record(row, idx, tz) for row in values[1:] if row)
        if record is not None
    ]
    rows = _collapse_events(records)
    logger.info(
        "Google Sheet read: %s event rows collapsed to %s issues (timezone %s)",
        len(records), len(rows), tz.key,
    )
    return rows
