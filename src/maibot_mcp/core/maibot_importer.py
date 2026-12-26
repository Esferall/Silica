"""Read-only parser and compatibility mapper from MaiBot bot_config.toml to Silica AppConfig."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import tomlkit

from .config import AppConfig


def _as_dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def _as_str_list(value: Any) -> List[str]:
    if not isinstance(value, list):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def _clamp_float(val: Any, low: float, high: float, default: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _clamp_int(val: Any, low: int, high: int, default: int) -> int:
    try:
        num = int(val)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def _extract_blacklist_user_ids(raw_items: Any) -> List[str]:
    users: List[str] = []
    for item in _as_list(raw_items):
        if isinstance(item, dict):
            uid = str(item.get("user_id") or "").strip()
            if uid and uid not in users:
                users.append(uid)
        elif isinstance(item, str) and item.strip():
            uid = item.strip().split(":")[-1]
            if uid and uid not in users:
                users.append(uid)
    return users


def _normalize_target_rule(raw: Any) -> Dict[str, str] | None:
    if not isinstance(raw, dict):
        return None
    platform = str(raw.get("platform") or "qq").strip() or "qq"
    rule_type = str(raw.get("rule_type") or raw.get("chat_type") or raw.get("type") or "group").strip().lower()
    chat_type = "private" if rule_type == "private" else "group"
    item_id = str(raw.get("item_id") or "").strip() or "*"
    return {"platform": platform, "chat_type": chat_type, "item_id": item_id}


def parse_maibot_bot_config_toml(
    toml_text: str,
    *,
    base_config: AppConfig | None = None,
) -> Tuple[Dict[str, Any], List[str], List[str]]:
    """Parse MaiBot bot_config.toml text into a validated Silica config patch.

    Returns (patch, imported_items, skipped_items). Never writes or touches any source file.
    """
    raw_doc = tomlkit.loads(toml_text)
    raw = raw_doc.unwrap() if hasattr(raw_doc, "unwrap") else dict(raw_doc)
    if not isinstance(raw, dict):
        raise ValueError("TOML 根节点必须是字典对象")

    current = base_config or AppConfig()
    patch: Dict[str, Any] = {}
    imported: List[str] = []
    skipped: List[str] = []

    # 1. [bot] & [personality]
    bot_sec = _as_dict(raw.get("bot"))
    pers_sec = _as_dict(raw.get("personality"))
    personality_patch: Dict[str, Any] = {}
    if "nickname" in bot_sec:
        personality_patch["nickname"] = str(bot_sec["nickname"]).strip() or current.personality.nickname
    if "alias_names" in bot_sec:
        personality_patch["alias_names"] = _as_str_list(bot_sec["alias_names"])
    for key in ("personality", "behavior_style", "reply_style"):
        if key in pers_sec and isinstance(pers_sec[key], str):
            personality_patch[key] = pers_sec[key]
    if "multiple_reply_style" in pers_sec:
        personality_patch["multiple_reply_style"] = _as_str_list(pers_sec["multiple_reply_style"])
    if "multiple_probability" in pers_sec:
        personality_patch["multiple_probability"] = _clamp_float(
            pers_sec["multiple_probability"], 0.0, 1.0, current.personality.multiple_probability
        )
    if isinstance(pers_sec.get("profiles"), list) and pers_sec["profiles"]:
        mapped_profiles: List[Dict[str, Any]] = []
        for idx, prof in enumerate(pers_sec["profiles"]):
            if not isinstance(prof, dict):
                continue
            pname = str(prof.get("name") or f"导入人设_{idx + 1}").strip()
            mapped_profiles.append(
                {
                    "id": f"mb_{idx + 1}_{abs(hash(pname)) % 100000}",
                    "name": pname,
                    "personality": str(prof.get("personality") or ""),
                    "behavior_style": str(prof.get("behavior_style") or ""),
                    "reply_style": str(prof.get("reply_style") or ""),
                    "group_chat_prompt": str(prof.get("group_chat_prompt") or ""),
                    "private_chat_prompt": str(prof.get("private_chat_prompts") or prof.get("private_chat_prompt") or ""),
                }
            )
        if mapped_profiles:
            personality_patch["profiles"] = mapped_profiles

    # 2. [chat], [chat.reply_timing], [chat.reply_style], [experimental.*_attention_drift]
    chat_sec = _as_dict(raw.get("chat"))
    timing_sec = _as_dict(chat_sec.get("reply_timing"))
    style_sec = _as_dict(chat_sec.get("reply_style"))
    exp_sec = _as_dict(raw.get("experimental"))

    if "group_chat_prompt" in style_sec and isinstance(style_sec["group_chat_prompt"], str):
        personality_patch["group_chat_prompt"] = style_sec["group_chat_prompt"]
    if "private_chat_prompts" in style_sec and isinstance(style_sec["private_chat_prompts"], str):
        personality_patch["private_chat_prompt"] = style_sec["private_chat_prompts"]

    chat_overrides = {k: v.model_dump(mode="json") for k, v in current.chat_overrides.items()}
    chat_prompts = dict(current.personality.chat_prompts)
    overrides_touched = False

    if isinstance(style_sec.get("chat_prompts"), list) and style_sec["chat_prompts"]:
        for item in style_sec["chat_prompts"]:
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "qq").strip() or "qq"
            rtype = "private" if str(item.get("rule_type") or "group").strip().lower() == "private" else "group"
            iid = str(item.get("item_id") or "").strip()
            pr = str(item.get("prompt") or "").strip()
            if iid and pr:
                sid = f"{plat}:{rtype}:{iid}"
                chat_prompts[sid] = pr
                ov = dict(
                    chat_overrides.get(
                        sid,
                        {
                            "paused": "inherit",
                            "learn_expression": "inherit",
                            "use_expression": "inherit",
                            "learn_jargon": "inherit",
                            "use_jargon": "inherit",
                            "custom_prompt": "",
                        },
                    )
                )
                ov["custom_prompt"] = pr
                chat_overrides[sid] = ov
                overrides_touched = True
        personality_patch["chat_prompts"] = chat_prompts

    if personality_patch:
        patch["personality"] = personality_patch
        imported.append(f"身份与人格 ({len(personality_patch)} 项)")

    rt_patch: Dict[str, Any] = {}
    if "enable_reply_at" in chat_sec:
        rt_patch["enable_reply_at"] = bool(chat_sec["enable_reply_at"])
    if "creative_mode" in chat_sec:
        rt_patch["creative_mode"] = bool(chat_sec["creative_mode"])
    if "max_context_size" in chat_sec:
        rt_patch["max_context_size"] = _clamp_int(chat_sec["max_context_size"], 5, 200, current.reply_timing.max_context_size)
    if "max_private_context_size" in chat_sec:
        rt_patch["max_private_context_size"] = _clamp_int(
            chat_sec["max_private_context_size"], 5, 200, current.reply_timing.max_private_context_size
        )
    if timing_sec.get("message_debounce_mode") in ("off", "fast", "natural", "steady"):
        rt_patch["group_debounce_mode"] = timing_sec["message_debounce_mode"]
    if timing_sec.get("private_message_debounce_mode") in ("off", "fast", "natural", "steady"):
        rt_patch["private_debounce_mode"] = timing_sec["private_message_debounce_mode"]
    if style_sec.get("group_quote_frequency") in ("never", "occasionally", "often"):
        rt_patch["group_quote_frequency"] = style_sec["group_quote_frequency"]
    if style_sec.get("private_quote_frequency") in ("never", "occasionally", "often"):
        rt_patch["private_quote_frequency"] = style_sec["private_quote_frequency"]
    if "talk_value" in timing_sec:
        rt_patch["talk_value"] = _clamp_float(timing_sec["talk_value"], 0.0, 1.0, current.reply_timing.talk_value)
    if "mentioned_bot_reply" in timing_sec:
        rt_patch["mentioned_bot_reply"] = bool(timing_sec["mentioned_bot_reply"])
    if "inevitable_at_reply" in timing_sec:
        rt_patch["inevitable_at_reply"] = bool(timing_sec["inevitable_at_reply"])
    if "private_reply_paused" in timing_sec:
        rt_patch["private_reply_paused"] = bool(timing_sec["private_reply_paused"])

    if "no_action_backoff_base_seconds" in timing_sec:
        base_s = _clamp_float(timing_sec["no_action_backoff_base_seconds"], 0.0, 300.0, 10.0)
        if base_s > 0:
            rt_patch["no_action_backoff_enabled"] = True
            rt_patch["no_action_backoff_base_seconds"] = max(1.0, base_s)
        else:
            rt_patch["no_action_backoff_enabled"] = False
    if "no_action_backoff_cap_seconds" in timing_sec:
        rt_patch["no_action_backoff_cap_seconds"] = _clamp_float(timing_sec["no_action_backoff_cap_seconds"], 5.0, 1800.0, 120.0)
    if "no_action_backoff_start_count" in timing_sec:
        rt_patch["no_action_backoff_start_count"] = _clamp_int(timing_sec["no_action_backoff_start_count"], 1, 20, 2)
    if "no_action_backoff_bypass_pending_count" in timing_sec:
        rt_patch["no_action_backoff_bypass_pending_count"] = _clamp_int(
            timing_sec["no_action_backoff_bypass_pending_count"], 0, 50, 4
        )

    if isinstance(timing_sec.get("private_reply_pause_rules"), list):
        for rule in timing_sec["private_reply_pause_rules"]:
            if not isinstance(rule, dict):
                continue
            plat = str(rule.get("platform") or "qq").strip() or "qq"
            uid = str(rule.get("item_id") or "").strip()
            if not uid:
                continue
            sid = f"{plat}:private:{uid}"
            ov = dict(
                chat_overrides.get(
                    sid,
                    {
                        "paused": "inherit",
                        "learn_expression": "inherit",
                        "use_expression": "inherit",
                        "learn_jargon": "inherit",
                        "use_jargon": "inherit",
                        "custom_prompt": "",
                    },
                )
            )
            ov["paused"] = "on" if bool(rule.get("paused", True)) else "off"
            chat_overrides[sid] = ov
            overrides_touched = True

    trg_raw = _as_dict(timing_sec.get("talk_rule_groups"))
    if trg_raw and isinstance(trg_raw.get("groups"), list):
        mapped_groups: List[Dict[str, Any]] = []
        for grp in trg_raw["groups"]:
            if not isinstance(grp, dict):
                continue
            gname = str(grp.get("name") or "默认").strip() or "默认"
            mapped_rules: List[Dict[str, Any]] = []
            for r in _as_list(grp.get("rules")):
                if not isinstance(r, dict):
                    continue
                mapped_rules.append(
                    {
                        "enabled": bool(r.get("enabled", True)),
                        "platform": str(r.get("platform") or "qq").strip() or "qq",
                        "chat_type": "private"
                        if str(r.get("rule_type") or r.get("chat_type") or "group").strip().lower() == "private"
                        else "group",
                        "item_id": str(r.get("item_id") or "").strip(),
                        "time": str(r.get("time") or "*").strip() or "*",
                        "value": _clamp_float(r.get("value"), 0.0, 1.0, 0.5),
                    }
                )
            mapped_groups.append({"name": gname, "rules": mapped_rules})
        if mapped_groups:
            active_g = str(trg_raw.get("active_group") or mapped_groups[0]["name"]).strip()
            if not any(g["name"] == active_g for g in mapped_groups):
                active_g = mapped_groups[0]["name"]
            rt_patch["talk_rule_groups"] = {"active_group": active_g, "groups": mapped_groups}

    for exp_key, target_key in (
        ("group_attention_drift", "group_attention_drift"),
        ("private_attention_drift", "private_attention_drift"),
    ):
        drift_raw = _as_dict(exp_sec.get(exp_key))
        if drift_raw:
            drift_patch: Dict[str, Any] = {}
            if "enabled" in drift_raw:
                drift_patch["enabled"] = bool(drift_raw["enabled"])
            if drift_raw.get("drift_level") in ("subtle", "active", "scattered", "wild"):
                drift_patch["drift_level"] = drift_raw["drift_level"]
            if drift_raw.get("anchor_policy") in ("strict", "balanced", "loose"):
                drift_patch["anchor_policy"] = drift_raw["anchor_policy"]
            if drift_raw.get("reaction_style") in ("reserved", "natural", "lively"):
                drift_patch["reaction_style"] = drift_raw["reaction_style"]
            if drift_patch:
                rt_patch[target_key] = drift_patch

    if isinstance(exp_sec.get("lightweight_private_chats"), list):
        lw_rules = [
            r
            for r in (_normalize_target_rule(item) for item in exp_sec["lightweight_private_chats"])
            if r is not None
        ]
        for rule in lw_rules:
            rule["chat_type"] = "private"
        rt_patch["lightweight_private_chats"] = lw_rules

    if rt_patch:
        patch["reply_timing"] = rt_patch
        imported.append(f"聊天节奏与动态规则 ({len(rt_patch)} 项)")

    # 3. [visual]
    vis_sec = _as_dict(raw.get("visual"))
    vis_patch: Dict[str, Any] = {}
    if vis_sec.get("visual_style") in ("enable", "only_emoji", "disable"):
        vis_patch["visual_style"] = vis_sec["visual_style"]
    if vis_sec.get("image_quality") in ("normal", "high"):
        vis_patch["image_quality"] = vis_sec["image_quality"]
    if "max_image_num" in vis_sec:
        vis_patch["max_image_num"] = _clamp_int(vis_sec["max_image_num"], 1, 32, current.visual.max_image_num)
    if "wait_image_recognize_max_time" in vis_sec:
        vis_patch["wait_image_recognize_max_time"] = _clamp_float(
            vis_sec["wait_image_recognize_max_time"], 0.0, 120.0, current.visual.wait_image_recognize_max_time
        )
    if "handle_oversized_images" in vis_sec:
        vis_patch["handle_oversized_images"] = bool(vis_sec["handle_oversized_images"])
    if "max_image_size_mb" in vis_sec:
        val_mb = _clamp_float(vis_sec["max_image_size_mb"], 0.0, 64.0, current.visual.max_image_size_mb)
        if val_mb >= 1.0:
            vis_patch["max_image_size_mb"] = val_mb
    if vis_sec.get("oversized_image_handle_method") in ("compress", "discard"):
        vis_patch["oversized_image_handle_method"] = vis_sec["oversized_image_handle_method"]
    vis_cleanup = _as_dict(vis_sec.get("image_cache_cleanup"))
    if "enabled" in vis_cleanup:
        vis_patch["image_cache_cleanup_enabled"] = bool(vis_cleanup["enabled"])
    if "check_interval_hours" in vis_cleanup:
        vis_patch["image_cache_cleanup_interval_hours"] = _clamp_float(
            vis_cleanup["check_interval_hours"], 1.0, 720.0, current.visual.image_cache_cleanup_interval_hours
        )
    if "image_file_retention_days" in vis_cleanup:
        vis_patch["image_cache_retention_days"] = _clamp_int(
            vis_cleanup["image_file_retention_days"], 1, 365, current.visual.image_cache_retention_days
        )
    if "no_file_result_retention_days" in vis_cleanup:
        vis_patch["no_file_result_retention_days"] = _clamp_int(
            vis_cleanup["no_file_result_retention_days"], 1, 365, current.visual.no_file_result_retention_days
        )
    if vis_patch:
        patch["visual"] = vis_patch
        imported.append(f"图片与视觉 ({len(vis_patch)} 项)")

    # 3b. [capabilities].files & [files]
    cap_sec = _as_dict(raw.get("capabilities"))
    files_sec = _as_dict(raw.get("files"))
    files_patch: Dict[str, Any] = {}
    if "files" in cap_sec:
        files_patch["enabled"] = bool(cap_sec["files"])
    if "max_file_mib" in files_sec:
        files_patch["max_file_mib"] = _clamp_int(files_sec["max_file_mib"], 1, 512, current.files.max_file_mib)
    if "max_storage_gib" in files_sec:
        files_patch["max_storage_gib"] = _clamp_float(files_sec["max_storage_gib"], 0.1, 500.0, current.files.max_storage_gib)
    if "max_text_mib" in files_sec:
        files_patch["max_text_mib"] = _clamp_int(files_sec["max_text_mib"], 1, 64, current.files.max_text_mib)
    if "cache_days" in files_sec:
        files_patch["cache_days"] = _clamp_int(files_sec["cache_days"], 1, 365, current.files.cache_days)
    if "max_concurrent_transfers" in files_sec:
        files_patch["max_concurrent_transfers"] = _clamp_int(
            files_sec["max_concurrent_transfers"], 1, 32, current.files.max_concurrent_transfers
        )
    if "transfer_timeout" in files_sec:
        files_patch["transfer_timeout"] = _clamp_float(files_sec["transfer_timeout"], 5.0, 600.0, current.files.transfer_timeout)
    if "trusted_download_origins" in files_sec:
        files_patch["trusted_download_origins"] = _as_str_list(files_sec["trusted_download_origins"])
    if files_patch:
        patch["files"] = files_patch
        imported.append(f"聊天文件附件 ({len(files_patch)} 项)")

    # 4. [message_receive], [response_post_process], [response_splitter]
    recv_sec = _as_dict(raw.get("message_receive"))
    mf_patch: Dict[str, Any] = {}
    if "ban_words" in recv_sec:
        mf_patch["ban_words"] = _as_str_list(recv_sec["ban_words"])
    if "ban_msgs_regex" in recv_sec:
        mf_patch["ban_msgs_regex"] = _as_str_list(recv_sec["ban_msgs_regex"])
    if mf_patch:
        patch["message_filter"] = mf_patch
        imported.append(f"消息屏蔽过滤 (屏蔽词 {len(mf_patch.get('ban_words', []))} / 正则 {len(mf_patch.get('ban_msgs_regex', []))})")

    pp_sec = _as_dict(raw.get("response_post_process"))
    sp_sec = _as_dict(raw.get("response_splitter"))
    dbg_sec = _as_dict(raw.get("debug"))
    pp_patch: Dict[str, Any] = {}
    if "enable_response_post_process" in pp_sec:
        pp_patch["enable_post_process"] = bool(pp_sec["enable_response_post_process"])
    if "remove_bracket_content" in pp_sec:
        pp_patch["remove_bracket_content"] = bool(pp_sec["remove_bracket_content"])
    if "typing_speed" in pp_sec:
        pp_patch["typing_speed"] = _clamp_float(pp_sec["typing_speed"], 0.0, 5.0, current.post_process.typing_speed)
    if "gemini_reply_compatibility" in dbg_sec:
        pp_patch["enable_gemini_guard"] = bool(dbg_sec["gemini_reply_compatibility"])
    if "enable" in sp_sec:
        pp_patch["splitter_enable"] = bool(sp_sec["enable"])
    if "max_length" in sp_sec:
        pp_patch["max_length"] = _clamp_int(sp_sec["max_length"], 32, 4096, current.post_process.max_length)
    if "max_sentence_num" in sp_sec:
        pp_patch["max_sentence_num"] = _clamp_int(sp_sec["max_sentence_num"], 1, 32, current.post_process.max_sentence_num)
    if "max_split_num" in sp_sec:
        pp_patch["max_split_num"] = _clamp_int(sp_sec["max_split_num"], 1, 10, current.post_process.max_split_num)
    if "enable_kaomoji_protection" in sp_sec:
        pp_patch["enable_kaomoji_protection"] = bool(sp_sec["enable_kaomoji_protection"])
    if "enable_overflow_return_all" in sp_sec:
        pp_patch["enable_overflow_return_all"] = bool(sp_sec["enable_overflow_return_all"])
    if pp_patch:
        patch["post_process"] = pp_patch
        imported.append(f"回复后处理与拆句 ({len(pp_patch)} 项)")

    # 5. [expression], [jargon], [emoji]
    expr_sec = _as_dict(raw.get("expression"))
    jar_sec = _as_dict(raw.get("jargon"))
    emo_sec = _as_dict(raw.get("emoji"))
    learn_patch: Dict[str, Any] = {}

    if "expression_checked_only" in expr_sec:
        learn_patch["expression_checked_only"] = bool(expr_sec["expression_checked_only"])
    if "expression_self_reflect" in expr_sec:
        learn_patch["expression_self_reflect"] = bool(expr_sec["expression_self_reflect"])
    if "use_vector_expression" in expr_sec:
        learn_patch["use_vector_expression"] = bool(expr_sec["use_vector_expression"])
    if "learning_blacklist" in expr_sec:
        learn_patch["expression_blacklist_users"] = _extract_blacklist_user_ids(expr_sec["learning_blacklist"])
    if "learning_blacklist" in jar_sec:
        learn_patch["jargon_blacklist_users"] = _extract_blacklist_user_ids(jar_sec["learning_blacklist"])

    for list_key, use_field, learn_field, sec_obj in (
        ("learning_list", "use_expression", "learn_expression", expr_sec),
        ("learning_list", "use_jargon", "learn_jargon", jar_sec),
    ):
        for item in _as_list(sec_obj.get(list_key)):
            if not isinstance(item, dict):
                continue
            plat = str(item.get("platform") or "").strip()
            iid = str(item.get("item_id") or "").strip()
            if not plat and not iid:
                if "use" in item:
                    learn_patch[use_field] = bool(item["use"])
                if "learn" in item:
                    learn_patch[learn_field] = bool(item["learn"])
            elif iid:
                rtype = "private" if str(item.get("type") or "group").strip().lower() == "private" else "group"
                sid = f"{plat or 'qq'}:{rtype}:{iid}"
                ov = dict(
                    chat_overrides.get(
                        sid,
                        {
                            "paused": "inherit",
                            "learn_expression": "inherit",
                            "use_expression": "inherit",
                            "learn_jargon": "inherit",
                            "use_jargon": "inherit",
                            "custom_prompt": "",
                        },
                    )
                )
                if "use" in item:
                    ov[use_field] = "on" if bool(item["use"]) else "off"
                if "learn" in item:
                    ov[learn_field] = "on" if bool(item["learn"]) else "off"
                chat_overrides[sid] = ov
                overrides_touched = True

    if "steal_emoji" in emo_sec:
        learn_patch["emoji_steal_enabled"] = bool(emo_sec["steal_emoji"])
    if "max_reg_num" in emo_sec:
        learn_patch["emoji_max_count"] = _clamp_int(emo_sec["max_reg_num"], 20, 5000, current.learning.emoji_max_count)
    if "do_replace" in emo_sec:
        learn_patch["emoji_do_replace"] = bool(emo_sec["do_replace"])
    if "max_emoji_size_mb" in emo_sec:
        val_mb = _clamp_float(emo_sec["max_emoji_size_mb"], 0.0, 32.0, current.learning.max_emoji_size_mb)
        if val_mb >= 0.5:
            learn_patch["max_emoji_size_mb"] = val_mb
    if "content_filtration" in emo_sec:
        learn_patch["emoji_content_filtration"] = bool(emo_sec["content_filtration"])
    emo_cleanup = _as_dict(emo_sec.get("cache_cleanup"))
    if "enabled" in emo_cleanup:
        learn_patch["emoji_cache_cleanup_enabled"] = bool(emo_cleanup["enabled"])
    if "check_interval_hours" in emo_cleanup:
        learn_patch["emoji_cache_cleanup_interval_hours"] = _clamp_float(
            emo_cleanup["check_interval_hours"], 1.0, 720.0, current.learning.emoji_cache_cleanup_interval_hours
        )
    if "emoji_file_retention_days" in emo_cleanup:
        learn_patch["emoji_retention_days"] = _clamp_int(
            emo_cleanup["emoji_file_retention_days"], 1, 365, current.learning.emoji_retention_days
        )
    if "no_file_record_retention_days" in emo_cleanup:
        learn_patch["emoji_no_file_record_retention_days"] = _clamp_int(
            emo_cleanup["no_file_record_retention_days"], 1, 365, current.learning.emoji_no_file_record_retention_days
        )

    if learn_patch:
        patch["learning"] = learn_patch
        imported.append(f"学习与表情包 ({len(learn_patch)} 项)")

    # 6. [a_memorix]
    am_sec = _as_dict(raw.get("a_memorix"))
    mem_patch: Dict[str, Any] = {}
    if am_sec:
        am_plugin = _as_dict(am_sec.get("plugin"))
        am_integ = _as_dict(am_sec.get("integration"))
        am_emb = _as_dict(am_sec.get("embedding"))
        am_img = _as_dict(am_sec.get("image_memory"))
        am_ret = _as_dict(am_sec.get("retrieval"))
        am_thr = _as_dict(am_sec.get("threshold"))
        am_flt = _as_dict(am_sec.get("filter"))
        am_epi = _as_dict(am_sec.get("episode"))
        am_prof = _as_dict(am_sec.get("person_profile"))
        am_evo = _as_dict(am_sec.get("memory"))

        if "enabled" in am_plugin:
            mem_patch["enabled"] = bool(am_plugin["enabled"])
        if "enable_memory_query_tool" in am_integ:
            mem_patch["enable_memory_query_tool"] = bool(am_integ["enable_memory_query_tool"])
        if "memory_query_default_limit" in am_integ:
            mem_patch["memory_query_default_limit"] = _clamp_int(am_integ["memory_query_default_limit"], 1, 20, 5)
        if "enable_person_profile_query_tool" in am_integ:
            mem_patch["enable_person_profile_query_tool"] = bool(am_integ["enable_person_profile_query_tool"])
        if "enable_person_profile_injection" in am_integ:
            mem_patch["person_profile_injection_enabled"] = bool(am_integ["enable_person_profile_injection"])
        if "person_profile_injection_max_profiles" in am_integ:
            mem_patch["person_profile_injection_max_profiles"] = _clamp_int(
                am_integ["person_profile_injection_max_profiles"], 1, 12, 3
            )
        if "heuristic_memory_recall_enabled" in am_integ:
            mem_patch["auto_pre_inject"] = bool(am_integ["heuristic_memory_recall_enabled"])
        if "heuristic_memory_recall_limit" in am_integ:
            mem_patch["pre_inject_limit"] = _clamp_int(am_integ["heuristic_memory_recall_limit"], 1, 20, 5)
        if "heuristic_memory_recall_window_size" in am_integ:
            mem_patch["heuristic_recall_window_size"] = _clamp_int(am_integ["heuristic_memory_recall_window_size"], 3, 100, 20)
        if "heuristic_memory_recall_max_chars" in am_integ:
            mem_patch["heuristic_recall_max_chars"] = _clamp_int(am_integ["heuristic_memory_recall_max_chars"], 100, 8000, 900)
        if "heuristic_memory_recall_min_interval_seconds" in am_integ:
            mem_patch["heuristic_recall_min_interval_seconds"] = _clamp_float(
                am_integ["heuristic_memory_recall_min_interval_seconds"], 0.0, 3600.0, 180.0
            )
        if "heuristic_memory_recall_min_new_messages" in am_integ:
            mem_patch["heuristic_recall_min_new_messages"] = _clamp_int(
                am_integ["heuristic_memory_recall_min_new_messages"], 0, 200, 0
            )
        if "heuristic_memory_recall_cache_ttl_seconds" in am_integ:
            mem_patch["heuristic_recall_cache_ttl_seconds"] = _clamp_float(
                am_integ["heuristic_memory_recall_cache_ttl_seconds"], 0.0, 3600.0, 300.0
            )
        if "heuristic_memory_cross_chat_enabled" in am_integ:
            mem_patch["cross_chat_recall_enabled"] = bool(am_integ["heuristic_memory_cross_chat_enabled"])
        if "heuristic_memory_group_to_private_enabled" in am_integ:
            mem_patch["group_to_private_recall_enabled"] = bool(am_integ["heuristic_memory_group_to_private_enabled"])
        if "heuristic_memory_private_to_group_enabled" in am_integ:
            mem_patch["private_to_group_recall_enabled"] = bool(am_integ["heuristic_memory_private_to_group_enabled"])
        if "person_fact_writeback_enabled" in am_integ:
            mem_patch["person_fact_writeback_enabled"] = bool(am_integ["person_fact_writeback_enabled"])
        if "chat_summary_writeback_enabled" in am_integ:
            mem_patch["background_ingest_enabled"] = bool(am_integ["chat_summary_writeback_enabled"])
        if "chat_summary_writeback_message_threshold" in am_integ:
            mem_patch["ingest_message_threshold"] = _clamp_int(am_integ["chat_summary_writeback_message_threshold"], 3, 200, 18)
        if "chat_summary_writeback_context_length" in am_integ:
            mem_patch["ingest_context_length"] = _clamp_int(am_integ["chat_summary_writeback_context_length"], 5, 200, 36)
        for bool_key in (
            "fuzzy_modify_enabled",
            "fuzzy_modify_auto_execute_enabled",
            "fuzzy_modify_allow_global_scope",
            "feedback_correction_enabled",
            "feedback_correction_prefilter_enabled",
            "feedback_correction_paragraph_mark_enabled",
            "feedback_correction_paragraph_hard_filter_enabled",
            "feedback_correction_profile_refresh_enabled",
            "feedback_correction_profile_force_refresh_on_read",
            "feedback_correction_episode_rebuild_enabled",
            "feedback_correction_episode_query_block_enabled",
        ):
            if bool_key in am_integ:
                mem_patch[bool_key] = bool(am_integ[bool_key])
        if "fuzzy_modify_confirm_threshold" in am_integ:
            mem_patch["fuzzy_modify_confirm_threshold"] = _clamp_float(am_integ["fuzzy_modify_confirm_threshold"], 0.0, 1.0, 0.85)
        if "fuzzy_modify_candidate_limit" in am_integ:
            mem_patch["fuzzy_modify_candidate_limit"] = _clamp_int(am_integ["fuzzy_modify_candidate_limit"], 1, 100, 20)
        if "fuzzy_modify_max_targets" in am_integ:
            mem_patch["fuzzy_modify_max_targets"] = _clamp_int(am_integ["fuzzy_modify_max_targets"], 1, 50, 5)
        if "feedback_correction_window_hours" in am_integ:
            mem_patch["feedback_correction_window_hours"] = _clamp_float(am_integ["feedback_correction_window_hours"], 0.1, 168.0, 12.0)
        if "feedback_correction_check_interval_minutes" in am_integ:
            mem_patch["feedback_correction_check_interval_minutes"] = _clamp_int(
                am_integ["feedback_correction_check_interval_minutes"], 1, 1440, 30
            )
        if "feedback_correction_batch_size" in am_integ:
            mem_patch["feedback_correction_batch_size"] = _clamp_int(am_integ["feedback_correction_batch_size"], 1, 200, 20)
        if "feedback_correction_auto_apply_threshold" in am_integ:
            mem_patch["feedback_correction_auto_apply_threshold"] = _clamp_float(
                am_integ["feedback_correction_auto_apply_threshold"], 0.0, 1.0, 0.85
            )
        if "feedback_correction_max_feedback_messages" in am_integ:
            mem_patch["feedback_correction_max_feedback_messages"] = _clamp_int(
                am_integ["feedback_correction_max_feedback_messages"], 1, 200, 30
            )
        if "feedback_correction_reconcile_interval_minutes" in am_integ:
            mem_patch["feedback_correction_reconcile_interval_minutes"] = _clamp_int(
                am_integ["feedback_correction_reconcile_interval_minutes"], 1, 1440, 30
            )
        if "feedback_correction_reconcile_batch_size" in am_integ:
            mem_patch["feedback_correction_reconcile_batch_size"] = _clamp_int(
                am_integ["feedback_correction_reconcile_batch_size"], 1, 200, 20
            )

        if "dimension" in am_emb:
            mem_patch["embedding_dimension"] = _clamp_int(am_emb["dimension"], 16, 8192, current.memory.embedding_dimension)
        for budget_key in ("paragraph_index_cache_mib", "graph_index_cache_mib"):
            budget = am_emb.get(budget_key)
            if type(budget) is int and budget >= 0:
                mem_patch[budget_key] = budget
        if am_emb.get("dimension_request_mode") in ("explicit", "always", "never"):
            mem_patch["embedding_dimension_request_mode"] = am_emb["dimension_request_mode"]
        if "batch_size" in am_emb:
            mem_patch["embedding_batch_size"] = _clamp_int(am_emb["batch_size"], 1, 256, 32)
        if "max_concurrent" in am_emb:
            mem_patch["embedding_max_concurrent"] = _clamp_int(am_emb["max_concurrent"], 1, 32, 5)
        if "enable_cache" in am_emb:
            mem_patch["embedding_enable_cache"] = bool(am_emb["enable_cache"])
        if "runtime_train_threshold" in am_emb:
            mem_patch["embedding_runtime_train_threshold"] = _clamp_int(am_emb["runtime_train_threshold"], 16, 100000, 256)

        if "enabled" in am_img:
            mem_patch["image_memory_enabled"] = bool(am_img["enabled"])
        if "similarity_threshold" in am_img:
            mem_patch["image_memory_similarity_threshold"] = _clamp_float(am_img["similarity_threshold"], 0.0, 1.0, 0.72)
        if "candidate_limit" in am_img:
            mem_patch["image_memory_candidate_limit"] = _clamp_int(am_img["candidate_limit"], 1, 50, 8)
        if "max_bytes" in am_img:
            mem_patch["image_memory_max_bytes"] = _clamp_int(am_img["max_bytes"], 102400, 64 * 1024 * 1024, 10 * 1024 * 1024)
        if "max_pixels" in am_img:
            mem_patch["image_memory_max_pixels"] = _clamp_int(am_img["max_pixels"], 65536, 100_000_000, 16_000_000)

        if "min_threshold" in am_thr:
            mem_patch["retrieval_similarity_threshold"] = _clamp_float(am_thr["min_threshold"], 0.0, 1.0, 0.29)
        if "max_threshold" in am_thr:
            mem_patch["retrieval_max_threshold"] = _clamp_float(am_thr["max_threshold"], 0.0, 1.0, 0.95)
        if "percentile" in am_thr:
            mem_patch["retrieval_percentile"] = _clamp_float(am_thr["percentile"], 0.0, 100.0, 75.0)
        if "min_results" in am_thr:
            mem_patch["retrieval_min_results"] = _clamp_int(am_thr["min_results"], 1, 20, 4)

        am_fusion = _as_dict(am_ret.get("fusion"))
        if "vector_weight" in am_fusion:
            mem_patch["retrieval_vector_weight"] = _clamp_float(am_fusion["vector_weight"], 0.0, 1.0, 0.7)
        if "bm25_weight" in am_fusion:
            mem_patch["retrieval_bm25_weight"] = _clamp_float(am_fusion["bm25_weight"], 0.0, 1.0, 0.3)
        if "rrf_k" in am_fusion:
            mem_patch["retrieval_rrf_k"] = _clamp_int(am_fusion["rrf_k"], 1, 500, 60)
        if "top_k_paragraphs" in am_ret:
            mem_patch["retrieval_top_k_paragraphs"] = _clamp_int(am_ret["top_k_paragraphs"], 1, 100, 20)
        if "top_k_relations" in am_ret:
            mem_patch["retrieval_top_k_relations"] = _clamp_int(am_ret["top_k_relations"], 1, 100, 10)
        if "top_k_final" in am_ret:
            mem_patch["retrieval_top_k_final"] = _clamp_int(am_ret["top_k_final"], 1, 50, 10)
        if "enable_ppr" in am_ret:
            mem_patch["retrieval_enable_ppr"] = bool(am_ret["enable_ppr"])
        if "ppr_alpha" in am_ret:
            mem_patch["retrieval_ppr_alpha"] = _clamp_float(am_ret["ppr_alpha"], 0.05, 0.99, 0.85)
        am_sp = _as_dict(am_ret.get("sparse"))
        if am_sp.get("mode") in ("auto", "fallback_only", "hybrid"):
            mem_patch["retrieval_sparse_mode"] = am_sp["mode"]
        if am_sp.get("tokenizer_mode") in ("jieba", "mixed", "char_2gram"):
            mem_patch["retrieval_sparse_tokenizer_mode"] = am_sp["tokenizer_mode"]
        am_vp = _as_dict(am_ret.get("vector_pools"))
        if am_vp.get("mode") in ("single", "dual"):
            mem_patch["vector_pools_mode"] = am_vp["mode"]
        am_rv = _as_dict(am_ret.get("relation_vectorization"))
        if "enabled" in am_rv:
            mem_patch["relation_vectorization_enabled"] = bool(am_rv["enabled"])

        if am_flt:
            flt_patch: Dict[str, Any] = {}
            if "enabled" in am_flt:
                flt_patch["enabled"] = bool(am_flt["enabled"])
            if am_flt.get("mode") in ("blacklist", "whitelist"):
                flt_patch["mode"] = am_flt["mode"]
            if "chats" in am_flt:
                flt_patch["chats"] = _as_str_list(am_flt["chats"])
            ret_flt_raw = _as_dict(am_flt.get("retrieval"))
            if ret_flt_raw:
                ret_flt_patch: Dict[str, Any] = {}
                for sub_key in ("chat_stream", "chat_summary", "episode"):
                    sub_raw = _as_dict(ret_flt_raw.get(sub_key))
                    if sub_raw:
                        sub_patch: Dict[str, Any] = {}
                        if "enabled" in sub_raw:
                            sub_patch["enabled"] = bool(sub_raw["enabled"])
                        if sub_raw.get("mode") in ("blacklist", "whitelist"):
                            sub_patch["mode"] = sub_raw["mode"]
                        if "chats" in sub_raw:
                            sub_patch["chats"] = _as_str_list(sub_raw["chats"])
                        if sub_patch:
                            ret_flt_patch[sub_key] = sub_patch
                if ret_flt_patch:
                    flt_patch["retrieval"] = ret_flt_patch
            if flt_patch:
                mem_patch["chat_filter"] = flt_patch

        if "enabled" in am_epi:
            mem_patch["episode_enabled"] = bool(am_epi["enabled"])
        if "generation_enabled" in am_epi:
            mem_patch["episode_generation_enabled"] = bool(am_epi["generation_enabled"])
        if "disabled_source_types" in am_epi:
            mem_patch["episode_disabled_source_types"] = _as_str_list(am_epi["disabled_source_types"])

        if "enabled" in am_prof:
            mem_patch["person_profile_enabled"] = bool(am_prof["enabled"])
        if "refresh_interval_minutes" in am_prof:
            mem_patch["person_profile_refresh_interval_minutes"] = _clamp_int(am_prof["refresh_interval_minutes"], 1, 1440, 30)
        if "active_window_hours" in am_prof:
            mem_patch["person_profile_active_window_hours"] = _clamp_int(am_prof["active_window_hours"], 1, 720, 72)
        if "top_k_evidence" in am_prof:
            mem_patch["person_profile_top_k_evidence"] = _clamp_int(am_prof["top_k_evidence"], 1, 50, 12)
        if "refresh_debounce_seconds" in am_prof:
            mem_patch["person_profile_refresh_debounce_seconds"] = _clamp_int(am_prof["refresh_debounce_seconds"], 0, 3600, 60)
        if "max_refresh_per_cycle" in am_prof:
            mem_patch["person_profile_max_refresh_per_cycle"] = _clamp_int(am_prof["max_refresh_per_cycle"], 1, 100, 10)

        if "enabled" in am_evo:
            mem_patch["evolution_enabled"] = bool(am_evo["enabled"])
        if "half_life_hours" in am_evo:
            mem_patch["evolution_half_life_hours"] = _clamp_float(am_evo["half_life_hours"], 1.0, 8760.0, 24.0)
        if "prune_threshold" in am_evo:
            mem_patch["evolution_prune_threshold"] = _clamp_float(am_evo["prune_threshold"], 0.0, 1.0, 0.1)
        if "freeze_duration_hours" in am_evo:
            mem_patch["evolution_freeze_duration_hours"] = _clamp_float(am_evo["freeze_duration_hours"], 1.0, 8760.0, 24.0)
        if "revive_threshold" in am_evo:
            mem_patch["evolution_revive_threshold"] = _clamp_float(am_evo["revive_threshold"], 0.0, 1.0, 0.15)
        if "access_reinforcement_alpha" in am_evo:
            mem_patch["evolution_access_reinforcement_alpha"] = _clamp_float(am_evo["access_reinforcement_alpha"], 0.0, 1.0, 0.05)
        if "access_reinforcement_cooldown_minutes" in am_evo:
            mem_patch["evolution_access_reinforcement_cooldown_minutes"] = _clamp_float(
                am_evo["access_reinforcement_cooldown_minutes"], 0.0, 10080.0, 60.0
            )

    if mem_patch:
        patch["memory"] = mem_patch
        imported.append(f"长期记忆 A_Memorix ({len(mem_patch)} 项)")

    # 7. Merge legacy sharing groups (expression_groups / jargon_groups / shared_memory_groups)
    merged_groups: Dict[Tuple[Tuple[str, str, str], ...], Dict[str, Any]] = {}
    for scope_name, raw_groups in (
        ("share_expression", _as_list(expr_sec.get("expression_groups"))),
        ("share_jargon", _as_list(jar_sec.get("jargon_groups"))),
        ("share_memory", _as_list(am_sec.get("shared_memory_groups"))),
    ):
        for grp in raw_groups:
            if not isinstance(grp, dict):
                continue
            targets = [t for t in (_normalize_target_rule(x) for x in _as_list(grp.get("targets"))) if t is not None]
            if not targets:
                continue
            sig = tuple(sorted((t["platform"], t["chat_type"], t["item_id"]) for t in targets))
            entry = merged_groups.get(sig)
            if entry is None:
                entry = {
                    "id": f"maibot_sg_{len(merged_groups) + 1}",
                    "name": f"MaiBot 相通组 {len(merged_groups) + 1}",
                    "enabled": True,
                    "color": "#5b8cff",
                    "notes": "从 MaiBot bot_config.toml 导入",
                    "targets": targets,
                    "share_memory": False,
                    "share_expression": False,
                    "share_jargon": False,
                }
                merged_groups[sig] = entry
            entry[scope_name] = True

    if merged_groups:
        patch["sharing_groups"] = list(merged_groups.values())
        imported.append(f"相通组 ({len(merged_groups)} 组)")

    if overrides_touched:
        patch["chat_overrides"] = chat_overrides
        imported.append(f"单聊覆盖规则 ({len(chat_overrides)} 条)")

    # 8. [voice], [log], [debug], & [plugin] command permissions
    voice_sec = _as_dict(raw.get("voice"))
    if "enable_asr" in voice_sec:
        patch["voice"] = {"enable_asr": bool(voice_sec["enable_asr"])}
        imported.append("语音 ASR (enable_asr)")

    log_sec = _as_dict(raw.get("log"))
    srv_patch: Dict[str, Any] = {}
    if log_sec.get("log_level") in ("DEBUG", "INFO", "WARNING", "ERROR"):
        srv_patch["log_level"] = log_sec["log_level"]
    if "log_file_max_bytes" in log_sec:
        srv_patch["log_file_max_bytes"] = _clamp_int(log_sec["log_file_max_bytes"], 256 * 1024, 100 * 1024 * 1024, 5 * 1024 * 1024)
    if "max_log_files" in log_sec:
        srv_patch["max_log_files"] = _clamp_int(log_sec["max_log_files"], 1, 50, 5)
    if "log_cleanup_days" in log_sec:
        srv_patch["log_cleanup_days"] = _clamp_int(log_sec["log_cleanup_days"], 1, 365, 14)
    if "suppress_libraries" in log_sec:
        srv_patch["suppress_libraries"] = _as_str_list(log_sec["suppress_libraries"])
    if "event_loop_watchdog_enabled" in log_sec:
        srv_patch["event_loop_watchdog_enabled"] = bool(log_sec["event_loop_watchdog_enabled"])
    if "event_loop_watchdog_warn_seconds" in log_sec:
        srv_patch["event_loop_watchdog_warn_seconds"] = _clamp_float(log_sec["event_loop_watchdog_warn_seconds"], 0.05, 30.0, 0.5)
    if "save_maisaka_reasoning" in dbg_sec:
        srv_patch["save_reasoning_trace"] = bool(dbg_sec["save_maisaka_reasoning"])
    elif "save_reasoning_trace" in dbg_sec:
        srv_patch["save_reasoning_trace"] = bool(dbg_sec["save_reasoning_trace"])
    if "reasoning_trace_limit" in dbg_sec:
        srv_patch["reasoning_trace_limit"] = _clamp_int(dbg_sec["reasoning_trace_limit"], 50, 5000, 200)
    if srv_patch:
        patch["server"] = srv_patch
        imported.append(f"日志、看门狗与追踪 ({len(srv_patch)} 项)")

    plugin_sec = _as_dict(raw.get("plugin"))
    mod_patch: Dict[str, Any] = {}
    if "permission" in plugin_sec:
        mod_patch["clear_context_admin_users"] = _as_str_list(plugin_sec["permission"])
    if "command_require_self_mention" in plugin_sec:
        mod_patch["command_require_self_mention"] = bool(plugin_sec["command_require_self_mention"])
    if "silent_permission_denied" in plugin_sec:
        mod_patch["silent_permission_denied"] = bool(plugin_sec["silent_permission_denied"])
    if "disabled_commands" in plugin_sec:
        mod_patch["disabled_commands"] = _as_str_list(plugin_sec["disabled_commands"])
    raw_cmd_perms = _as_dict(plugin_sec.get("command_permissions"))
    if raw_cmd_perms:
        mapped_perms: Dict[str, Dict[str, List[str]]] = {}
        for cmd_id, rule_obj in raw_cmd_perms.items():
            rd = _as_dict(rule_obj)
            if rd:
                mapped_perms[str(cmd_id)] = {
                    "allow_users": _as_str_list(rd.get("allow_users")),
                    "allow_chats": _as_str_list(rd.get("allow_chats")),
                }
        if mapped_perms:
            mod_patch["command_permissions"] = mapped_perms
    raw_usage_perms = _as_dict(plugin_sec.get("usage_permissions"))
    if raw_usage_perms:
        mapped_usage: Dict[str, Dict[str, Any]] = {}
        for pid, rule_obj in raw_usage_perms.items():
            rd = _as_dict(rule_obj)
            if rd:
                mapped_usage[str(pid)] = {
                    "enabled": bool(rd.get("enabled", False)),
                    "allow_users": _as_str_list(rd.get("allow_users")),
                    "allow_chats": _as_str_list(rd.get("allow_chats")),
                }
        if mapped_usage:
            mod_patch["usage_permissions"] = mapped_usage
    if mod_patch:
        patch["modules"] = mod_patch
        imported.append(f"命令与插件权限策略 ({len(mod_patch)} 项)")

    # Report intentionally skipped MaiBot-only sections
    skipped_candidates = [
        ("agent", "ACP 外接配置（Silica 改由 MCP 授权管理）"),
        ("desktop_pet", "桌宠模块（不适用）"),
        ("plugin", "MaiBot 插件与运行时（不适用）"),
        ("mcp", "MaiBot 外连 MCP 客户端（不适用）"),
        ("maim_message", "maim_message 服务（Silica 使用 OneBot + MCP 网关）"),
    ]
    for sec_key, desc in skipped_candidates:
        if sec_key in raw:
            skipped.append(f"[{sec_key}] {desc}")

    # Validate merged patch against AppConfig so invalid types fail early
    merged_preview = current.model_dump(mode="json")
    from .config import _deep_merge

    _deep_merge(merged_preview, patch)
    AppConfig.model_validate(merged_preview)

    return patch, imported, skipped
