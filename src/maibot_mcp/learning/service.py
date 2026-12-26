"""Unified background learning queue for chat_learn, image_caption, and emoji_tag tasks."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from mcp import types
from sqlalchemy import func, update
from sqlmodel import select

import asyncio
import base64
import json
import os
import re
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import (
    BackgroundTaskRecord,
    ChatSessionRecord,
    ExpressionRecord,
    JargonRecord,
    MessageRecord,
)
from maibot_mcp.core.quota_fallback import (
    AgyFallbackUnavailableError,
    QuotaFallbackBroker,
    is_quota_exhausted_error,
    is_transient_llm_error,
)
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.prompts.summary_relations import RELATION_RULE
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.postprocess.anti_slop import (
    is_cliche_expression,
    is_single_char_jargon,
    normalize_expression_style_for_learning,
    normalize_expression_style_key,
)
from maibot_mcp.onebot.models import InboundEvent, InboundImage

from . import person_retries
from .codex_pool import CodexPool, PoolUnavailable
from .review_store import LearningReviewMixin
from .review_store import split_learning_text as split_learning_text

logger = get_logger("learning.service")

_JARGON_PRE_INJECT_MEANING_MAX_CHARS = 100
_API_WORKER_GRANT_ID = "__internal_api_worker__"
_API_WORKER_IDLE_SLEEP_SECONDS = 8.0
_API_WORKER_BUSY_SLEEP_SECONDS = 1.0
_API_WORKER_BACKOFF_INITIAL_SECONDS = 15.0
_API_WORKER_BACKOFF_MAX_SECONDS = 120.0
_API_WORKER_BATCH_LIMIT = 4
_API_WORKER_TASK_MODEL_CANDIDATES: Dict[str, Tuple[str, ...]] = {
    "chat_learn": ("learner", "memory"),
    "text_learn": ("learner", "memory"),
    "memory_extract": ("memory", "learner"),
    "image_caption": ("vlm",),
    "emoji_tag": ("emoji", "vlm"),
}


_API_WORKER_IMAGE_CAPTION_GRACE_SECONDS = 45.0
_PROTOCOL_NOISE_RE = re.compile(
    r"(?:https?://|```|batch_id|session_id|plan_id|idempotency_key|execute_reply|wait_events|tool_call|"
    r"\[(?:图片|表情包|表情|语音消息|语音|合并转发|文件|视频消息|卡片消息))",
    re.IGNORECASE,
)
_PURE_PUNCT_OR_DIGITS_RE = re.compile(r"^[\d\s\W_]+$")
_is_quota_exhausted_error = is_quota_exhausted_error
_is_transient_llm_error = is_transient_llm_error


def _is_noisy_expression(situation: str, style: str) -> Optional[str]:
    """Return a noise reason if an expression candidate is protocol/markup/punctuation noise, else None."""
    sit = (situation or "").strip()
    sty = (style or "").strip()
    if not sit or not sty:
        return "empty"
    if _PROTOCOL_NOISE_RE.search(sty) or _PROTOCOL_NOISE_RE.search(sit):
        return "protocol_or_placeholder"
    if _PURE_PUNCT_OR_DIGITS_RE.fullmatch(sty):
        return "punctuation_only"
    core_key = normalize_expression_style_key(sty)
    if not core_key:
        return "empty_core_key"
    return None


def _is_noisy_jargon(content: str, meaning: str) -> Optional[str]:
    """Return a noise reason if a jargon entry is empty, single-char, sentence-like, or protocol noise."""
    term = (content or "").strip()
    desc = (meaning or "").strip()
    if not term or not desc:
        return "empty"
    if is_single_char_jargon(term):
        return "single_char"
    if len(term) > 14 or any(p in term for p in ("，", "。", "！", "？", "；", "\n")):
        return "too_long_or_sentence"
    if _PROTOCOL_NOISE_RE.search(term) or _PURE_PUNCT_OR_DIGITS_RE.fullmatch(term):
        return "protocol_or_noise"
    return None


def _compact_jargon_meaning_for_inject(meaning: str, max_chars: int = _JARGON_PRE_INJECT_MEANING_MAX_CHARS) -> str:
    """Collapse whitespace and bound pre-injected jargon meaning length."""
    collapsed = " ".join(meaning.split()).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    window = collapsed[: max_chars - 1]
    for sep in ("。", "；", "！", "？", ".", ";"):
        cut = window.rfind(sep)
        if cut >= 40:
            return window[: cut + 1]
    return window.rstrip() + "…"


class LearningService(LearningReviewMixin):
    """Coordinates Agent-delegated (Antigravity) and optional API background learning tasks."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        llm_client: OpenAICompatClient,
        focus_manager: FocusManager,
        memory_service: MemoryService,
        emoji_manager: EmojiManager,
        image_pipeline: ImagePipeline,
        quota_fallback: Optional[QuotaFallbackBroker] = None,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._llm = llm_client
        self.codex_pool = CodexPool(config_manager)
        self._focus_manager = focus_manager
        self._memory = memory_service
        self._emoji = emoji_manager
        self._image_pipeline = image_pipeline
        self._quota_fallback = quota_fallback if quota_fallback is not None else QuotaFallbackBroker(config_manager)
        self._scan_task: Optional[asyncio.Task[None]] = None
        self._cleanup_task: Optional[asyncio.Task[None]] = None
        self._api_worker_task: Optional[asyncio.Task[None]] = None
        self._expr_embed_task: Optional[asyncio.Task[None]] = None
        self._person_retry_task: Optional[asyncio.Task[None]] = None
        self._retry_stop = asyncio.Event()
        self._last_img_cleanup_at: float = 0.0
        self._last_emoji_cleanup_at: float = 0.0
        self._delivered_jargons: Dict[str, Dict[str, float]] = {}
        self._api_worker_unconfigured_warned: bool = False
        self._stopping = False

    @property
    def _agy_fallback_session_factory(self) -> Optional[Callable[[str], Any]]:
        return self._quota_fallback._session_factory

    @_agy_fallback_session_factory.setter
    def _agy_fallback_session_factory(self, factory: Optional[Callable[[str], Any]]) -> None:
        self._quota_fallback.set_session_factory(factory)

    def _cursor_path(self) -> Path:
        return self._config_manager.data_dir / "learning_cursors.json"

    async def start(self) -> None:
        self._stopping = False
        if self._scan_task is None or self._scan_task.done():
            self._scan_task = asyncio.create_task(self._scan_loop(), name="learning.scan")
        if self._cleanup_task is None or self._cleanup_task.done():
            self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name="learning.cache_cleanup")
        if self._api_worker_task is None or self._api_worker_task.done():
            self._api_worker_task = asyncio.create_task(self._api_worker_loop(), name="learning.api_worker")
        if self._person_retry_task is None or self._person_retry_task.done():
            self._retry_stop = asyncio.Event()
            self._person_retry_task = asyncio.create_task(self._person_retry_loop(), name="learning.person_retry")
        self._schedule_expression_preembed(limit=128)

    async def stop(self) -> None:
        self._stopping = True
        self._retry_stop.set()
        tasks = (self._scan_task, self._cleanup_task, self._api_worker_task, self._expr_embed_task)
        self._scan_task = None
        self._cleanup_task = None
        self._api_worker_task = None
        self._expr_embed_task = None
        for task in tasks:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        # 等已经领取的一条完成本地写回，再允许记忆服务关闭。
        if self._person_retry_task is not None:
            await self._person_retry_task
            self._person_retry_task = None

    async def _person_retry_loop(self) -> None:
        while not self._retry_stop.is_set():
            try:
                await self.retry_person_fact_once()
            except Exception as exc:
                logger.warning("人物事实后台核验失败，保留本次重试进度 (%s)", type(exc).__name__)
            try:
                await asyncio.wait_for(self._retry_stop.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                continue

    async def retry_person_fact_once(self) -> bool:
        cfg = self._config_manager.config
        if (self._stopping or not cfg.learning.enabled or not cfg.memory.enabled
                or not cfg.memory.person_fact_writeback_enabled or not cfg.memory.person_fact_retry_enabled
                or not self._memory.ready_for_fact_writeback):
            return False
        candidate = await asyncio.to_thread(person_retries.take_due, self._db, time.time())
        if not candidate:
            return False
        blocked = self._normalize_blacklist_set(self._config_manager.config.learning.expression_blacklist_users)
        if candidate.person_id in blocked or not self._memory.is_chat_allowed_for_memory(candidate.session_id):
            await asyncio.to_thread(person_retries.discard, self._db, candidate.key)
            return False
        result = await self._memory.save_person_fact(
            person_id=candidate.person_id, session_id=candidate.session_id, fact=candidate.fact,
            source_rows=[candidate.message_db_id],
        )
        if result.get("ok"):
            await asyncio.to_thread(person_retries.discard, self._db, candidate.key)
            return True
        return False

    def _embedding_model_signature(self) -> str:
        info = self._llm.resolve_task_info("embedding")
        if info is None:
            return ""
        provider, task = info
        return f"{provider.name.strip()}:{task.model.strip()}"

    def _schedule_expression_preembed(self, *, limit: int = 64) -> None:
        cfg = self._config_manager.config
        if self._stopping or not cfg.learning.use_vector_expression or not self._llm.is_task_configured("embedding"):
            return
        if self._expr_embed_task is not None and not self._expr_embed_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            try:
                await self.preembed_missing_expressions(limit=limit)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("后台预计算表达向量失败: %s", exc)

        self._expr_embed_task = loop.create_task(_runner(), name="learning.expr_preembed")

    def _fetch_unembedded_expressions_sync(self, model_sig: str, limit: int) -> List[Tuple[int, str, str]]:
        with self._db.session(auto_commit=False) as session:
            stmt = (
                select(ExpressionRecord)
                .where(
                    ExpressionRecord.rejected == False,  # noqa: E712
                    (ExpressionRecord.embedding_json == "") | (ExpressionRecord.embedding_model != model_sig),
                )
                .order_by(ExpressionRecord.last_active_time.desc())  # type: ignore[union-attr]
                .limit(limit)
            )
            rows = list(session.exec(stmt).all())
        return [
            (int(r.id), r.situation, r.style)
            for r in rows
            if r.id is not None and (r.situation or r.style)
        ]

    def _save_expression_embeddings_sync(self, updates: List[Tuple[int, List[float]]], model_sig: str) -> int:
        if not updates:
            return 0
        saved = 0
        with self._db.session() as session:
            for eid, vec in updates:
                rec = session.get(ExpressionRecord, eid)
                if rec is None:
                    continue
                rec.embedding_json = json.dumps([round(float(x), 6) for x in vec], separators=(",", ":"))
                rec.embedding_model = model_sig
                session.add(rec)
                saved += 1
        return saved

    async def preembed_missing_expressions(self, *, limit: int = 64) -> int:
        """Pre-compute and persist embeddings for expressions missing vectors so foreground wait_events never stalls."""
        if not self._llm.is_task_configured("embedding"):
            return 0
        model_sig = self._embedding_model_signature()
        if not model_sig:
            return 0
        pending = await asyncio.to_thread(self._fetch_unembedded_expressions_sync, model_sig, max(1, int(limit)))
        if not pending:
            return 0
        total_saved = 0
        chunk_size = 32
        for start in range(0, len(pending), chunk_size):
            if self._stopping:
                break
            chunk = pending[start : start + chunk_size]
            texts = [f"情景：{sit}\n风格：{sty}".strip() for _eid, sit, sty in chunk]
            vectors = await self._llm.create_embeddings("embedding", texts)
            updates: List[Tuple[int, List[float]]] = []
            for (eid, _sit, _sty), vec in zip(chunk, vectors, strict=False):
                if vec:
                    updates.append((eid, vec))
            if updates:
                total_saved += await asyncio.to_thread(self._save_expression_embeddings_sync, updates, model_sig)
        if total_saved > 0:
            logger.info("后台预计算并持久化 %d 条表达向量 (model=%s)", total_saved, model_sig)
        return total_saved

    def cleanup_stale_image_results_sync(self, *, no_file_retention_days: Optional[int] = None) -> int:
        """Delete completed/failed image_caption task rows whose cached image file is missing past retention."""
        days = (
            self._config_manager.config.visual.no_file_result_retention_days
            if no_file_retention_days is None
            else no_file_retention_days
        )
        cutoff = time.time() - max(1, int(days)) * 86400.0
        removed = 0
        with self._db.session() as session:
            stmt = select(BackgroundTaskRecord).where(
                BackgroundTaskRecord.task_type == "image_caption",
                BackgroundTaskRecord.status.in_(["COMPLETED", "FAILED"]),  # type: ignore[union-attr]
                BackgroundTaskRecord.updated_at < cutoff,  # type: ignore[operator]
            )
            for rec in session.exec(stmt).all():
                try:
                    payload = json.loads(rec.payload_json or "{}")
                except ValueError:
                    payload = {}
                local_path = str(payload.get("local_path") or "").strip()
                if not local_path or not Path(local_path).is_file():
                    session.delete(rec)
                    removed += 1
        if removed > 0:
            logger.info("无文件识图结果清理完成: 删除 %d 条超过 %d 天的记录", removed, days)
        return removed

    async def _cleanup_loop(self) -> None:
        try:
            while not self._stopping:
                await asyncio.sleep(600.0)
                if self._stopping:
                    break
                now = time.time()
                cfg = self._config_manager.config
                if cfg.visual.image_cache_cleanup_enabled:
                    interval_s = max(1.0, cfg.visual.image_cache_cleanup_interval_hours) * 3600.0
                    if now - self._last_img_cleanup_at >= interval_s:
                        self._last_img_cleanup_at = now
                        await asyncio.to_thread(self._image_pipeline.cleanup_expired_cache_sync)
                        await asyncio.to_thread(self.cleanup_stale_image_results_sync)
                if cfg.learning.emoji_cache_cleanup_enabled:
                    interval_s = max(1.0, cfg.learning.emoji_cache_cleanup_interval_hours) * 3600.0
                    if now - self._last_emoji_cleanup_at >= interval_s:
                        self._last_emoji_cleanup_at = now
                        await asyncio.to_thread(self._emoji.cleanup_expired_cache_sync)
        except asyncio.CancelledError:
            raise

    async def run_cache_cleanup_now(self) -> Dict[str, int]:
        """Run image cache, no-file image result, and unregistered emoji cache cleanup immediately."""
        img_removed = await asyncio.to_thread(self._image_pipeline.cleanup_expired_cache_sync)
        img_results_removed = await asyncio.to_thread(self.cleanup_stale_image_results_sync)
        emoji_removed = await asyncio.to_thread(self._emoji.cleanup_expired_cache_sync)
        now = time.time()
        self._last_img_cleanup_at = now
        self._last_emoji_cleanup_at = now
        return {
            "images_removed": img_removed,
            "image_results_removed": img_results_removed,
            "emojis_removed": emoji_removed,
        }

    # ------------------------------------------------------------------
    # Always-On Offline Event Hook (Images + Emoji Stealing)
    # ------------------------------------------------------------------

    async def on_inbound_event(self, event: InboundEvent) -> None:
        """Steal inbound emojis and queue pending image caption tasks even when Agent is offline."""
        if not self._config_manager.config.learning.enabled:
            return
        if not event.images:
            return
        for img in event.images:
            if img.is_emoji:
                try:
                    stolen = await self._emoji.steal_emoji(img)
                    if stolen is not None:
                        rec, is_new = stolen
                        if is_new or not rec.is_registered:
                            await asyncio.to_thread(
                                self._enqueue_task_sync,
                                task_type="emoji_tag",
                                session_id=event.session_id,
                                dedup_key=f"emoji_tag:{rec.emoji_hash}",
                                payload={
                                    "emoji_hash": rec.emoji_hash,
                                    "local_path": rec.file_path,
                                    "session_id": event.session_id,
                                },
                            )
                except Exception as exc:
                    logger.warning("偷图入队失败: %s", exc)
            else:
                try:
                    asset = await self._image_pipeline.fetch_and_normalize(img)
                    if asset is None:
                        continue
                    img.sha256 = asset.sha256
                    img.local_path = asset.local_path
                    img.mime_type = asset.mime_type
                    ext_ref = f"chat:{event.session_id}:{event.platform_msg_id}:{img.index}"
                    if self._config_manager.config.memory.llm_executor in ("agent", "hybrid"):
                        await asyncio.to_thread(
                            self._enqueue_task_sync,
                            task_type="image_caption",
                            session_id=event.session_id,
                            dedup_key=f"img_cap:{asset.sha256}:{event.platform_msg_id}",
                            payload={
                                "image_sha256": asset.sha256,
                                "local_path": asset.local_path,
                                "mime_type": asset.mime_type,
                                "session_id": event.session_id,
                                "platform_msg_id": event.platform_msg_id,
                                "sender_name": event.sender_card or event.sender_name or event.sender_id,
                                "external_ref": ext_ref,
                            },
                        )
                except Exception as exc:
                    logger.warning("图片识图任务入队失败: %s", exc)

    # ------------------------------------------------------------------
    # Foreground Zero-Extra-Turn Image Caption Submission
    # ------------------------------------------------------------------

    async def submit_inline_image_captions(
        self,
        *,
        captions: Optional[Dict[str, str]] = None,
        session_id: str = "",
        sender_map: Optional[Dict[str, Tuple[str, str, str]]] = None,
        occurrences: Optional[List[Dict[str, str]]] = None,
    ) -> int:
        """Persist captions supplied inline by foreground plan_reply and mark matching caption tasks done."""
        items: List[Dict[str, str]] = []
        if occurrences is not None:
            for occ in occurrences:
                if not isinstance(occ, dict):
                    continue
                sha = str(occ.get("image_sha256") or "").strip()
                desc = str(occ.get("description") or "").strip()
                sid = str(occ.get("session_id") or session_id).strip()
                if sha and desc and sid:
                    items.append(
                        {
                            "image_sha256": sha,
                            "description": desc,
                            "session_id": sid,
                            "sender_name": str(occ.get("sender_name") or "").strip(),
                            "platform_msg_id": str(occ.get("platform_msg_id") or "").strip(),
                            "external_ref": str(occ.get("external_ref") or "").strip(),
                        }
                    )
        else:
            smap = sender_map or {}
            for sha_key, raw_desc in (captions or {}).items():
                desc = str(raw_desc or "").strip()
                sha = str(sha_key or "").strip()
                if not sha or not desc or not session_id.strip():
                    continue
                sender_name, platform_msg_id, external_ref = smap.get(sha, ("", "", ""))
                items.append(
                    {
                        "image_sha256": sha,
                        "description": desc,
                        "session_id": session_id.strip(),
                        "sender_name": sender_name,
                        "platform_msg_id": platform_msg_id,
                        "external_ref": external_ref,
                    }
                )

        committed = 0
        for occ in items:
            sha = occ["image_sha256"]
            desc = occ["description"]
            sid = occ["session_id"]
            mid = occ["platform_msg_id"]
            try:
                res = await self._memory.commit_image_caption(
                    image_sha256=sha,
                    description=desc,
                    session_id=sid,
                    sender_name=occ["sender_name"],
                    platform_msg_id=mid,
                    external_ref=occ["external_ref"],
                )
            except Exception as exc:
                logger.warning(
                    "前台内联图片描述入库失败 (sha=%s, sid=%s, msg_id=%s): %s",
                    sha[:12],
                    sid,
                    mid,
                    exc,
                )
                continue
            if res.get("ok"):
                committed += 1
                final_desc = str(res.get("canonical_description") or desc)
                await asyncio.to_thread(
                    self._complete_image_caption_tasks_sync,
                    sha,
                    final_desc,
                    sid,
                    mid,
                )
        return committed

    def _complete_image_caption_tasks_sync(
        self,
        image_sha256: str,
        description: str,
        session_id: str = "",
        platform_msg_id: str = "",
    ) -> None:
        cleaned_mid = platform_msg_id.strip()
        exact_key = f"img_cap:{image_sha256}:{cleaned_mid}" if cleaned_mid else ""
        prefix = f"img_cap:{image_sha256}:"
        cleaned_sid = session_id.strip()
        with self._db.session() as session:
            stmt = select(BackgroundTaskRecord).where(
                BackgroundTaskRecord.task_type == "image_caption",
                BackgroundTaskRecord.status.in_(["PENDING", "CLAIMED"]),  # type: ignore[union-attr]
            )
            if cleaned_sid:
                stmt = stmt.where(BackgroundTaskRecord.session_id == cleaned_sid)
            for rec in session.exec(stmt).all():
                matched = (rec.dedup_key == exact_key) if exact_key else rec.dedup_key.startswith(prefix)
                if matched:
                    rec.status = "COMPLETED"
                    rec.result_json = json.dumps(
                        {"description": description, "source": "inline_plan_reply"},
                        ensure_ascii=False,
                    )
                    rec.updated_at = time.time()
                    session.add(rec)

    # ------------------------------------------------------------------
    # Periodic Chat Window Scanner -> Enqueue `chat_learn` Tasks
    # ------------------------------------------------------------------

    async def _scan_loop(self) -> None:
        try:
            while not self._stopping:
                interval = self._config_manager.config.learning.chat_learn_interval_seconds
                await asyncio.sleep(interval)
                if self._stopping:
                    break
                if not self._config_manager.config.learning.enabled:
                    continue
                try:
                    await self.scan_and_enqueue_chat_windows()
                except Exception as exc:
                    logger.warning("后台学习窗口扫描失败: %s", exc)
        except asyncio.CancelledError:
            raise

    async def scan_and_enqueue_chat_windows(self) -> int:
        """Scan chat sessions for >= threshold new messages and enqueue chat_learn tasks."""
        cfg = self._config_manager.config.learning
        if not cfg.enabled:
            return 0
        cursors = await asyncio.to_thread(self._load_cursors_sync)
        windows = await asyncio.to_thread(self._collect_chat_windows_sync, cursors, cfg.chat_learn_message_threshold)
        enqueued = 0
        for session_id, display_name, rows in windows:
            first_id = int(rows[0].id or 0)
            last_id = int(rows[-1].id or 0)
            transcript_lines: List[str] = []
            expr_bl = self._normalize_blacklist_set(cfg.expression_blacklist_users)
            jargon_bl = self._normalize_blacklist_set(cfg.jargon_blacklist_users)
            participants: Dict[str, str] = {}
            non_expr_bl_count = 0
            non_jargon_bl_count = 0
            window_rows = rows
            line_meta: List[Dict[str, Any]] = []
            domain_counts: Dict[str, int] = {}
            has_real_chat_lines = False
            for r in window_rows:
                row_domain = str(r.domain or "real_chat").strip() or "real_chat"
                is_rp_isolated = row_domain != "real_chat"
                if row_domain == "real_chat" and r.plain_text.strip():
                    has_real_chat_lines = True
                name = r.sender_card or r.sender_name or r.sender_id or "未知"
                if r.sender_id and not r.is_self and not is_rp_isolated:
                    pid_str = f"qq:{r.sender_id}"
                    if pid_str not in expr_bl and r.sender_id not in expr_bl:
                        if row_domain == "real_chat":
                            participants[pid_str] = name
                        non_expr_bl_count += 1
                    if pid_str not in jargon_bl and r.sender_id not in jargon_bl:
                        non_jargon_bl_count += 1
                if r.plain_text.strip():
                    domain_counts[row_domain] = domain_counts.get(row_domain, 0) + 1
                    line_id = len(transcript_lines) + 1
                    role_tag = "[BOT]" if r.is_self else f"[{name}(qq:{r.sender_id})]"
                    transcript_lines.append(f"[#{line_id}] {role_tag}: {r.plain_text.strip()}")
                    line_meta.append(
                        {
                            "line_id": line_id,
                            "message_db_id": int(r.id or 0),
                            "sender_id": str(r.sender_id or ""),
                            "is_self": bool(r.is_self),
                            "domain": row_domain,
                        }
                    )
            cursors[session_id] = last_id
            if not transcript_lines:
                continue
            total_text_lines = max(1, len(transcript_lines))
            dominant_domain = "real_chat"
            for d_tok, d_cnt in sorted(domain_counts.items(), key=lambda kv: -kv[1]):
                if d_tok != "real_chat" and (d_cnt / total_text_lines) >= 0.7:
                    dominant_domain = d_tok
                    break
            allow_person_facts = (
                bool(self._config_manager.config.memory.person_fact_writeback_enabled)
                and has_real_chat_lines
                and dominant_domain == "real_chat"
            )
            payload = {
                "session_id": session_id,
                "display_name": display_name,
                "domain": dominant_domain,
                "first_msg_db_id": first_id,
                "last_msg_db_id": last_id,
                "time_start": window_rows[0].timestamp,
                "time_end": window_rows[-1].timestamp,
                "participants": [{"person_id": pid, "nickname": nick} for pid, nick in participants.items()],
                "line_meta": line_meta,
                "allow_expressions": non_expr_bl_count > 0,
                "allow_jargons": non_jargon_bl_count > 0,
                "expression_blacklist_users": list(cfg.expression_blacklist_users),
                "jargon_blacklist_users": list(cfg.jargon_blacklist_users),
                "expression_self_reflect": bool(cfg.expression_self_reflect),
                "person_fact_writeback_enabled": allow_person_facts,
                "transcript": "\n".join(transcript_lines),
            }
            created = await asyncio.to_thread(
                self._enqueue_task_sync,
                task_type="chat_learn",
                session_id=session_id,
                dedup_key=f"chat_learn:{session_id}:{first_id}-{last_id}",
                payload=payload,
            )
            if created:
                enqueued += 1
        if windows:
            await asyncio.to_thread(self._save_cursors_sync, cursors)
        return enqueued

    def _load_cursors_sync(self) -> Dict[str, int]:
        path = self._cursor_path()
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_cursors_sync(self, cursors: Dict[str, int]) -> None:
        path = self._cursor_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cursors, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def _collect_chat_windows_sync(
        self,
        cursors: Dict[str, int],
        threshold: int,
    ) -> List[Tuple[str, str, List[MessageRecord]]]:
        windows: List[Tuple[str, str, List[MessageRecord]]] = []
        with self._db.session(auto_commit=False) as session:
            chats = list(session.exec(select(ChatSessionRecord)).all())
            for chat in chats:
                last_id = cursors.get(chat.session_id, 0)
                clear_row_id = session.exec(
                    select(MessageRecord.id)
                    .where(
                        MessageRecord.session_id == chat.session_id,
                        MessageRecord.clear_context_marker == True,  # noqa: E712
                    )
                    .order_by(MessageRecord.id.desc())  # type: ignore[union-attr]
                    .limit(1)
                ).first()
                effective_after = max(last_id, int(clear_row_id or 0))
                query_limit = max(int(threshold), 50)
                stmt = (
                    select(MessageRecord)
                    .where(
                        MessageRecord.session_id == chat.session_id,
                        MessageRecord.event_kind == "message",
                        MessageRecord.is_command == False,  # noqa: E712
                        MessageRecord.recalled == False,  # noqa: E712
                        MessageRecord.id > effective_after,  # type: ignore[operator]
                    )
                    .order_by(MessageRecord.id.asc())  # type: ignore[union-attr]
                    .limit(query_limit)
                )
                rows = list(session.exec(stmt).all())
                if len(rows) >= threshold:
                    windows.append((chat.session_id, chat.display_name or chat.session_id, rows))
        return windows

    def _enqueue_task_sync(
        self,
        *,
        task_type: str,
        session_id: str,
        dedup_key: str,
        payload: Dict[str, Any],
    ) -> bool:
        with self._db.session() as session:
            existing = session.exec(
                select(BackgroundTaskRecord).where(BackgroundTaskRecord.dedup_key == dedup_key)
            ).first()
            if existing is not None:
                return False
            rec = BackgroundTaskRecord(
                task_id=f"tsk_{uuid4().hex[:12]}",
                task_type=task_type,
                session_id=session_id,
                dedup_key=dedup_key,
                status="PENDING",
                payload_json=json.dumps(payload, ensure_ascii=False),
                created_at=time.time(),
                updated_at=time.time(),
            )
            session.add(rec)
            return True

    # ------------------------------------------------------------------
    # Internal API Background Worker (`learning.llm_executor = api|hybrid`)
    # ------------------------------------------------------------------

    def _resolve_api_task_model(self, task_type: str) -> Optional[str]:
        """Return the first configured OpenAI-compatible model slot for a background task type."""
        for candidate in _API_WORKER_TASK_MODEL_CANDIDATES.get(task_type, ()):
            if self._llm.is_task_configured(candidate):
                return candidate
        return None

    def _configured_api_task_types(self) -> List[str]:
        if self.codex_pool.active or self._quota_fallback.is_enabled():
            return list(_API_WORKER_TASK_MODEL_CANDIDATES.keys())
        return [t for t in _API_WORKER_TASK_MODEL_CANDIDATES if self._resolve_api_task_model(t) is not None]

    async def enqueue_image_caption_fallback(self, payload: Dict[str, Any]) -> None:
        """Enqueue a failed direct-VLM image caption task for background API/agy-fallback retry."""
        sha = str(payload.get("image_sha256") or "").strip()
        sid = str(payload.get("session_id") or "").strip()
        mid = str(payload.get("platform_msg_id") or "").strip()
        if not sha or not sid:
            return
        await asyncio.to_thread(
            self._enqueue_task_sync,
            task_type="image_caption",
            session_id=sid,
            dedup_key=f"img_cap:{sha}:{mid or uuid4().hex[:8]}",
            payload=dict(payload),
        )

    def api_fallback_status(self) -> Dict[str, Any]:
        return self._quota_fallback.status()

    def reset_api_quota_fallback(self) -> Dict[str, Any]:
        """Clear active API quota cooldown so the next background task retries the primary API immediately."""
        return self._quota_fallback.reset()

    def _build_agy_fallback_session(self, model: str) -> Any:
        return self._quota_fallback.build_agy_session(model)

    async def _execute_task_via_agy_fallback(
        self,
        agy: Any,
        rec: BackgroundTaskRecord,
        payload: Dict[str, Any],
        lease_token: str,
    ) -> Dict[str, Any]:
        """Execute one background learning task through a short-lived MCP-denied headless agy session."""
        temp_img_path: Optional[Path] = None

        def _write_temp_img(dest: Path, raw_b64: str) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(base64.b64decode(raw_b64))

        try:
            if rec.task_type == "chat_learn":
                msgs = self._build_chat_learn_messages(payload)
                prompt = (
                    "【后台学习退化模式：禁止调用任何 MCP/写文件/命令工具，直接输出合法 JSON 对象】\n\n"
                    f"{msgs[0]['content']}\n\n{msgs[1]['content']}"
                )
                raw_resp = await self._quota_fallback.send_turn_checked(agy, prompt, timeout_seconds=180.0)
                parsed = self._parse_json_object(raw_resp)
                return {
                    "task_id": rec.task_id,
                    "lease_token": lease_token,
                    "summary": str(parsed.get("summary") or "").strip(),
                    "relations": parsed.get("relations") if isinstance(parsed.get("relations"), list) else [],
                    "person_facts": parsed.get("person_facts") if isinstance(parsed.get("person_facts"), list) else [],
                    "expressions": parsed.get("expressions") if isinstance(parsed.get("expressions"), list) else [],
                    "jargons": parsed.get("jargons") if isinstance(parsed.get("jargons"), list) else [],
                }

            if rec.task_type == "image_caption":
                local_path = str(payload.get("local_path") or "").strip()
                if not local_path or not await asyncio.to_thread(Path(local_path).is_file):
                    raise FileNotFoundError(f"图片文件不存在: {local_path or '(empty)'}")
                asset = await self._image_pipeline.fetch_and_normalize(InboundImage(index=0, local_path=local_path))
                if asset is None:
                    raise ValueError(f"图片解码或规范化失败: {local_path}")
                temp_img_path = agy.workspace_dir / "inbound" / f"{rec.task_id}.jpg"
                await asyncio.to_thread(_write_temp_img, temp_img_path, asset.base64_data)
                prompt = (
                    f"请用 read_file 查看 `{temp_img_path.as_posix()}`，然后只返回一个合法 JSON 对象"
                    '（禁止 Markdown 代码块）：{"description": "用简洁客观的中文描述图片中的主要主体、场景、文字和氛围（不超过120字）"}。'
                )
                raw_resp = await self._quota_fallback.send_turn_checked(agy, prompt, timeout_seconds=120.0)
                try:
                    parsed = self._parse_json_object(raw_resp)
                    desc = str(parsed.get("description") or "").strip()
                except ValueError:
                    desc = raw_resp.strip()
                if not desc:
                    raise ValueError("agy 退化识图返回空描述")
                return {"task_id": rec.task_id, "lease_token": lease_token, "description": desc}

            if rec.task_type == "emoji_tag":
                local_path = str(payload.get("local_path") or "").strip()
                if not local_path or not await asyncio.to_thread(Path(local_path).is_file):
                    raise FileNotFoundError(f"表情文件不存在: {local_path or '(empty)'}")
                asset = await self._image_pipeline.fetch_and_normalize(InboundImage(index=0, local_path=local_path))
                if asset is None:
                    raise ValueError(f"表情图片解码或规范化失败: {local_path}")
                temp_img_path = agy.workspace_dir / "inbound" / f"{rec.task_id}.jpg"
                await asyncio.to_thread(_write_temp_img, temp_img_path, asset.base64_data)
                tag_prompt = self._build_emoji_tag_prompt(self._config_manager.config.learning.emoji_content_filtration)
                prompt = f"请先调用 read_file 查看表情包图片 `{temp_img_path.as_posix()}`，然后严格按要求输出：\n\n{tag_prompt}"
                raw_resp = await self._quota_fallback.send_turn_checked(agy, prompt, timeout_seconds=120.0)
                parsed = self._parse_json_object(raw_resp)
                appropriate = parsed.get("appropriate", True)
                if isinstance(appropriate, str):
                    appropriate = appropriate.strip().lower() not in ("false", "0", "no")
                desc = str(parsed.get("description") or "").strip()
                emo_tags = [str(t).strip() for t in (parsed.get("emotion_tags") or []) if str(t).strip()]
                cnt_tags = [str(t).strip() for t in (parsed.get("content_tags") or []) if str(t).strip()]
                if (appropriate or not self._config_manager.config.learning.emoji_content_filtration) and not (
                    desc or emo_tags or cnt_tags
                ):
                    raise ValueError("agy 退化表情标注返回空 description 与空标签")
                return {
                    "task_id": rec.task_id,
                    "lease_token": lease_token,
                    "description": desc,
                    "emotion_tags": emo_tags,
                    "content_tags": cnt_tags,
                    "appropriate": bool(appropriate),
                }

            if rec.task_type == "text_learn":
                kind = str(payload.get("kind") or "expression").strip().lower()
                text = str(payload.get("text") or "").strip()
                if not text:
                    raise ValueError("text_learn 任务缺少文本内容")
                if kind == "expression":
                    inst = (
                        "请从以下文本中提取值得学习的口语表达风格，只返回 JSON 对象："
                        '{"candidates":[{"title":"适用语境 situation","description":"说话风格 style","evidence":"原文依据"}]}。宁缺毋滥，最多 20 条。'
                    )
                else:
                    inst = (
                        "请从以下文本中提取黑话、梗或专有词条及其含义，只返回 JSON 对象："
                        '{"candidates":[{"title":"词条 content","description":"释义 meaning","evidence":"原文依据"}]}。宁缺毋滥，最多 20 条。'
                    )
                raw_resp = await self._quota_fallback.send_turn_checked(agy, f"{inst}\n\n{text}", timeout_seconds=180.0)
                parsed = self._parse_json_object(raw_resp)
                return {
                    "task_id": rec.task_id,
                    "lease_token": lease_token,
                    "candidates": self._normalize_candidates(parsed.get("candidates") or []),
                }

            if rec.task_type == "memory_extract":
                text = str(payload.get("text") or "").strip()
                source_name = str(payload.get("source_name") or "paste_import").strip()
                if not text:
                    raise ValueError("memory_extract 任务缺少文本内容")
                prompt = (
                    "请从给定文本中提炼值得长期记忆的客观事实、设定或摘要，严禁编造未出现的信息。"
                    "只返回一个合法 JSON 对象：\n"
                    '{"memories":[{"text":"记忆正文","kind":"note 或 summary","tags":["标签"]}],'
                    '"person_facts":[{"person_id":"若文中明确给出用户ID则填写，否则省略","nickname":"昵称","fact":"事实","source_line":1}]}。原样摘录事实，source_line 为正文从 1 开始的行号，空行也计数。\n\n'
                    f"来源：{source_name}\n\n{text}"
                )
                raw_resp = await self._quota_fallback.send_turn_checked(agy, prompt, timeout_seconds=180.0)
                parsed = self._parse_json_object(raw_resp)
                return {
                    "task_id": rec.task_id,
                    "lease_token": lease_token,
                    "memories": parsed.get("memories") if isinstance(parsed.get("memories"), list) else [],
                    "person_facts": parsed.get("person_facts") if isinstance(parsed.get("person_facts"), list) else [],
                }

            raise ValueError(f"不支持的后台退化任务类型: {rec.task_type}")
        finally:
            if temp_img_path is not None:
                await asyncio.to_thread(temp_img_path.unlink, True)

    def _release_claimed_task_sync(
        self,
        task_id: str,
        expected_owner: str,
        expected_claimed_at: Optional[float],
        error_message: str = "",
    ) -> bool:
        """Return a transiently failed CLAIMED task back to PENDING for later retry."""
        now = time.time()
        with self._db.session() as session:
            upd = (
                update(BackgroundTaskRecord)
                .where(
                    BackgroundTaskRecord.task_id == task_id,
                    BackgroundTaskRecord.status == "CLAIMED",
                    BackgroundTaskRecord.claimed_by == expected_owner,
                    BackgroundTaskRecord.claimed_at == expected_claimed_at,
                )
                .values(
                    status="PENDING",
                    claimed_by="",
                    claimed_at=None,
                    error_message=error_message[:500],
                    updated_at=now,
                )
            )
            res = session.exec(upd)
            return int(res.rowcount or 0) == 1

    def _fail_claimed_task_sync(
        self,
        task_id: str,
        expected_owner: str,
        expected_claimed_at: Optional[float],
        error_message: str,
    ) -> bool:
        """Mark a CLAIMED task as FAILED on non-transient payload/parse errors."""
        now = time.time()
        with self._db.session() as session:
            upd = (
                update(BackgroundTaskRecord)
                .where(
                    BackgroundTaskRecord.task_id == task_id,
                    BackgroundTaskRecord.status == "CLAIMED",
                    BackgroundTaskRecord.claimed_by == expected_owner,
                    BackgroundTaskRecord.claimed_at == expected_claimed_at,
                )
                .values(
                    status="FAILED",
                    result_json="{}",
                    error_message=error_message[:500],
                    updated_at=now,
                )
            )
            res = session.exec(upd)
            return int(res.rowcount or 0) == 1

    @staticmethod
    def _build_chat_learn_messages(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        allow_expr = bool(payload.get("allow_expressions", True))
        allow_jargon = bool(payload.get("allow_jargons", True))
        strict_reflect = bool(payload.get("expression_self_reflect", False))
        allow_facts = bool(payload.get("person_fact_writeback_enabled", True))
        display_name = str(payload.get("display_name") or payload.get("session_id") or "聊天").strip()
        participants = payload.get("participants") or []
        transcript = str(payload.get("transcript") or "").strip()
        expr_bl = payload.get("expression_blacklist_users") or []
        jargon_bl = payload.get("jargon_blacklist_users") or []

        rules: List[str] = [
            "你是严谨客观的后台记忆与语言学习分析器，只根据提供的带行号聊天记录提炼结构化信息，严禁编造任何未出现的人名、事件或细节。",
            '必须只返回一个合法 JSON 对象，不要输出 Markdown 代码块或任何解释文字，结构严格为：{"summary": "...", "person_facts": [...], "expressions": [...], "jargons": [...], "relations": [...]}。',
            "1. summary：2~4 句客观中文摘要，概括本段对话的核心话题、关键人物和明确事实；无实质信息时写简洁事实概括。",
        ]
        if allow_facts:
            rules.append(
                '2. person_facts：列表，每项 {"person_id": "...", "nickname": "...", "fact": "...", "source_line": 1}。必须给出本人消息行号，原样摘录个人陈述，不要转述或推测。'
                "只记录聊天中明确出现且具有长期参考价值的个人事实/偏好/经历，person_id 必须原样取自参与者列表，不能确定或无新增事实时返回 []。"
            )
        else:
            rules.append("2. person_facts：本次已关闭，固定返回 []。")

        if allow_expr:
            expr_rule = (
                '3. expressions：列表，每项 {"situation": "适用语境", "style": "可复用的简短口语风格", "source_line": 整数行号}。'
                "source_line 必须对应聊天记录里的 [#行号] 整数，严禁提取 [BOT] 自身发言或黑名单用户发言。"
            )
            if strict_reflect:
                expr_rule += (
                    "严格质检：仅限跨场景可复用的简短口语短语/句式（<=15字或带 …… 槽位），"
                    "严禁照抄当场完整原句、含具体人名/作品名句子、复读/接龙指令、孤立语气词或网评套话，宁缺毋滥，无合格条目时返回 []。"
                )
            rules.append(expr_rule)
        else:
            rules.append("3. expressions：本次已关闭，固定返回 []。")

        if allow_jargon:
            jargon_rule = (
                '4. jargons：列表，每项 {"content": "词条", "meaning": "释义", "is_jargon": true, "is_global": false, "source_line": 整数行号}。'
                "source_line 必须对应 [#行号] 整数，严禁提取 [BOT] 或黑名单用户发言。"
                "仅限脱离本群语境难以理解的 2~10 字圈内黑话/缩写，严禁提交单字、普通词汇或常见动漫/游戏百科专有名词，无真黑话时返回 []。"
            )
            rules.append(jargon_rule)
        else:
            rules.append("4. jargons：本次已关闭，固定返回 []。")

        rules.append(RELATION_RULE)
        user_parts = [
            f"会话：{display_name}",
            f"参与者：{json.dumps(participants, ensure_ascii=False)}",
        ]
        if expr_bl:
            user_parts.append(f"表达学习黑名单用户（禁止从中提取 expressions/person_facts）：{json.dumps(expr_bl, ensure_ascii=False)}")
        if jargon_bl:
            user_parts.append(f"黑话学习黑名单用户（禁止从中提取 jargons）：{json.dumps(jargon_bl, ensure_ascii=False)}")
        user_parts.append(f"聊天记录：\n{transcript}")
        return [
            {"role": "system", "content": "\n".join(rules)},
            {"role": "user", "content": "\n".join(user_parts)},
        ]

    @staticmethod
    def _build_emoji_tag_prompt(content_filtration: bool) -> str:
        base = (
            "请仔细查看这张 QQ 表情包图片，只返回一个合法 JSON 对象（不要输出 Markdown 代码块或多余解释），字段严格如下：\n"
            '{"description": "客观简洁的中文画面与配文描述（若图中有文字请用中文引号原样写出，例如图中文字“不是，哥们”）", '
            '"emotion_tags": ["3~5个简洁中文情绪/氛围标签，如无语、嘲笑、开心、委屈、震惊、傲娇、可爱"], '
            '"content_tags": ["3~5个简洁中文主体/角色/动作/配文标签，如猫猫、动漫少女、比心、图中文字“不是，哥们”"], '
            '"appropriate": true}'
        )
        if content_filtration:
            base += "\n若图片包含明显违规、广告引流、血腥或令人严重不适的内容，请将 appropriate 设为 false。"
        return base

    async def _execute_api_task(
        self,
        rec: BackgroundTaskRecord,
        payload: Dict[str, Any],
        lease_token: str,
        model_task: str,
        pool: CodexPool | None = None,
    ) -> Dict[str, Any]:
        """Run one claimed background task through the configured OpenAI-compatible API model."""
        client = pool or self._llm
        if rec.task_type == "chat_learn":
            messages = self._build_chat_learn_messages(payload)
            raw = await client.chat_completion(model_task, messages, temperature=0.2, max_tokens=2048)
            parsed = self._parse_json_object(raw)
            return {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "summary": str(parsed.get("summary") or "").strip(),
                "relations": parsed.get("relations") if isinstance(parsed.get("relations"), list) else [],
                "person_facts": parsed.get("person_facts") if isinstance(parsed.get("person_facts"), list) else [],
                "expressions": parsed.get("expressions") if isinstance(parsed.get("expressions"), list) else [],
                "jargons": parsed.get("jargons") if isinstance(parsed.get("jargons"), list) else [],
            }

        if rec.task_type == "image_caption":
            local_path = str(payload.get("local_path") or "").strip()
            if not local_path or not Path(local_path).is_file():
                raise FileNotFoundError(f"图片文件不存在: {local_path or '(empty)'}")
            asset = await self._image_pipeline.fetch_and_normalize(InboundImage(index=0, local_path=local_path))
            if asset is None:
                raise ValueError(f"图片解码或规范化失败: {local_path}")
            img_bytes = base64.b64decode(asset.base64_data)
            desc = (await client.describe_image(img_bytes, mime_type=asset.mime_type, task_name=model_task)).strip()
            if not desc:
                raise ValueError("VLM 返回空的图片描述")
            return {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "description": desc,
            }

        if rec.task_type == "emoji_tag":
            local_path = str(payload.get("local_path") or "").strip()
            if not local_path or not Path(local_path).is_file():
                raise FileNotFoundError(f"表情文件不存在: {local_path or '(empty)'}")
            # Normalize through ImagePipeline so animated GIF/WEBP are flattened to static JPEG
            asset = await self._image_pipeline.fetch_and_normalize(InboundImage(index=0, local_path=local_path))
            if asset is None:
                raise ValueError(f"表情图片解码或规范化失败: {local_path}")
            prompt = self._build_emoji_tag_prompt(self._config_manager.config.learning.emoji_content_filtration)
            data_uri = f"data:{asset.mime_type};base64,{asset.base64_data}"
            raw = await client.chat_completion(
                model_task,
                [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    }
                ],
                temperature=0.2,
                max_tokens=1024,
            )
            parsed = self._parse_json_object(raw)
            appropriate = parsed.get("appropriate", True)
            if isinstance(appropriate, str):
                appropriate = appropriate.strip().lower() not in ("false", "0", "no")
            desc = str(parsed.get("description") or "").strip()
            emo_tags = [str(t).strip() for t in (parsed.get("emotion_tags") or []) if str(t).strip()]
            cnt_tags = [str(t).strip() for t in (parsed.get("content_tags") or []) if str(t).strip()]
            if (appropriate or not self._config_manager.config.learning.emoji_content_filtration) and not (
                desc or emo_tags or cnt_tags
            ):
                raise ValueError("表情标注返回空 description 与空标签")
            return {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "description": desc,
                "emotion_tags": emo_tags,
                "content_tags": cnt_tags,
                "appropriate": bool(appropriate),
            }

        if rec.task_type == "text_learn":
            kind = str(payload.get("kind") or "expression").strip().lower()
            text = str(payload.get("text") or "").strip()
            if not text:
                raise ValueError("text_learn 任务缺少文本内容")
            candidates = await self._extract_text_chunk_via_api(kind, text, task_name=model_task, pool=pool)
            return {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "candidates": candidates,
            }

        if rec.task_type == "memory_extract":
            text = str(payload.get("text") or "").strip()
            source_name = str(payload.get("source_name") or "paste_import").strip()
            if not text:
                raise ValueError("memory_extract 任务缺少文本内容")
            sys_prompt = (
                "请从给定文本中提炼值得长期记忆的客观事实、设定或摘要，严禁编造未出现的信息。"
                "只返回一个合法 JSON 对象，不要输出 Markdown 代码块或多余文字：\n"
                '{"memories":[{"text":"记忆正文","kind":"note 或 summary","tags":["标签"]}],'
                '"person_facts":[{"person_id":"若文中明确给出用户ID则填写，否则省略","nickname":"昵称","fact":"事实","source_line":1}]}。原样摘录事实，source_line 为正文从 1 开始的行号，空行也计数。'
                "若无人物 ID，person_facts 返回 []。"
            )
            raw = await client.chat_completion(
                model_task,
                [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": f"来源：{source_name}\n\n{text}"},
                ],
                temperature=0.2,
                max_tokens=2048,
            )
            parsed = self._parse_json_object(raw)
            return {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "memories": parsed.get("memories") if isinstance(parsed.get("memories"), list) else [],
                "person_facts": parsed.get("person_facts") if isinstance(parsed.get("person_facts"), list) else [],
            }

        raise ValueError(f"不支持的后台 API 任务类型: {rec.task_type}")

    async def run_api_worker_once(
        self,
        *,
        limit: int = _API_WORKER_BATCH_LIMIT,
        image_caption_min_age_seconds: float = 0.0,
    ) -> Dict[str, int]:
        """Claim and execute up to `limit` pending learning tasks via configured OpenAI-compatible models."""
        stats = {"claimed": 0, "completed": 0, "failed": 0, "transient_errors": 0}
        cfg = self._config_manager.config.learning
        if not cfg.enabled or cfg.llm_executor not in ("api", "hybrid"):
            return stats
        allowed_types = self._configured_api_task_types()
        if not allowed_types:
            if cfg.llm_executor == "api" and not self._api_worker_unconfigured_warned:
                self._api_worker_unconfigured_warned = True
                logger.warning(
                    "learning.llm_executor=api 但未配置任何可用后台模型槽位（learner/memory/vlm/emoji），后台任务暂不消费"
                )
            return stats
        self._api_worker_unconfigured_warned = False

        lease = float(cfg.claim_lease_seconds)
        bounded = max(1, min(int(limit), 20))
        fallback_agy: Optional[Any] = None
        fallback_sem_held = False

        async def _ensure_fallback_agy(fb_model: str) -> Any:
            nonlocal fallback_agy, fallback_sem_held
            if fallback_agy is None:
                await self._quota_fallback._agy_semaphore.acquire()
                fallback_sem_held = True
                try:
                    await self._quota_fallback.discard_pooled_under_lock()
                    fallback_agy = await asyncio.to_thread(self._build_agy_fallback_session, fb_model)
                except Exception:
                    fallback_sem_held = False
                    self._quota_fallback._agy_semaphore.release()
                    raise
            return fallback_agy

        try:
            for _ in range(bounded):
                if self._stopping:
                    break
                cur_cfg = self._config_manager.config.learning
                if not cur_cfg.enabled or cur_cfg.llm_executor not in ("api", "hybrid"):
                    break
                claimed_rows = await asyncio.to_thread(
                    self._claim_tasks_sync,
                    _API_WORKER_GRANT_ID,
                    1,
                    allowed_types,
                    lease,
                    None,
                    0,
                    0,
                    image_caption_min_age_seconds,
                )
                if not claimed_rows:
                    break
                rec = claimed_rows[0]
                stats["claimed"] += 1
                owner_tag = rec.claimed_by or ""
                owner_parts = owner_tag.split("|")
                lease_token = owner_parts[1] if len(owner_parts) > 1 else ""
                claimed_at = rec.claimed_at
                model_task = self._resolve_api_task_model(rec.task_type)
                pool_mode = self.codex_pool.state.mode
                if pool_mode == "off" and model_task is None and not self._quota_fallback.is_enabled():
                    await asyncio.to_thread(
                        self._release_claimed_task_sync, rec.task_id, owner_tag, claimed_at, ""
                    )
                    break

                used_fallback = False
                executor_label = model_task or "agy"
                provider_key = (
                    self._quota_fallback.resolve_provider_key(model_task, self._llm)
                    if model_task is not None
                    else "__unconfigured__"
                )
                try:
                    payload = json.loads(rec.payload_json or "{}")
                    pooled = None
                    if pool_mode != "off":
                        executor_label = "codex-pool"
                        try:
                            async with asyncio.timeout(min(180.0, lease - 8.0)):
                                with self.codex_pool.job(rec.task_type):
                                    pooled = await self._execute_api_task(
                                        rec, payload, lease_token, model_task or "learner", pool=self.codex_pool,
                                    )
                        except PoolUnavailable:
                            if (pool_mode == "only" or self.codex_pool.state.mode != "prefer"
                                    or (not model_task and not self._quota_fallback.is_enabled())
                                    or claimed_at is None or time.time() - claimed_at >= lease / 2):
                                raise
                            executor_label = model_task or "agy"
                    fb_model = self._quota_fallback.fallback_model()
                    use_direct_fallback = bool(
                        self._quota_fallback.is_enabled()
                        and (model_task is None or self._quota_fallback.is_provider_in_cooldown(provider_key))
                    )
                    if pooled is not None:
                        result_item = pooled
                    elif use_direct_fallback:
                        used_fallback = True
                        executor_label = f"agy:{fb_model}"
                        agy = await _ensure_fallback_agy(fb_model)
                        result_item = await self._execute_task_via_agy_fallback(agy, rec, payload, lease_token)
                    else:
                        assert model_task is not None
                        try:
                            result_item = await self._execute_api_task(rec, payload, lease_token, model_task)
                            self._quota_fallback.record_primary_success(provider_key)
                        except Exception as primary_exc:
                            if self._quota_fallback.is_enabled() and is_quota_exhausted_error(primary_exc):
                                self._quota_fallback.arm_cooldown(provider_key, primary_exc)
                                used_fallback = True
                                executor_label = f"agy:{fb_model}"
                                try:
                                    agy = await _ensure_fallback_agy(fb_model)
                                    result_item = await self._execute_task_via_agy_fallback(
                                        agy, rec, payload, lease_token
                                    )
                                except AgyFallbackUnavailableError:
                                    # Roll back cooldown if agy binary/runtime itself is unavailable.
                                    self._quota_fallback.clear_provider_cooldown(provider_key)
                                    raise
                            else:
                                raise
                except asyncio.CancelledError:
                    await asyncio.to_thread(
                        self._release_claimed_task_sync, rec.task_id, owner_tag, claimed_at, ""
                    )
                    raise
                except Exception as exc:
                    if is_transient_llm_error(exc):
                        stats["transient_errors"] += 1
                        logger.warning(
                            "后台 API 任务暂不可达，已退回队列稍后重试 (task_id=%s, type=%s, executor=%s): %s",
                            rec.task_id,
                            rec.task_type,
                            executor_label,
                            exc,
                        )
                        await asyncio.to_thread(
                            self._release_claimed_task_sync,
                            rec.task_id,
                            owner_tag,
                            claimed_at,
                            f"transient: {exc}",
                        )
                        break
                    stats["failed"] += 1
                    logger.warning(
                        "后台 API 任务执行失败 (task_id=%s, type=%s, executor=%s): %s",
                        rec.task_id,
                        rec.task_type,
                        executor_label,
                        exc,
                    )
                    await asyncio.to_thread(
                        self._fail_claimed_task_sync,
                        rec.task_id,
                        owner_tag,
                        claimed_at,
                        str(exc),
                    )
                    continue

                submit_res = await self.submit_results(grant_id=_API_WORKER_GRANT_ID, results=[result_item])
                receipts = submit_res.get("receipts") or []
                if receipts and receipts[0].get("ok"):
                    stats["completed"] += 1
                    if used_fallback:
                        self._quota_fallback.record_fallback_completed(1)
                    logger.info(
                        "后台学习任务完成 (task_id=%s, type=%s, executor=%s)",
                        rec.task_id,
                        rec.task_type,
                        executor_label,
                    )
                else:
                    err_detail = str(receipts[0].get("error") or "") if receipts else "提交未返回回执"
                    if "COMPLETED" in err_detail:
                        logger.info(
                            "后台学习任务已由前台并发完成，跳过重复入库 (task_id=%s, type=%s, executor=%s)",
                            rec.task_id,
                            rec.task_type,
                            executor_label,
                        )
                    else:
                        stats["failed"] += 1
                        logger.warning(
                            "后台学习任务入库失败 (task_id=%s, type=%s, executor=%s): %s",
                            rec.task_id,
                            rec.task_type,
                            executor_label,
                            err_detail,
                        )
        finally:
            if fallback_agy is not None:
                try:
                    await fallback_agy.close(grace_seconds=1.5)
                except TypeError:
                    await fallback_agy.close()
                except Exception as exc:
                    logger.debug("关闭后台学习退化 agy 会话异常: %s", exc)
            if fallback_sem_held:
                self._quota_fallback._agy_semaphore.release()
        return stats

    async def _api_worker_loop(self) -> None:
        backoff = 0.0
        try:
            while not self._stopping:
                cfg = self._config_manager.config.learning
                try:
                    if not cfg.enabled or cfg.llm_executor not in ("api", "hybrid"):
                        await self.codex_pool.check_idle_account()
                        backoff = 0.0
                        await asyncio.sleep(_API_WORKER_IDLE_SLEEP_SECONDS)
                        continue
                    stats = await self.run_api_worker_once(
                        limit=_API_WORKER_BATCH_LIMIT,
                        image_caption_min_age_seconds=_API_WORKER_IMAGE_CAPTION_GRACE_SECONDS,
                    )
                    if not stats["claimed"]:
                        await self.codex_pool.check_idle_account()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("后台 API Worker 轮次异常: %s", exc)
                    backoff = (
                        _API_WORKER_BACKOFF_INITIAL_SECONDS
                        if backoff <= 0.0
                        else min(_API_WORKER_BACKOFF_MAX_SECONDS, backoff * 2.0)
                    )
                    await asyncio.sleep(backoff)
                    continue

                if stats["transient_errors"] > 0:
                    backoff = (
                        _API_WORKER_BACKOFF_INITIAL_SECONDS
                        if backoff <= 0.0
                        else min(_API_WORKER_BACKOFF_MAX_SECONDS, backoff * 2.0)
                    )
                    await asyncio.sleep(backoff)
                elif stats["claimed"] > 0:
                    backoff = 0.0
                    await asyncio.sleep(_API_WORKER_BUSY_SLEEP_SECONDS)
                else:
                    backoff = 0.0
                    await asyncio.sleep(_API_WORKER_IDLE_SLEEP_SECONDS)
        except asyncio.CancelledError:
            raise

    # ------------------------------------------------------------------
    # MCP Background Worker Interface: Claim & Submit
    # ------------------------------------------------------------------

    async def count_available_tasks(self) -> int:
        """Return count of pending or lease-expired background tasks without claiming them."""
        if not self._config_manager.config.learning.enabled:
            return 0
        lease = self._config_manager.config.learning.claim_lease_seconds
        return await asyncio.to_thread(self.count_available_tasks_sync, lease)

    def count_available_tasks_sync(self, lease_seconds: Optional[float] = None) -> int:
        """Synchronously count unclaimed or lease-expired background tasks."""
        lease = (
            self._config_manager.config.learning.claim_lease_seconds
            if lease_seconds is None
            else lease_seconds
        )
        lease_cutoff = time.time() - lease
        with self._db.session(auto_commit=False) as session:
            stmt = (
                select(func.count())
                .select_from(BackgroundTaskRecord)
                .where(
                    (BackgroundTaskRecord.status == "PENDING")
                    | (
                        (BackgroundTaskRecord.status == "CLAIMED")
                        & (BackgroundTaskRecord.claimed_at < lease_cutoff)  # type: ignore[operator]
                    )
                    | (
                        (BackgroundTaskRecord.status == "APPLYING")
                        & (BackgroundTaskRecord.updated_at < lease_cutoff)  # type: ignore[operator]
                    ),
                )
            )
            return int(session.exec(stmt).one() or 0)

    @staticmethod
    def _measure_mcp_json_bytes(obj: Any) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    @staticmethod
    def _strip_internal_wire_payload(task_type: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        if task_type == "chat_learn" and "line_meta" in payload:
            return {k: v for k, v in payload.items() if k != "line_meta"}
        return dict(payload)

    def _build_claim_submit_instructions(self, *, has_continuation: bool = False) -> str:
        cfg_learn = self._config_manager.config.learning
        extra_rules: List[str] = []
        if cfg_learn.expression_self_reflect:
            extra_rules.append(
                "- 【表达与黑话严格质检】expressions 仅限具有跨场景泛用性的简短口语短语/句式（<=15字或带 …… 槽位），严禁照抄当场完整原句、含具体人名/作品名句子、复读/接龙指令、句末加（）/喵等孤立口癖或比喻网评套话，无真正可复用风格时传 []；"
                "jargons 仅限脱离本群语境无法理解的 2~10 字圈内黑话/缩写，严禁提交单字、普通词汇或常规动漫游戏角色/百科名词，无真黑话时传 []。"
            )
        if cfg_learn.emoji_content_filtration:
            extra_rules.append(
                "- 【表情内容过滤已开启】emoji_tag 结果请附带 appropriate(bool)；若表情包含不适、广告或违规内容请设 appropriate=false，服务端将自动拒用。"
            )
        if has_continuation:
            extra_rules.append(
                "- 【长任务分页续读】若某任务包含 continuation.has_more=true，请先按原 task_id、lease_token 与 continuation.next_offset 调用 claim_background_tasks(continue_task_id=..., continue_lease_token=..., continue_offset=...) 续读全部片段，保留原始 [#行号] 后再一次性 submit_background_results。"
            )
        extra_text = ("\n" + "\n".join(extra_rules)) if extra_rules else ""
        return (
            "请处理完成后调用 submit_background_results(results=[...]) 提交（建议原样回传每项的 lease_token）：\n"
            "- chat_learn: {task_id, lease_token, summary, relations:[{subject,predicate,object,source_line}], person_facts:[{person_id,nickname,fact,source_line}], expressions:[{situation,style,source_line}], jargons:[{content,meaning,is_jargon,is_global,source_line}]}（source_line 必填对应 [#行号] 整数，严禁提取 [BOT] 自身发言或黑名单用户行）\n"
            f"  {RELATION_RULE}\n"
            "- image_caption: {task_id, lease_token, description}\n"
            "- emoji_tag: {task_id, lease_token, description, emotion_tags:[...], content_tags:[...], appropriate:true}\n"
            "- text_learn: {task_id, lease_token, candidates:[{title, description, evidence}]}（expression 时 title=语境 situation, description=说话风格 style；jargon 时 title=词条 content, description=含义 meaning）\n"
            "- memory_extract: {task_id, lease_token, memories:[{text, kind:'note'|'summary', tags:[...]}], person_facts:[{person_id, nickname, fact, source_line}]}（原文摘录，source_line 从任务 text 的第一行计为 1，包含空行）"
            f"{extra_text}"
        )

    def _slice_task_entry_to_budget(
        self,
        *,
        entry_shell: Dict[str, Any],
        wire_payload: Dict[str, Any],
        offset: int,
        max_total_bytes: int,
        image_count: int,
    ) -> Tuple[Dict[str, Any], bool]:
        """Fit a single task entry into max_total_bytes using exact character offsets (immune to config hot-reload)."""
        full_entry = {**entry_shell, "payload": wire_payload}
        if offset == 0:
            full_env = {
                "ok": True,
                "claimed_count": 1,
                "attached_image_count": image_count,
                "tasks": [full_entry],
                "submit_instructions": self._build_claim_submit_instructions(has_continuation=False),
            }
            if self._measure_mcp_json_bytes(full_env) <= max_total_bytes:
                return full_entry, False

        text_field = "transcript" if isinstance(wire_payload.get("transcript"), str) else (
            "text" if isinstance(wire_payload.get("text"), str) else ""
        )
        if not text_field:
            return full_entry, False

        raw_text = str(wire_payload.get(text_field) or "")
        total_chars = len(raw_text)
        total_lines = len(raw_text.splitlines())
        start = max(0, min(int(offset), total_chars))

        base_payload: Dict[str, Any] = {k: v for k, v in wire_payload.items() if k != text_field}
        cont_instructions = self._build_claim_submit_instructions(has_continuation=True)
        continues_prev = start > 0 and start < total_chars and raw_text[start - 1] != "\n"

        if start > 0:
            # Static lists already delivered on chunk 0; omit on continuation chunks to maximize throughput.
            for drop_k in ("participants", "expression_blacklist_users", "jargon_blacklist_users"):
                base_payload.pop(drop_k, None)

        def _candidate_envelope(chunk_text: str, next_off: int) -> Tuple[Dict[str, Any], Dict[str, Any]]:
            p_copy = dict(base_payload)
            p_copy[text_field] = chunk_text
            cont_meta: Dict[str, Any] = {
                "task_id": entry_shell["task_id"],
                "lease_token": entry_shell["lease_token"],
                "field": text_field,
                "offset": start,
                "next_offset": next_off,
                "total_lines": total_lines,
                "total_chars": total_chars,
                "has_more": next_off < total_chars,
            }
            if continues_prev:
                cont_meta["continues_previous_line"] = True
            ent = {**entry_shell, "payload": p_copy, "continuation": cont_meta}
            env = {
                "ok": True,
                "claimed_count": 1,
                "attached_image_count": image_count,
                "tasks": [ent],
                "submit_instructions": cont_instructions,
            }
            return ent, env

        # On chunk 0, ensure oversized static lists (participants / expression / jargon blacklists) never starve text room.
        if start == 0:
            _, empty_env = _candidate_envelope("", total_chars)
            if max_total_bytes - self._measure_mcp_json_bytes(empty_env) < 1200:
                for list_k in ("participants", "expression_blacklist_users", "jargon_blacklist_users"):
                    cur_list = base_payload.get(list_k)
                    if not isinstance(cur_list, list) or len(cur_list) <= 20:
                        continue
                    base_payload[list_k] = cur_list[:20]
                    base_payload[f"{list_k}_truncated"] = True
                    _, empty_env = _candidate_envelope("", total_chars)
                    if max_total_bytes - self._measure_mcp_json_bytes(empty_env) >= 1200:
                        break
            if max_total_bytes - self._measure_mcp_json_bytes(empty_env) < 512:
                for list_k in ("participants", "expression_blacklist_users", "jargon_blacklist_users"):
                    if isinstance(base_payload.get(list_k), list) and base_payload[list_k]:
                        base_payload[list_k] = []
                        base_payload[f"{list_k}_truncated"] = True
                        _, empty_env = _candidate_envelope("", total_chars)
                        if max_total_bytes - self._measure_mcp_json_bytes(empty_env) >= 512:
                            break

        if start >= total_chars:
            ent, _ = _candidate_envelope("", total_chars)
            return ent, True

        remaining = total_chars - start
        lo, hi = 1, remaining
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            _, env_mid = _candidate_envelope(raw_text[start : start + mid], start + mid)
            if self._measure_mcp_json_bytes(env_mid) <= max_total_bytes:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1

        end = start + best
        if end < total_chars:
            # Prefer clean newline boundary when at least one complete line fits inside raw_text[start:end].
            nl_pos = raw_text.rfind("\n", start, end)
            if nl_pos > start:
                chunk_text = raw_text[start:nl_pos]
                next_off = nl_pos + 1
            elif raw_text[end] == "\n":
                chunk_text = raw_text[start:end]
                next_off = end + 1
            else:
                chunk_text = raw_text[start:end]
                next_off = end
        else:
            chunk_text = raw_text[start:end]
            next_off = end

        ent, _ = _candidate_envelope(chunk_text, next_off)
        return ent, True

    def _get_claimed_task_for_continue_sync(
        self,
        task_id: str,
        grant_id: str,
        lease_token: str,
        lease_seconds: float,
        session_filter: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[Optional[BackgroundTaskRecord], Optional[str]]:
        now = time.time()
        lease_cutoff = now - lease_seconds
        with self._db.session() as session:
            rec = session.exec(select(BackgroundTaskRecord).where(BackgroundTaskRecord.task_id == task_id)).first()
            if rec is None:
                return None, "task_id 不存在"
            if rec.status != "CLAIMED":
                return None, f"任务状态为 {rec.status!r}（仅允许续读处于 CLAIMED 状态的任务）"
            owner_parts = (rec.claimed_by or "").split("|")
            stored_grant = owner_parts[0] if owner_parts else ""
            stored_tok = owner_parts[1] if len(owner_parts) > 1 else ""
            if stored_grant != grant_id:
                return None, "任务领取租约不属于当前授权"
            if not lease_token or not stored_tok or lease_token != stored_tok:
                return None, "lease_token 与当前任务租约不匹配，拒绝跨租约续读"
            if rec.claimed_at < lease_cutoff:
                return None, "任务领取租约已超时失效，请重新领取"
            if session_filter is not None and not session_filter(rec.session_id):
                return None, "目标会话不在当前授权允许范围内"
            rec.claimed_at = now
            rec.updated_at = now
            session.add(rec)
            session.commit()
            session.refresh(rec)
            return rec, None

    async def claim_tasks(
        self,
        *,
        grant_id: str,
        limit: int = 5,
        task_types: Optional[List[str]] = None,
        session_filter: Optional[Callable[[str], bool]] = None,
        continue_task_id: str = "",
        continue_lease_token: str = "",
        continue_offset: int = 0,
        max_response_bytes: int = 9800,
    ) -> Tuple[Dict[str, Any], List[types.ImageContent]]:
        """Claim pending (or lease-expired) background tasks or continue reading a chunked claimed task within 10 KB."""
        lease = self._config_manager.config.learning.claim_lease_seconds
        cont_tid = continue_task_id.strip()
        if cont_tid:
            rec, err_msg = await asyncio.to_thread(
                self._get_claimed_task_for_continue_sync,
                cont_tid,
                grant_id,
                continue_lease_token.strip(),
                lease,
                session_filter,
            )
            if err_msg is not None or rec is None:
                return {
                    "ok": False,
                    "error_type": "lease_invalid",
                    "error": err_msg or "无法续读指定任务",
                }, []
            raw_payload = json.loads(rec.payload_json or "{}")
            wire_payload = self._strip_internal_wire_payload(rec.task_type, raw_payload)
            owner_parts = (rec.claimed_by or "").split("|")
            lease_token = owner_parts[1] if len(owner_parts) > 1 else ""
            entry_shell: Dict[str, Any] = {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "task_type": rec.task_type,
                "session_id": rec.session_id,
            }
            sliced_entry, used_cont = self._slice_task_entry_to_budget(
                entry_shell=entry_shell,
                wire_payload=wire_payload,
                offset=max(0, int(continue_offset)),
                max_total_bytes=max_response_bytes,
                image_count=0,
            )
            result_payload = {
                "ok": True,
                "claimed_count": 1,
                "attached_image_count": 0,
                "tasks": [sliced_entry],
                "submit_instructions": self._build_claim_submit_instructions(has_continuation=used_cont),
            }
            return result_payload, []

        bounded = max(1, min(int(limit), 10))
        valid_types = {"chat_learn", "image_caption", "emoji_tag", "text_learn", "memory_extract"}
        allowed_types = [t for t in (task_types or list(valid_types)) if t in valid_types]
        empty_env = {
            "ok": True,
            "claimed_count": 10,
            "attached_image_count": 10,
            "tasks": [],
            "submit_instructions": self._build_claim_submit_instructions(has_continuation=False),
        }
        envelope_overhead = self._measure_mcp_json_bytes(empty_env)
        claimed_rows = await asyncio.to_thread(
            self._claim_tasks_sync,
            grant_id,
            bounded,
            allowed_types,
            lease,
            session_filter,
            max_response_bytes,
            envelope_overhead,
        )

        tasks_out: List[Dict[str, Any]] = []
        image_contents: List[types.ImageContent] = []
        used_continuation = False
        for rec in claimed_rows:
            raw_payload = json.loads(rec.payload_json or "{}")
            wire_payload = self._strip_internal_wire_payload(rec.task_type, raw_payload)
            owner_parts = (rec.claimed_by or "").split("|")
            lease_token = owner_parts[1] if len(owner_parts) > 1 else ""
            entry: Dict[str, Any] = {
                "task_id": rec.task_id,
                "lease_token": lease_token,
                "task_type": rec.task_type,
                "session_id": rec.session_id,
                "payload": wire_payload,
            }
            if rec.task_type in ("image_caption", "emoji_tag"):
                local_path = str(wire_payload.get("local_path") or "")
                if local_path and Path(local_path).is_file():
                    asset = await self._image_pipeline.fetch_and_normalize(
                        InboundImage(index=0, local_path=local_path)
                    )
                    if asset is not None:
                        entry["image_index"] = len(image_contents)
                        image_contents.append(
                            types.ImageContent(type="image", data=asset.base64_data, mimeType=asset.mime_type)
                        )
            tasks_out.append(entry)

        if len(tasks_out) == 1:
            single_shell = {k: v for k, v in tasks_out[0].items() if k != "payload"}
            single_wire = tasks_out[0]["payload"]
            sliced, used_continuation = self._slice_task_entry_to_budget(
                entry_shell=single_shell,
                wire_payload=single_wire,
                offset=0,
                max_total_bytes=max_response_bytes,
                image_count=len(image_contents),
            )
            tasks_out = [sliced]

        result_payload = {
            "ok": True,
            "claimed_count": len(tasks_out),
            "attached_image_count": len(image_contents),
            "tasks": tasks_out,
            "submit_instructions": self._build_claim_submit_instructions(has_continuation=used_continuation),
        }
        return result_payload, image_contents

    def _claim_tasks_sync(
        self,
        grant_id: str,
        limit: int,
        allowed_types: List[str],
        lease_seconds: float,
        session_filter: Optional[Callable[[str], bool]] = None,
        max_payload_bytes: int = 9800,
        envelope_overhead_bytes: int = 1350,
        image_caption_min_age_seconds: float = 0.0,
    ) -> List[BackgroundTaskRecord]:
        now = time.time()
        lease_cutoff = now - lease_seconds
        img_cap_cutoff = now - max(0.0, float(image_caption_min_age_seconds))
        claimed: List[BackgroundTaskRecord] = []
        used_bytes = envelope_overhead_bytes
        eligible_cond = (
            (BackgroundTaskRecord.status == "PENDING")
            | (
                (BackgroundTaskRecord.status == "CLAIMED")
                & (BackgroundTaskRecord.claimed_at < lease_cutoff)  # type: ignore[operator]
            )
            | (
                (BackgroundTaskRecord.status == "APPLYING")
                & (BackgroundTaskRecord.updated_at < lease_cutoff)  # type: ignore[operator]
            )
        )
        with self._db.session() as session:
            stmt = (
                select(BackgroundTaskRecord)
                .where(
                    BackgroundTaskRecord.task_type.in_(allowed_types),  # type: ignore[union-attr]
                    eligible_cond,
                )
                .order_by(BackgroundTaskRecord.created_at.asc())  # type: ignore[union-attr]
            )
            rows = list(session.exec(stmt).all())
            for rec in rows:
                if session_filter is not None and not session_filter(rec.session_id):
                    continue
                if (
                    image_caption_min_age_seconds > 0.0
                    and rec.task_type == "image_caption"
                    and rec.created_at > img_cap_cutoff
                ):
                    continue
                raw_payload = json.loads(rec.payload_json or "{}")
                wire_payload = self._strip_internal_wire_payload(rec.task_type, raw_payload)
                est_entry = {
                    "task_id": rec.task_id,
                    "lease_token": "clm_000000000000",
                    "task_type": rec.task_type,
                    "session_id": rec.session_id,
                    "payload": wire_payload,
                }
                if rec.task_type in ("image_caption", "emoji_tag"):
                    est_entry["image_index"] = 0
                row_bytes = self._measure_mcp_json_bytes(est_entry) + 4
                if claimed and max_payload_bytes > 0 and (used_bytes + row_bytes) > max_payload_bytes:
                    break
                was_previously_claimed = bool(rec.claimed_by)
                lease_token = f"clm_{uuid4().hex[:12]}"
                owner_tag = f"{grant_id}|{lease_token}|r" if was_previously_claimed else f"{grant_id}|{lease_token}"
                upd = (
                    update(BackgroundTaskRecord)
                    .where(
                        BackgroundTaskRecord.task_id == rec.task_id,
                        eligible_cond,
                    )
                    .values(
                        status="CLAIMED",
                        claimed_by=owner_tag,
                        claimed_at=now,
                        updated_at=now,
                    )
                )
                res = session.exec(upd)
                if int(res.rowcount or 0) != 1:
                    continue
                session.refresh(rec)
                claimed.append(rec)
                used_bytes += row_bytes
                # If this single task itself fills/exceeds the budget, deliver it alone (chunked if needed).
                if max_payload_bytes > 0 and used_bytes >= max_payload_bytes:
                    break
                if len(claimed) >= limit:
                    break
        return claimed

    def _begin_applying_task_sync(
        self,
        task_id: str,
        grant_id: str,
        lease_token: str,
        lease_seconds: float,
        session_filter: Optional[Callable[[str], bool]] = None,
    ) -> Tuple[Optional[BackgroundTaskRecord], Optional[Dict[str, Any]]]:
        now = time.time()
        lease_cutoff = now - lease_seconds
        with self._db.session() as session:
            rec = session.exec(select(BackgroundTaskRecord).where(BackgroundTaskRecord.task_id == task_id)).first()
            if rec is None:
                return None, {"task_id": task_id, "ok": False, "error": "task_id 不存在"}
            if rec.status != "CLAIMED":
                return None, {
                    "task_id": task_id,
                    "ok": False,
                    "error_type": "lease_invalid",
                    "error": f"任务状态为 {rec.status!r}（仅允许提交处于 CLAIMED 状态的任务）",
                }
            stored_owner = rec.claimed_by or ""
            owner_parts = stored_owner.split("|")
            stored_grant = owner_parts[0] if owner_parts else ""
            stored_tok = owner_parts[1] if len(owner_parts) > 1 else ""
            is_reclaimed = len(owner_parts) > 2 and owner_parts[2] == "r"
            if stored_grant != grant_id:
                return None, {
                    "task_id": task_id,
                    "ok": False,
                    "error_type": "lease_invalid",
                    "error": "任务领取租约不属于当前授权",
                }
            if lease_token:
                if stored_tok and lease_token != stored_tok:
                    return None, {
                        "task_id": task_id,
                        "ok": False,
                        "error_type": "lease_expired",
                        "error": "旧领取凭据已失效（任务已被重新领取），拒绝写入迟到结果",
                    }
            elif is_reclaimed:
                return None, {
                    "task_id": task_id,
                    "ok": False,
                    "error_type": "lease_invalid",
                    "error": "重领过的任务提交时必须携带当次领取返回的 lease_token",
                }
            if rec.claimed_at is None or rec.claimed_at < lease_cutoff:
                return None, {
                    "task_id": task_id,
                    "ok": False,
                    "error_type": "lease_expired",
                    "error": "任务领取租约已过期，请重新调用 claim_background_tasks",
                }
            if session_filter is not None and not session_filter(rec.session_id):
                return None, {
                    "task_id": task_id,
                    "ok": False,
                    "error_type": "permission_denied",
                    "error": "任务所属会话不在当前授权允许范围内",
                }
            upd = (
                update(BackgroundTaskRecord)
                .where(
                    BackgroundTaskRecord.task_id == task_id,
                    BackgroundTaskRecord.status == "CLAIMED",
                    BackgroundTaskRecord.claimed_by == stored_owner,
                    BackgroundTaskRecord.claimed_at == rec.claimed_at,
                    BackgroundTaskRecord.claimed_at >= lease_cutoff,  # type: ignore[operator]
                )
                .values(status="APPLYING", updated_at=now)
            )
            res = session.exec(upd)
            if int(res.rowcount or 0) != 1:
                return None, {
                    "task_id": task_id,
                    "ok": False,
                    "error_type": "lease_invalid",
                    "error": "任务已被其他并发提交抢占或租约状态已变更",
                }
            session.refresh(rec)
            return rec, None

    async def submit_results(
        self,
        *,
        grant_id: str,
        results: List[Dict[str, Any]],
        session_filter: Optional[Callable[[str], bool]] = None,
    ) -> Dict[str, Any]:
        """Apply Antigravity Worker outputs into A_Memorix, emojis FAISS index, expressions, and jargons."""
        lease_seconds = float(self._config_manager.config.learning.claim_lease_seconds)
        allow_global = session_filter is None
        receipts: List[Dict[str, Any]] = []
        for item in results:
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("task_id") or "").strip()
            if not task_id:
                receipts.append({"ok": False, "error": "缺少 task_id"})
                continue
            lease_token = str(item.get("lease_token") or "").strip()
            rec, claim_err = await asyncio.to_thread(
                self._begin_applying_task_sync, task_id, grant_id, lease_token, lease_seconds, session_filter
            )
            if claim_err is not None or rec is None:
                receipts.append(claim_err or {"task_id": task_id, "ok": False, "error": "任务状态异常"})
                continue
            expected_owner = rec.claimed_by
            expected_claimed_at = rec.claimed_at or 0.0
            lease_deadline = expected_claimed_at + lease_seconds
            payload = json.loads(rec.payload_json or "{}")
            try:
                outcome = await self._apply_single_result(
                    rec,
                    payload,
                    item,
                    allow_global=allow_global,
                    lease_deadline=lease_deadline,
                    expected_owner=expected_owner,
                    expected_claimed_at=expected_claimed_at,
                )
                committed = await asyncio.to_thread(
                    self._finish_claimed_task_sync,
                    task_id,
                    expected_owner,
                    expected_claimed_at,
                    "COMPLETED",
                    json.dumps(outcome, ensure_ascii=False),
                    "",
                    stage_fact_retries=rec.task_type == "chat_learn" and bool(outcome.get("person_fact_review")),
                )
                if not committed:
                    receipts.append(
                        {
                            "task_id": task_id,
                            "task_type": rec.task_type,
                            "ok": False,
                            "error_type": "lease_invalid",
                            "error": "提交期间任务租约已失效或被其他 Worker 接管",
                        }
                    )
                    continue
                # 审核原材料只留在本地任务，与 payload_json 一起查阅，不随 Agent 回执发出。
                outcome.pop("person_fact_review", None)
                receipts.append({"task_id": task_id, "task_type": rec.task_type, "ok": True, **outcome})
            except Exception as exc:
                logger.warning("提交后台学习结果失败 (%s): %s", task_id, exc)
                await asyncio.to_thread(
                    self._finish_claimed_task_sync, task_id, expected_owner, expected_claimed_at, "FAILED", "{}", str(exc)
                )
                receipts.append({"task_id": task_id, "task_type": rec.task_type, "ok": False, "error": str(exc)})
        return {"ok": True, "processed": len(receipts), "receipts": receipts}

    def _is_applying_lease_current_sync(
        self,
        task_id: str,
        expected_owner: str,
        expected_claimed_at: float,
        lease_deadline: float,
    ) -> bool:
        if time.time() > lease_deadline:
            return False
        with self._db.session(auto_commit=False) as session:
            cur = session.exec(select(BackgroundTaskRecord).where(BackgroundTaskRecord.task_id == task_id)).first()
            if cur is None:
                return False
            return (
                cur.status == "APPLYING"
                and cur.claimed_by == expected_owner
                and (cur.claimed_at or 0.0) == expected_claimed_at
            )

    async def _apply_single_result(
        self,
        rec: BackgroundTaskRecord,
        payload: Dict[str, Any],
        item: Dict[str, Any],
        *,
        allow_global: bool = True,
        lease_deadline: float = float("inf"),
        expected_owner: str = "",
        expected_claimed_at: float = 0.0,
    ) -> Dict[str, Any]:
        review: list[dict[str, Any]] = []

        def _review(pid: str, text: str, line: Any, *, source_db_id: int = 0) -> None:
            if len(review) < 32:
                entry: dict[str, Any] = {"person_id": pid[:120], "fact": text[:512],
                                         "source_line": line if type(line) is int else None}
                if source_db_id > 0 and len(pid) <= 120 and len(text) <= 512:
                    entry["source_db_id"] = source_db_id
                review.append(entry)

        async def _ensure_lease_active() -> None:
            if time.time() > lease_deadline:
                raise TimeoutError("后台任务执行超过租约有效期，中止后续写入")
            if expected_owner:
                still_owned = await asyncio.to_thread(
                    self._is_applying_lease_current_sync,
                    rec.task_id,
                    expected_owner,
                    expected_claimed_at,
                    lease_deadline,
                )
                if not still_owned:
                    raise TimeoutError("后台任务租约已被重新领取或状态已变更，中止后续写入")

        await _ensure_lease_active()
        if rec.task_type == "chat_learn":
            session_id = str(payload.get("session_id") or rec.session_id)
            window_domain = str(payload.get("domain") or "real_chat").strip() or "real_chat"
            summary = str(item.get("summary") or "").strip()
            summary_stored = False
            if summary:
                await _ensure_lease_active()
                participants = [
                    str(p.get("nickname") or p.get("person_id") or "")
                    for p in (payload.get("participants") or [])
                    if isinstance(p, dict)
                ]
                summary_person_ids: List[str] = []
                for p in payload.get("participants") or []:
                    if isinstance(p, dict) and p.get("person_id"):
                        raw_pid = str(p["person_id"]).strip()
                        norm_pid = raw_pid if ":" in raw_pid else f"qq:{raw_pid}"
                        if norm_pid not in summary_person_ids:
                            summary_person_ids.append(norm_pid)
                res = await self._memory.ingest_summary(
                    text=summary,
                    session_id=session_id,
                    external_id=rec.dedup_key,
                    person_ids=summary_person_ids,
                    participants=[p for p in participants if p],
                    time_start=payload.get("time_start"),
                    time_end=payload.get("time_end"),
                    tags=["agent_summary"],
                    domain=window_domain,
                    relations=item.get("relations") if isinstance(item.get("relations"), list) else [],
                    line_ids={
                        row["line_id"]: row["message_db_id"]
                        for row in payload.get("line_meta") or []
                        if isinstance(row, dict) and row.get("line_id") and row.get("message_db_id")
                    },
                )
                summary_stored = bool(res.get("ok"))

            cfg_learn = self._config_manager.config.learning
            expr_bl = self._normalize_blacklist_set(cfg_learn.expression_blacklist_users)
            jargon_bl = self._normalize_blacklist_set(cfg_learn.jargon_blacklist_users)
            window_pids: set[str] = set()
            for p in payload.get("participants") or []:
                if isinstance(p, dict) and p.get("person_id"):
                    raw_pid = str(p["person_id"]).strip()
                    window_pids.add(raw_pid)
                    window_pids.add(raw_pid.removeprefix("qq:"))

            facts_stored = 0
            allow_fact_writeback = (
                self._config_manager.config.memory.person_fact_writeback_enabled
                and bool(payload.get("person_fact_writeback_enabled", True))
                and window_domain == "real_chat"
            )
            if allow_fact_writeback:
                for fact_obj in item.get("person_facts") or []:
                    if not isinstance(fact_obj, dict):
                        continue
                    pid = str(fact_obj.get("person_id") or "").strip()
                    fact_text = str(fact_obj.get("fact") or "").strip()
                    nick = str(fact_obj.get("nickname") or "").strip()
                    if not pid or not fact_text:
                        continue
                    norm_pid = pid if ":" in pid else f"qq:{pid}"
                    if norm_pid in expr_bl or pid in expr_bl:
                        continue
                    if norm_pid not in window_pids and pid not in window_pids:
                        continue
                    await _ensure_lease_active()
                    line = fact_obj.get("source_line")
                    if line is not None and (type(line) is not int or line <= 0):
                        _review(norm_pid, fact_text, line)
                        continue
                    sources = [
                        row for row in payload.get("line_meta") or []
                        if isinstance(row, dict) and type(row.get("message_db_id")) is int
                        and (line is None or line == row.get("line_id"))
                    ]
                    source_rows = [row["message_db_id"] for row in sources]
                    f_res = await self._memory.save_person_fact(
                        source_rows=source_rows,
                        person_id=norm_pid,
                        nickname=nick,
                        fact=fact_text,
                        session_id=session_id,
                    )
                    if f_res.get("ok"):
                        facts_stored += 1
                    elif not f_res.get("filtered"):
                        # 只接受宿主冻结的唯一来源。模型自报的数据库 ID 不进入复核队列。
                        retryable = (
                            f_res.get("error") == "attribution_unverified" and session_id == rec.session_id
                            and len(sources) == 1 and not sources[0].get("is_self")
                            and sources[0].get("domain") == "real_chat"
                            and f"qq:{sources[0].get('sender_id')}" == norm_pid
                        )
                        _review(norm_pid, fact_text, line, source_db_id=source_rows[0] if retryable else 0)

            line_by_id: Dict[int, Dict[str, Any]] = {}
            for meta in payload.get("line_meta") or []:
                if isinstance(meta, dict) and str(meta.get("line_id") or "").isdigit():
                    line_by_id[int(meta["line_id"])] = meta
            window_has_self = any(bool(m.get("is_self")) for m in line_by_id.values())
            window_has_rp_lines = any(
                str(m.get("domain") or "real_chat").strip() != "real_chat" for m in line_by_id.values()
            )
            window_has_expr_bl = any(
                (not bool(m.get("is_self")))
                and (str(m.get("sender_id") or "") in expr_bl or f"qq:{m.get('sender_id')}" in expr_bl)
                for m in line_by_id.values()
            )
            window_has_jargon_bl = any(
                (not bool(m.get("is_self")))
                and (str(m.get("sender_id") or "") in jargon_bl or f"qq:{m.get('sender_id')}" in jargon_bl)
                for m in line_by_id.values()
            )

            def _is_source_allowed(entry: Dict[str, Any], bl_set: set[str], window_has_bl: bool) -> bool:
                if not line_by_id:
                    return False
                src_uid = str(entry.get("source_user_id") or entry.get("sender_id") or "").strip()
                if src_uid and (src_uid in bl_set or f"qq:{src_uid}" in bl_set):
                    return False
                raw_line = entry.get("source_line") if entry.get("source_line") is not None else entry.get("source_id")
                if raw_line is not None and str(raw_line).strip() != "":
                    token = str(raw_line).strip().strip("[]# ")
                    if not token.isdigit():
                        return False
                    meta_row = line_by_id.get(int(token))
                    if meta_row is None or bool(meta_row.get("is_self")):
                        return False
                    if str(meta_row.get("domain") or "real_chat").strip() != "real_chat":
                        return False
                    real_uid = str(meta_row.get("sender_id") or "").strip()
                    if not real_uid or real_uid in bl_set or f"qq:{real_uid}" in bl_set:
                        return False
                    return True
                if window_has_bl or window_has_self or window_has_rp_lines:
                    return False
                return True

            line_text_by_id: Dict[int, str] = {}
            for t_line in str(payload.get("transcript") or "").splitlines():
                m_line = re.match(r"^\[#(\d+)\]\s*\[[^\]]*\]:\s*(.*)$", t_line.strip())
                if m_line:
                    line_text_by_id[int(m_line.group(1))] = m_line.group(2).strip()

            await _ensure_lease_active()
            raw_exprs = (item.get("expressions") or []) if payload.get("allow_expressions", True) else []
            filtered_exprs: List[Dict[str, Any]] = []
            for e in raw_exprs:
                if not isinstance(e, dict) or not _is_source_allowed(e, expr_bl, window_has_expr_bl):
                    continue
                raw_ln = e.get("source_line") if e.get("source_line") is not None else e.get("source_id")
                ln_tok = str(raw_ln or "").strip().strip("[]# ")
                src_txt = line_text_by_id.get(int(ln_tok), "") if ln_tok.isdigit() else ""
                filtered_exprs.append({**e, "_source_text": src_txt})
            expr_count = await asyncio.to_thread(
                self._upsert_expressions_sync,
                session_id,
                filtered_exprs,
            )
            if expr_count > 0:
                self._schedule_expression_preembed(limit=64)
            await _ensure_lease_active()
            raw_jargons = (item.get("jargons") or []) if payload.get("allow_jargons", True) else []
            filtered_jargons: List[Dict[str, Any]] = []
            for j in raw_jargons:
                if not isinstance(j, dict) or not _is_source_allowed(j, jargon_bl, window_has_jargon_bl):
                    continue
                raw_ln = j.get("source_line") if j.get("source_line") is not None else j.get("source_id")
                ln_tok = str(raw_ln or "").strip().strip("[]# ")
                src_txt = line_text_by_id.get(int(ln_tok), "") if ln_tok.isdigit() else ""
                filtered_jargons.append({**j, "_source_text": src_txt})
            jargon_count = await asyncio.to_thread(
                self._upsert_jargons_sync,
                session_id,
                filtered_jargons,
                allow_global,
            )
            return {
                "summary_stored": summary_stored,
                **({"person_fact_review": review} if review else {}),
                "person_facts_stored": facts_stored,
                "expressions_upserted": expr_count,
                "jargons_upserted": jargon_count,
            }

        if rec.task_type == "image_caption":
            desc = str(item.get("description") or "").strip()
            if not desc:
                raise ValueError("image_caption 缺少 description")
            await _ensure_lease_active()
            res = await self._memory.commit_image_caption(
                image_sha256=str(payload.get("image_sha256") or ""),
                description=desc,
                session_id=str(payload.get("session_id") or rec.session_id),
                sender_name=str(payload.get("sender_name") or ""),
                platform_msg_id=str(payload.get("platform_msg_id") or ""),
                external_ref=str(payload.get("external_ref") or ""),
            )
            if res.get("filtered"):
                return {"captioned": False, "skipped_filtered": True, "description": desc}
            if not res.get("ok"):
                raise RuntimeError(str(res.get("error") or "图片描述入库失败"))
            final_desc = str(res.get("canonical_description") or desc)
            return {
                "captioned": True,
                "already_committed": bool(res.get("already_committed")),
                "description": final_desc,
            }

        if rec.task_type == "emoji_tag":
            emoji_hash = str(payload.get("emoji_hash") or "").strip()
            await _ensure_lease_active()
            if self._config_manager.config.learning.emoji_content_filtration and item.get("appropriate") is False:
                ban_res = await self._emoji.ban_emoji(emoji_hash)
                return {"ok": True, "emoji_hash": emoji_hash, "filtered_out": True, "banned": bool(ban_res.get("ok"))}
            desc = str(item.get("description") or "").strip()
            emo_tags = [str(t) for t in (item.get("emotion_tags") or [])]
            cnt_tags = [str(t) for t in (item.get("content_tags") or [])]
            res = await self._emoji.register_emoji(
                emoji_hash=emoji_hash,
                description=desc,
                emotion_tags=emo_tags,
                content_tags=cnt_tags,
            )
            if not res.get("ok"):
                raise ValueError(str(res.get("error") or "表情注册失败"))
            return res

        if rec.task_type == "text_learn":
            job_id = str(payload.get("job_id") or "").strip()
            raw_candidates = item.get("candidates") or []
            if not job_id:
                raise ValueError("text_learn 任务缺少 job_id")
            await _ensure_lease_active()
            return await asyncio.to_thread(self._append_text_learning_candidates_sync, job_id, raw_candidates)

        if rec.task_type == "memory_extract":
            session_id = str(payload.get("session_id") or rec.session_id or "global:import")
            source_name = str(payload.get("source_name") or "paste_import")
            stored = 0
            for mem_item in item.get("memories") or []:
                if isinstance(mem_item, str):
                    m_text = mem_item.strip()
                    m_kind = "note"
                    m_tags: List[str] = ["memory_extract", source_name]
                elif isinstance(mem_item, dict):
                    m_text = str(mem_item.get("text") or mem_item.get("content") or "").strip()
                    m_kind = str(mem_item.get("kind") or "note").strip().lower()
                    m_tags = [str(t) for t in (mem_item.get("tags") or []) if str(t).strip()] or ["memory_extract", source_name]
                else:
                    continue
                if not m_text:
                    continue
                await _ensure_lease_active()
                if m_kind == "summary":
                    res = await self._memory.ingest_summary(
                        text=m_text,
                        session_id=session_id,
                        tags=m_tags,
                    )
                else:
                    res = await self._memory.ingest_text(
                        text=m_text,
                        session_id=session_id,
                        source_type="document_extract",
                        tags=m_tags,
                        metadata={"source_name": source_name},
                    )
                if res.get("ok"):
                    stored += 1
            facts_stored = 0
            if self._config_manager.config.memory.person_fact_writeback_enabled:
                expr_bl = self._normalize_blacklist_set(self._config_manager.config.learning.expression_blacklist_users)
                for fact_obj in item.get("person_facts") or []:
                    if not isinstance(fact_obj, dict):
                        continue
                    pid = str(fact_obj.get("person_id") or "").strip()
                    fact_text = str(fact_obj.get("fact") or "").strip()
                    nick = str(fact_obj.get("nickname") or "").strip()
                    if pid and fact_text and pid not in expr_bl and f"qq:{pid}" not in expr_bl:
                        await _ensure_lease_active()
                        f_res = await self._memory.save_person_fact(
                            document_task_id=rec.task_id,
                            document_text=str(payload.get("text") or ""),
                            source_line=fact_obj.get("source_line"),
                            person_id=pid,
                            nickname=nick,
                            fact=fact_text,
                            session_id=session_id,
                        )
                        if f_res.get("ok"):
                            facts_stored += 1
                        elif not f_res.get("filtered"):
                            _review(pid, fact_text, fact_obj.get("source_line"))
            return {"memories_stored": stored, "person_facts_stored": facts_stored,
                    **({"person_fact_review": review} if review else {})}

        raise ValueError(f"不支持的任务类型: {rec.task_type}")

    async def enqueue_memory_extract_text(
        self,
        *,
        text: str,
        session_id: str = "",
        source_name: str = "paste_import",
        max_chunk_chars: int = 3200,
    ) -> Dict[str, Any]:
        """Split pasted/document text and enqueue memory_extract tasks for Antigravity background worker."""
        chunks = split_learning_text(text, max_len=max(400, min(max_chunk_chars, 6000)))
        if not chunks:
            raise ValueError("导入文本不能为空")
        batch_key = uuid4().hex[:10]
        target_sid = session_id.strip() or "global:import"
        created = 0
        for idx, chunk in enumerate(chunks):
            ok = await asyncio.to_thread(
                self._enqueue_task_sync,
                task_type="memory_extract",
                session_id=target_sid,
                dedup_key=f"memory_extract:{batch_key}:{idx}",
                payload={
                    "batch_key": batch_key,
                    "chunk_index": idx,
                    "total_chunks": len(chunks),
                    "session_id": target_sid,
                    "source_name": source_name,
                    "text": chunk,
                },
            )
            if ok:
                created += 1
        return {
            "ok": True,
            "mode": "queue",
            "batch_key": batch_key,
            "total_chunks": len(chunks),
            "enqueued_tasks": created,
        }

    def _get_task_sync(self, task_id: str) -> Optional[BackgroundTaskRecord]:
        with self._db.session(auto_commit=False) as session:
            return session.exec(select(BackgroundTaskRecord).where(BackgroundTaskRecord.task_id == task_id)).first()

    def _finish_task_sync(self, task_id: str, status: str, result_json: str, error_message: str) -> None:
        with self._db.session() as session:
            rec = session.exec(select(BackgroundTaskRecord).where(BackgroundTaskRecord.task_id == task_id)).first()
            if rec is not None:
                rec.status = status
                rec.result_json = result_json
                rec.error_message = error_message
                rec.updated_at = time.time()
                session.add(rec)

    def _finish_claimed_task_sync(
        self,
        task_id: str,
        expected_owner: str,
        expected_claimed_at: Optional[float],
        status: str,
        result_json: str,
        error_message: str,
        *,
        stage_fact_retries: bool = False,
    ) -> bool:
        now = time.time()
        with self._db.session() as session:
            upd = (
                update(BackgroundTaskRecord)
                .where(
                    BackgroundTaskRecord.task_id == task_id,
                    BackgroundTaskRecord.status == "APPLYING",
                    BackgroundTaskRecord.claimed_by == expected_owner,
                    BackgroundTaskRecord.claimed_at == expected_claimed_at,
                )
                .values(
                    status=status,
                    result_json=result_json,
                    error_message=error_message,
                    updated_at=now,
                )
            )
            res = session.exec(upd)
            if res.rowcount != 1:
                return False
            if status == "COMPLETED" and stage_fact_retries:
                person_retries.stage_candidates(session, task_id, now)
            return True

    @staticmethod
    def _normalize_blacklist_set(raw_users: List[str]) -> set[str]:
        out: set[str] = set()
        for entry in raw_users or []:
            cleaned = str(entry or "").strip()
            if not cleaned:
                continue
            out.add(cleaned)
            if ":" in cleaned:
                out.add(cleaned.split(":", 1)[1])
            else:
                out.add(f"qq:{cleaned}")
        return out

    def _upsert_expressions_sync(self, session_id: str, items: List[Any]) -> int:
        count = 0
        now = time.time()
        strict_reflect = self._config_manager.config.learning.expression_self_reflect
        bot_nick = self._config_manager.config.personality.nickname.strip()
        anti_cfg = self._config_manager.config.post_process.anti_slop
        with self._db.session() as session:
            existing_rows = list(
                session.exec(
                    select(ExpressionRecord).where(
                        ExpressionRecord.session_id == session_id,
                        ExpressionRecord.rejected == False,  # noqa: E712
                    )
                ).all()
            )
            by_core_key: Dict[str, ExpressionRecord] = {}
            for row in existing_rows:
                ck = normalize_expression_style_key(row.style)
                if ck and ck not in by_core_key:
                    by_core_key[ck] = row

            for item in items:
                if not isinstance(item, dict):
                    continue
                situation = str(item.get("situation") or "").strip()[:160]
                style = normalize_expression_style_for_learning(str(item.get("style") or ""))[:160]
                src_text = str(item.get("_source_text") or "").strip()
                if not situation or not style:
                    continue
                if _is_noisy_expression(situation, style) is not None:
                    continue
                if bot_nick and style.casefold() == bot_nick.casefold():
                    continue
                if strict_reflect and (len(situation) < 3 or len(style) < 2 or situation == style):
                    continue
                if anti_cfg.enabled and anti_cfg.expr_cliche_filter_enabled and is_cliche_expression(
                    situation,
                    style,
                    source_text=src_text,
                ):
                    continue
                core_key = normalize_expression_style_key(style)
                if not core_key:
                    continue
                existing = by_core_key.get(core_key)
                if existing is not None:
                    existing.count = min(float(existing.count or 1.0) + 1.0, 5.0)
                    existing.last_active_time = now
                    session.add(existing)
                else:
                    new_rec = ExpressionRecord(
                        session_id=session_id,
                        situation=situation,
                        style=style,
                        count=1.0,
                        checked=False,
                        rejected=False,
                        modified_by="ai" if strict_reflect else "",
                        domain="real_chat",
                        created_at=now,
                        last_active_time=now,
                    )
                    session.add(new_rec)
                    by_core_key[core_key] = new_rec
                count += 1
        return count

    @staticmethod
    def _merge_jargon_clues(raw_json: str, new_clue: str, max_clues: int = 12) -> str:
        """Append a deduplicated context clue snippet to JargonRecord.raw_content_json."""
        try:
            parsed = json.loads(raw_json or "[]")
            clues = [str(x).strip() for x in parsed if isinstance(x, str) and str(x).strip()] if isinstance(parsed, list) else []
        except Exception:
            clues = []
        cleaned = " ".join(str(new_clue or "").split()).strip()[:120]
        if cleaned and cleaned not in clues:
            clues.append(cleaned)
        if len(clues) > max_clues:
            clues = clues[-max_clues:]
        return json.dumps(clues, ensure_ascii=False)

    def _upsert_jargons_sync(self, session_id: str, items: List[Any], allow_global: bool = True) -> int:
        count = 0
        now = time.time()
        min_count = max(1, int(self._config_manager.config.learning.jargon_min_count))
        with self._db.session() as session:
            all_rows = list(session.exec(select(JargonRecord)).all())
            by_session_norm: Dict[str, JargonRecord] = {
                self._normalize_jargon_key(r.content): r for r in all_rows if r.session_id == session_id
            }
            other_scope_norms: set[str] = {
                self._normalize_jargon_key(r.content) for r in all_rows if r.session_id != session_id
            }
            for item in items:
                if not isinstance(item, dict):
                    continue
                content = str(item.get("content") or "").strip()[:80]
                meaning = str(item.get("meaning") or "").strip()[:240]
                if _is_noisy_jargon(content, meaning) is not None:
                    continue
                want_jargon = bool(item.get("is_jargon", True))
                want_global = bool(item.get("is_global", False)) if allow_global else False
                clue_text = str(item.get("_source_text") or item.get("clue") or item.get("raw_content") or "").strip()
                norm_key = self._normalize_jargon_key(content)
                existing = by_session_norm.get(norm_key)
                # Do not silently auto-promote a per-chat term to global when another chat defines the same term.
                if want_global and norm_key in other_scope_norms:
                    want_global = False
                if existing is not None:
                    if is_single_char_jargon(content) and existing.created_by != "MANUAL":
                        continue
                    existing.count += 1
                    if clue_text:
                        existing.raw_content_json = self._merge_jargon_clues(existing.raw_content_json, clue_text)
                    if existing.created_by != "MANUAL" and not existing.auto_update_paused:
                        if not want_jargon:
                            existing.is_jargon = False
                        else:
                            if not existing.is_jargon or not existing.meaning.strip() or existing.count <= min_count:
                                existing.meaning = meaning
                                existing.is_global = want_global
                            existing.is_jargon = bool(existing.is_jargon or existing.count >= min_count)
                        existing.is_complete = True
                    existing.updated_at = now
                    session.add(existing)
                else:
                    if is_single_char_jargon(content):
                        continue
                    clues_json = self._merge_jargon_clues("[]", clue_text) if clue_text else "[]"
                    new_rec = JargonRecord(
                        session_id=session_id,
                        content=content,
                        meaning=meaning,
                        is_jargon=bool(want_jargon and 1 >= min_count),
                        is_complete=True,
                        is_global=want_global,
                        auto_update_paused=False,
                        created_by="AI",
                        count=1,
                        raw_content_json=clues_json,
                        domain="real_chat",
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(new_rec)
                    by_session_norm[norm_key] = new_rec
                count += 1
        return count

    # ------------------------------------------------------------------
    # wait_events Jargon Pre-Injection Hook (1:1 MaiBot jargon_context_matcher)
    # ------------------------------------------------------------------

    def clear_delivered_jargons(self, session_id: str) -> None:
        """Reset per-session delivered jargon dedup cache (e.g. on /clear)."""
        self._delivered_jargons.pop(session_id, None)

    @staticmethod
    def _extract_event_pure_text(ev: InboundEvent) -> str:
        """Extract only real TextComponent text, excluding @mentions, forward IDs, and media placeholders."""
        if ev.pure_text:
            return " ".join(ev.pure_text.lower().split()).strip()
        if ev.segments:
            text_parts = [
                str(seg.get("data", {}).get("text") or "")
                for seg in ev.segments
                if isinstance(seg, dict) and seg.get("type") == "text"
            ]
            if text_parts:
                return " ".join(" ".join(text_parts).lower().split()).strip()
            # When segments exist without any text segment (pure image/emoji/forward/at), do not fall back to plain_text
            return ""
        # Fallback for synthetic unit-test events constructed without segments
        cleaned = re.sub(r"\[(?:合并转发|图片|表情包|表情|文件|语音消息|视频消息|卡片消息)[^\]]*\]", " ", ev.plain_text or "")
        cleaned = re.sub(r"@\S+", " ", cleaned)
        return " ".join(cleaned.lower().split()).strip()

    @staticmethod
    def _contains_mechanical_jargon(normalized_text: str, normalized_term: str) -> bool:
        """Mechanical substring match with ASCII short-token word boundary protection."""
        if not normalized_term or normalized_term not in normalized_text:
            return False
        # Prevent single/two-letter ASCII jargons like 'b', 'M', 'md', 'ns' from matching inside English words/URLs
        if normalized_term.isascii() and len(normalized_term) <= 3 and normalized_term.isalnum():
            pattern = rf"(?<![a-z0-9]){re.escape(normalized_term)}(?![a-z0-9])"
            return re.search(pattern, normalized_text) is not None
        return True

    async def build_jargon_pre_injections(self, batch: FocusBatch) -> Dict[str, Any]:
        """Match active batch pure text against learned session/shared/global jargons."""
        cfg = self._config_manager.config.learning
        if not cfg.enabled:
            return {}
        return await asyncio.to_thread(self._match_jargons_sync, batch, cfg.jargon_pre_inject_limit)

    def _match_jargons_sync(self, batch: FocusBatch, limit: int) -> Dict[str, Any]:
        # Group pure user text lines per session (skip self, notify, and command events)
        session_lines: Dict[str, List[str]] = {}
        for ev in batch.events:
            if ev.is_self or ev.is_notify or ev.is_command:
                continue
            pure = self._extract_event_pure_text(ev)
            if pure:
                session_lines.setdefault(ev.session_id, []).append(pure)
        if not session_lines:
            return {}

        now = time.monotonic()
        dedup_ttl = 600.0
        # Keyed by (sid, term_key) so each chat resolves its own per-chat definition first.
        scored_matches: Dict[Tuple[str, str], Tuple[int, float, int, Dict[str, Any]]] = {}

        with self._db.session(auto_commit=False) as session:
            cfg = self._config_manager.config
            for sid, texts in session_lines.items():
                if MemoryService.is_lightweight_private_chat(cfg, sid):
                    continue
                ov = cfg.chat_overrides.get(sid)
                use_jargon = (
                    (ov.use_jargon == "on")
                    if (ov is not None and ov.use_jargon != "inherit")
                    else cfg.learning.use_jargon
                )
                if not use_jargon:
                    continue
                delivered = self._delivered_jargons.setdefault(sid, {})
                # Expire old dedup entries
                expired = [k for k, ts in delivered.items() if now - ts >= dedup_ttl]
                for k in expired:
                    delivered.pop(k, None)

                scopes = set(self._focus_manager.sharing.resolve_scopes(sid, "jargon"))
                stmt = select(JargonRecord).where(
                    JargonRecord.is_jargon == True,  # noqa: E712
                    JargonRecord.meaning != "",
                    (JargonRecord.session_id.in_(list(scopes))) | (JargonRecord.is_global == True),  # type: ignore[union-attr] # noqa: E712
                )
                candidates = list(session.exec(stmt).all())
                if not candidates:
                    continue

                def _scope_tier(rec: JargonRecord, current_sid: str = sid, scope_set: set[str] = scopes) -> int:
                    if rec.session_id == current_sid and not rec.is_global:
                        return 0  # Exact local meaning for current chat
                    if rec.session_id == current_sid and rec.is_global:
                        return 1  # Chat-origin global meaning
                    if rec.session_id in scope_set and rec.session_id != current_sid:
                        return 2  # Peer chat inside the same sharing group
                    return 3  # Pure global fallback

                candidates.sort(
                    key=lambda r: (
                        _scope_tier(r),
                        0 if r.created_by == "MANUAL" else 1,
                        -int(r.count or 0),
                        -int(r.id or 0),
                    )
                )

                min_count = max(1, int(cfg.learning.jargon_min_count))
                for msg_idx, norm_text in enumerate(texts):
                    for rec in candidates:
                        term = rec.content.strip()
                        meaning = rec.meaning.strip()
                        if not term or not meaning:
                            continue
                        if rec.created_by != "MANUAL" and (
                            (rec.domain or "real_chat") != "real_chat"
                            or _is_noisy_jargon(term, meaning) is not None
                            or int(rec.count or 0) < min_count
                        ):
                            continue
                        term_key = " ".join(term.lower().split())
                        match_key = (sid, term_key)
                        if term_key in delivered or match_key in scored_matches:
                            continue
                        if not self._contains_mechanical_jargon(norm_text, term_key):
                            continue
                        tier = _scope_tier(rec)
                        score = float(rec.count or 0) - msg_idx * 0.01
                        scored_matches[match_key] = (
                            tier,
                            score,
                            msg_idx,
                            {
                                "term": term,
                                "meaning": _compact_jargon_meaning_for_inject(meaning),
                                "is_global": rec.is_global,
                                "scope": "local" if tier <= 1 else ("shared" if tier == 2 else "global"),
                                "_sid": sid,
                            },
                        )

        if not scored_matches:
            return {}

        ordered = sorted(
            scored_matches.items(),
            key=lambda kv: (kv[1][0], -kv[1][1], kv[1][2], -len(kv[1][3]["term"]), kv[1][3]["term"]),
        )[: min(max(1, int(limit)), 6)]

        result_items: List[Dict[str, Any]] = []
        for (_sid_k, term_key), (_tier, _score, _idx, item) in ordered:
            sid = item.pop("_sid")
            self._delivered_jargons.setdefault(sid, {})[term_key] = now
            result_items.append(item)
        return {"jargons": result_items} if result_items else {}

    def cleanup_noisy_expressions_and_jargons_sync(self, *, dry_run: bool = True) -> Dict[str, Any]:
        """Audit (and optionally prune/reject) noisy, cliché, empty-meaning, or duplicate AI expressions/jargons.

        Never modifies human-curated records (`ExpressionRecord.checked=True` or `JargonRecord.created_by=='MANUAL'`).
        """
        stats: Dict[str, int] = {
            "expressions_scanned": 0,
            "expressions_noisy": 0,
            "expressions_cliche": 0,
            "expressions_duplicates": 0,
            "expressions_rejected": 0,
            "jargons_scanned": 0,
            "jargons_empty_meaning": 0,
            "jargons_invalid": 0,
            "jargons_duplicates": 0,
            "jargons_removed": 0,
        }
        with self._db.session() as session:
            expr_rows = list(
                session.exec(
                    select(ExpressionRecord).where(
                        ExpressionRecord.rejected == False,  # noqa: E712
                    )
                ).all()
            )
            stats["expressions_scanned"] = len(expr_rows)
            # Keep checked rows first, then higher count, then earliest original id
            expr_rows.sort(
                key=lambda r: (
                    0 if r.checked else 1,
                    -float(r.count or 0.0),
                    int(r.id or 0),
                )
            )
            seen_expr_keys: Dict[Tuple[str, str], ExpressionRecord] = {}
            for rec in expr_rows:
                core_key = normalize_expression_style_key(rec.style)
                if not rec.checked:
                    noise_reason = _is_noisy_expression(rec.situation, rec.style)
                    if noise_reason is not None:
                        stats["expressions_noisy"] += 1
                        if not dry_run:
                            rec.rejected = True
                            session.add(rec)
                            stats["expressions_rejected"] += 1
                        continue
                    if is_cliche_expression(rec.situation, rec.style):
                        stats["expressions_cliche"] += 1
                        if not dry_run:
                            rec.rejected = True
                            session.add(rec)
                            stats["expressions_rejected"] += 1
                        continue
                if core_key:
                    dedup_k = (rec.session_id, core_key)
                    winner = seen_expr_keys.get(dedup_k)
                    if winner is None:
                        seen_expr_keys[dedup_k] = rec
                    elif not rec.checked:
                        stats["expressions_duplicates"] += 1
                        if not dry_run:
                            winner.count = min(float(winner.count or 1.0) + float(rec.count or 1.0), 5.0)
                            rec.rejected = True
                            session.add(winner)
                            session.add(rec)
                            stats["expressions_rejected"] += 1

            jargon_rows = list(session.exec(select(JargonRecord)).all())
            stats["jargons_scanned"] = len(jargon_rows)
            jargon_rows.sort(
                key=lambda r: (
                    0 if r.created_by == "MANUAL" else 1,
                    0 if (r.meaning or "").strip() else 1,
                    0 if r.is_jargon else 1,
                    -int(r.count or 0),
                    -int(r.id or 0),
                )
            )
            seen_jargon_keys: Dict[Tuple[str, str], JargonRecord] = {}
            for rec in jargon_rows:
                is_manual = rec.created_by == "MANUAL"
                term = (rec.content or "").strip()
                meaning = (rec.meaning or "").strip()
                if not is_manual:
                    if not meaning:
                        stats["jargons_empty_meaning"] += 1
                        if not dry_run:
                            session.delete(rec)
                            stats["jargons_removed"] += 1
                        continue
                    if _is_noisy_jargon(term, meaning) is not None:
                        stats["jargons_invalid"] += 1
                        if not dry_run:
                            session.delete(rec)
                            stats["jargons_removed"] += 1
                        continue
                norm_k = (rec.session_id, self._normalize_jargon_key(term))
                winner_j = seen_jargon_keys.get(norm_k)
                if winner_j is None:
                    seen_jargon_keys[norm_k] = rec
                elif not is_manual:
                    stats["jargons_duplicates"] += 1
                    if not dry_run:
                        winner_j.count = int(winner_j.count or 0) + int(rec.count or 0)
                        session.add(winner_j)
                        session.delete(rec)
                        stats["jargons_removed"] += 1

        return {"dry_run": dry_run, **stats}

    # ------------------------------------------------------------------
    # WebUI Inspection & Curation Helpers
    # ------------------------------------------------------------------

    def status_sync(self) -> Dict[str, Any]:
        with self._db.session(auto_commit=False) as session:
            tasks = list(session.exec(select(BackgroundTaskRecord)).all())
            expr_count = len(list(session.exec(select(ExpressionRecord.id)).all()))
            jargon_count = len(list(session.exec(select(JargonRecord.id)).all()))
        by_status: Dict[str, int] = {"PENDING": 0, "CLAIMED": 0, "COMPLETED": 0, "FAILED": 0}
        by_type_pending: Dict[str, int] = {"chat_learn": 0, "image_caption": 0, "emoji_tag": 0, "text_learn": 0}
        for t in tasks:
            by_status[t.status] = by_status.get(t.status, 0) + 1
            if t.status == "PENDING":
                by_type_pending[t.task_type] = by_type_pending.get(t.task_type, 0) + 1
        return {
            "enabled": self._config_manager.config.learning.enabled,
            "llm_executor": self._config_manager.config.learning.llm_executor,
            "queue": by_status,
            "pending_by_type": by_type_pending,
            "expressions_count": expr_count,
            "jargons_count": jargon_count,
            "emojis": self._emoji.stats_sync(),
            "api_fallback": self.api_fallback_status(),
        }
