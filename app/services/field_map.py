import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import JiraField

_CACHE_TTL_SECONDS = 300

# Used when `jira_fields` has not been synced yet. These ids cover the defaults of
# most Jira Cloud sites; run scripts/sync_fields.py for an exact mapping.
_FALLBACK_STORY_POINT_IDS = ("customfield_10016", "customfield_10026", "customfield_10004")
_FALLBACK_SPRINT_IDS = ("customfield_10020", "customfield_10010", "customfield_10007")
_FALLBACK_EPIC_LINK_IDS = ("customfield_10014", "customfield_10008")


@dataclass
class FieldMap:
    names: dict[str, str] = field(default_factory=dict)
    story_point_ids: tuple[str, ...] = _FALLBACK_STORY_POINT_IDS
    sprint_ids: tuple[str, ...] = _FALLBACK_SPRINT_IDS
    epic_link_ids: tuple[str, ...] = _FALLBACK_EPIC_LINK_IDS
    loaded_at: float = 0.0

    def first_value(self, fields: dict[str, Any], ids: tuple[str, ...]) -> Any:
        for field_id in ids:
            if fields.get(field_id) is not None:
                return fields[field_id]
        return None


_cache = FieldMap()


def get_field_map(session: Session) -> FieldMap:
    global _cache
    if _cache.loaded_at and time.monotonic() - _cache.loaded_at < _CACHE_TTL_SECONDS:
        return _cache

    rows = session.execute(
        select(JiraField.id, JiraField.name, JiraField.schema_custom)
    ).all()

    if not rows:
        _cache = FieldMap(loaded_at=time.monotonic())
        return _cache

    names: dict[str, str] = {}
    story, sprint, epic = [], [], []
    for field_id, name, schema_custom in rows:
        if name:
            names[field_id] = name
        custom = (schema_custom or "").lower()
        lowered_name = (name or "").lower()
        if "story-point" in custom or lowered_name in {
            "story points",
            "story point estimate",
        }:
            story.append(field_id)
        elif "gh-sprint" in custom or lowered_name == "sprint":
            sprint.append(field_id)
        elif "gh-epic-link" in custom or lowered_name == "epic link":
            epic.append(field_id)

    _cache = FieldMap(
        names=names,
        story_point_ids=tuple(story) or _FALLBACK_STORY_POINT_IDS,
        sprint_ids=tuple(sprint) or _FALLBACK_SPRINT_IDS,
        epic_link_ids=tuple(epic) or _FALLBACK_EPIC_LINK_IDS,
        loaded_at=time.monotonic(),
    )
    return _cache


def invalidate() -> None:
    global _cache
    _cache = FieldMap()
