"""Load and cache config/bandwidth.yml."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "bandwidth.yml"


def _default_config() -> dict[str, Any]:
    return {
        "baseline": {
            "weeks": 8,
            "min_weeks": 4,
            "floor": 2.0,
            "trim": True,
            "provisional_label": True,
        },
        "bands": {"green_max": 60, "amber_max": 90},
        "exclusions": {
            "dormant_project_days": 45,
            "milestone_status_patterns": [
                r"(?i)milestone",
                r"(?i)weekly\s*target",
                r"(?i)actions\s+for\s+execution",
            ],
            "exclude_unassigned": True,
            "exclude_done": True,
        },
        "staleness": {"max_multiplier": 1.5},
        "subtask_multiplier": 0.5,
        "issue_type_multipliers": {},
        "work_types": {},
        "teams": {},
        "employees": [],
        "hidden_people": [],
    }


def _fmt_num(value: float) -> str:
    """Compact YAML scalar: 2.0 stays 2.0, integers stay integers when large."""
    if float(value).is_integer():
        as_int = int(value)
        return str(as_int) if abs(as_int) >= 10 else f"{as_int}.0"
    text = f"{float(value):.4f}".rstrip("0").rstrip(".")
    return text if "." in text else f"{text}.0"


def _replace_scalar_line(block: str, key: str, value: float) -> str | None:
    """Replace `key: <num>` in a YAML fragment, keeping trailing comments."""
    pattern = re.compile(
        rf"^([ \t]*{re.escape(key)}:\s*)(\S+)([ \t]*#.*)?$",
        re.MULTILINE,
    )
    match = pattern.search(block)
    if not match:
        return None
    trailing = match.group(3) or ""
    replacement = f"{match.group(1)}{_fmt_num(value)}{trailing}"
    return block[: match.start()] + replacement + block[match.end() :]


def _replace_top_level_scalar(text: str, key: str, value: float) -> str:
    updated = _replace_scalar_line(text, key, value)
    return updated if updated is not None else text


def _replace_nested_scalar(text: str, parent: str, key: str, value: float) -> str:
    """Replace `key:` under a top-level `parent:` mapping (2-space children)."""
    parent_re = re.compile(
        rf"(^{re.escape(parent)}:\s*\n)(.*?)(?=^[^\s#]|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = parent_re.search(text)
    if not match:
        return text
    block = match.group(2)
    updated = _replace_scalar_line(block, key, value)
    if updated is None:
        return text
    return text[: match.start(2)] + updated + text[match.end(2) :]


def _work_type_block_span(text: str, work_type: str) -> tuple[int, int] | None:
    """Return [start, end) of a work_type entry inside `work_types:`."""
    wt_match = re.search(
        r"^work_types:\s*\n(.*?)(?=^[^\s#]|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    if not wt_match:
        return None
    section = wt_match.group(1)
    section_start = wt_match.start(1)
    entry_re = re.compile(
        rf"^  ({re.escape(work_type)}):\s*\n(.*?)(?=^  [^\s#]|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    entry = entry_re.search(section)
    if not entry:
        return None
    return (section_start + entry.start(), section_start + entry.end())


def _replace_in_work_type(
    text: str, work_type: str, field: str, value: float
) -> str:
    span = _work_type_block_span(text, work_type)
    if span is None:
        return text
    start, end = span
    block = text[start:end]
    updated = _replace_scalar_line(block, field, value)
    if updated is None:
        return text
    return text[:start] + updated + text[end:]


def _upsert_issue_type_multipliers(text: str, multipliers: dict[str, float]) -> str:
    """Create or update the `issue_type_multipliers` mapping."""
    section_re = re.compile(
        r"^(issue_type_multipliers:\s*\n)(.*?)(?=^[^\s#]|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = section_re.search(text)
    if not match:
        lines = ["issue_type_multipliers:"]
        for name, mult in sorted(multipliers.items(), key=lambda x: x[0].lower()):
            lines.append(f"  {name}: {_fmt_num(mult)}")
        block = "\n".join(lines) + "\n\n"
        # Prefer inserting before work_types so scoring knobs stay together.
        anchor = re.search(r"^work_types:\s*$", text, re.MULTILINE)
        if anchor:
            return text[: anchor.start()] + block + text[anchor.start() :]
        return text.rstrip() + "\n\n" + block

    header, body = match.group(1), match.group(2)
    existing: dict[str, str] = {}
    other_lines: list[str] = []
    for line in body.splitlines(keepends=True):
        m = re.match(r"^([ \t]*)([^:#\n]+):\s*([^\n#]*)", line)
        if m and m.group(1).startswith(" "):
            existing[m.group(2).strip()] = line
        else:
            other_lines.append(line)

    for name, mult in multipliers.items():
        indent = "  "
        existing[name] = f"{indent}{name}: {_fmt_num(mult)}\n"

    ordered = sorted(existing.items(), key=lambda x: x[0].lower())
    new_body = "".join(line for _, line in ordered)
    if other_lines:
        new_body += "".join(other_lines)
    if not new_body.endswith("\n"):
        new_body += "\n"
    return text[: match.start()] + header + new_body + text[match.end() :]


def update_scoring_config(
    *,
    work_type_scores: dict[str, dict[str, float]] | None = None,
    bands: dict[str, float] | None = None,
    subtask_multiplier: float | None = None,
    issue_type_multipliers: dict[str, float] | None = None,
    path: Path | str | None = None,
) -> dict[str, Any]:
    """Persist load weights / thresholds into bandwidth.yml, preserving comments.

    `work_type_scores` maps work_type key -> {weight?, expected_days?}.
    """
    cfg_path = Path(path) if path else CONFIG_PATH
    text = cfg_path.read_text(encoding="utf-8")

    if bands:
        if "green_max" in bands:
            text = _replace_nested_scalar(text, "bands", "green_max", float(bands["green_max"]))
        if "amber_max" in bands:
            text = _replace_nested_scalar(text, "bands", "amber_max", float(bands["amber_max"]))

    if subtask_multiplier is not None:
        text = _replace_top_level_scalar(text, "subtask_multiplier", float(subtask_multiplier))

    if work_type_scores:
        known = set((load_bandwidth_config(str(cfg_path)).get("work_types") or {}))
        # Prefer keys already in the file; ignore unknown form noise.
        for key, fields in work_type_scores.items():
            if key not in known:
                continue
            if "weight" in fields:
                text = _replace_in_work_type(text, key, "weight", float(fields["weight"]))
            if "expected_days" in fields:
                text = _replace_in_work_type(
                    text, key, "expected_days", float(fields["expected_days"])
                )

    if issue_type_multipliers is not None:
        cleaned = {
            str(name).strip(): float(mult)
            for name, mult in issue_type_multipliers.items()
            if str(name).strip()
        }
        text = _upsert_issue_type_multipliers(text, cleaned)

    cfg_path.write_text(text, encoding="utf-8")
    return reload_bandwidth_config(str(cfg_path))


@lru_cache(maxsize=1)
def load_bandwidth_config(path: str | None = None) -> dict[str, Any]:
    """Return the bandwidth YAML as a dict. Cached until `reload_bandwidth_config()`."""
    cfg_path = Path(path) if path else CONFIG_PATH
    data = _default_config()
    if cfg_path.exists():
        with cfg_path.open(encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh) or {}
        data.update(loaded)
    return data


def reload_bandwidth_config(path: str | None = None) -> dict[str, Any]:
    load_bandwidth_config.cache_clear()
    return load_bandwidth_config(path)


def config_fingerprint(path: str | None = None) -> tuple[int, int]:
    """(mtime_ns, size) of the YAML, for cache keys that must notice edits."""
    cfg_path = Path(path) if path else CONFIG_PATH
    try:
        stat = cfg_path.stat()
    except OSError:
        return (0, 0)
    return (stat.st_mtime_ns, stat.st_size)


_META_CACHE: tuple[dict[str, Any], dict[str, dict[str, Any]]] | None = None


def work_type_meta(cfg: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Work-type table for `cfg`. Treat the result as read-only: it is shared,
    because this is called once per ticket on every scoring pass."""
    global _META_CACHE
    cfg = cfg or load_bandwidth_config()
    if _META_CACHE is None or _META_CACHE[0] is not cfg:
        _META_CACHE = (cfg, dict(cfg.get("work_types") or {}))
    return _META_CACHE[1]


