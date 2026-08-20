import hashlib
import re
from datetime import date, datetime, timezone
from typing import Any

_EPOCH_MS_MIN = 10**11  # anything above this is treated as milliseconds


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_dt(value: Any) -> datetime | None:
    """Parse the several timestamp shapes Jira uses into an aware datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > _EPOCH_MS_MIN else value
        return datetime.fromtimestamp(seconds, tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            return parse_dt(int(text))
        # "2024-05-01T12:34:56.789+0530" -> "+05:30" for fromisoformat on older parsers
        text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text.replace("Z", "+00:00"))
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def parse_date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    parsed = parse_dt(value)
    return parsed.date() if parsed else None


def to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def adf_to_text(node: Any) -> str | None:
    """Flatten Atlassian Document Format (API v3 rich text) into plain text.

    Jira v2 webhooks send plain strings, v3 sends an ADF document; handle both so
    the `description`/`body` columns are always queryable text.
    """
    if node is None:
        return None
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        parts = [adf_to_text(item) for item in node]
        return "".join(p for p in parts if p)
    if not isinstance(node, dict):
        return str(node)

    node_type = node.get("type")
    if node_type == "text":
        return node.get("text", "")
    if node_type == "hardBreak":
        return "\n"
    if node_type == "mention":
        return f"@{node.get('attrs', {}).get('text', '').lstrip('@')}"
    if node_type == "emoji":
        return node.get("attrs", {}).get("shortName", "")
    if node_type == "inlineCard":
        return node.get("attrs", {}).get("url", "")

    inner = adf_to_text(node.get("content"))
    if inner is None:
        return None
    if node_type == "doc":
        return inner.rstrip()
    block_types = {
        "paragraph",
        "heading",
        "blockquote",
        "codeBlock",
        "listItem",
        "rule",
        "panel",
        "tableRow",
    }
    return f"{inner}\n" if node_type in block_types else inner


_SPRINT_ATTR_RE = re.compile(r"([A-Za-z]+)=([^,\]]*)")


def parse_sprint_value(value: Any) -> dict[str, Any] | None:
    """Normalize a sprint entry, which arrives as a dict or a GreenHopper toString blob.

    Legacy form:
    com.atlassian.greenhopper.service.sprint.Sprint@1a2b[id=42,name=Sprint 3,state=ACTIVE,...]
    """
    if isinstance(value, dict):
        sprint_id = to_int(value.get("id"))
        if sprint_id is None:
            return None
        return {
            "id": sprint_id,
            "name": value.get("name"),
            "state": value.get("state"),
            "board_id": to_int(value.get("boardId") or value.get("originBoardId")),
            "goal": value.get("goal"),
            "startDate": value.get("startDate"),
            "endDate": value.get("endDate"),
            "completeDate": value.get("completeDate"),
            "raw": value,
        }
    if isinstance(value, str) and "[" in value:
        attrs = {
            k: (None if v in ("<null>", "") else v)
            for k, v in _SPRINT_ATTR_RE.findall(value[value.index("[") + 1 :])
        }
        sprint_id = to_int(attrs.get("id"))
        if sprint_id is None:
            return None
        return {
            "id": sprint_id,
            "name": attrs.get("name"),
            "state": attrs.get("state"),
            "board_id": to_int(attrs.get("rapidViewId")),
            "goal": attrs.get("goal"),
            "startDate": attrs.get("startDate"),
            "endDate": attrs.get("endDate"),
            "completeDate": attrs.get("completeDate"),
            "raw": {"toString": value, **attrs},
        }
    return None


def redact_headers(headers: dict[str, str]) -> dict[str, str]:
    sensitive = {"authorization", "x-hub-signature", "cookie", "x-atlassian-token"}
    return {k: v for k, v in headers.items() if k.lower() not in sensitive}
