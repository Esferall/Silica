"""Rule matching for Focus groups and cross-session sharing scopes."""

from __future__ import annotations

from datetime import datetime
from typing import List, Literal, Optional, Tuple

from maibot_mcp.core.config import FocusTargetRule, ReplyTimingConfig, SharingGroupConfig, TalkRuleItem
from maibot_mcp.onebot.models import parse_session_id

SharingKind = Literal["memory", "expression", "jargon"]


def _parse_hhmm(raw: str) -> Optional[int]:
    parts = raw.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        h = int(parts[0])
        m = int(parts[1])
    except ValueError:
        return None
    if not (0 <= h <= 24 and 0 <= m <= 59):
        return None
    if h == 24 and m > 0:
        return None
    return h * 60 + m


def time_range_matches(time_spec: str, now_dt: Optional[datetime] = None) -> bool:
    """Return True if now_dt falls inside time_spec ('*', '', or 'HH:MM-HH:MM', supporting cross-midnight)."""
    spec = time_spec.strip()
    if not spec or spec == "*":
        return True
    if "-" not in spec:
        return False
    left, right = spec.split("-", 1)
    start_min = _parse_hhmm(left)
    end_min = _parse_hhmm(right)
    if start_min is None or end_min is None:
        return False
    dt = now_dt or datetime.now()
    cur_min = dt.hour * 60 + dt.minute
    if start_min <= end_min:
        return start_min <= cur_min <= end_min
    return cur_min >= start_min or cur_min <= end_min


def resolve_effective_talk_value(
    timing: ReplyTimingConfig,
    session_id: str,
    now_dt: Optional[datetime] = None,
) -> Tuple[float, str]:
    """Resolve effective group talk frequency from talk_rule_groups or default talk_value."""
    try:
        platform, chat_type, target_id = parse_session_id(session_id)
    except ValueError:
        return float(timing.talk_value), "default"

    if chat_type != "group":
        return 1.0, "private"

    active_name = timing.talk_rule_groups.active_group
    active_group = next((g for g in timing.talk_rule_groups.groups if g.name == active_name), None)
    if active_group is None:
        return float(timing.talk_value), "default"

    best_rule: Optional[Tuple[int, TalkRuleItem]] = None
    for rule in active_group.rules:
        if not rule.enabled or rule.chat_type != "group":
            continue
        if rule.platform and rule.platform != "*" and rule.platform != platform:
            continue
        if rule.item_id and rule.item_id != "*" and rule.item_id.strip() != target_id.strip():
            continue
        if not time_range_matches(rule.time, now_dt):
            continue
        # Specificity score: explicit target > wildcard, explicit time > wildcard
        score = 0
        if rule.item_id and rule.item_id != "*":
            score += 4
        if rule.platform and rule.platform != "*":
            score += 2
        if rule.time.strip() and rule.time.strip() != "*":
            score += 1
        if best_rule is None or score > best_rule[0]:
            best_rule = (score, rule)

    if best_rule is not None:
        r = best_rule[1]
        return float(r.value), f"rule:{active_name}({r.item_id or '*'}@{r.time or '*'})"
    return float(timing.talk_value), "default"


def rule_matches(rule: FocusTargetRule, platform: str, chat_type: str, target_id: str) -> bool:
    """Return True if a dynamic target rule matches the given chat coordinates."""
    if rule.platform != "*" and rule.platform != platform:
        return False
    if rule.chat_type != chat_type:
        return False
    if rule.item_id == "*":
        return True
    return rule.item_id.strip() == target_id.strip()


class SharingGroupResolver:
    """Resolves memory/expression/jargon scope IDs for any canonical session_id."""

    def __init__(self, groups: List[SharingGroupConfig]) -> None:
        self._groups = list(groups)

    def update_groups(self, groups: List[SharingGroupConfig]) -> None:
        self._groups = list(groups)

    def resolve_scopes(self, session_id: str, kind: SharingKind) -> List[str]:
        """Return the ordered unique scope IDs applicable to this session."""
        platform, chat_type, target_id = parse_session_id(session_id)
        scopes: List[str] = [session_id]
        for group in self._groups:
            if not group.enabled:
                continue
            if kind == "memory" and not group.share_memory:
                continue
            if kind == "expression" and not group.share_expression:
                continue
            if kind == "jargon" and not group.share_jargon:
                continue
            if any(rule_matches(rule, platform, chat_type, target_id) for rule in group.targets):
                scope_id = f"share:{group.id}"
                if scope_id not in scopes:
                    scopes.append(scope_id)
        return scopes
