"""Map a Jira status name to a load bucket.

Jira's own `statusCategory` cannot carry this: the same status name is filed
under different categories from one project to the next, so the bucket has to
be decided from the name. See `status_buckets` in config/bandwidth.yml.
"""

from __future__ import annotations

import re
from typing import Any

from app.bandwidth.config import load_bandwidth_config

DEFAULT_BUCKET = "active"

_NON_WORD = re.compile(r"[^a-z0-9]+")

# Both maps are rebuilt only when the config object changes identity, which a
# reload guarantees. Lookups run once per open ticket on every scoring pass.
_INDEX_CACHE: tuple[dict[str, Any], dict[str, str]] | None = None
_BUCKET_OF_NAME: tuple[dict[str, Any], dict[str, str]] | None = None


def normalize_status(name: str | None) -> str:
    """Fold case, punctuation and separators so status spellings collapse.

    "Ice-Box", "Ice box" and "ICE BOX" all normalise to "ice box".
    """
    if not name:
        return ""
    return _NON_WORD.sub(" ", name.lower()).strip()


def _bucket_index(cfg: dict[str, Any]) -> dict[str, str]:
    """normalized status name -> bucket key."""
    global _INDEX_CACHE
    if _INDEX_CACHE is not None and _INDEX_CACHE[0] is cfg:
        return _INDEX_CACHE[1]

    index: dict[str, str] = {}
    for bucket_key, meta in (cfg.get("status_buckets") or {}).items():
        for status in (meta or {}).get("statuses") or []:
            key = normalize_status(str(status))
            if key:
                index[key] = bucket_key
    _INDEX_CACHE = (cfg, index)
    return index


def default_bucket(cfg: dict[str, Any] | None = None) -> str:
    cfg = cfg or load_bandwidth_config()
    return str(cfg.get("status_bucket_default") or DEFAULT_BUCKET)


def status_bucket(status_name: str | None, cfg: dict[str, Any] | None = None) -> str:
    global _BUCKET_OF_NAME
    cfg = cfg or load_bandwidth_config()
    if _BUCKET_OF_NAME is None or _BUCKET_OF_NAME[0] is not cfg:
        _BUCKET_OF_NAME = (cfg, {})
    memo = _BUCKET_OF_NAME[1]

    raw = status_name or ""
    hit = memo.get(raw)
    if hit is None:
        hit = _bucket_index(cfg).get(normalize_status(raw)) or default_bucket(cfg)
        memo[raw] = hit
    return hit


def bucket_meta(bucket_key: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg or load_bandwidth_config()
    return (cfg.get("status_buckets") or {}).get(bucket_key) or {}


def bucket_label(bucket_key: str, cfg: dict[str, Any] | None = None) -> str:
    meta = bucket_meta(bucket_key, cfg)
    return str(meta.get("label") or bucket_key.replace("_", " ").title())


def status_multiplier(status_name: str | None, cfg: dict[str, Any] | None = None) -> float:
    cfg = cfg or load_bandwidth_config()
    meta = bucket_meta(status_bucket(status_name, cfg), cfg)
    try:
        return max(0.0, float(meta.get("multiplier", 1.0)))
    except (TypeError, ValueError):
        return 1.0


def is_terminal_status(status_name: str | None, cfg: dict[str, Any] | None = None) -> bool:
    """True when the status means the ticket is finished or abandoned."""
    cfg = cfg or load_bandwidth_config()
    return bool(bucket_meta(status_bucket(status_name, cfg), cfg).get("terminal"))


def terminal_names(names: list[str | None], cfg: dict[str, Any] | None = None) -> list[str]:
    """The subset of `names` that are terminal, for SQL prefiltering."""
    cfg = cfg or load_bandwidth_config()
    return [n for n in names if n and is_terminal_status(n, cfg)]


def unbucketed_statuses(
    names: list[str | None], cfg: dict[str, Any] | None = None
) -> list[str]:
    """Status names that fell through to the default bucket — i.e. ones nobody
    has classified yet. Surfaced so new workflow states do not silently score
    as active work."""
    cfg = cfg or load_bandwidth_config()
    index = _bucket_index(cfg)
    seen: dict[str, None] = {}
    for name in names:
        if name and normalize_status(name) not in index:
            seen.setdefault(name, None)
    return list(seen)
