from __future__ import annotations

from typing import Any, Callable

from .runtime_payloads import argument_tokens

ConfigGetter = Callable[[str, Any], Any]


def should_auto_enqueue_episode(
    config_getter: ConfigGetter,
    *,
    source_type: str,
    source: str = "",
) -> bool:
    if not bool(config_getter("episode.enabled", True)):
        return False
    if not bool(config_getter("episode.generation_enabled", True)):
        return False

    normalized_source_type = str(source_type or "").strip().lower()
    normalized_source = str(source or "").strip().lower()
    disabled_rules = {
        str(item or "").strip().lower()
        for item in argument_tokens(
            config_getter("episode.disabled_source_types", ["person_fact", "knowledge_pack"])
        )
        if str(item or "").strip()
    }
    # 已加工知识包含有权威段落、实体和关系，不应再次交给 LLM 生成 Episode。
    disabled_rules.add("knowledge_pack")
    if normalized_source_type in disabled_rules:
        return False
    if normalized_source:
        for rule in disabled_rules:
            if ":" not in rule:
                continue
            if normalized_source == rule or normalized_source.startswith(f"{rule}:"):
                return False
            rule_type, rule_scope = rule.split(":", 1)
            if rule_type == normalized_source_type and rule_scope and f":{rule_scope}:" in normalized_source:
                return False
    return True


def person_profile_refresh_queue_interval_seconds(config_getter: ConfigGetter) -> float:
    return max(1.0, float(config_getter("person_profile.refresh_queue_interval_seconds", 60) or 60))


def person_profile_refresh_queue_batch_size(config_getter: ConfigGetter) -> int:
    return max(1, int(config_getter("person_profile.refresh_queue_batch_size", 10) or 10))


def person_profile_refresh_debounce_seconds(config_getter: ConfigGetter) -> float:
    return max(0.0, float(config_getter("person_profile.refresh_debounce_seconds", 120) or 0))


def person_profile_refresh_retry_backoff_seconds(config_getter: ConfigGetter) -> float:
    return max(0.0, float(config_getter("person_profile.refresh_retry_backoff_seconds", 300) or 0))


def person_profile_refresh_max_retry(config_getter: ConfigGetter) -> int:
    return max(0, int(config_getter("person_profile.max_retry", 3) or 0))