def team_label(team_key: str | None, cfg: dict[str, Any] | None = None) -> str | None:
    if not team_key:
        return None
    cfg = cfg or load_bandwidth_config()
    teams = cfg.get("teams") or {}
    entry = teams.get(team_key) or {}
    return entry.get("label") or team_key


def normalize_person_name(value: str | None) -> str:
    """Lowercase a name and treat dots/underscores as spaces."""
    if not value:
        return ""
    folded = value.replace(".", " ").replace("_", " ").replace("-", " ").lower()
    return " ".join(folded.split())


def hidden_name_set(cfg: dict[str, Any] | None = None) -> set[str]:
    cfg = cfg or load_bandwidth_config()
    names = set()
    for entry in cfg.get("hidden_people") or []:
        if isinstance(entry, dict):
            names.add(normalize_person_name(entry.get("display_name") or entry.get("name")))
            aid = (entry.get("account_id") or "").strip().lower()
            if aid:
                names.add(aid)
        else:
            names.add(normalize_person_name(str(entry)))
    return {n for n in names if n}


def is_hidden_person(
    *,
    display_name: str | None = None,
    account_id: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> bool:
    hidden = hidden_name_set(cfg)
    if not hidden:
        return False
    aid = (account_id or "").strip().lower()
    if aid and aid in hidden:
        return True
    name = normalize_person_name(display_name)
    return bool(name) and name in hidden
