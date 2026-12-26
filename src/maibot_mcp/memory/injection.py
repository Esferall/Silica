"""Foreground wait_events pre-injection orchestration (heuristic recall, person profiles, image memory)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from sqlmodel import col, select

import asyncio
import re
import time

from maibot_mcp.core.config import AppConfig
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import MessageRecord
from maibot_mcp.focus.group_manager import FocusBatch
from maibot_mcp.focus.sharing import rule_matches
from maibot_mcp.onebot.models import InboundEvent, parse_session_id

from .host_ports import get_person_id
from .image_lookup import visible_hash
from .recent_topic import RecallTopic, TopicLine, recent_query
from .profile_ops import _compact_profile_summary_for_inject, _is_valid_person_scope_id

if TYPE_CHECKING:
    from maibot_mcp.core.config import ConfigManager
    from maibot_mcp.core.database import DatabaseManager

    from .a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

logger = get_logger("memory.injection")

_IMAGE_MEMORY_PRE_INJECT_MAX_CHARS = 160
_PHATIC_ONLY_RE = re.compile(
    r"^(?:嗯+|哦+|噢+|啊+|呃+|额+|哈+|呵+|嘻+|嘿+|好(?:的|呀|啊|哦|嘛|吧|耶)?|"
    r"行(?:吧|呀|啊)?|可(?:以|呀)?|中|成|收到|谢谢(?:啦|呀|你)?|谢了|"
    r"早(?:安|上好)?[呀啊啦咯哦嘛呢]?|午安[呀啊啦咯哦]?|晚安[呀啊啦咯哦]?|"
    r"拜拜[呀啊啦]?|再见|在吗|在不在|"
    r"ok|okay|k|yes|no|hi|hello|gn|gm|6+|草+|艹+|乐+|典|蚌|寄|赢|好家伙)[!！?？。.~～…\s]*$",
    re.IGNORECASE,
)


def _is_phatic_only_query(text: str) -> bool:
    """Return True when inbound user text is pure greeting/backchannel with no topical recall value."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return True
    if len(cleaned) <= 1:
        return True
    if _PHATIC_ONLY_RE.fullmatch(cleaned) is not None:
        return True
    return False


def _extract_hit_domain(meta: Dict[str, Any]) -> str:
    direct = str(meta.get("domain") or "").strip()
    if direct:
        return direct
    tags = meta.get("tags")
    if isinstance(tags, list):
        for tag in tags:
            tok = str(tag or "").strip()
            if tok.startswith("domain:"):
                return tok[len("domain:") :].strip()
    return "real_chat"


def is_lightweight_private_chat_for_config(cfg: AppConfig, session_id: str) -> bool:
    """1:1 port of MaiBot lightweight.is_lightweight_private_chat."""
    targets = cfg.reply_timing.lightweight_private_chats
    if not targets:
        return False
    try:
        platform, chat_type, target_id = parse_session_id(session_id)
    except ValueError:
        return False
    if chat_type != "private":
        return False
    return any(
        rule.chat_type == "private" and rule_matches(rule, platform, chat_type, target_id)
        for rule in targets
    )


