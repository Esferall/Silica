"""A_Memorix schema v26 runtime manager, MCP pre-injector, and offline background learners."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

from sqlmodel import select

import asyncio
import base64
import datetime
import gc
import json
import os
import re
import stat
import time

from maibot_mcp.core.config import AppConfig, ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord
from maibot_mcp.core.quota_fallback import QuotaFallbackBroker, is_quota_exhausted_error
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.models import InboundEvent, InboundImage, parse_session_id

from .a_memorix.core.runtime.models import KernelSearchRequest
from .a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel
from .host_ports import bind_host_ports
from .image_lookup import AmbiguousImage, visible_hash
from .group_topic import RecentChatMemorySearch
from .injection import MemoryInjectionMixin
from .queries import chat_filter_allows, normalize_filter_chats
from .prompts.summary_relations import RELATION_RULE, SummaryBatchError, parse_summary_reply, verify_relations
from .profile_ops import (
    _PROFILE_PRE_INJECT_MAX_CHARS as _PROFILE_PRE_INJECT_MAX_CHARS,
    MemoryProfileOpsMixin,
    _compact_profile_summary_for_inject as _compact_profile_summary_for_inject,
    _extract_snapshot_primary_name as _extract_snapshot_primary_name,
    _is_valid_person_scope_id as _is_valid_person_scope_id,
)

if TYPE_CHECKING:
    from maibot_mcp.learning.codex_pool import CodexPool

logger = get_logger("memory.service")

_A_MEMORIX_ROOT = Path(__file__).resolve().parent / "a_memorix"


class MemoryService(MemoryProfileOpsMixin, MemoryInjectionMixin):
    """Hosts an isolated A_Memorix (schema v26) kernel and background summary/image workers."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        llm_client: OpenAICompatClient,
        focus_manager: FocusManager,
        image_pipeline: ImagePipeline,
        bot_qq_getter: Optional[Callable[[], str]] = None,
        quota_fallback: Optional[QuotaFallbackBroker] = None,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._llm = llm_client
        self._focus_manager = focus_manager
        self._image_pipeline = image_pipeline
        self._bot_qq_getter = bot_qq_getter
        self._quota_fallback = quota_fallback
        self.codex_pool: Optional[CodexPool] = None

        self._lock = asyncio.Lock()
        self._kernel: Optional[SDKMemoryKernel] = None
        self._state: str = "stopped"  # stopped | disabled | starting | ready | failed
        self._last_error: str = ""
        self._recent_chat_search = RecentChatMemorySearch()
        self._image_queue: asyncio.Queue[Tuple[InboundEvent, InboundImage]] = asyncio.Queue(maxsize=256)
        self._image_task: Optional[asyncio.Task[None]] = None
        self._summary_task: Optional[asyncio.Task[None]] = None
        self._stopping = False
        self._last_models_sig = self._models_signature(config_manager.config)
        # Heuristic recall cache keyed by session, domain and group input strategy.
        self._recall_cache: Dict[str, Tuple[float, int, List[Dict[str, Any]]]] = {}
        self._last_recall_domain: Dict[str, str] = {}
        self._delivered_profile_hashes: Dict[Tuple[str, str], str] = {}
        self._session_msg_counter: Dict[str, int] = {}
        # Recent image captions + wait events keyed by (session_id, sha256)
        self._recent_captions: Dict[Tuple[str, str], str] = {}
        self._caption_events: Dict[Tuple[str, str], asyncio.Event] = {}
        self._caption_commit_lock = asyncio.Lock()
        self._caption_fallback_enqueuer: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None

    @property
    def _pool_active(self) -> bool:
        return self.codex_pool is not None and self.codex_pool.active

    def register_caption_fallback_enqueuer(self, fn: Callable[[Dict[str, Any]], Awaitable[None]]) -> None:
        """Register an async fallback callback invoked when direct API VLM captioning fails."""
        self._caption_fallback_enqueuer = fn

    @property
    def data_dir(self) -> Path:
        return (self._config_manager.data_dir / "a-memorix").resolve()

    @property
    def kernel(self) -> Optional[SDKMemoryKernel]:
        return self._kernel

    @property
    def ready_for_fact_writeback(self) -> bool:
        return (not self._stopping and self._state == "ready" and self._kernel is not None
                and self._kernel.metadata_store is not None)

    _normalize_filter_chats = staticmethod(normalize_filter_chats)

    def is_chat_allowed_for_memory(self, session_id: str) -> bool:
        return chat_filter_allows(self._config_manager.config.memory.chat_filter, session_id)

    @staticmethod
    def _models_signature(cfg: AppConfig) -> str:
        """Hash only kernel-restart-requiring memory & model fields (skip hot-read integration knobs)."""
        m = cfg.memory
        kernel_fields = {
            "enabled": m.enabled,
            "embedding_dimension": m.embedding_dimension,
            "embedding_dimension_request_mode": m.embedding_dimension_request_mode,
            "embedding_batch_size": m.embedding_batch_size,
            "embedding_max_concurrent": m.embedding_max_concurrent,
            "embedding_enable_cache": m.embedding_enable_cache,
            "paragraph_index_cache_mib": m.paragraph_index_cache_mib,
            "graph_index_cache_mib": m.graph_index_cache_mib,
            "sparse_only_when_no_embedding": m.sparse_only_when_no_embedding,
            "image_memory_enabled": m.image_memory_enabled,
            "image_memory_similarity_threshold": m.image_memory_similarity_threshold,
            "image_memory_candidate_limit": m.image_memory_candidate_limit,
            "image_memory_max_bytes": m.image_memory_max_bytes,
            "image_memory_max_pixels": m.image_memory_max_pixels,
            "topic_index_snapshot": m.topic_index_snapshot,
            "topic_build_scratch_dir": m.topic_build_scratch_dir,
            "retrieval_similarity_threshold": m.retrieval_similarity_threshold,
            "retrieval_max_threshold": m.retrieval_max_threshold,
            "retrieval_percentile": m.retrieval_percentile,
            "retrieval_min_results": m.retrieval_min_results,
            "retrieval_vector_weight": m.retrieval_vector_weight,
            "retrieval_bm25_weight": m.retrieval_bm25_weight,
            "retrieval_rrf_k": m.retrieval_rrf_k,
            "retrieval_top_k_paragraphs": m.retrieval_top_k_paragraphs,
            "retrieval_top_k_relations": m.retrieval_top_k_relations,
            "retrieval_top_k_final": m.retrieval_top_k_final,
            "retrieval_enable_ppr": m.retrieval_enable_ppr,
            "retrieval_ppr_alpha": m.retrieval_ppr_alpha,
            "retrieval_sparse_mode": m.retrieval_sparse_mode,
            "retrieval_sparse_tokenizer_mode": m.retrieval_sparse_tokenizer_mode,
            "embedding_runtime_train_threshold": m.embedding_runtime_train_threshold,
            "vector_pools_mode": m.vector_pools_mode,
            "relation_vectorization_enabled": m.relation_vectorization_enabled,
            "chat_filter": m.chat_filter.model_dump(mode="json"),
            "person_profile_enabled": m.person_profile_enabled,
            "person_profile_refresh_interval_minutes": m.person_profile_refresh_interval_minutes,
            "person_profile_active_window_hours": m.person_profile_active_window_hours,
            "person_profile_top_k_evidence": m.person_profile_top_k_evidence,
            "person_profile_refresh_debounce_seconds": m.person_profile_refresh_debounce_seconds,
            "person_profile_max_refresh_per_cycle": m.person_profile_max_refresh_per_cycle,
            "episode_enabled": m.episode_enabled,
            "episode_generation_enabled": m.episode_generation_enabled,
            "episode_disabled_source_types": m.episode_disabled_source_types,
            "evolution_enabled": m.evolution_enabled,
            "evolution_half_life_hours": m.evolution_half_life_hours,
            "evolution_prune_threshold": m.evolution_prune_threshold,
            "evolution_freeze_duration_hours": m.evolution_freeze_duration_hours,
            "evolution_revive_threshold": m.evolution_revive_threshold,
            "evolution_access_reinforcement_alpha": m.evolution_access_reinforcement_alpha,
            "evolution_access_reinforcement_cooldown_minutes": m.evolution_access_reinforcement_cooldown_minutes,
            "fuzzy_modify_enabled": m.fuzzy_modify_enabled,
            "feedback_correction_enabled": m.feedback_correction_enabled,
        }
        payload = {
            "memory_kernel": kernel_fields,
            "providers": [p.model_dump(mode="json") for p in cfg.models.providers],
            "embedding": cfg.models.embedding.model_dump(mode="json"),
            "image_embedding": cfg.models.image_embedding.model_dump(mode="json"),
            "mem_task": cfg.models.memory.model_dump(mode="json"),
        }
        return json.dumps(payload, sort_keys=True, ensure_ascii=False)

    def _build_kernel_config(self) -> Dict[str, Any]:
        cfg = self._config_manager.config
        m = cfg.memory
        has_embedding = self._llm.is_task_configured("embedding")
        has_image_embedding = self._llm.is_task_configured("image_embedding")
        emb_dim = cfg.models.embedding.dimension if cfg.models.embedding.dimension > 0 else m.embedding_dimension
        sparse_only = (not has_embedding) and m.sparse_only_when_no_embedding
        ret_filter = m.chat_filter.retrieval
        return {
            "plugin": {"enabled": m.enabled},
            "storage": {"data_dir": str(self.data_dir)},
            "embedding": {
                "dimension": emb_dim,
                "dimension_request_mode": m.embedding_dimension_request_mode,
                "enable_cache": m.embedding_enable_cache,
                "batch_size": m.embedding_batch_size,
                "max_concurrent": m.embedding_max_concurrent,
                "runtime_train_threshold": m.embedding_runtime_train_threshold,
                "paragraph_index_cache_mib": m.paragraph_index_cache_mib,
                "graph_index_cache_mib": m.graph_index_cache_mib,
            },
            "retrieval": {
                "topic_index_snapshot": m.topic_index_snapshot,
                "topic_build_scratch_dir": m.topic_build_scratch_dir,
                "sparse_only": sparse_only,
                "top_k_paragraphs": m.retrieval_top_k_paragraphs,
                "top_k_relations": m.retrieval_top_k_relations,
                "top_k_final": m.retrieval_top_k_final,
                "enable_ppr": m.retrieval_enable_ppr,
                "ppr_alpha": m.retrieval_ppr_alpha,
                "fusion": {
                    "vector_weight": m.retrieval_vector_weight,
                    "bm25_weight": m.retrieval_bm25_weight,
                    "rrf_k": m.retrieval_rrf_k,
                },
                "vector_pools": {
                    "mode": m.vector_pools_mode,
                },
                "relation_vectorization": {"enabled": m.relation_vectorization_enabled},
                "sparse": {
                    "enabled": True,
                    "mode": m.retrieval_sparse_mode,
                    "tokenizer_mode": m.retrieval_sparse_tokenizer_mode,
                    "enable_like_fallback": True,
                },
            },
            "threshold": {
                "min_threshold": m.retrieval_similarity_threshold,
                "max_threshold": m.retrieval_max_threshold,
                "percentile": m.retrieval_percentile,
                "min_results": m.retrieval_min_results,
            },
            "filter": {
                "enabled": m.chat_filter.enabled,
                "mode": m.chat_filter.mode,
                "chats": self._normalize_filter_chats(m.chat_filter.chats),
                "retrieval": {
                    "chat_stream": {
                        "enabled": ret_filter.chat_stream.enabled,
                        "mode": ret_filter.chat_stream.mode,
                        "chats": self._normalize_filter_chats(ret_filter.chat_stream.chats),
                    },
                    "chat_summary": {
                        "enabled": ret_filter.chat_summary.enabled,
                        "mode": ret_filter.chat_summary.mode,
                        "chats": self._normalize_filter_chats(ret_filter.chat_summary.chats),
                    },
                    "episode": {
                        "enabled": ret_filter.episode.enabled,
                        "mode": ret_filter.episode.mode,
                        "chats": self._normalize_filter_chats(ret_filter.episode.chats),
                    },
                },
            },
            "person_profile": {
                "enabled": m.person_profile_enabled,
                "refresh_interval_minutes": m.person_profile_refresh_interval_minutes,
                "active_window_hours": m.person_profile_active_window_hours,
                "top_k_evidence": m.person_profile_top_k_evidence,
                "refresh_debounce_seconds": m.person_profile_refresh_debounce_seconds,
                "max_refresh_per_cycle": m.person_profile_max_refresh_per_cycle,
            },
            "episode": {
                "enabled": m.episode_enabled,
                "generation_enabled": m.episode_generation_enabled,
                "disabled_source_types": list(m.episode_disabled_source_types),
            },
            "memory": {
                "enabled": m.evolution_enabled,
                "half_life_hours": m.evolution_half_life_hours,
                "prune_threshold": m.evolution_prune_threshold,
                "freeze_duration_hours": m.evolution_freeze_duration_hours,
                "revive_threshold": m.evolution_revive_threshold,
                "access_reinforcement_alpha": m.evolution_access_reinforcement_alpha,
                "access_reinforcement_cooldown_minutes": m.evolution_access_reinforcement_cooldown_minutes,
            },
            "image_memory": {
                "enabled": bool(m.image_memory_enabled and has_image_embedding),
                "task_name": "image_embedding",
                "similarity_threshold": m.image_memory_similarity_threshold,
                "candidate_limit": m.image_memory_candidate_limit,
                "max_bytes": m.image_memory_max_bytes,
                "max_pixels": m.image_memory_max_pixels,
            },
            "feedback_correction": {
                "enabled": m.feedback_correction_enabled,
            },
            "web": {"enabled": False},
            "maintenance": {"enabled": False},
        }

    async def start(self) -> None:
        async with self._lock:
            bind_host_ports(
                config_manager=self._config_manager,
                db=self._db,
                llm_client=self._llm,
                bot_qq_getter=self._bot_qq_getter,
                quota_fallback=self._quota_fallback,
                codex_pool=self.codex_pool,
            )
            self._stopping = False
            if not self._config_manager.config.memory.enabled:
                self._state = "disabled"
                self._last_error = ""
                logger.info("A_Memorix 长期记忆已禁用，跳过初始化")
                return
            if self._kernel is not None and self._state == "ready":
                return

            self._state = "starting"
            self._last_error = ""
            self.data_dir.mkdir(parents=True, exist_ok=True)
            kernel = SDKMemoryKernel(plugin_root=_A_MEMORIX_ROOT, config=self._build_kernel_config())
            try:
                await kernel.initialize()
                if kernel.embedding_manager is not None and not kernel._active_vector_space_id:
                    try:
                        await kernel._embedding_state_service._recover_embedding_once()
                    except Exception as probe_exc:
                        logger.warning("A_Memorix 初始向量空间同步未完成，将由后台探测继续恢复: %s", probe_exc)
                if kernel.metadata_store is not None:
                    purged = await asyncio.to_thread(
                        self._sanitize_identity_aliases_sync, kernel.metadata_store, self._db
                    )
                    if purged > 0:
                        logger.info(
                            "已清理 %d 条污染/无效人物身份记录（含跨人重名伪装别名与异常作用域）",
                            purged,
                        )
                self._kernel = kernel
                self._state = "ready"
                logger.info("A_Memorix (schema v26) 已就绪: data_dir=%s", self.data_dir)
            except Exception as exc:
                self._state = "failed"
                self._last_error = str(exc)
                try:
                    await kernel.shutdown()
                except Exception:
                    pass
                self._kernel = None
                logger.exception("A_Memorix 初始化失败: %s", exc)
                return

            if self._image_task is None or self._image_task.done():
                self._image_task = asyncio.create_task(self._image_worker_loop(), name="memory.image_worker")
            if self._summary_task is None or self._summary_task.done():
                self._summary_task = asyncio.create_task(self._summary_worker_loop(), name="memory.summary_worker")

    async def stop(self) -> None:
        async with self._lock:
            self._stopping = True
            await self._recent_chat_search.close()
            self._recall_cache.clear()
            if self._recall_topics is not None:
                self._recall_topics.clear()
            for task_attr in ("_image_task", "_summary_task"):
                task: Optional[asyncio.Task[None]] = getattr(self, task_attr)
                if task is not None:
                    task.cancel()
                    try:
                        await task
                    except asyncio.CancelledError:
                        pass
                    setattr(self, task_attr, None)
            if self._kernel is not None:
                try:
                    if self._kernel.sparse_index is not None:
                        self._kernel.sparse_index.unload()
                except Exception:
                    pass
                try:
                    await self._kernel.shutdown()
                except Exception as exc:
                    logger.warning("A_Memorix 关闭异常: %s", exc)
                self._kernel = None
            self._state = "stopped"
            gc.collect()

    async def on_config_reload(self, cfg: AppConfig) -> None:
        sig = self._models_signature(cfg)
        if sig == self._last_models_sig:
            return
        self._last_models_sig = sig
        await self.stop()
        await self.start()

    def status(self) -> Dict[str, Any]:
        cfg = self._config_manager.config
        cap: Dict[str, Any] = {}
        stats: Dict[str, Any] = {}
        image_status: Dict[str, Any] = {}
        if self._kernel is not None and self._state == "ready":
            try:
                cap = self._kernel._runtime_capability_status()
            except Exception:
                cap = {}
            try:
                stats = dict(self._kernel.memory_stats())
                if self._kernel.metadata_store is not None:
                    stats["image_memory"] = self._kernel.metadata_store.image_memory_stats()
            except Exception as exc:
                logger.warning("读取 A_Memorix 统计失败: %s", exc)
                stats = {}
            try:
                if self._kernel.image_memory_runtime is not None:
                    image_status = self._kernel.image_memory_runtime.status()
            except Exception:
                image_status = {}
        return {
            "enabled": cfg.memory.enabled,
            "state": self._state,
            "data_dir": str(self.data_dir),
            "last_error": self._last_error,
            "retrieval_mode": str(cap.get("retrieval_mode", "unavailable")),
            "available_channels": list(cap.get("available_channels", [])),
            "degraded": bool(cap.get("degraded", False)),
            "models_configured": {
                "memory": self._pool_active or self._llm.is_task_configured("memory"),
                "embedding": self._llm.is_task_configured("embedding"),
                "image_embedding": self._llm.is_task_configured("image_embedding"),
                "vlm": self._pool_active or self._llm.is_task_configured("vlm"),
                "fast_model": self._llm.is_task_configured("fast_model"),
            },
            "stats": stats,
            "image_memory": image_status,
            "image_queue_size": self._image_queue.qsize(),
        }

    # ------------------------------------------------------------------
    # Retrieval & Profile Queries
    # ------------------------------------------------------------------

    async def retrieve_recent_chat_context(
        self,
        *,
        session_id: str,
        messages: tuple[str, ...] | list[str],
        window_size: int,
        limit: int,
        cached_ids: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """Only use TopicGraph for live group recall. None requests the older retrieval path."""
        kernel = self._kernel
        if self._stopping or kernel is None or self._state != "ready":
            return {"hits": []}
        _, kind, group_id = parse_session_id(session_id)
        if kind != "group":
            return None
        if not self.is_chat_allowed_for_memory(session_id):
            return {"hits": []}
        allowed = self._resolve_allowed_memory_chat_ids(session_id)
        focus = self._focus_manager
        domain = focus.resolve_session_domain(session_id) if focus else "real_chat"
        result = await self._recent_chat_search.search(
            kernel,
            messages=messages,
            chat_id=session_id,
            group_id=group_id,
            allowed=allowed,
            domain=domain,
            window_size=max(1, min(window_size, 100)),
            limit=min(20, limit),
            cached_ids=cached_ids,
        )
        if (
            self._stopping or self._kernel is not kernel
            or (focus is not None and focus.resolve_session_domain(session_id) != domain)
            or self._resolve_allowed_memory_chat_ids(session_id) != allowed
        ):
            return {"hits": []}
        return result

    async def search_memory(
        self,
        query: str,
        *,
        session_id: str = "",
        mode: str = "search",
        limit: Optional[int] = None,
        person_id: str = "",
        time_start: str = "",
        time_end: str = "",
        heuristic_mode: bool = False,
    ) -> Dict[str, Any]:
        if self._kernel is None or self._state != "ready":
            return {
                "ok": False,
                "state": self._state,
                "error": self._last_error or "A_Memorix 尚未就绪或未启用",
                "hits": [],
                "summary": "",
            }
        cleaned_query = query.strip()
        if not cleaned_query and mode not in ("time", "episode"):
            return {"ok": False, "error": "query 不能为空", "hits": [], "summary": ""}

        mem_cfg = self._config_manager.config.memory
        effective_limit = mem_cfg.memory_query_default_limit if limit is None else int(limit)

        group_id = ""
        user_id = ""
        cur_chat_type = ""
        shared_chat_ids: Tuple[str, ...] = ()
        if session_id:
            try:
                _, cur_chat_type, target_id = parse_session_id(session_id)
                if cur_chat_type == "group":
                    group_id = target_id
                else:
                    user_id = target_id
            except ValueError:
                pass
            scopes = self._focus_manager.sharing.resolve_scopes(session_id, "memory")
            if not mem_cfg.cross_chat_recall_enabled:
                shared_chat_ids = ()
            else:
                filtered_peers: List[str] = []
                for peer in scopes:
                    if peer == session_id:
                        continue
                    try:
                        _, peer_type, _ = parse_session_id(peer)
                    except ValueError:
                        peer_type = cur_chat_type
                    if cur_chat_type == "private" and peer_type == "group" and not mem_cfg.group_to_private_recall_enabled:
                        continue
                    if cur_chat_type == "group" and peer_type == "private" and not mem_cfg.private_to_group_recall_enabled:
                        continue
                    filtered_peers.append(peer)
                shared_chat_ids = tuple(filtered_peers)

        req = KernelSearchRequest(
            query=cleaned_query,
            mode=mode,
            limit=max(1, min(effective_limit, 20)),
            chat_id=session_id,
            shared_chat_ids=shared_chat_ids,
            person_id=person_id.strip(),
            group_id=group_id,
            user_id=user_id,
            time_start=time_start or None,
            time_end=time_end or None,
            respect_filter=True,
        )
        raw = await self._kernel.search_memory(req)
        hits = raw.get("hits") if isinstance(raw, dict) else []
        compact_hits = []
        for item in hits or []:
            if not isinstance(item, dict):
                continue
            compact_hits.append(
                {
                    "id": str(item.get("id") or item.get("hash") or ""),
                    "text": str(item.get("content") or item.get("text") or item.get("summary") or "").strip(),
                    "score": round(float(item.get("score") or 0.0), 4),
                    "source": str(item.get("source") or ""),
                    "timestamp": item.get("timestamp") or item.get("created_at"),
                    "kind": str(item.get("kind") or item.get("type") or item.get("hit_type") or "memory"),
                    "metadata": dict(item.get("metadata") or {}) if isinstance(item.get("metadata"), dict) else {},
                }
            )
        return {
            "ok": True,
            "query": cleaned_query,
            "mode": mode,
            "retrieval_mode": str(raw.get("retrieval_mode", "")),
            "summary": str(raw.get("summary") or ""),
            "hits": compact_hits,
        }

    # ------------------------------------------------------------------
    # Ingestion (Text / Summary / Image Memory)
    # ------------------------------------------------------------------

    async def ingest_text(
        self,
        *,
        text: str,
        session_id: str,
        external_id: str = "",
        source_type: str = "chat_note",
        person_ids: Optional[List[str]] = None,
        participants: Optional[List[str]] = None,
        tags: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if self._kernel is None or self._state != "ready":
            return {"ok": False, "error": "A_Memorix 尚未就绪"}
        if session_id and not self.is_chat_allowed_for_memory(session_id):
            return {"ok": False, "filtered": True, "error": "该聊天流已被记忆过滤规则排除"}
        ext_id = external_id or f"note_{uuid4().hex[:12]}"
        res = await self._kernel.ingest_text(
            external_id=ext_id,
            source_type=source_type,
            text=text,
            chat_id=session_id,
            person_ids=list(person_ids or []),
            participants=list(participants or []),
            timestamp=time.time(),
            tags=list(tags or []),
            metadata=dict(metadata or {}),
            respect_filter=True,
        )
        return {"ok": True, "result": res}

    async def ingest_summary(
        self,
        *,
        text: str,
        session_id: str,
        external_id: str = "",
        person_ids: Optional[List[str]] = None,
        participants: Optional[List[str]] = None,
        time_start: Optional[float] = None,
        time_end: Optional[float] = None,
        tags: Optional[List[str]] = None,
        domain: str = "real_chat",
        metadata: Optional[Dict[str, Any]] = None,
        relations: Optional[List[Any]] = None,
        line_ids: Optional[Dict[int, int]] = None,
    ) -> Dict[str, Any]:
        if self._kernel is None or self._state != "ready":
            return {"ok": False, "error": "A_Memorix 尚未就绪"}
        if session_id and not self.is_chat_allowed_for_memory(session_id):
            return {"ok": False, "filtered": True, "error": "该聊天流已被记忆过滤规则排除"}
        raw_domain = str(domain or "").strip()
        norm_domain = raw_domain or "real_chat"
        # Only ordinary conversation may contribute facts to a real person profile.
        profile_isolated = norm_domain != "real_chat"
        norm_pids: List[str] = []
        if not profile_isolated:
            seen_pids: set[str] = set()
            for raw_pid in person_ids or []:
                tok = str(raw_pid or "").strip()
                if not tok:
                    continue
                full_pid = tok if ":" in tok else f"qq:{tok}"
                if full_pid not in seen_pids:
                    seen_pids.add(full_pid)
                    norm_pids.append(full_pid)
            if session_id:
                try:
                    plat, chat_type, target_id = parse_session_id(session_id)
                    if chat_type == "private" and target_id:
                        priv_pid = f"{plat}:{target_id}"
                        if priv_pid not in seen_pids:
                            seen_pids.add(priv_pid)
                            norm_pids.append(priv_pid)
                except ValueError:
                    pass
        merged_tags = [str(t).strip() for t in (tags or []) if str(t).strip()]
        if norm_domain != "real_chat":
            domain_tag = f"domain:{norm_domain}"
            if domain_tag not in merged_tags:
                merged_tags.append(domain_tag)
        merged_meta = dict(metadata or {})
        merged_meta["domain"] = norm_domain
        ext_id = external_id or f"sum_{uuid4().hex[:12]}"
        evidence: List[Dict[str, Any]] = []
        if external_id and {"agent_summary", "auto_summary"}.intersection(merged_tags):
            merged_meta["summary_identity_version"] = 1
            if relations and line_ids and not profile_isolated:
                cfg = self._config_manager.config
                evidence = await asyncio.to_thread(
                    verify_relations, self._db, session_id, relations, line_ids,
                    {str(x).strip() for x in cfg.learning.expression_blacklist_users},
                    cfg.memory.person_fact_writeback_enabled,
                )
                if evidence:
                    # 三元组跨来源复用，各群的消息标识只留在本群的段落上。
                    merged_meta["relation_evidence"] = evidence
        res = await self._kernel.ingest_summary(
            external_id=ext_id,
            chat_id=session_id,
            text=text,
            person_ids=norm_pids,
            participants=[] if profile_isolated else list(participants or []),
            time_start=time_start,
            time_end=time_end,
            tags=merged_tags,
            metadata=merged_meta,
            relations=[
                {**item, "metadata": {"source_type": "chat_summary"}} for item in evidence
            ],
            respect_filter=True,
        )
        return {"ok": True, "result": res}

    def _resolve_allowed_memory_chat_ids(self, session_id: str) -> List[str]:
        if not session_id:
            return []
        mem_cfg = self._config_manager.config.memory
        if not mem_cfg.cross_chat_recall_enabled:
            return [session_id]
        try:
            _, cur_chat_type, _ = parse_session_id(session_id)
        except ValueError:
            return [session_id]
        allowed: List[str] = [session_id]
        for peer in self._focus_manager.sharing.resolve_scopes(session_id, "memory"):
            if peer == session_id or peer in allowed:
                continue
            try:
                _, peer_type, _ = parse_session_id(peer)
            except ValueError:
                peer_type = cur_chat_type
            if cur_chat_type == "private" and peer_type == "group" and not mem_cfg.group_to_private_recall_enabled:
                continue
            if cur_chat_type == "group" and peer_type == "private" and not mem_cfg.private_to_group_recall_enabled:
                continue
            allowed.append(peer)
        return allowed

    async def search_image_memory(
        self,
        *,
        query: str = "",
        session_id: str = "",
        image_sha256: str = "",
        limit: int = 5,
    ) -> Dict[str, Any]:
        if self._kernel is None or self._state != "ready":
            return {"ok": False, "error": "A_Memorix 尚未就绪", "hits": []}
        bounded = max(1, min(int(limit), 15))
        chats = self._image_recall_scope(session_id)
        if not chats:
            return {"ok": False, "error": "当前会话不允许检索图片记忆", "hits": []}
        cleaned_sha = image_sha256.strip().lower()
        if cleaned_sha:
            if re.fullmatch(r"[0-9a-f]{16,64}", cleaned_sha) is None:
                return {"ok": False, "error": "image_sha256 必须是 16~64 位小写十六进制哈希值", "hits": []}
            store = self._kernel.metadata_store
            if self._kernel.image_memory_runtime is not None and store is not None:
                try:
                    digest = await asyncio.to_thread(visible_hash, store, cleaned_sha, chats)
                    cached_bytes = None
                    if not digest:
                        cached_bytes = await asyncio.to_thread(self._find_cached_image_bytes_sync, cleaned_sha)
                        if cached_bytes:
                            normalized = sha256(cached_bytes).hexdigest()
                            # The media cache is shared. An existing asset must
                            # still pass the same visibility check as a cold query.
                            if await asyncio.to_thread(store.get_image_asset_by_hash, normalized):
                                digest = await asyncio.to_thread(visible_hash, store, normalized, chats)
                                cached_bytes = None
                    if digest or cached_bytes:
                        raw = await self._kernel.image_memory(
                            action="search", content_hash=digest, image_bytes=cached_bytes,
                            chat_ids=chats, candidate_limit=bounded,
                        )
                        if raw.get("success") or raw.get("hits"):
                            return {"ok": True, "mode": "visual_similarity", "result": raw}
                except AmbiguousImage as exc:
                    return {"ok": False, "error": str(exc), "hits": []}
                except Exception as exc:
                    logger.warning("图片向量相似检索失败，回退文本记忆检索: %s", exc)
            if not query.strip():
                return {"ok": False, "error": "当前会话未找到可检索的对应图片", "hits": []}
        if query.strip():
            return await self.search_memory(
                f"图片 {query.strip()}",
                session_id=session_id,
                mode="search",
                limit=bounded,
            )
        return {"ok": False, "error": "请至少提供 query 或 image_sha256", "hits": []}

    def _find_cached_image_bytes_sync(self, sha256_prefix: str) -> Optional[bytes]:
        if re.fullmatch(r"[0-9a-f]{16,64}", sha256_prefix) is None:
            return None
        cache_dir = (self._config_manager.data_dir / "media_cache").resolve()
        if not cache_dir.is_dir():
            return None
        for path in cache_dir.iterdir():
            if not path.name.lower().startswith(sha256_prefix):
                continue
            if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                continue
            try:
                if path.resolve().parent == cache_dir and stat.S_ISREG(path.stat().st_mode):
                    return path.read_bytes()
            except OSError:
                continue
        return None

    def _record_caption_done(self, sha256_hash: str, description: str, *, session_id: str = "") -> None:
        if not sha256_hash:
            return
        key = (session_id.strip(), sha256_hash)
        if description:
            self._recent_captions[key] = description
            if len(self._recent_captions) > 256:
                oldest = next(iter(self._recent_captions))
                self._recent_captions.pop(oldest, None)
        ev = self._caption_events.get(key)
        if ev is not None:
            ev.set()

    def get_cached_image_caption(self, sha256_hash: str, *, session_id: str = "") -> str:
        if not sha256_hash:
            return ""
        sid = session_id.strip()
        if sid:
            for allowed_sid in self._resolve_allowed_memory_chat_ids(sid):
                hit = self._recent_captions.get((allowed_sid, sha256_hash))
                if hit:
                    return hit
            return ""
        return self._recent_captions.get(("", sha256_hash), "")

    async def wait_for_image_caption(self, sha256_hash: str, timeout: float, *, session_id: str = "") -> str:
        """Wait up to timeout seconds for background VLM captioning of sha256_hash in session_id."""
        if not sha256_hash:
            return ""
        cached = self.get_cached_image_caption(sha256_hash, session_id=session_id)
        if cached:
            return cached
        if timeout <= 0:
            return ""
        key = (session_id.strip(), sha256_hash)
        if key not in self._caption_events and len(self._caption_events) >= 256:
            self._caption_events.pop(next(iter(self._caption_events)), None)
        ev = self._caption_events.setdefault(key, asyncio.Event())
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
        return self.get_cached_image_caption(sha256_hash, session_id=session_id)

    # ------------------------------------------------------------------
    # Background Always-On Workers (Image Memory + Chat Summary)
    # ------------------------------------------------------------------

    async def on_inbound_event(self, event: InboundEvent) -> None:
        """Post-ingest hook registered on FocusManager; keeps running even when Agent is offline."""
        if self._kernel is None or self._state != "ready":
            return
        if not self._config_manager.config.memory.image_memory_enabled:
            return
        if event.images:
            for img in event.images:
                if img.is_emoji:
                    continue
                try:
                    self._image_queue.put_nowait((event, img))
                except asyncio.QueueFull:
                    logger.warning("图片记忆后台队列已满，跳过图片入库")

    async def _image_worker_loop(self) -> None:
        try:
            while not self._stopping:
                event, img = await self._image_queue.get()
                try:
                    await self._process_single_image(event, img)
                except Exception as exc:
                    logger.warning("后台图片记忆处理失败: %s", exc)
                finally:
                    self._image_queue.task_done()
        except asyncio.CancelledError:
            raise

    @staticmethod
    def _extract_canonical_caption(paragraph_content: str, fallback: str) -> str:
        text = str(paragraph_content or "").strip()
        marker = "发送了一张图片："
        if marker in text:
            tail = text.split(marker, 1)[1].strip()
            if tail:
                return tail
        return fallback

    def _lookup_existing_image_caption_sync(
        self,
        candidate_ext_ids: List[str],
        *,
        session_id: str,
    ) -> Tuple[Optional[str], Optional[str], set[str]]:
        """Check whether an active image_caption paragraph already exists for this occurrence.

        Returns (canonical_paragraph_hash, canonical_paragraph_content, occupied_ext_ids).
        """
        if self._kernel is None or self._kernel.metadata_store is None:
            return None, None, set()
        store = self._kernel.metadata_store
        occupied: set[str] = set()
        for ext_id in candidate_ext_ids:
            if not ext_id:
                continue
            ref = store.get_external_memory_ref(ext_id)
            if not isinstance(ref, dict):
                continue
            occupied.add(ext_id)
            para_hash = str(ref.get("paragraph_hash") or "")
            saved_meta = ref.get("metadata") if isinstance(ref.get("metadata"), dict) else {}
            if ref.get("source_type") != "image_caption":
                continue
            if "chat_id" in saved_meta and str(saved_meta.get("chat_id") or "") != session_id:
                continue
            para = store.get_paragraph(para_hash) if para_hash else None
            if isinstance(para, dict) and not para.get("is_deleted"):
                return para_hash, str(para.get("content") or ""), occupied
        return None, None, occupied

    async def _publish_image_observations(
        self,
        *,
        image_sha256: str,
        cleaned: str,
        cleaned_sid: str,
        external_ref: str,
    ) -> None:
        if self._kernel is None or self._kernel.image_memory_runtime is None:
            return
        rt_store = self._kernel.image_memory_runtime.metadata_store
        target_occ_ids: List[str] = []
        if external_ref:
            try:
                occ = await asyncio.to_thread(rt_store.get_image_occurrence_by_ref, external_ref)
                if isinstance(occ, dict) and occ.get("occurrence_id"):
                    if str(occ.get("chat_id") or "") == cleaned_sid:
                        target_occ_ids.append(str(occ["occurrence_id"]))
            except Exception as exc:
                logger.warning("A_Memorix 查询图片 occurrence 失败 (%s): %s", external_ref, exc)
        if not target_occ_ids and image_sha256:
            try:
                asset_row = await asyncio.to_thread(rt_store.get_image_asset_by_hash, image_sha256)
                if isinstance(asset_row, dict) and asset_row.get("asset_id"):
                    occs = await asyncio.to_thread(
                        rt_store.list_image_occurrences_for_asset, str(asset_row["asset_id"])
                    )
                    for occ_item in occs:
                        if isinstance(occ_item, dict) and str(occ_item.get("chat_id") or "") == cleaned_sid:
                            oid = str(occ_item.get("occurrence_id") or "")
                            if oid:
                                target_occ_ids.append(oid)
            except Exception as exc:
                logger.warning("A_Memorix 按会话定位图片 occurrence 失败 (%s): %s", image_sha256[:12], exc)
        for oid in target_occ_ids:
            try:
                await self._kernel.image_memory(
                    action="observe",
                    occurrence_id=oid,
                    text=cleaned,
                    source_kind="caption",
                    confirm_status="confirmed",
                )
            except Exception as exc:
                logger.warning("A_Memorix image_memory observe 失败 (%s): %s", oid, exc)

    async def commit_image_caption(
        self,
        *,
        image_sha256: str,
        description: str,
        session_id: str,
        sender_name: str = "",
        platform_msg_id: str = "",
        external_ref: str = "",
    ) -> Dict[str, Any]:
        """Write an Agent- or VLM-generated image caption into A_Memorix with canonical first-writer idempotency."""
        cleaned = description.strip()
        cleaned_sid = session_id.strip()
        if not cleaned or not cleaned_sid or self._kernel is None or self._state != "ready":
            return {"ok": False, "error": "描述或 session_id 为空，或 A_Memorix 未就绪"}
        if not self.is_chat_allowed_for_memory(cleaned_sid):
            return {"ok": False, "filtered": True, "error": "该聊天流已被记忆过滤规则排除"}

        cleaned_ref = external_ref.strip()
        cleaned_mid = platform_msg_id.strip()
        if cleaned_ref:
            ref_sig = sha256(cleaned_ref.encode("utf-8")).hexdigest()[:12]
            occ_ext_id = f"img_{image_sha256[:16]}_{ref_sig}"
        elif cleaned_mid:
            sid_sig = sha256(cleaned_sid.encode("utf-8")).hexdigest()[:8]
            occ_ext_id = f"img_{image_sha256[:16]}_{sid_sig}_{cleaned_mid}"
        else:
            occ_ext_id = f"img_{image_sha256[:16]}_{uuid4().hex[:8]}"
        legacy_ext_id = f"img_{image_sha256[:16]}_{cleaned_mid}" if cleaned_mid else ""
        check_ids = [occ_ext_id] + ([legacy_ext_id] if legacy_ext_id and legacy_ext_id != occ_ext_id else [])

        async with self._caption_commit_lock:
            existing_hash, existing_content, occupied = await asyncio.to_thread(
                self._lookup_existing_image_caption_sync,
                check_ids,
                session_id=cleaned_sid,
            )
            if existing_hash is not None and existing_content is not None:
                canonical_desc = self._extract_canonical_caption(existing_content, cleaned)
                await self._publish_image_observations(
                    image_sha256=image_sha256,
                    cleaned=canonical_desc,
                    cleaned_sid=cleaned_sid,
                    external_ref=cleaned_ref,
                )
                self._record_caption_done(image_sha256, canonical_desc, session_id=cleaned_sid)
                return {
                    "ok": True,
                    "already_committed": True,
                    "canonical_description": canonical_desc,
                    "result": {"stored_ids": [], "skipped_ids": [existing_hash]},
                }

            ext_id = occ_ext_id
            if ext_id in occupied:
                ext_id = f"{occ_ext_id}_r{uuid4().hex[:6]}"

            who = sender_name.strip() or "群友"
            ingest_res = await self.ingest_text(
                text=f"[图片记忆] {who} 发送了一张图片：{cleaned}",
                session_id=cleaned_sid,
                external_id=ext_id,
                source_type="image_caption",
                participants=[who] if sender_name.strip() else [],
                tags=["image_memory"],
                metadata={
                    "image_sha256": image_sha256,
                    "platform_msg_id": cleaned_mid,
                    **({"external_ref": cleaned_ref} if cleaned_ref else {}),
                },
            )
            if not ingest_res.get("ok"):
                return ingest_res
            await self._publish_image_observations(
                image_sha256=image_sha256,
                cleaned=cleaned,
                cleaned_sid=cleaned_sid,
                external_ref=cleaned_ref,
            )
            self._record_caption_done(image_sha256, cleaned, session_id=cleaned_sid)
            return ingest_res

    async def _process_single_image(self, event: InboundEvent, img: InboundImage) -> Optional[Dict[str, str]]:
        if self._kernel is None or self._state != "ready":
            return None
        asset = await self._image_pipeline.fetch_and_normalize(img)
        if asset is None:
            return None
        img.sha256 = asset.sha256
        img.local_path = asset.local_path
        img.mime_type = asset.mime_type
        # A RAM cache hit can outlive its temporary JPEG on disk.
        image_bytes = await asyncio.to_thread(base64.b64decode, asset.base64_data, validate=True)
        ext_ref = f"chat:{event.session_id}:{event.platform_msg_id}:{img.index}"

        if self._kernel.image_memory_runtime is not None and self._llm.is_task_configured("image_embedding"):
            try:
                await self._kernel.image_memory(
                    action="ingest",
                    image_bytes=image_bytes,
                    chat_id=event.session_id,
                    external_ref=ext_ref,
                    message_id=event.platform_msg_id,
                    occurred_at=event.timestamp or time.time(),
                )
            except Exception as exc:
                logger.warning("A_Memorix 图片向量入库失败: %s", exc)

        executor = self._config_manager.config.memory.llm_executor
        learning = self._config_manager.config.learning
        description = ""
        vlm_failed = False
        direct = executor in ("api", "hybrid")
        # The learning hook already enqueues hybrid images. Let that worker be the sole
        # pool consumer and keep caption waiters alive until it commits the result.
        queued = (
            executor == "hybrid" and self._pool_active and learning.enabled
            and learning.llm_executor in ("api", "hybrid") and self._caption_fallback_enqueuer is not None
        )
        if direct and not queued and self.codex_pool is not None and self.codex_pool.active:
            try:
                description = await self.codex_pool.try_memory_call(
                    image_bytes=image_bytes, mime_type=asset.mime_type
                ) or ""
            except Exception:
                self._record_caption_done(asset.sha256, "", session_id=event.session_id)
                raise
            vlm_failed = not description and not self._llm.is_task_configured("vlm")
        if direct and not queued and not description and self._llm.is_task_configured("vlm"):
            vlm_in_cooldown = self._quota_fallback is not None and self._quota_fallback.is_task_in_cooldown(
                "vlm", self._llm
            )
            if vlm_in_cooldown:
                vlm_failed = True
                logger.debug("主 VLM 处于配额退化冷却期，跳过直连识图并转入后台退化队列 (sha=%s)", asset.sha256[:12])
            else:
                try:
                    description = await self._llm.describe_image(image_bytes, mime_type=asset.mime_type)
                    if self._quota_fallback is not None:
                        self._quota_fallback.record_primary_success(
                            self._quota_fallback.resolve_provider_key("vlm", self._llm)
                        )
                except Exception as exc:
                    vlm_failed = True
                    if (
                        self._quota_fallback is not None
                        and self._quota_fallback.is_enabled()
                        and is_quota_exhausted_error(exc)
                    ):
                        self._quota_fallback.arm_cooldown(
                            self._quota_fallback.resolve_provider_key("vlm", self._llm), exc
                        )
                    logger.warning("后台 VLM 图片描述失败: %s", exc)

        if description:
            await self.commit_image_caption(
                image_sha256=asset.sha256,
                description=description,
                session_id=event.session_id,
                sender_name=event.sender_card or event.sender_name or event.sender_id,
                platform_msg_id=event.platform_msg_id,
                external_ref=ext_ref,
            )
        elif not queued:
            if (
                vlm_failed
                and self._caption_fallback_enqueuer is not None
                and self._config_manager.config.learning.enabled
                and self._config_manager.config.learning.api_quota_fallback_to_agy
            ):
                try:
                    await self._caption_fallback_enqueuer(
                        {
                            "image_sha256": asset.sha256,
                            "local_path": asset.local_path,
                            "mime_type": asset.mime_type,
                            "session_id": event.session_id,
                            "platform_msg_id": event.platform_msg_id,
                            "sender_name": event.sender_card or event.sender_name or event.sender_id,
                            "external_ref": ext_ref,
                        }
                    )
                except Exception as exc:
                    logger.warning("图片描述退化入队失败: %s", exc)
            self._record_caption_done(asset.sha256, "", session_id=event.session_id)
        return {
            "sha256": asset.sha256,
            "local_path": asset.local_path,
            "mime_type": asset.mime_type,
            "external_ref": ext_ref,
            "captioned": "1" if description else "0",
        }

    def _cursor_path(self) -> Path:
        return self.data_dir / "summary_cursors.json"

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

    async def _summary_worker_loop(self) -> None:
        try:
            while not self._stopping:
                interval = self._config_manager.config.memory.ingest_interval_seconds
                await asyncio.sleep(interval)
                if self._stopping:
                    break
                cfg = self._config_manager.config
                if not cfg.memory.background_ingest_enabled:
                    continue
                if cfg.memory.llm_executor == "agent":
                    continue
                if (
                    cfg.learning.enabled
                    and cfg.learning.llm_executor in ("api", "hybrid")
                    and (self._pool_active or self._llm.is_task_configured("learner") or self._llm.is_task_configured("memory"))
                ):
                    # LearningService API worker already generates richer chat summaries together
                    # with person facts, expressions, and jargons in a single chat_learn call.
                    continue
                if not self._pool_active and not self._llm.is_task_configured("memory"):
                    continue
                try:
                    await self.run_summary_pass_once()
                except Exception as exc:
                    logger.warning("后台记忆摘要轮次失败: %s", exc)
        except asyncio.CancelledError:
            raise

    async def run_summary_pass_once(self) -> int:
        """Scan sessions with >= threshold unsummarized messages and commit summaries into A_Memorix."""
        if self._kernel is None or self._state != "ready":
            return 0
        fallback_ready = self._quota_fallback is not None and self._quota_fallback.is_enabled()
        if not self._pool_active and not self._llm.is_task_configured("memory") and not fallback_ready:
            return 0
        threshold = self._config_manager.config.memory.ingest_message_threshold
        cursors = await asyncio.to_thread(self._load_cursors_sync)
        pending_batches = await asyncio.to_thread(self._collect_unsummarized_sync, cursors, threshold)
        committed = 0
        invalid = 0
        first_error: ValueError | None = None
        cursors_dirty = False
        ctx_len = self._config_manager.config.memory.ingest_context_length
        try:
            for session_id, display_name, records in pending_batches:
                if not self.is_chat_allowed_for_memory(session_id):
                    cursors[session_id] = int(records[-1].id or 0)
                    cursors_dirty = True
                    continue
                lines = []
                text_ids: List[int] = []
                participants = []
                person_ids_batch: List[str] = []
                for rec in records:
                    name = rec.sender_card or rec.sender_name or rec.sender_id or "未知"
                    if name not in participants:
                        participants.append(name)
                    if not rec.is_self and rec.sender_id:
                        pid_tok = rec.sender_id if ":" in rec.sender_id else f"qq:{rec.sender_id}"
                        if pid_tok not in person_ids_batch:
                            person_ids_batch.append(pid_tok)
                    if rec.plain_text.strip():
                        role = "[BOT]" if rec.is_self else name
                        lines.append(f"{role}: {rec.plain_text.strip()}")
                        text_ids.append(int(rec.id or 0))
                if not lines:
                    cursors[session_id] = int(records[-1].id or 0)
                    cursors_dirty = True
                    continue
                transcript = "\n".join(f"[#{i}] {line}" for i, line in enumerate(lines[-ctx_len:], 1))
                prompt = (
                    f"请将以下发生在「{display_name}」的聊天片段浓缩成 2~4 句客观、保留人物与关键事实的长期记忆摘要"
                    '。只返回 JSON 对象 {"summary":"正文","relations":[]}。'
                    f"{RELATION_RULE}\n\n"
                    f"{transcript}"
                )
                summary_text = await self.codex_pool.try_memory_call(prompt=prompt) if self.codex_pool else None
                if summary_text is None and self._quota_fallback is not None:
                    summary_text, _exec_label = await self._quota_fallback.chat_completion_with_fallback(
                        self._llm,
                        "memory",
                        [{"role": "user", "content": prompt}],
                    )
                elif summary_text is None:
                    summary_text = await self._llm.chat_completion("memory", [{"role": "user", "content": prompt}])
                if summary_text:
                    try:
                        summary_text, relations = parse_summary_reply(summary_text)
                    except ValueError as exc:
                        invalid += 1
                        first_error = first_error or exc
                        continue
                    first_id = int(records[0].id or 0)
                    last_id = int(records[-1].id or 0)
                    domain_counts: Dict[str, int] = {}
                    for rec in records:
                        d_tok = str(rec.domain or "real_chat").strip() or "real_chat"
                        domain_counts[d_tok] = domain_counts.get(d_tok, 0) + 1
                    total_recs = max(1, len(records))
                    dominant_domain = "real_chat"
                    for d_tok, cnt in sorted(domain_counts.items(), key=lambda kv: -kv[1]):
                        if d_tok != "real_chat" and cnt / total_recs >= 0.7:
                            dominant_domain = d_tok
                            break
                    await self.ingest_summary(
                        text=summary_text,
                        session_id=session_id,
                        external_id=f"chat_sum:{session_id}:{first_id}-{last_id}",
                        person_ids=person_ids_batch,
                        participants=participants,
                        time_start=records[0].timestamp,
                        time_end=records[-1].timestamp,
                        tags=["auto_summary"],
                        domain=dominant_domain,
                        relations=relations,
                        line_ids=dict(enumerate(text_ids[-ctx_len:], 1)),
                    )
                    cursors[session_id] = last_id
                    cursors_dirty = True
                    committed += 1
                    await asyncio.to_thread(self._save_cursors_sync, cursors)
                    cursors_dirty = False
        finally:
            if cursors_dirty:
                await asyncio.to_thread(self._save_cursors_sync, cursors)
        if invalid:
            raise SummaryBatchError(
                f"{invalid} 个会话的摘要格式异常，已保留原进度供重试。其余已完成 {committed} 个会话。"
            ) from first_error
        return committed

    def _collect_unsummarized_sync(
        self,
        cursors: Dict[str, int],
        threshold: int,
    ) -> List[Tuple[str, str, List[MessageRecord]]]:
        batches: List[Tuple[str, str, List[MessageRecord]]] = []
        with self._db.session(auto_commit=False) as session:
            chats = list(session.exec(select(ChatSessionRecord)).all())
            for chat in chats:
                last_id = cursors.get(chat.session_id, 0)
                stmt = (
                    select(MessageRecord)
                    .where(
                        MessageRecord.session_id == chat.session_id,
                        MessageRecord.event_kind == "message",
                        MessageRecord.id > last_id,  # type: ignore[operator]
                    )
                    .order_by(MessageRecord.id.asc())  # type: ignore[union-attr]
                    .limit(100)
                )
                rows = list(session.exec(stmt).all())
                if len(rows) >= threshold:
                    batches.append((chat.session_id, chat.display_name or chat.session_id, rows))
        return batches

    def get_recent_session_summaries_sync(
        self,
        session_id: str,
        *,
        days: int = 5,
        recent_count: int = 3,
        max_chars: int = 900,
        min_timestamp: Optional[float] = None,
    ) -> List[str]:
        """Return a stratified recent-days timeline of chat_summary paragraphs for a single session.

        Selects the newest `recent_count` summaries plus 1 summary per earlier calendar day within `days`,
        packed newest-first into `max_chars` and returned in chronological order.
        """
        cleaned_sid = session_id.strip()
        if not cleaned_sid or max_chars <= 0:
            return []
        if self._kernel is None or self._kernel.metadata_store is None or self._state != "ready":
            return []
        now = time.time()
        cutoff = max(now - max(1, days) * 86400.0, float(min_timestamp or 0.0))
        source = f"chat_summary:{cleaned_sid}"
        try:
            with self._kernel.metadata_store.transaction(immediate=False) as conn:
                rows = conn.execute(
                    """
                    SELECT COALESCE(event_time_end, event_time, created_at) AS ts, content
                    FROM paragraphs
                    WHERE source = ? AND is_deleted = 0
                      AND COALESCE(event_time_end, event_time, created_at) >= ?
                    ORDER BY ts DESC
                    LIMIT 160
                    """,
                    (source, cutoff),
                ).fetchall()
        except Exception as exc:
            logger.debug("读取会话近期摘要底片失败 (%s): %s", cleaned_sid, exc)
            return []

        entries: List[Tuple[float, str, str]] = []
        for raw_ts, raw_content in rows:
            txt = " ".join(str(raw_content or "").split()).strip()
            if not txt:
                continue
            ts_val = float(raw_ts or 0.0)
            if ts_val > 1e12:
                ts_val /= 1000.0
            if ts_val < cutoff:
                continue
            dt = datetime.datetime.fromtimestamp(ts_val)
            entries.append((ts_val, dt.strftime("%Y-%m-%d"), f"[{dt.strftime('%m-%d %H:%M')}] {txt[:160]}"))

        if not entries:
            return []

        selected: List[Tuple[float, str]] = []
        covered_days: set[str] = set()
        for ts_val, day_key, formatted in entries[: max(1, recent_count)]:
            selected.append((ts_val, formatted))
            covered_days.add(day_key)

        earlier_days_seen = 0
        max_earlier_days = max(0, days - 1)
        for ts_val, day_key, formatted in entries[max(1, recent_count) :]:
            if day_key in covered_days:
                continue
            covered_days.add(day_key)
            selected.append((ts_val, formatted))
            earlier_days_seen += 1
            if earlier_days_seen >= max_earlier_days:
                break

        # Prioritize newest entries if max_chars is tight, then sort chronologically.
        packed: List[Tuple[float, str]] = []
        used = 0
        for ts_val, formatted in selected:
            need = len(formatted) + (1 if packed else 0)
            if used + need > max_chars:
                if not packed and max_chars >= 24:
                    packed.append((ts_val, formatted[: max_chars - 1].rstrip() + "…"))
                break
            packed.append((ts_val, formatted))
            used += need
        packed.sort(key=lambda item: item[0])
        return [item[1] for item in packed]

    def get_recent_session_episodes_sync(
        self,
        session_id: str,
        *,
        limit: int = 3,
        max_chars: int = 480,
        min_timestamp: Optional[float] = None,
    ) -> List[str]:
        """Return the newest compact episodes for a single session (newest-first packed, returned chronologically)."""
        cleaned_sid = session_id.strip()
        if not cleaned_sid or limit <= 0 or max_chars <= 0:
            return []
        if self._kernel is None or self._kernel.metadata_store is None or self._state != "ready":
            return []
        source = f"chat_summary:{cleaned_sid}"
        cutoff = float(min_timestamp or 0.0)
        try:
            with self._kernel.metadata_store.transaction(immediate=False) as conn:
                rows = conn.execute(
                    """
                    SELECT COALESCE(event_time_end, event_time_start, updated_at, created_at) AS ts,
                           title, summary
                    FROM episodes
                    WHERE source = ?
                    ORDER BY ts DESC
                    LIMIT ?
                    """,
                    (source, max(1, min(int(limit) * 2, 12))),
                ).fetchall()
        except Exception as exc:
            logger.debug("读取会话近期情景记忆失败 (%s): %s", cleaned_sid, exc)
            return []

        packed: List[Tuple[float, str]] = []
        used = 0
        for raw_ts, raw_title, raw_summary in rows:
            ts_val = float(raw_ts or 0.0)
            if ts_val > 1e12:
                ts_val /= 1000.0
            if cutoff > 0.0 and ts_val < cutoff:
                continue
            title = " ".join(str(raw_title or "").split()).strip()
            summary = " ".join(str(raw_summary or "").split()).strip()
            if not title and not summary:
                continue
            dt_tag = datetime.datetime.fromtimestamp(ts_val).strftime("%m-%d") if ts_val > 0 else ""
            body = f"{title}：{summary[:110]}" if (title and summary) else (title or summary[:120])
            formatted = f"[{dt_tag}] {body}" if dt_tag else body
            need = len(formatted) + (1 if packed else 0)
            if used + need > max_chars:
                if not packed and max_chars >= 24:
                    packed.append((ts_val, formatted[: max_chars - 1].rstrip() + "…"))
                break
            packed.append((ts_val, formatted))
            used += need
            if len(packed) >= limit:
                break
        packed.sort(key=lambda item: item[0])
        return [item[1] for item in packed]
