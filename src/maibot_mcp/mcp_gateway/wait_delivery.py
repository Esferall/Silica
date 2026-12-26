"""Authorized chat_prompt projection, version-diff caching, and 10 KB continuable pagination for wait_events."""

from __future__ import annotations

from maibot_mcp.plugin_runtime.native import agent_features

from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

import json
import time

from maibot_mcp.core.config import AppConfig
from maibot_mcp.focus.group_manager import FocusGroupRuntime
from maibot_mcp.onebot.models import parse_session_id

COMPACT_MAX_TEXT_BYTES = 9800
DEFAULT_CONTEXT_BUDGET_CHARS = 18000


def _measure_json_chars(payload: Any) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _compress_json_value_for_budget(value: Any, *, max_str_chars: int, max_list_items: int = 8) -> Any:
    """Recursively return a budget-compressed copy of an arbitrary plugin JSON structure."""
    if isinstance(value, str):
        if len(value) <= max_str_chars:
            return value
        keep = max(16, max_str_chars - 16)
        return value[:keep].rstrip() + "…[budget_trimmed]"
    if isinstance(value, list):
        sliced = value[:max_list_items]
        return [_compress_json_value_for_budget(item, max_str_chars=max_str_chars, max_list_items=max_list_items) for item in sliced]
    if isinstance(value, dict):
        return {
            k: _compress_json_value_for_budget(v, max_str_chars=max_str_chars, max_list_items=max_list_items)
            for k, v in value.items()
        }
    return value