class MemoryInjectionMixin:
    """Mixin implementing foreground wait_events memory, profile, and image pre-injection."""

    _focus_manager: Optional[Any] = None
    _last_recall_domain: Optional[Dict[str, str]] = None
    _recall_topics: dict[str, RecallTopic] | None = None

    if TYPE_CHECKING:
        _config_manager: ConfigManager
        _db: DatabaseManager
        _kernel: Optional[SDKMemoryKernel]
        _state: str
        _bot_qq_getter: Optional[Callable[[], str]]
        _session_msg_counter: Dict[str, int]
        _recall_cache: Dict[str, Tuple[float, int, List[Dict[str, Any]]]]
        _delivered_profile_hashes: Dict[Tuple[str, str], str]

        def is_chat_allowed_for_memory(self, session_id: str) -> bool: ...
        def _resolve_allowed_memory_chat_ids(self, session_id: str) -> List[str]: ...

        async def retrieve_recent_chat_context(
            self, *, session_id: str, messages: tuple[str, ...] | list[str], window_size: int, limit: int,
            cached_ids: tuple[str, ...] = (),
        ) -> dict[str, Any] | None: ...

        async def search_memory(
            self,
            query: str,
            *,
            session_id: str = "",
            mode: str = "search",
            limit: int = 8,
            person_id: str = "",
            time_start: Optional[float] = None,
            time_end: Optional[float] = None,
            heuristic_mode: bool = False,
        ) -> Dict[str, Any]: ...

        async def get_person_profile(
            self,
            person_query: str,
            *,
            session_id: str = "",
            allow_refresh: bool = True,
            context_text: str = "",
        ) -> Dict[str, Any]: ...

    @staticmethod
    def is_lightweight_private_chat(cfg: AppConfig, session_id: str) -> bool:
        """1:1 port of MaiBot lightweight.is_lightweight_private_chat."""
        return is_lightweight_private_chat_for_config(cfg, session_id)

    def clear_delivered_profiles(self, session_id: str) -> None:
        """Clear delivered profile dedup cache and heuristic recall cache for a session (e.g. on /clear)."""
        prefix = f"{session_id}|"
        stale_recall = [k for k in self._recall_cache if k == session_id or k.startswith(prefix)]
        for k in stale_recall:
            self._recall_cache.pop(k, None)
            if self._recall_topics is not None:
                self._recall_topics.pop(k, None)
        if self._last_recall_domain is not None:
            self._last_recall_domain.pop(session_id, None)
        stale_keys = [key for key in self._delivered_profile_hashes if key[0] == session_id]
        for key in stale_keys:
            self._delivered_profile_hashes.pop(key, None)

    def _fetch_heuristic_window_sync(
        self, session_id: str, window_size: int, *, domain: str = "real_chat", through_id: int = 0,
    ) -> List[MessageRecord]:
        with self._db.session(auto_commit=False) as session:
            clear_stmt = (
                select(MessageRecord.id)
                .where(
                    MessageRecord.session_id == session_id,
                    MessageRecord.clear_context_marker == True,  # noqa: E712
                )
                .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
                .limit(1)
            )
            clear_id = session.exec(clear_stmt).first()
            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.event_kind == "message",
                MessageRecord.domain == domain,
                col(MessageRecord.recalled).is_(False),
                MessageRecord.is_self == False,  # noqa: E712
                MessageRecord.is_notify == False,  # noqa: E712
                MessageRecord.is_command == False,  # noqa: E712
            )
            if clear_id is not None:
                stmt = stmt.where(MessageRecord.id > int(clear_id))  # type: ignore[operator]
            if through_id:
                stmt = stmt.where(col(MessageRecord.id) <= through_id)
            stmt = stmt.order_by(MessageRecord.id.desc()).limit(window_size)  # type: ignore[union-attr]
            return list(reversed(list(session.exec(stmt).all())))

    def _lookup_reply_senders_sync(self, session_id: str, reply_msg_ids: List[str]) -> Dict[str, Tuple[str, str]]:
        cleaned = [mid.strip() for mid in reply_msg_ids if mid and mid.strip()]
        if not cleaned:
            return {}
        with self._db.session(auto_commit=False) as session:
            stmt = select(MessageRecord).where(
                MessageRecord.session_id == session_id,
                MessageRecord.platform_msg_id.in_(cleaned),  # type: ignore[union-attr]
            )
            out: Dict[str, Tuple[str, str]] = {}
            for rec in session.exec(stmt).all():
                if rec.sender_id and not rec.is_self:
                    out[rec.platform_msg_id] = (rec.sender_id, rec.sender_card or rec.sender_name or rec.sender_id)
            return out

    def _is_heuristic_hit_allowed(
        self,
        hit: Dict[str, Any],
        *,
        session_id: str,
        active_person_ids: set[str],
    ) -> bool:
        """1:1 port of MaiBot heuristic_injector._is_hit_allowed source authorization."""
        m = self._config_manager.config.memory
        meta = hit.get("metadata") if isinstance(hit.get("metadata"), dict) else {}
        source = str(meta.get("source") or hit.get("source") or "").strip()
        source_type = str(meta.get("source_type") or "").strip()
        hit_kind = str(hit.get("kind") or "").strip().lower()
        chat_id = str(meta.get("chat_id") or "").strip()

        hit_domain = _extract_hit_domain(meta)
        # Historical plugin events stay isolated even after uninstall. Only explicit recaps are shareable.
        if hit_domain != "real_chat" and not hit_domain.endswith("_recap"):
            cur_domain = (
                self._focus_manager.resolve_session_domain(session_id)
                if self._focus_manager is not None
                else "real_chat"
            )
            if cur_domain == "real_chat":
                return False

        if hit_kind == "episode":
            return source == f"chat_summary:{session_id}" or chat_id == session_id

        if source_type == "person_fact" or source.startswith("person_fact:"):
            pid = str(meta.get("person_id") or "").strip()
            if not pid:
                pids = meta.get("person_ids")
                if isinstance(pids, list):
                    pid = next((str(x).strip() for x in pids if str(x).strip()), "")
            if not pid and source.startswith("person_fact:"):
                tail = source[len("person_fact:") :].strip()
                if _is_valid_person_scope_id(tail):
                    pid = tail
            return bool(pid and pid in active_person_ids)

        source_sid = chat_id
        if not source_sid and source.startswith("chat_summary:"):
            source_sid = source[len("chat_summary:") :].strip()
        if source_sid:
            if source_sid == session_id:
                return True
            if not m.cross_chat_recall_enabled:
                return False
            try:
                _, cur_type, _ = parse_session_id(session_id)
                _, src_type, _ = parse_session_id(source_sid)
            except ValueError:
                return False
            if cur_type == "private" and src_type == "group":
                return bool(m.group_to_private_recall_enabled)
            if cur_type == "group" and src_type == "private":
                return bool(m.private_to_group_recall_enabled)
            return True
        # Legacy/unscoped hits returned by chat-scoped KernelSearchRequest remain allowed
        return True

    def _image_recall_scope(self, session_id: str) -> List[str]:
        if not session_id or not self.is_chat_allowed_for_memory(session_id):
            return []
        return [sid for sid in self._resolve_allowed_memory_chat_ids(session_id) if self.is_chat_allowed_for_memory(sid)]

    async def _build_image_memory_injections(
        self,
        by_session: Dict[str, List[InboundEvent]],
    ) -> List[Dict[str, Any]]:
        """1:1 port of MaiBot ImageMemoryInjector (auto exact-hash & similar-image pre-injection)."""
        m = self._config_manager.config.memory
        if not (m.image_memory_enabled and m.image_memory_pre_inject_enabled):
            return []
        if self._kernel is None or self._kernel.image_memory_runtime is None:
            return []

        queries: List[Tuple[str, str, str]] = []
        for sid, events in by_session.items():
            for ev in reversed(events):
                for img in ev.images:
                    if img.is_emoji or not img.sha256:
                        continue
                    ext_ref = f"chat:{sid}:{ev.platform_msg_id}:{img.index}"
                    queries.append((sid, img.sha256, ext_ref))
                    if len(queries) >= 3:
                        break
                if len(queries) >= 3:
                    break
            if len(queries) >= 3:
                break
        if not queries:
            return []

        async def _search_one(sid: str, content_hash: str, ext_ref: str) -> Dict[str, Any]:
            assert self._kernel is not None
            chats = self._image_recall_scope(sid)
            if not chats:
                return {"hits": []}
            store = getattr(self._kernel, "metadata_store", None)
            if store is not None:
                content_hash = await asyncio.to_thread(visible_hash, store, content_hash, chats, current_ref=ext_ref)
                if not content_hash:
                    return {"hits": []}
            return await self._kernel.image_memory(
                action="search",
                content_hash=content_hash,
                current_external_ref=ext_ref,
                chat_ids=chats,
                candidate_limit=m.image_memory_candidate_limit,
                similarity_threshold=m.image_memory_similarity_threshold,
            )

        raw_results = await asyncio.gather(*(_search_one(*q) for q in queries), return_exceptions=True)
        items: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()
        for (sid, content_hash, _ext_ref), raw in zip(queries, raw_results, strict=True):
            if isinstance(raw, BaseException) or not isinstance(raw, dict) or raw.get("success") is False:
                continue
            for hit in raw.get("hits") or []:
                if not isinstance(hit, dict):
                    continue
                score = round(float(hit.get("similarity") or 0.0), 3)
                match_kind = "同一图片" if hit.get("match_kind") == "exact_hash" else "相似图片"
                for obs in hit.get("observations") or []:
                    text = " ".join(str(obs.get("text") or "").split()) if isinstance(obs, dict) else ""
                    if len(text) > _IMAGE_MEMORY_PRE_INJECT_MAX_CHARS:
                        text = text[: _IMAGE_MEMORY_PRE_INJECT_MAX_CHARS - 1].rstrip() + "…"
                    key = f"obs:{text}"
                    if text and key not in seen_keys:
                        seen_keys.add(key)
                        items.append(
                            {
                                "session_id": sid,
                                "image_sha256": content_hash,
                                "match_kind": match_kind,
                                "similarity": score,
                                "text": text,
                            }
                        )
                for mem in hit.get("related_memories") or []:
                    if not isinstance(mem, dict):
                        continue
                    text = " ".join(str(mem.get("content") or "").split())
                    if len(text) > _IMAGE_MEMORY_PRE_INJECT_MAX_CHARS:
                        text = text[: _IMAGE_MEMORY_PRE_INJECT_MAX_CHARS - 1].rstrip() + "…"
                    key = f"mem:{mem.get('target_type')}:{mem.get('target_id')}:{text}"
                    if text and key not in seen_keys:
                        seen_keys.add(key)
                        items.append(
                            {
                                "session_id": sid,
                                "image_sha256": content_hash,
                                "match_kind": "关联记忆",
                                "similarity": score,
                                "text": text,
                            }
                        )
        return items[:5]

    async def build_pre_injections(self, batch: FocusBatch) -> Dict[str, Any]:
        """Fast, timeout-bounded memory, person profile (A8), and image memory (B1) pre-injection."""
        cfg = self._config_manager.config
        m = cfg.memory
        if not m.enabled:
            return {}
        if not (
            m.auto_pre_inject
            or (m.person_profile_enabled and m.person_profile_injection_enabled)
            or (m.image_memory_enabled and m.image_memory_pre_inject_enabled)
        ):
            return {}
        if self._kernel is None or self._state != "ready":
            return {}

        by_session: Dict[str, List[InboundEvent]] = {}
        for ev in batch.events:
            if ev.is_self or ev.is_notify or ev.is_command:
                continue
            if (ev.session_id, ev.platform_msg_id) in batch.recalled_msg_ids:
                continue
            if self.is_lightweight_private_chat(cfg, ev.session_id):
                continue
            by_session.setdefault(ev.session_id, []).append(ev)

        if not by_session:
            return {}

        bot_qq = (self._bot_qq_getter() if self._bot_qq_getter is not None else "").strip()
        now_mono = time.monotonic()
        session_counts: Dict[str, int] = {}
        for sid, events in by_session.items():
            self._session_msg_counter[sid] = self._session_msg_counter.get(sid, 0) + len(events)
            session_counts[sid] = self._session_msg_counter[sid]

        async def _collect_memories() -> List[Dict[str, Any]]:
            if not m.auto_pre_inject:
                return []
            memories: List[Dict[str, Any]] = []
            if self._recall_topics is None:
                self._recall_topics = {}
            for sid, events in by_session.items():
                if not self.is_chat_allowed_for_memory(sid):
                    continue
                cur_domain = (
                    self._focus_manager.resolve_session_domain(sid)
                    if self._focus_manager is not None
                    else "real_chat"
                )
                group = events[-1].chat_type == "group"
                mode = m.topic_graph_input if group else "private"
                full_window = mode == "window"
                window_n = max(3, min(m.heuristic_recall_window_size, 100 if full_window else 40))
                legacy_n = min(window_n, 40)
                # Changing the input strategy must not reuse a different strategy's hits or cooldown.
                scope = f"{cur_domain}|{mode}" if group else cur_domain
                if self._last_recall_domain is None:
                    self._last_recall_domain = {}
                prev_scope = self._last_recall_domain.get(sid)
                if prev_scope is not None and prev_scope != scope:
                    prefix = f"{sid}|"
                    for stale_k in [k for k in self._recall_cache if k == sid or k.startswith(prefix)]:
                        self._recall_cache.pop(stale_k, None)
                        self._recall_topics.pop(stale_k, None)
                self._last_recall_domain[sid] = scope

                cur_count = session_counts[sid]
                cache_key = f"{sid}|{scope}"
                events = [ev for ev in events if not ev.db_id or ev.domain == cur_domain]
                if not events:
                    continue
                current = [
                    TopicLine(
                        ev.sender_id, ev.platform_msg_id, ev.reply_to_msg_id, text,
                        tuple(uid for uid in ev.mentioned_user_ids if uid and uid not in {bot_qq, "all"}),
                    )
                    for ev in events[-legacy_n:]
                    if ev.event_kind not in ("proactive", "schedule")
                    and (text := (ev.pure_text or ev.plain_text).strip())
                ]
                meaningful = [line for line in current if not _is_phatic_only_query(line.text)]
                cached = self._recall_cache.get(cache_key)
                should_query = True
                if cached is not None:
                    fetched_at, last_count, cached_hits = cached
                    age = now_mono - fetched_at
                    new_msgs = cur_count - last_count
                    if (
                        cached_hits
                        and m.heuristic_recall_cache_ttl_seconds > 0
                        and age < m.heuristic_recall_cache_ttl_seconds
                    ):
                        topic = self._recall_topics.get(cache_key)
                        if topic is not None and topic.accepts(meaningful):
                            if topic.graph_ids:
                                fresh = await self.retrieve_recent_chat_context(
                                    session_id=sid, messages=(), window_size=window_n, limit=len(topic.graph_ids),
                                    cached_ids=topic.graph_ids,
                                )
                                valid = {hit["text"] for hit in (fresh or {}).get("hits", [])}
                                memories.extend(item for item in cached_hits if item["text"] in valid)
                            else:
                                memories.extend(cached_hits)
                        should_query = False
                    else:
                        interval_blocked = (
                            m.heuristic_recall_min_interval_seconds > 0
                            and age < m.heuristic_recall_min_interval_seconds
                        )
                        msg_blocked = (
                            m.heuristic_recall_min_new_messages > 0
                            and new_msgs < m.heuristic_recall_min_new_messages
                        )
                        if interval_blocked or msg_blocked:
                            should_query = False

                if not should_query:
                    continue
                if current and not meaningful:
                    self._recall_cache[cache_key] = (now_mono, cur_count, [])
                    self._recall_topics.pop(cache_key, None)
                    continue
                window_rows = await asyncio.to_thread(
                    self._fetch_heuristic_window_sync, sid, window_n, domain=cur_domain,
                    through_id=max((ev.db_id or 0 for ev in events), default=0),
                )
                active_person_ids: set[str] = set()
                for row in window_rows:
                    if row.sender_id and not row.is_self and row.sender_id != bot_qq:
                        active_person_ids.add(get_person_id("qq", row.sender_id))
                for ev in events:
                    if ev.event_kind in ("proactive", "schedule"):
                        if ev.chat_type == "private" and ev.target_id and ev.target_id != bot_qq:
                            active_person_ids.add(get_person_id(ev.platform, ev.target_id))
                        continue
                    if ev.sender_id and ev.sender_id != bot_qq:
                        active_person_ids.add(get_person_id(ev.platform, ev.sender_id))
                    for uid in ev.mentioned_user_ids:
                        if uid and uid != bot_qq:
                            active_person_ids.add(get_person_id(ev.platform, uid))

                history = [
                    TopicLine(row.sender_id, row.platform_msg_id, row.reply_to_msg_id, text)
                    for row in window_rows[-legacy_n:] if (text := row.plain_text.strip()) and not _is_phatic_only_query(text)
                ]
                # Selecting an older reply must never expand the previous concatenation budget.
                budget = sum(len(line.text) + 1 for line in current)
                if len(current) < 3:
                    budget += sum(len(row.plain_text.strip()) + 1 for row in window_rows[-6:] if row.plain_text.strip())
                # Keep the existing lexical query for ordinary fallback and cache topic checks.
                # It must never gate the graph's full window, even for an unresolved follow-up.
                messages: list[str] | None = [] if mode == "filtered" else None
                query_text, topic = recent_query(meaningful, history, char_limit=max(0, budget - 1), messages=messages)
                if full_window:
                    # Persisted events are already in the scoped, chronological database window.
                    messages = [row.plain_text.strip() for row in window_rows if row.plain_text.strip()]
                    messages.extend(
                        text for ev in events if not ev.db_id and ev.event_kind == "message"
                        and (text := (ev.pure_text or ev.plain_text).strip())
                    )
                    messages = messages[-window_n:]
                can_search = len(query_text) >= 2 and not _is_phatic_only_query(query_text)
                if can_search or (full_window and messages):
                    limit = min(20, m.pre_inject_limit * 4)
                    res = None
                    if messages is not None:
                        res = await self.retrieve_recent_chat_context(
                            session_id=sid, messages=messages, window_size=window_n, limit=limit,
                        )
                    if res is None:
                        if not can_search:
                            continue
                        res = await self.search_memory(
                            query_text, session_id=sid, mode="search", limit=limit, heuristic_mode=True,
                        )
                    elif topic is not None:
                        topic.graph_ids = tuple(hit["id"] for hit in res.get("hits", []))
                    score_floor = max(
                        float(m.retrieval_similarity_threshold),
                        float(m.passive_retrieval_min_score),
                    )
                    min_passive = max(0, int(m.passive_retrieval_min_results))
                    above_floor: List[Dict[str, Any]] = []
                    below_floor: List[Dict[str, Any]] = []
                    seen_hit_keys: set[str] = set()
                    for hit in res.get("hits", []):
                        if not self._is_heuristic_hit_allowed(
                            hit,
                            session_id=sid,
                            active_person_ids=active_person_ids,
                        ):
                            continue
                        hit_text = str(hit.get("text") or "").strip()
                        dedup_key = str(hit.get("id") or hit_text)
                        if not hit_text or dedup_key in seen_hit_keys:
                            continue
                        seen_hit_keys.add(dedup_key)
                        slim_hit: Dict[str, Any] = {
                            "session_id": sid,
                            "text": hit_text,
                        }
                        raw_score = hit.get("score")
                        if raw_score is not None:
                            slim_hit["score"] = round(float(raw_score), 4)
                        if hit.get("timestamp") is not None:
                            slim_hit["timestamp"] = hit["timestamp"]
                        if raw_score is None or float(raw_score) >= score_floor:
                            above_floor.append(slim_hit)
                        else:
                            below_floor.append(slim_hit)
                    session_hits = above_floor[: m.pre_inject_limit]
                    if len(session_hits) < min_passive and below_floor:
                        need = min(m.pre_inject_limit, min_passive) - len(session_hits)
                        session_hits.extend(below_floor[:need])
                    self._recall_cache[cache_key] = (now_mono, cur_count, session_hits)
                    if topic is not None:
                        self._recall_topics[cache_key] = topic
                    else:
                        self._recall_topics.pop(cache_key, None)
                    memories.extend(session_hits)
            return memories

        async def _collect_profiles() -> List[Dict[str, Any]]:
            if not (m.person_profile_enabled and m.person_profile_injection_enabled):
                return []
            profiles: Dict[str, Dict[str, Any]] = {}
            max_prof = m.person_profile_injection_max_profiles
            for sid, events in by_session.items():
                if len(profiles) >= max_prof:
                    break
                if not self.is_chat_allowed_for_memory(sid):
                    continue
                reply_ids = [ev.reply_to_msg_id for ev in events if ev.reply_to_msg_id]
                reply_senders = (
                    await asyncio.to_thread(self._lookup_reply_senders_sync, sid, reply_ids)
                    if reply_ids
                    else {}
                )
                # A8: 1:1 MaiBot priority order: sender -> @mentioned users -> replied-to message sender
                candidates: List[Tuple[str, str]] = []
                seen_cand: set[str] = set()
                for ev in reversed(events):
                    if ev.event_kind in ("proactive", "schedule"):
                        if ev.chat_type == "private" and ev.target_id and ev.target_id != bot_qq:
                            pid = get_person_id(ev.platform, ev.target_id)
                            if pid not in seen_cand:
                                seen_cand.add(pid)
                                candidates.append((pid, ev.display_name or ev.target_id))
                        continue
                    if ev.sender_id and ev.sender_id != bot_qq:
                        pid = get_person_id(ev.platform, ev.sender_id)
                        if pid not in seen_cand:
                            seen_cand.add(pid)
                            candidates.append((pid, ev.sender_card or ev.sender_name or ev.sender_id))
                    for uid in ev.mentioned_user_ids:
                        if uid and uid != bot_qq:
                            pid = get_person_id(ev.platform, uid)
                            if pid not in seen_cand:
                                seen_cand.add(pid)
                                candidates.append((pid, uid))
                    if ev.reply_to_msg_id and ev.reply_to_msg_id in reply_senders:
                        r_uid, r_name = reply_senders[ev.reply_to_msg_id]
                        if r_uid and r_uid != bot_qq:
                            pid = get_person_id(ev.platform, r_uid)
                            if pid not in seen_cand:
                                seen_cand.add(pid)
                                candidates.append((pid, r_name))

                for pid, fallback_name in candidates:
                    if len(profiles) >= max_prof:
                        break
                    if pid in profiles:
                        continue
                    context = "\n".join(
                        ev.plain_text.strip() for ev in reversed(events)
                        if ev.domain == "real_chat" and ev.event_kind == "message" and ev.plain_text.strip()
                        and (get_person_id(ev.platform, ev.sender_id) == pid
                             or any(get_person_id(ev.platform, uid) == pid for uid in ev.mentioned_user_ids)
                             or (ev.reply_to_msg_id in reply_senders
                                 and get_person_id(ev.platform, reply_senders[ev.reply_to_msg_id][0]) == pid))
                    )[:1000]
                    prof = await self.get_person_profile(
                        pid, session_id=sid, allow_refresh=False, context_text=context,
                    )
                    summary_txt = str(prof.get("summary") or "").strip()
                    traits_list = [str(t).strip() for t in (prof.get("traits") or []) if str(t).strip()][:5]
                    if prof.get("ok") and (summary_txt or traits_list):
                        prof_item: Dict[str, Any] = {
                            "session_id": sid,
                            "person_id": pid,
                            "nickname": prof.get("nickname") or fallback_name,
                        }
                        if summary_txt:
                            prof_item["summary"] = _compact_profile_summary_for_inject(summary_txt)
                        else:
                            prof_item["traits"] = traits_list
                        profiles[pid] = prof_item
            return list(profiles.values())[:max_prof]

        async def _run_bounded(category: str, coro: Any, timeout_s: float) -> List[Dict[str, Any]]:
            t0 = time.monotonic()
            try:
                return await asyncio.wait_for(coro, timeout=timeout_s)
            except asyncio.TimeoutError:
                elapsed_ms = int(round((time.monotonic() - t0) * 1000))
                logger.warning(
                    "wait_events 预注入子项超时 (category=%s, timeout=%.2fs, elapsed=%dms)",
                    category,
                    timeout_s,
                    elapsed_ms,
                )
                return []
            except Exception as exc:
                logger.warning("wait_events 预注入子项异常 (category=%s): %s", category, exc)
                return []

        memories, prof_values, image_memories = await asyncio.gather(
            _run_bounded("memories", _collect_memories(), 1.5),
            _run_bounded("person_profiles", _collect_profiles(), 0.5),
            _run_bounded("image_memories", self._build_image_memory_injections(by_session), 0.8),
        )

        bounded_memories: List[Dict[str, Any]] = []
        char_budget = m.heuristic_recall_max_chars
        used_chars = 0
        for item in memories[: m.pre_inject_limit]:
            txt = str(item.get("text") or "")
            if not txt:
                continue
            remaining = char_budget - used_chars
            if remaining <= 20:
                break
            if len(txt) > remaining:
                item = {**item, "text": txt[: remaining - 1] + "…"}
            used_chars += len(str(item.get("text") or ""))
            bounded_memories.append(item)

        injected: Dict[str, Any] = {}
        if bounded_memories:
            injected["memories"] = bounded_memories
        if prof_values:
            injected["person_profiles"] = prof_values
        if image_memories:
            injected["image_memories"] = image_memories
        return injected
