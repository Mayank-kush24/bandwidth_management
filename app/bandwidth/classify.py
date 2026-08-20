"""Rules engine: classify an issue summary into a work type."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.bandwidth.config import load_bandwidth_config, work_type_meta


@dataclass
class Classification:
    work_type: str
    confidence: float
    matched_rule: str | None
    source: str = "rules"


# Compiling the rule set costs more than running it, and classification runs
# once per open ticket, so both pattern sets are memoised against the config
# object they came from. Holding a reference to that config keeps the identity
# check honest: a reload builds a new dict and therefore misses the cache.
_RULES_CACHE: tuple[dict[str, Any], list[tuple[str, list[re.Pattern[str]]]]] | None = None
_MILESTONE_CACHE: tuple[dict[str, Any], list[re.Pattern[str]]] | None = None
_MILESTONE_HITS: tuple[dict[str, Any], dict[str, bool]] | None = None


def _compile_rules(cfg: dict[str, Any] | None = None) -> list[tuple[str, list[re.Pattern[str]]]]:
    global _RULES_CACHE
    cfg = cfg or load_bandwidth_config()
    if _RULES_CACHE is not None and _RULES_CACHE[0] is cfg:
        return _RULES_CACHE[1]

    rules: list[tuple[str, list[re.Pattern[str]]]] = []
    for key, meta in (cfg.get("work_types") or {}).items():
        if key == "unclassified":
            continue
        patterns = []
        for pat in meta.get("patterns") or []:
            patterns.append(re.compile(pat, re.IGNORECASE))
        if patterns:
            rules.append((key, patterns))
    _RULES_CACHE = (cfg, rules)
    return rules


def _milestone_patterns(cfg: dict[str, Any] | None = None) -> list[re.Pattern[str]]:
    global _MILESTONE_CACHE
    cfg = cfg or load_bandwidth_config()
    if _MILESTONE_CACHE is not None and _MILESTONE_CACHE[0] is cfg:
        return _MILESTONE_CACHE[1]

    pats = (cfg.get("exclusions") or {}).get("milestone_status_patterns") or []
    compiled = [re.compile(p) for p in pats]
    _MILESTONE_CACHE = (cfg, compiled)
    return compiled


def is_milestone_status(status_name: str | None, cfg: dict[str, Any] | None = None) -> bool:
    global _MILESTONE_HITS
    if not status_name:
        return False
    cfg = cfg or load_bandwidth_config()
    # A few dozen distinct status names cover thousands of tickets, so the
    # answer is worth memoising per status rather than re-scanning patterns.
    if _MILESTONE_HITS is None or _MILESTONE_HITS[0] is not cfg:
        _MILESTONE_HITS = (cfg, {})
    memo = _MILESTONE_HITS[1]
    hit = memo.get(status_name)
    if hit is None:
        hit = any(pat.search(status_name) for pat in _milestone_patterns(cfg))
        memo[status_name] = hit
    return hit


def classify_summary(
    summary: str | None,
    *,
    status_name: str | None = None,
    team_key: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> Classification:
    """Classify a ticket. Milestone statuses are tagged as work_type='milestone'."""
    cfg = cfg or load_bandwidth_config()

    if is_milestone_status(status_name, cfg):
        return Classification(
            work_type="milestone",
            confidence=1.0,
            matched_rule="status:milestone",
            source="rules",
        )

    text = summary or ""
    if not text.strip():
        return Classification("unclassified", 0.0, None)

    hits: list[tuple[str, str, float]] = []  # work_type, pattern, score
    for work_type, patterns in _compile_rules(cfg):
        for pat in patterns:
            if pat.search(text):
                hits.append((work_type, pat.pattern, 0.8))
                break

    if not hits:
        return Classification("unclassified", 0.2, None)

    # Team tiebreaker: boost types preferred by the assignee's team.
    meta = work_type_meta(cfg)
    if team_key and len(hits) > 1:
        scored: list[tuple[float, str, str]] = []
        for wt, pat, base in hits:
            prefer = (meta.get(wt) or {}).get("prefer_teams") or []
            boost = 0.15 if team_key in prefer else 0.0
            scored.append((base + boost, wt, pat))
        scored.sort(key=lambda x: (-x[0], x[1]))
        best_score, best_wt, best_pat = scored[0]
        return Classification(best_wt, min(best_score, 1.0), best_pat)

    # First match in YAML order wins when no tiebreaker needed.
    wt, pat, score = hits[0]
    # Slight confidence bump when only one rule matched.
    conf = 0.95 if len(hits) == 1 else score
    return Classification(wt, conf, pat)


def classify_issue(
    *,
    summary: str | None,
    status_name: str | None = None,
    team_key: str | None = None,
    manual_work_type: str | None = None,
    cfg: dict[str, Any] | None = None,
) -> Classification:
    """Respect a stored manual override when provided."""
    if manual_work_type:
        return Classification(
            work_type=manual_work_type,
            confidence=1.0,
            matched_rule="manual_override",
            source="manual",
        )
    return classify_summary(
        summary, status_name=status_name, team_key=team_key, cfg=cfg
    )