def apply_context_budget(
    payload: Dict[str, Any],
    *,
    max_total_chars: int = DEFAULT_CONTEXT_BUDGET_CHARS,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Enforce a hard total character budget across an assembled wait_events payload by priority tiers.

    Preserves Priority 1 (live `events` and `delivery_notices`) and trims lower-priority sections
    first: expression_candidates/attention_drift/jargons -> recent_timeline/rotation_handoff/recent_dialogue ->
    memories/image_memories -> person_profiles -> plugin_tools & arbitrary plugin pre_injections ->
    hard drop fallback with explicit `context_budget_dropped` / `context_budget_exceeded` markers.
    """
    cap = max(2048, int(max_total_chars))
    before_chars = _measure_json_chars(payload)
    if before_chars <= cap:
        return payload, {
            "before_chars": before_chars,
            "after_chars": before_chars,
            "trimmed": [],
            "dropped": [],
            "exceeded": False,
        }

    out: Dict[str, Any] = dict(payload)
    sessions = [dict(s) if isinstance(s, dict) else s for s in (out.get("sessions") or [])]
    if "sessions" in out:
        out["sessions"] = sessions
    pre_inj = dict(out["pre_injections"]) if isinstance(out.get("pre_injections"), dict) else None
    if pre_inj is not None:
        out["pre_injections"] = pre_inj
    trimmed: List[str] = []
    dropped: List[str] = []

    def _over() -> bool:
        return _measure_json_chars(out) > cap

    # Tier 5: optional style hints & jargons
    for sess in sessions:
        if not isinstance(sess, dict):
            continue
        for key in ("attention_drift", "expression_candidates"):
            if key in sess and _over():
                sess.pop(key, None)
                trimmed.append(key)
    if pre_inj is not None and "jargons" in pre_inj and _over():
        pre_inj.pop("jargons", None)
        trimmed.append("pre_injections.jargons")

    # Tier 4: historical timeline & older recent_dialogue lines
    if _over():
        for sess in sessions:
            if not isinstance(sess, dict):
                continue
            tl = sess.get("recent_timeline")
            if isinstance(tl, list) and tl:
                tl_copy = list(tl)
                while tl_copy and _over():
                    tl_copy.pop(0)
                    sess["recent_timeline"] = tl_copy
                if not tl_copy:
                    sess.pop("recent_timeline", None)
                trimmed.append("recent_timeline")
            rh = sess.get("rotation_handoff")
            if isinstance(rh, dict) and isinstance(rh.get("recent_episodes"), list) and rh["recent_episodes"] and _over():
                rh_copy = dict(rh)
                eps_copy = list(rh["recent_episodes"])
                while eps_copy and _over():
                    eps_copy.pop(0)
                    rh_copy["recent_episodes"] = eps_copy
                    sess["rotation_handoff"] = rh_copy
                if not eps_copy:
                    rh_copy.pop("recent_episodes", None)
                    sess["rotation_handoff"] = rh_copy
                trimmed.append("rotation_handoff.recent_episodes")
            dlg = sess.get("recent_dialogue")
            if isinstance(dlg, list) and dlg:
                dlg_copy = list(dlg)
                while len(dlg_copy) > 4 and _over():
                    dlg_copy.pop(0)
                    sess["recent_dialogue"] = dlg_copy
                if _over() and dlg_copy:
                    while dlg_copy and _over():
                        dlg_copy.pop(0)
                        sess["recent_dialogue"] = dlg_copy
                if not dlg_copy:
                    sess.pop("recent_dialogue", None)
                trimmed.append("recent_dialogue")

    # Tier 3: memories & image_memories
    if pre_inj is not None and _over():
        for mkey in ("image_memories", "memories"):
            mval = pre_inj.get(mkey)
            if isinstance(mval, list) and mval and _over():
                m_copy = list(mval)
                while len(m_copy) > 2 and _over():
                    m_copy.pop()
                    pre_inj[mkey] = m_copy
                if _over() and m_copy:
                    pre_inj[mkey] = m_copy[:1]
                trimmed.append(f"pre_injections.{mkey}")

    # Tier 2: person_profiles summary truncation
    if pre_inj is not None and _over():
        profs = pre_inj.get("person_profiles")
        if isinstance(profs, list) and profs:
            new_profs: List[Any] = []
            for p in profs:
                if isinstance(p, dict) and isinstance(p.get("summary"), str) and len(p["summary"]) > 520:
                    p2 = dict(p)
                    p2["summary"] = p["summary"][:520].rstrip() + "…"
                    new_profs.append(p2)
                else:
                    new_profs.append(p)
            pre_inj["person_profiles"] = new_profs
            trimmed.append("pre_injections.person_profiles")

    # Tier 1.5: plugin_tools & arbitrary/oversized plugin pre_injections compression
    if _over() and isinstance(out.get("plugin_tools"), list) and out["plugin_tools"]:
        pt_copy = list(out["plugin_tools"])
        while pt_copy and _over():
            pt_copy.pop()
            out["plugin_tools"] = pt_copy
        if not pt_copy:
            out.pop("plugin_tools", None)
            dropped.append("plugin_tools")
        trimmed.append("plugin_tools")

    if pre_inj is not None and _over():
        core_pre_keys = frozenset({"memories", "image_memories", "person_profiles", "jargons"})
        per_plugin_cap = max(1024, cap // 4)
        plugin_keys = [k for k in list(pre_inj.keys()) if k not in core_pre_keys]
        # Compress largest arbitrary plugin payloads first before any hard drop.
        plugin_keys.sort(key=lambda k: -_measure_json_chars(pre_inj[k]))
        for pkey in plugin_keys:
            if not _over():
                break
            cur_size = _measure_json_chars(pre_inj[pkey])
            if cur_size <= per_plugin_cap and cur_size <= 512:
                continue
            for str_lim, list_lim in ((600, 6), (240, 4), (120, 2)):
                compressed = _compress_json_value_for_budget(
                    pre_inj[pkey], max_str_chars=str_lim, max_list_items=list_lim
                )
                pre_inj[pkey] = compressed
                trimmed.append(f"pre_injections.{pkey}")
                if not _over() or _measure_json_chars(compressed) <= per_plugin_cap:
                    break

    # Tier 1: hard-drop fallback (always preserves Priority 1 live `events` and `delivery_notices`)
    if _over():
        if pre_inj is not None:
            core_order = ("image_memories", "memories", "person_profiles")
            ext_keys = sorted(
                [k for k in pre_inj if k not in core_order],
                key=lambda k: -_measure_json_chars(pre_inj[k]),
            )
            for k in [*ext_keys, *[ck for ck in core_order if ck in pre_inj]]:
                if not _over():
                    break
                pre_inj.pop(k, None)
                dropped.append(f"pre_injections.{k}")
                trimmed.append(f"pre_injections.{k}")
        if _over():
            for sess in sessions:
                if not isinstance(sess, dict) or not _over():
                    continue
                for skey in ("rotation_handoff", "turn_posture", "anti_slop_hint"):
                    if skey in sess and _over():
                        sess.pop(skey, None)
                        dropped.append(f"sessions.{skey}")
                        trimmed.append(skey)

    if pre_inj is not None and not pre_inj:
        out.pop("pre_injections", None)

    dedup_dropped = list(dict.fromkeys(dropped))
    if dedup_dropped:
        out["context_budget_dropped"] = dedup_dropped
    exceeded = _measure_json_chars(out) > cap
    if exceeded:
        out["context_budget_exceeded"] = True

    after_chars = _measure_json_chars(out)
    dedup_trimmed = list(dict.fromkeys(trimmed))
    return out, {
        "before_chars": before_chars,
        "after_chars": after_chars,
        "trimmed": dedup_trimmed,
        "dropped": dedup_dropped,
        "exceeded": exceeded,
    }


def measure_mcp_json_bytes(payload: Any) -> int:
    """Measure exact UTF-8 byte length of the serialized MCP TextContent payload."""
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _build_base_chat_prompt(cfg: AppConfig) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "nickname": cfg.personality.nickname,
        "alias_names": cfg.personality.alias_names,
        "personality": cfg.personality.personality,
        "behavior_style": cfg.personality.behavior_style,
        "reply_style": cfg.personality.reply_style,
        "group_chat_prompt": cfg.personality.group_chat_prompt,
        "private_chat_prompt": cfg.personality.private_chat_prompt,
        "chat_prompts": cfg.personality.chat_prompts,
        "visual": {
            "visual_style": cfg.visual.visual_style,
            "inline_known_emoji_description": cfg.visual.inline_known_emoji_description,
        },
        "voice_asr_enabled": cfg.voice.enable_asr,
        "post_process": {
            "splitter_enable": cfg.post_process.splitter_enable,
            "max_split_num": cfg.post_process.max_split_num,
            "typo_enabled": cfg.post_process.typo.enabled,
            "anti_slop_enabled": cfg.post_process.anti_slop.enabled,
            **(
                {
                    "turn_posture_rule": (
                        "若某会话条目附带 turn_posture（含 only_for_batch、move、soft_bubble_cap、hint），"
                        "仅在该 batch_id 内按 hint 收敛气泡数与起承结构；无 turn_posture 的普通批次或对方正经提问时自然完整作答。"
                    )
                }
                if cfg.post_process.anti_slop.enabled
                else {}
            ),
        },
        "reply_timing": {
            "talk_value": cfg.reply_timing.talk_value,
            "enable_reply_at": cfg.reply_timing.enable_reply_at,
            "mentioned_bot_reply": cfg.reply_timing.mentioned_bot_reply,
            "inevitable_at_reply": cfg.reply_timing.inevitable_at_reply,
            "creative_mode": cfg.reply_timing.creative_mode,
            "creative_mode_hint": (
                "创造模式已开启：在不偏离人设与事实的前提下，可适当增强表达的新鲜感、联想角度和措辞变化，避免模板化复读。"
                if cfg.reply_timing.creative_mode
                else ""
            ),
            "max_context_size": cfg.reply_timing.max_context_size,
            "max_private_context_size": cfg.reply_timing.max_private_context_size,
            "group_attention_drift": cfg.reply_timing.group_attention_drift.model_dump(mode="json"),
            "private_attention_drift": cfg.reply_timing.private_attention_drift.model_dump(mode="json"),
        },
    }
    payload["_extension_data"] = {
        key: value for feature in agent_features() if feature.prompt_data
        for key, value in feature.prompt_data(cfg).items()
    }
    return payload


def infer_focus_group_chat_type(runtime: FocusGroupRuntime) -> str:
    """Return 'group' or 'private' if every target rule in the Focus group restricts to one chat type, else ''."""
    targets = getattr(runtime.config, "targets", None) or ()
    types_seen = {
        str(rule.chat_type or "").strip().lower()
        for rule in targets
        if str(rule.chat_type or "").strip().lower() in ("group", "private")
    }
    if len(types_seen) == 1:
        return next(iter(types_seen))
    return ""


def _split_string_to_json_budget(text: str, max_json_bytes: int) -> List[str]:
    """Losslessly split text into slices whose JSON-encoded UTF-8 byte length (accounting for escapes) is <= max_json_bytes."""
    if len(json.dumps(text, ensure_ascii=False).encode("utf-8")) <= max_json_bytes:
        return [text]
    cap = max(64, max_json_bytes)
    parts: List[str] = []
    cur = 0
    n = len(text)
    while cur < n:
        lo, hi = 1, n - cur
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if len(json.dumps(text[cur : cur + mid], ensure_ascii=False).encode("utf-8")) <= cap:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        parts.append(text[cur : cur + best])
        cur += best
    return parts


def build_authorized_chat_prompt(
    cfg: AppConfig,
    *,
    grant_chat_type: str = "",
    focus_chat_type: str = "",
    scope_sid: str = "",
    scope_type: str = "",
    session_ids: Optional[Sequence[str]] = None,
    is_session_allowed: Optional[Callable[[str], bool]] = None,
    compact: bool = False,
) -> Tuple[Dict[str, Any], str, Tuple[str, ...]]:
    """Single authorized chat_prompt projection shared across full, compact, idle, events, and version diffs.

    When no concrete authorized session_id is resolved, per-session `chat_prompts` is NEVER leaked;
    only the channel's shared public fields are emitted.
    """
    raw_sids: List[str] = []
    if session_ids:
        raw_sids = [str(s).strip() for s in session_ids if str(s).strip()]
    elif scope_sid.strip():
        raw_sids = [scope_sid.strip()]

    resolved_sids: List[str] = []
    for sid in raw_sids:
        if is_session_allowed is not None and not is_session_allowed(sid):
            continue
        if sid not in resolved_sids:
            resolved_sids.append(sid)

    chan_type = grant_chat_type.strip().lower() if grant_chat_type.strip().lower() in ("group", "private") else ""
    if not chan_type and focus_chat_type.strip().lower() in ("group", "private"):
        chan_type = focus_chat_type.strip().lower()
    if not chan_type and scope_type.strip().lower() in ("group", "private"):
        chan_type = scope_type.strip().lower()
    if not chan_type and resolved_sids:
        parsed_types = set()
        for sid in resolved_sids:
            try:
                _p, ct, _t = parse_session_id(sid)
                parsed_types.add(ct)
            except ValueError:
                pass
        if len(parsed_types) == 1:
            chan_type = next(iter(parsed_types))

    base = _build_base_chat_prompt(cfg)
    raw_cp = base.get("chat_prompts") or {}
    scoped_cp = {sid: raw_cp[sid] for sid in resolved_sids if sid in raw_cp and raw_cp[sid]} if resolved_sids else {}

    if compact:
        out: Dict[str, Any] = {
            "nickname": base["nickname"],
            "alias_names": base["alias_names"],
            "personality": base["personality"],
            "behavior_style": base["behavior_style"],
            "reply_style": base["reply_style"],
        }
        if chan_type != "private":
            out["group_chat_prompt"] = base["group_chat_prompt"]
        if chan_type != "group":
            out["private_chat_prompt"] = base["private_chat_prompt"]
        if scoped_cp:
            out["chat_prompts"] = scoped_cp
        out["visual"] = base["visual"]
        if base.get("voice_asr_enabled"):
            out["voice_asr_enabled"] = True
        out["post_process"] = base["post_process"]
        if chan_type != "private":
            out["enable_reply_at"] = cfg.reply_timing.enable_reply_at
        if cfg.reply_timing.creative_mode:
            out["creative_mode_hint"] = base["reply_timing"]["creative_mode_hint"]
        out.update(base["_extension_data"])
        return out, chan_type, tuple(sorted(resolved_sids))

    full_out: Dict[str, Any] = {
        "nickname": base["nickname"],
        "alias_names": base["alias_names"],
        "personality": base["personality"],
        "behavior_style": base["behavior_style"],
        "reply_style": base["reply_style"],
        "chat_prompts": scoped_cp,
        "visual": base["visual"],
        "voice_asr_enabled": base["voice_asr_enabled"],
        "post_process": base["post_process"],
        "reply_timing": dict(base["reply_timing"]),
    }
    if chan_type != "private":
        full_out["group_chat_prompt"] = base["group_chat_prompt"]
    else:
        full_out["reply_timing"].pop("group_attention_drift", None)
        full_out["reply_timing"].pop("max_context_size", None)
    if chan_type != "group":
        full_out["private_chat_prompt"] = base["private_chat_prompt"]
    else:
        full_out["reply_timing"].pop("private_attention_drift", None)
        full_out["reply_timing"].pop("max_private_context_size", None)
    full_out.update(base["_extension_data"])
    return full_out, chan_type, tuple(sorted(resolved_sids))


def _split_event_text_into_parts(ev: Dict[str, Any], *, max_text_bytes: int) -> List[Dict[str, Any]]:
    """Split a single oversized event text losslessly using JSON-escaped UTF-8 byte budget."""
    text = str(ev.get("text") or "")
    chunks = _split_string_to_json_budget(text, max_text_bytes)
    if len(chunks) <= 1:
        return [ev]
    total = len(chunks)
    out: List[Dict[str, Any]] = []
    for idx, piece in enumerate(chunks):
        part = dict(ev)
        part["text"] = piece
        part["part_index"] = idx
        part["part_total"] = total
        if idx > 0:
            part.pop("image_refs", None)
            part.pop("file_refs", None)
            part.pop("audio_refs", None)
            part.pop("forward_ids", None)
        out.append(part)
    return out


class WaitDeliveryController:
    """Owns prompt projection snapshots and continuable <=10 KB compact wait pagination."""

    def __init__(self) -> None:
        self._prompt_snapshots: OrderedDict[Tuple[str, str, Tuple[str, ...]], Dict[str, Any]] = OrderedDict()
        # (grant_id, cont_id) -> (expires_at_mono, is_real_batch, clear_epochs_by_sid, bound_sids, bound_scope_type, pages)
        self._continuation_pages: OrderedDict[
            Tuple[str, str],
            Tuple[float, bool, Dict[str, int], Tuple[str, ...], str, List[Dict[str, Any]]],
        ] = OrderedDict()

    def record_prompt_baselines(self, cfg: AppConfig, ver: Optional[str] = None) -> None:
        v = ver or cfg.prompt_version()
        for ct in ("all", "group", "private"):
            key = (v, ct, ())
            if key not in self._prompt_snapshots:
                scoped, _, _ = build_authorized_chat_prompt(
                    cfg,
                    grant_chat_type=("" if ct == "all" else ct),
                    compact=True,
                )
                self._store_snapshot(key, scoped)

    def _store_snapshot(self, key: Tuple[str, str, Tuple[str, ...]], snap: Dict[str, Any]) -> None:
        if key in self._prompt_snapshots:
            self._prompt_snapshots.move_to_end(key)
        self._prompt_snapshots[key] = snap
        while len(self._prompt_snapshots) > 96:
            self._prompt_snapshots.popitem(last=False)

    def resolve_chat_prompt(
        self,
        cfg: AppConfig,
        *,
        current_ver: str,
        known_ver: str,
        grant_chat_type: str = "",
        focus_chat_type: str = "",
        scope_sid: str = "",
        scope_type: str = "",
        session_ids: Optional[Sequence[str]] = None,
        is_session_allowed: Optional[Callable[[str], bool]] = None,
        compact: bool = False,
    ) -> Dict[str, Any]:
        """Compute authorized chat_prompt (and safe same-scope version delta in compact mode)."""
        self.record_prompt_baselines(cfg, current_ver)
        projected, chan_type, sids_key = build_authorized_chat_prompt(
            cfg,
            grant_chat_type=grant_chat_type,
            focus_chat_type=focus_chat_type,
            scope_sid=scope_sid,
            scope_type=scope_type,
            session_ids=session_ids,
            is_session_allowed=is_session_allowed,
            compact=compact,
        )
        if not compact:
            return projected

        snap_ct = chan_type if chan_type in ("group", "private") else "all"
        cur_key = (current_ver, snap_ct, sids_key)
        self._store_snapshot(cur_key, projected)

        if known_ver and known_ver not in ("skip", current_ver):
            prev = self._prompt_snapshots.get((known_ver, snap_ct, sids_key))
            if prev is None and not projected.get("chat_prompts"):
                prev = self._prompt_snapshots.get((known_ver, snap_ct, ()))
            if prev is not None:
                changed = {k: v for k, v in projected.items() if prev.get(k) != v}
                removed = [k for k in prev if k not in projected]
                if 0 < (len(changed) + len(removed)) < len(projected):
                    delta: Dict[str, Any] = {"updated_fields_only": True, **changed}
                    if removed:
                        delta["removed_fields"] = removed
                    return delta
        return projected

    def _store_continuation_pages(
        self,
        *,
        grant_id: str,
        cont_id: str,
        is_real_batch: bool,
        clear_epochs: Dict[str, int],
        bound_sids: Sequence[str],
        bound_scope_type: str,
        pages: List[Dict[str, Any]],
        ttl_seconds: float = 300.0,
    ) -> None:
        key = (grant_id, cont_id)
        norm_sids = tuple(sorted({str(s).strip() for s in bound_sids if str(s).strip()}))
        self._continuation_pages[key] = (
            time.monotonic() + max(30.0, ttl_seconds),
            is_real_batch,
            dict(clear_epochs),
            norm_sids,
            bound_scope_type.strip().lower(),
            pages,
        )
        self._continuation_pages.move_to_end(key)
        while len(self._continuation_pages) > 64:
            self._continuation_pages.popitem(last=False)

    def invalidate_batch(self, batch_id: str) -> None:
        cleaned = batch_id.strip()
        if not cleaned:
            return
        for key in [k for k in self._continuation_pages if k[1] == cleaned]:
            self._continuation_pages.pop(key, None)

    def invalidate_session(self, session_id: str) -> None:
        cleaned = session_id.strip()
        if not cleaned:
            return
        for key, (_exp, _is_batch, epochs, bound_sids, _scope_t, _pages) in list(self._continuation_pages.items()):
            if cleaned in epochs or cleaned in bound_sids:
                self._continuation_pages.pop(key, None)

    def get_continuation_page(
        self,
        *,
        grant_id: str,
        cont_id: str,
        offset: int,
        runtime: FocusGroupRuntime,
        is_session_allowed: Optional[Callable[[str], bool]] = None,
        grant_chat_type: str = "",
        focus_chat_type: str = "",
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Retrieve a previously paginated wait_events chunk after re-validating live Grant/Focus/clear authority."""
        key = (grant_id, cont_id.strip())
        entry = self._continuation_pages.get(key)
        if entry is None:
            return None, "续读批次不存在、已过期或不属于当前授权，请重新调用 wait_events。"
        exp_mono, is_real_batch, saved_epochs, bound_sids, bound_scope_type, pages = entry
        if time.monotonic() > exp_mono:
            self._continuation_pages.pop(key, None)
            return None, "续读批次已过期，请重新调用 wait_events。"
        if is_real_batch:
            if runtime.get_batch(cont_id) is None or runtime.is_batch_settled(cont_id):
                self._continuation_pages.pop(key, None)
                return None, "对应批次已结算或失效，无需继续续读。"
        for sid, prev_ep in saved_epochs.items():
            if runtime.clear_epoch(sid) != prev_ep:
                self._continuation_pages.pop(key, None)
                return None, "目标会话已执行 /clear 清理上下文，已中止续读。"
        if is_session_allowed is not None:
            for sid in set(bound_sids) | set(saved_epochs.keys()):
                if sid and not is_session_allowed(sid):
                    self._continuation_pages.pop(key, None)
                    return None, "当前授权或 Focus 组会话权限已变更，已拒绝继续续读该批次。"
        cur_ct = grant_chat_type.strip().lower() if grant_chat_type.strip().lower() in ("group", "private") else ""
        if not cur_ct and focus_chat_type.strip().lower() in ("group", "private"):
            cur_ct = focus_chat_type.strip().lower()
        if cur_ct in ("group", "private") and bound_scope_type != cur_ct:
            if bound_scope_type in ("group", "private", "all", ""):
                self._continuation_pages.pop(key, None)
                return None, "当前授权通道类型范围已收紧，已拒绝继续续读旧范围分页。"
        idx = int(offset)
        if idx < 0 or idx >= len(pages):
            return None, f"续读 offset={idx} 超出有效分页范围 (0..{max(0, len(pages) - 1)})。"
        return dict(pages[idx]), None

    def fit_compact_wait_payload(
        self,
        payload: Dict[str, Any],
        *,
        grant_id: str,
        clear_epochs: Optional[Dict[str, int]] = None,
        bound_sids: Optional[Sequence[str]] = None,
        bound_scope_type: str = "",
        max_bytes: int = COMPACT_MAX_TEXT_BYTES,
    ) -> Dict[str, Any]:
        """Guarantee actual serialized UTF-8 MCP JSON bytes <= max_bytes via prompt deferral and lossless pagination."""
        if measure_mcp_json_bytes(payload) <= max_bytes:
            return payload

        working = dict(payload)
        # Step 1: On event batches, defer chat_prompt cleanly (even on cold start!) so events stay prioritized.
        if working.get("status") == "events" and "chat_prompt" in working:
            working.pop("chat_prompt", None)
            working.pop("prompt_version", None)
            working["prompt_deferred"] = True
            if measure_mcp_json_bytes(working) <= max_bytes:
                return working

        # Step 2: If idle with an oversized chat_prompt, paginate chat_prompt fields losslessly.
        if working.get("status") == "idle" and isinstance(working.get("chat_prompt"), dict):
            prompt_sids = list(bound_sids or ())
            cp_map = working["chat_prompt"].get("chat_prompts")
            if isinstance(cp_map, dict):
                prompt_sids.extend(str(k) for k in cp_map.keys())
            return self._paginate_idle_prompt(
                working,
                grant_id=grant_id,
                bound_sids=prompt_sids,
                bound_scope_type=bound_scope_type,
                max_bytes=max_bytes,
            )

        # Step 3: Paginate heavy event batches losslessly while preserving batch_id and all events/context.
        if working.get("status") == "events" and isinstance(working.get("sessions"), list):
            return self._paginate_event_batch(
                working,
                grant_id=grant_id,
                clear_epochs=clear_epochs or {},
                bound_scope_type=bound_scope_type,
                max_bytes=max_bytes,
            )
        return working

    def _paginate_idle_prompt(
        self,
        working: Dict[str, Any],
        *,
        grant_id: str,
        bound_sids: Sequence[str],
        bound_scope_type: str,
        max_bytes: int,
    ) -> Dict[str, Any]:
        cont_id = f"prm_{uuid4().hex[:10]}"
        prompt_map: Dict[str, Any] = dict(working["chat_prompt"])
        base_shell = {k: v for k, v in working.items() if k != "chat_prompt"}
        cont_overhead_probe = {
            "batch_id": cont_id,
            "offset": 99,
            "next_offset": 100,
            "total_pages": 100,
            "has_more": True,
        }
        base_overhead = measure_mcp_json_bytes(
            {
                **base_shell,
                "chat_prompt": {},
                "prompt_field_parts": {"personality": {"part_index": 99, "part_total": 100}},
                "continuation": cont_overhead_probe,
            }
        )
        slice_cap = max(512, max_bytes - base_overhead - 128)

        # Flatten prompt fields using JSON-escaped UTF-8 byte budgets so escaped strings never overflow.
        items: List[Tuple[str, Any, Optional[int], Optional[int]]] = []
        for k, v in prompt_map.items():
            if isinstance(v, str) and len(json.dumps(v, ensure_ascii=False).encode("utf-8")) > slice_cap:
                parts = _split_string_to_json_budget(v, slice_cap)
                for idx, piece in enumerate(parts):
                    items.append((k, piece, idx, len(parts)))
            elif (
                k == "chat_prompts"
                and isinstance(v, dict)
                and len(json.dumps(v, ensure_ascii=False).encode("utf-8")) > slice_cap
            ):
                for sid_k, sid_v in v.items():
                    if isinstance(sid_v, str) and len(json.dumps(sid_v, ensure_ascii=False).encode("utf-8")) > max(256, slice_cap - 128):
                        sub_parts = _split_string_to_json_budget(sid_v, max(256, slice_cap - 128))
                        for idx, piece in enumerate(sub_parts):
                            items.append((k, {sid_k: piece}, idx, len(sub_parts)))
                    else:
                        items.append((k, {sid_k: sid_v}, None, None))
            else:
                items.append((k, v, None, None))

        pages_raw: List[Dict[str, Any]] = []
        cur_chunk: Dict[str, Any] = {}
        cur_part_meta: Dict[str, Dict[str, int]] = {}
        for key, val, p_idx, p_tot in items:
            trial_chunk = dict(cur_chunk)
            trial_meta = dict(cur_part_meta)
            if key in trial_chunk:
                pages_raw.append({"chat_prompt": cur_chunk, **({"prompt_field_parts": cur_part_meta} if cur_part_meta else {})})
                cur_chunk = {}
                cur_part_meta = {}
                trial_chunk = {}
                trial_meta = {}
            trial_chunk[key] = val
            if p_idx is not None and p_tot is not None:
                trial_meta[key] = {"part_index": p_idx, "part_total": p_tot}
            cand = {
                **base_shell,
                "chat_prompt": trial_chunk,
                **({"prompt_field_parts": trial_meta} if trial_meta else {}),
                "continuation": cont_overhead_probe,
            }
            if cur_chunk and measure_mcp_json_bytes(cand) > max_bytes:
                pages_raw.append({"chat_prompt": cur_chunk, **({"prompt_field_parts": cur_part_meta} if cur_part_meta else {})})
                cur_chunk = {key: val}
                cur_part_meta = {key: {"part_index": p_idx, "part_total": p_tot}} if (p_idx is not None and p_tot is not None) else {}
            else:
                cur_chunk = trial_chunk
                cur_part_meta = trial_meta
        if cur_chunk:
            pages_raw.append({"chat_prompt": cur_chunk, **({"prompt_field_parts": cur_part_meta} if cur_part_meta else {})})

        total = len(pages_raw)
        pages: List[Dict[str, Any]] = []
        for idx, p_data in enumerate(pages_raw):
            page = {
                **base_shell,
                **p_data,
                "continuation": {
                    "batch_id": cont_id,
                    "offset": idx,
                    "next_offset": idx + 1,
                    "total_pages": total,
                    "has_more": (idx + 1) < total,
                },
            }
            pages.append(page)
        self._store_continuation_pages(
            grant_id=grant_id,
            cont_id=cont_id,
            is_real_batch=False,
            clear_epochs={},
            bound_sids=bound_sids,
            bound_scope_type=bound_scope_type,
            pages=pages,
        )
        return dict(pages[0])

    def _paginate_event_batch(
        self,
        working: Dict[str, Any],
        *,
        grant_id: str,
        clear_epochs: Dict[str, int],
        bound_scope_type: str,
        max_bytes: int,
    ) -> Dict[str, Any]:
        batch_id = str(working.get("batch_id") or "")
        sessions: List[Dict[str, Any]] = list(working.get("sessions") or [])
        base_top = {
            k: v
            for k, v in working.items()
            if k not in ("sessions", "pre_injections", "plugin_tools", "plugin_tools_version")
        }
        aux_top: Dict[str, Any] = {}
        for aux_k in ("pre_injections", "plugin_tools_version", "plugin_tools"):
            if aux_k in working:
                aux_top[aux_k] = working[aux_k]

        cont_probe = {
            "batch_id": batch_id,
            "offset": 99,
            "next_offset": 100,
            "total_pages": 100,
            "has_more": True,
        }

        session_headers: Dict[str, Dict[str, Any]] = {}
        event_stream: List[Tuple[str, str, Any]] = []
        dialogue_stream: List[Tuple[str, str, Any]] = []
        single_ev_text_cap = max(1200, max_bytes - 3200)

        for sess in sessions:
            sid = str(sess.get("session_id") or "")
            hdr = {k: v for k, v in sess.items() if k not in ("events", "recent_dialogue")}
            session_headers[sid] = hdr
            for ev in sess.get("events") or []:
                for ev_part in _split_event_text_into_parts(ev, max_text_bytes=single_ev_text_cap):
                    event_stream.append((sid, "event", ev_part))
            for line in sess.get("recent_dialogue") or []:
                for line_piece in _split_string_to_json_budget(str(line), single_ev_text_cap):
                    dialogue_stream.append((sid, "recent_line", line_piece))

        pages_body: List[Dict[str, Any]] = []
        cur_sessions: OrderedDict[str, Dict[str, Any]] = OrderedDict()
        cur_aux: Dict[str, Any] = {}

        def _render_candidate(
            sess_map: OrderedDict[str, Dict[str, Any]],
            aux_map: Dict[str, Any],
        ) -> Dict[str, Any]:
            return {
                **base_top,
                **aux_map,
                "sessions": list(sess_map.values()),
                "continuation": cont_probe,
            }

        def _flush_page() -> None:
            nonlocal cur_sessions, cur_aux
            if cur_sessions or cur_aux:
                pages_body.append({**base_top, **cur_aux, "sessions": list(cur_sessions.values())})
                cur_sessions = OrderedDict()
                cur_aux = {}

        def _ensure_sess(sess_map: OrderedDict[str, Dict[str, Any]], sid: str, *, include_full_header: bool) -> Dict[str, Any]:
            if sid not in sess_map:
                if include_full_header:
                    sess_map[sid] = {**session_headers[sid], "events": []}
                else:
                    hdr = session_headers[sid]
                    sess_map[sid] = {
                        "session_id": sid,
                        "display_name": hdr.get("display_name", sid),
                        "chat_type": hdr.get("chat_type", ""),
                        "events": [],
                    }
            return sess_map[sid]

        def _append_item_to_fresh(sid: str, kind: str, val: Any, *, include_full_header: bool) -> OrderedDict[str, Dict[str, Any]]:
            fresh: OrderedDict[str, Dict[str, Any]] = OrderedDict()
            f_sess = _ensure_sess(fresh, sid, include_full_header=include_full_header)
            if kind == "event":
                f_sess["events"].append(val)
            else:
                f_sess.setdefault("recent_dialogue", []).append(val)
            return fresh

        seen_full_header: set[str] = set()

        def _emit_full_header_pages(sid: str) -> None:
            """Emit a session's full header losslessly across 1+ metadata pages if it could not fit with the first item."""
            nonlocal cur_sessions
            hdr = session_headers[sid]
            hdr_only: OrderedDict[str, Dict[str, Any]] = OrderedDict([(sid, {**hdr, "events": []})])
            if measure_mcp_json_bytes(_render_candidate(hdr_only, {})) <= max_bytes:
                cur_sessions = hdr_only
                _flush_page()
                seen_full_header.add(sid)
                return
            # Header itself exceeds max_bytes: emit base identity keys + split oversized fields across header pages.
            base_hdr = {
                "session_id": sid,
                "display_name": hdr.get("display_name", sid),
                "chat_type": hdr.get("chat_type", ""),
                "events": [],
            }
            extra_items: List[Tuple[str, Any]] = [
                (hk, hv) for hk, hv in hdr.items() if hk not in ("session_id", "display_name", "chat_type", "events")
            ]
            part_hdr = dict(base_hdr)
            for hk, hv in extra_items:
                trial_h = {**part_hdr, hk: hv}
                if measure_mcp_json_bytes(_render_candidate(OrderedDict([(sid, trial_h)]), {})) <= max_bytes:
                    part_hdr = trial_h
                    continue
                if len(part_hdr) > len(base_hdr):
                    cur_sessions = OrderedDict([(sid, part_hdr)])
                    _flush_page()
                    part_hdr = dict(base_hdr)
                if measure_mcp_json_bytes(_render_candidate(OrderedDict([(sid, {**base_hdr, hk: hv})]), {})) <= max_bytes:
                    part_hdr = {**base_hdr, hk: hv}
                elif isinstance(hv, list):
                    chunk: List[Any] = []
                    for elem in hv:
                        cand_h = {**base_hdr, hk: [*chunk, elem]}
                        if measure_mcp_json_bytes(_render_candidate(OrderedDict([(sid, cand_h)]), {})) <= max_bytes:
                            chunk.append(elem)
                        else:
                            if chunk:
                                cur_sessions = OrderedDict([(sid, {**base_hdr, hk: chunk})])
                                _flush_page()
                            chunk = [elem]
                    if chunk:
                        cur_sessions = OrderedDict([(sid, {**base_hdr, hk: chunk})])
                        _flush_page()
                elif isinstance(hv, str):
                    overhead = measure_mcp_json_bytes(_render_candidate(OrderedDict([(sid, {**base_hdr, hk: ""})]), {}))
                    room = max(128, max_bytes - overhead - 64)
                    for piece in _split_string_to_json_budget(hv, room):
                        cur_sessions = OrderedDict([(sid, {**base_hdr, hk: piece})])
                        _flush_page()
                else:
                    cur_sessions = OrderedDict([(sid, {**base_hdr, hk: hv})])
                    _flush_page()
            if len(part_hdr) > len(base_hdr):
                cur_sessions = OrderedDict([(sid, part_hdr)])
                _flush_page()
            seen_full_header.add(sid)

        def _pack_stream_items(items: List[Tuple[str, str, Any]]) -> None:
            nonlocal cur_sessions
            for sid, kind, val in items:
                first_hdr = sid not in seen_full_header
                trial = OrderedDict(
                    (
                        k,
                        {
                            **v,
                            "events": list(v.get("events") or []),
                            **({"recent_dialogue": list(v["recent_dialogue"])} if "recent_dialogue" in v else {}),
                        },
                    )
                    for k, v in cur_sessions.items()
                )
                t_sess = _ensure_sess(trial, sid, include_full_header=first_hdr)
                if kind == "event":
                    t_sess["events"].append(val)
                else:
                    t_sess.setdefault("recent_dialogue", []).append(val)

                if measure_mcp_json_bytes(_render_candidate(trial, cur_aux)) <= max_bytes:
                    cur_sessions = trial
                    if first_hdr:
                        seen_full_header.add(sid)
                    continue

                _flush_page()
                fresh = _append_item_to_fresh(sid, kind, val, include_full_header=first_hdr)
                if measure_mcp_json_bytes(_render_candidate(fresh, {})) <= max_bytes:
                    cur_sessions = fresh
                    if first_hdr:
                        seen_full_header.add(sid)
                    continue

                # If full header + first item didn't fit together, emit full header on its own page(s) first so NO metadata is lost.
                if first_hdr:
                    _emit_full_header_pages(sid)
                    fresh = _append_item_to_fresh(sid, kind, val, include_full_header=False)
                    if measure_mcp_json_bytes(_render_candidate(fresh, {})) <= max_bytes:
                        cur_sessions = fresh
                        continue

                # Final hard byte guarantee: dynamically re-split oversized event/line text to fit the fresh slim page.
                if kind == "event" and isinstance(val, dict):
                    empty_ev = {**val, "text": ""}
                    overhead = measure_mcp_json_bytes(
                        _render_candidate(_append_item_to_fresh(sid, "event", empty_ev, include_full_header=False), {})
                    )
                    room = max(128, max_bytes - overhead - 64)
                    sub_parts = _split_event_text_into_parts(val, max_text_bytes=room)
                    for sub_ev in sub_parts[:-1]:
                        cur_sessions = _append_item_to_fresh(sid, "event", sub_ev, include_full_header=False)
                        _flush_page()
                    cur_sessions = _append_item_to_fresh(sid, "event", sub_parts[-1], include_full_header=False)
                elif kind == "recent_line":
                    overhead = measure_mcp_json_bytes(
                        _render_candidate(_append_item_to_fresh(sid, "recent_line", "", include_full_header=False), {})
                    )
                    room = max(128, max_bytes - overhead - 64)
                    sub_lines = _split_string_to_json_budget(str(val), room)
                    for sub_ln in sub_lines[:-1]:
                        cur_sessions = _append_item_to_fresh(sid, "recent_line", sub_ln, include_full_header=False)
                        _flush_page()
                    cur_sessions = _append_item_to_fresh(sid, "recent_line", sub_lines[-1], include_full_header=False)
                else:
                    cur_sessions = fresh

        def _split_oversized_dict_item(aux_k: str, sub_k: str, item: Dict[str, Any]) -> List[Dict[str, Any]]:
            """Losslessly split oversized string fields inside a dict item so every chunk fits within max_bytes."""
            if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: [item]}})) <= max_bytes:
                return [item]
            str_keys = [k for k, v in item.items() if isinstance(v, str) and len(v) > 64]
            if not str_keys:
                return [item]
            biggest_k = max(str_keys, key=lambda k: len(str(item[k])))
            shell = {**item, biggest_k: "", "part_index": 99, "part_total": 100}
            overhead = measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: [shell]}}))
            room = max(128, max_bytes - overhead - 64)
            pieces = _split_string_to_json_budget(str(item[biggest_k]), room)
            total_p = len(pieces)
            return [
                {**item, biggest_k: piece, "part_index": idx, "part_total": total_p}
                for idx, piece in enumerate(pieces)
            ]

        def _emit_oversized_sub_value(aux_k: str, sub_k: str, sub_v: Any) -> None:
            """Paginate an oversized pre_injections[sub_k] value losslessly across continuation pages."""
            nonlocal cur_aux
            if isinstance(sub_v, list):
                expanded: List[Any] = []
                for elem in sub_v:
                    if isinstance(elem, dict):
                        expanded.extend(_split_oversized_dict_item(aux_k, sub_k, elem))
                    elif isinstance(elem, str):
                        overhead = measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: [""]}}))
                        room = max(128, max_bytes - overhead - 64)
                        expanded.extend(_split_string_to_json_budget(elem, room))
                    else:
                        expanded.append(elem)
                chunk_l: List[Any] = []
                for elem in expanded:
                    cand_l = [*chunk_l, elem]
                    if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: cand_l}})) <= max_bytes:
                        chunk_l = cand_l
                    else:
                        if chunk_l:
                            cur_aux = {aux_k: {sub_k: chunk_l}}
                            _flush_page()
                        chunk_l = [elem]
                if chunk_l:
                    cur_aux = {aux_k: {sub_k: chunk_l}}
                    _flush_page()
                return

            if isinstance(sub_v, dict):
                part_sub: Dict[str, Any] = {}
                for k2, v2 in sub_v.items():
                    cand_sub = {**part_sub, k2: v2}
                    if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: cand_sub}})) <= max_bytes:
                        part_sub = cand_sub
                        continue
                    if part_sub:
                        cur_aux = {aux_k: {sub_k: part_sub}}
                        _flush_page()
                        part_sub = {}
                    if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: {k2: v2}}})) <= max_bytes:
                        part_sub = {k2: v2}
                    elif isinstance(v2, str):
                        shell = {k2: "", "_part": {"field": k2, "part_index": 99, "part_total": 100}}
                        overhead = measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: shell}}))
                        room = max(128, max_bytes - overhead - 64)
                        pieces = _split_string_to_json_budget(v2, room)
                        for idx, piece in enumerate(pieces):
                            cur_aux = {
                                aux_k: {
                                    sub_k: {
                                        k2: piece,
                                        "_part": {"field": k2, "part_index": idx, "part_total": len(pieces)},
                                    }
                                }
                            }
                            _flush_page()
                    elif isinstance(v2, list):
                        # Preserve dict entries whose value is itself an oversized list.
                        chunk_v: List[Any] = []
                        for elem in v2:
                            cand_v = [*chunk_v, elem]
                            if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: {k2: cand_v}}})) <= max_bytes:
                                chunk_v = cand_v
                            else:
                                if chunk_v:
                                    cur_aux = {aux_k: {sub_k: {k2: chunk_v}}}
                                    _flush_page()
                                chunk_v = [elem]
                        if chunk_v:
                            cur_aux = {aux_k: {sub_k: {k2: chunk_v}}}
                            _flush_page()
                    else:
                        cur_aux = {aux_k: {sub_k: {k2: v2}}}
                        _flush_page()
                if part_sub:
                    cur_aux = {aux_k: {sub_k: part_sub}}
                    _flush_page()
                return

            if isinstance(sub_v, str):
                shell = {sub_k: "", f"{sub_k}_part": {"part_index": 99, "part_total": 100}}
                overhead = measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: shell}))
                room = max(128, max_bytes - overhead - 64)
                pieces = _split_string_to_json_budget(sub_v, room)
                for idx, piece in enumerate(pieces):
                    cur_aux = {
                        aux_k: {
                            sub_k: piece,
                            f"{sub_k}_part": {"part_index": idx, "part_total": len(pieces)},
                        }
                    }
                    _flush_page()
                return

            cur_aux = {aux_k: {sub_k: sub_v}}
            _flush_page()

        def _attach_aux_entry(aux_k: str, aux_v: Any) -> None:
            nonlocal cur_aux
            trial_aux = {**cur_aux, aux_k: aux_v}
            if measure_mcp_json_bytes(_render_candidate(cur_sessions, trial_aux)) <= max_bytes:
                cur_aux = trial_aux
                return
            if isinstance(aux_v, dict):
                # Prioritize person_profiles -> memories -> image_memories onto the current page before spilling.
                prio = {"person_profiles": 0, "memories": 1, "image_memories": 2}
                ordered_sub = sorted(aux_v.items(), key=lambda kv: (prio.get(kv[0], 9), kv[0]))
                part_d: Dict[str, Any] = dict(cur_aux.get(aux_k) or {}) if isinstance(cur_aux.get(aux_k), dict) else {}
                for sub_k, sub_v in ordered_sub:
                    cand_d = {**part_d, sub_k: sub_v}
                    trial_sub = {**cur_aux, aux_k: cand_d}
                    if measure_mcp_json_bytes(_render_candidate(cur_sessions, trial_sub)) <= max_bytes:
                        part_d = cand_d
                        cur_aux = trial_sub
                        continue
                    _flush_page()
                    part_d = {}
                    if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: {sub_k: sub_v}})) <= max_bytes:
                        part_d = {sub_k: sub_v}
                        cur_aux = {aux_k: part_d}
                    else:
                        _emit_oversized_sub_value(aux_k, sub_k, sub_v)
                return
            _flush_page()
            single_aux = {aux_k: aux_v}
            if measure_mcp_json_bytes(_render_candidate(OrderedDict(), single_aux)) <= max_bytes:
                cur_aux = single_aux
            elif isinstance(aux_v, list):
                part_l: List[Any] = []
                for elem in aux_v:
                    cand_l = [*part_l, elem]
                    if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: cand_l})) <= max_bytes:
                        part_l = cand_l
                    else:
                        if part_l:
                            cur_aux = {aux_k: part_l}
                            _flush_page()
                            part_l = []
                        if measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: [elem]})) <= max_bytes:
                            part_l = [elem]
                        elif isinstance(elem, str):
                            overhead = measure_mcp_json_bytes(_render_candidate(OrderedDict(), {aux_k: [""]}))
                            room = max(128, max_bytes - overhead - 64)
                            for piece in _split_string_to_json_budget(elem, room):
                                cur_aux = {aux_k: [piece]}
                                _flush_page()
                        else:
                            part_l = [elem]
                if part_l:
                    cur_aux = {aux_k: part_l}

        # Page-1 priority: live events -> pre_injections (profiles/memories) -> recent_dialogue -> plugin_tools.
        _pack_stream_items(event_stream)
        if "pre_injections" in aux_top:
            _attach_aux_entry("pre_injections", aux_top["pre_injections"])
        _pack_stream_items(dialogue_stream)
        for aux_k in ("plugin_tools_version", "plugin_tools"):
            if aux_k in aux_top:
                _attach_aux_entry(aux_k, aux_top[aux_k])

        _flush_page()
        if not pages_body:
            pages_body = [{**base_top, "sessions": []}]

        total = len(pages_body)
        pages: List[Dict[str, Any]] = []
        for idx, body in enumerate(pages_body):
            page = {
                **body,
                "continuation": {
                    "batch_id": batch_id,
                    "offset": idx,
                    "next_offset": idx + 1,
                    "total_pages": total,
                    "has_more": (idx + 1) < total,
                },
            }
            pages.append(page)

        self._store_continuation_pages(
            grant_id=grant_id,
            cont_id=batch_id,
            is_real_batch=True,
            clear_epochs=clear_epochs,
            bound_sids=list(session_headers.keys()),
            bound_scope_type=bound_scope_type,
            pages=pages,
        )
        return dict(pages[0])
