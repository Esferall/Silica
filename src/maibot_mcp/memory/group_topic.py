"""Group topic search adapted from MaiBot 1.5 src/services/recent_chat_memory.py."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from maibot_mcp.core.logging import get_logger

from .a_memorix.core.embedding import EmbeddingAPIAdapter
from .a_memorix.core.utils.async_work import cancellation_safe_to_thread, cancel_and_wait_for_tasks

if TYPE_CHECKING:
    from .a_memorix.core.retrieval.topic_graph_retriever import TopicGraphRetriever
    from .a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

logger = get_logger("memory.group_topic")

# Leave part of wait_events' 1.5 second memory window for normal search on failure.
_TOPIC_TIMEOUT = 0.8


class RecentChatMemorySearch:
    def __init__(self) -> None:
        self.retriever: TopicGraphRetriever | None = None
        self._pending: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}

    async def close(self) -> None:
        await cancel_and_wait_for_tasks(list(self._pending.values()), operation="话题召回")
        self.retriever = None

    def _finished(self, chat_id: str, task: asyncio.Task[list[dict[str, Any]]]) -> None:
        if self._pending.get(chat_id) is task:
            self._pending.pop(chat_id)
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.warning("群聊话题召回不可用，回退到常规检索 (%s)", type(exc).__name__)

    async def search(
        self,
        kernel: SDKMemoryKernel,
        *,
        messages: Sequence[str],
        chat_id: str,
        group_id: str,
        allowed: Sequence[str],
        domain: str,
        window_size: int,
        limit: int,
        cached_ids: tuple[str, ...] = (),
    ) -> dict[str, Any] | None:
        """None signals backend failure. Filters and valid zero-hit results stay empty."""
        if not group_id or chat_id not in allowed or limit <= 0:
            return {"hits": []}
        status = kernel._runtime_capability_status()
        required = {"metadata"} if cached_ids else {"embedding", "vector_read", "graph", "metadata"}
        if not isinstance(status, dict) or not required.issubset(status.get("available_channels") or ()):
            return None
        # Synchronization can expose vector_read before the new space and
        # its SQLite registration are committed. Never index a moving pool.
        if not cached_ids and kernel._vector_rebuild_lock.locked():
            return None
        if kernel._is_chat_filtered(respect_filter=True, stream_id=chat_id, group_id=group_id):
            return {"hits": []}
        if chat_id in self._pending:
            return None
        task = asyncio.create_task(
            self._query(
                kernel, messages[-window_size:], chat_id, group_id, allowed, domain, window_size, limit, cached_ids
            ),
            name="memory.group_topic",
        )
        self._pending[chat_id] = task
        task.add_done_callback(lambda done: self._finished(chat_id, done))
        try:
            done, _ = await asyncio.wait({task}, timeout=_TOPIC_TIMEOUT)
            if not done:
                # Let a cold solver finish its one index build for this group.
                # The task callback removes it without caching its old answers.
                logger.debug("群聊话题召回超时，回退到常规检索")
                return None
            if task.cancelled() or task.exception() is not None:
                return None
            return {"hits": task.result()}
        except asyncio.CancelledError:
            task.cancel()
            raise

    async def _query(
        self,
        kernel: SDKMemoryKernel,
        messages: Sequence[str],
        chat_id: str,
        group_id: str,
        allowed: Sequence[str],
        domain: str,
        window_size: int,
        limit: int,
        cached_ids: tuple[str, ...],
    ) -> list[dict[str, Any]]:
        if cached_ids:
            candidates = dict.fromkeys(cached_ids, 0.0)
        else:
            scope = await cancellation_safe_to_thread(
                kernel._get_search_hit_service()._resolve_retrieval_scope,
                chat_id,
                allowed,
                paragraphs_only=True,
            )
            if not messages or scope is None or not scope.paragraph_ids:
                return []
            retriever = self._for_kernel(kernel, window_size)
            results = await retriever.retrieve_from_messages(messages, top_k=limit, scope=scope)
            candidates = {item.hash_value: item.score for item in results if item.hash_value in scope.paragraph_ids}
        return await cancellation_safe_to_thread(
            self._visible_hits, kernel, candidates, allowed, chat_id, group_id, domain
        )

    def _for_kernel(self, kernel: SDKMemoryKernel, window: int) -> TopicGraphRetriever:
        # Lazy even for memory-enabled installs. Private chat and sparse-only
        # deployments never need the solver or any snapshot work.
        from .a_memorix.core.retrieval.topic_graph_retriever import TopicGraphConfig, TopicGraphRetriever

        dual = kernel._dual_vector_pools_enabled()
        paragraphs = kernel.paragraph_vector_store if dual else kernel.vector_store
        vectors = kernel.graph_vector_store if dual else kernel.vector_store
        graph = kernel.graph_store
        metadata = kernel.metadata_store
        embedding = cast(EmbeddingAPIAdapter | None, kernel.embedding_manager)
        if paragraphs is None or vectors is None or graph is None or metadata is None or embedding is None:
            raise RuntimeError("话题图检索依赖尚未就绪")
        snapshot = bool(kernel._cfg("retrieval.topic_index_snapshot", False))
        retriever = self.retriever
        if (
            retriever is None
            or retriever.config.topic_index_snapshot != snapshot
            or retriever.paragraph_vector_store is not paragraphs
            or retriever.graph_vector_store is not vectors
            or retriever.graph_store is not graph
            or retriever.metadata_store is not metadata
            or retriever.embedding_manager is not embedding
            or retriever.sparse_index is not kernel.sparse_index
        ):
            retriever = self.retriever = TopicGraphRetriever(
                paragraph_vector_store=paragraphs,
                graph_vector_store=vectors,
                graph_store=graph,
                metadata_store=metadata,
                embedding_manager=embedding,
                sparse_index=kernel.sparse_index,
                config=TopicGraphConfig(max_recent_messages=max(64, window), topic_index_snapshot=snapshot),
                graph_projection_lock=kernel._relation_graph_projection_lock,
            )
        elif retriever.config.max_recent_messages < window:
            retriever.config.max_recent_messages = window
        directory = kernel._cfg("retrieval.topic_build_scratch_dir", "").strip()
        retriever.build_scratch_dir = Path(directory) if directory else None
        return retriever

    @staticmethod
    def _visible_hits(
        kernel: SDKMemoryKernel,
        candidates: dict[str, float],
        allowed: Sequence[str],
        chat_id: str,
        group_id: str,
        domain: str,
    ) -> list[dict[str, Any]]:
        store = kernel.metadata_store
        if not candidates or store is None:
            return []
        # Global graph evidence and topic names never enter the prompt. Re-read
        # the canonical text and scope even on a TTL hit, in case of deletion.
        rows = store.get_paragraphs_by_hashes(list(candidates))
        service = kernel._get_search_hit_service()
        visible = []
        allowed_ids = set(allowed)
        for key, score in candidates.items():
            row = rows.get(key)
            if row is None or not service._paragraph_matches_chat_scope(row, allowed_ids):
                continue
            meta = row.get("metadata") or {}
            source = str(row.get("source") or "")
            if source.startswith("chat_summary:") and source.removeprefix("chat_summary:") not in allowed:
                continue
            if meta.get("summary_subjects_recorded") is False:
                continue
            if str(meta.get("domain") or "real_chat") != domain:
                continue
            visible.append(
                {
                    "hash": key,
                    "type": "paragraph",
                    "score": score,
                    "content": row["content"],
                    "source": source,
                    "metadata": meta,
                }
            )
        hits = kernel._filter_hits_by_retrieval_type_scope(
            kernel._filter_user_visible_hits(visible),
            current_stream_id=chat_id,
            current_group_id=group_id,
        )
        return [
            {
                "id": hit["hash"],
                "kind": "paragraph",
                "score": hit["score"],
                "text": hit["content"],
                "source": hit["source"],
                "metadata": hit["metadata"],
            }
            for hit in hits
        ]
