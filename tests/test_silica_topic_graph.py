"""MaiBot 1.5 topic graph through Silica's own ingestion, MCP and provider prompt."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import numpy as np
import pytest
from mcp import types

from maibot_mcp.bridge.prompts import format_turn_message
from maibot_mcp.core.config import ConfigManager, ModelProviderConfig, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import MessageRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.a_memorix.core.embedding import EmbeddingAPIAdapter
from maibot_mcp.memory.host_ports import unbind_host_ports
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent, parse_session_id

GROUP = "qq:group:101"
OTHER = "qq:group:102"
PRIVATE = "qq:private:103"
GPU = "显卡风扇需要更换硅脂"
COFFEE = "咖啡馆约在工业园"
HIDDEN = "显卡风扇在隔壁群有保密备件"


class LocalEmbeddings(OpenAICompatClient):
    async def create_embeddings(self, task_name: str, texts: list[str]) -> list[list[float]]:
        results: list[list[float]] = []
        for text in texts:
            row = [0.0] * 32
            idx = 0 if "显卡" in text else 1 if "咖啡" in text else 2 + sum(map(ord, text)) % 30
            row[idx] = 1.0
            results.append(row)
        return results


class Chat:
    def __init__(self, root: Path) -> None:
        cm = self.cm = ConfigManager(root)
        cfg = cm.config
        cfg.reply_timing.group_debounce_mode = cfg.reply_timing.private_debounce_mode = "off"
        cfg.reply_timing.group_dynamic_gate_enabled = False
        cfg.memory.person_profile_enabled = cfg.memory.image_memory_enabled = False
        cfg.memory.embedding_dimension = 32
        cfg.memory.pre_inject_limit = 1
        cfg.models.providers = [ModelProviderConfig(name="fake", base_url="http://127.0.0.1:1/v1", api_key="local")]
        cfg.models.embedding = ModelTaskConfig(provider="fake", model="fake-emb", dimension=32)
        self.db = DatabaseManager(cm.data_dir / "test.sqlite3")
        self.fm = FocusManager(cm, self.db)
        self.images = ImagePipeline(cm, cm.data_dir / "media")
        self.memory = MemoryService(
            config_manager=cm,
            db=self.db,
            llm_client=LocalEmbeddings(cm),
            focus_manager=self.fm,
            image_pipeline=self.images,
        )
        self.proto = McpProtocolService(
            config_manager=cm,
            db=self.db,
            focus_manager=self.fm,
            onebot=OneBotClient(cm, on_event=self.fm.ingest_event),
            image_pipeline=self.images,
            memory_service=self.memory,
        )
        self.proto.register_pre_injection_hook(self.memory.build_pre_injections)
        self.grant, _ = GrantManager(self.db).create_grant_sync(name="fixture")
        self.index = 0

    async def seed(self) -> None:
        await self.memory.start()
        assert self.memory.status()["state"] == "ready"
        for text, sid in [(GPU, GROUP), (COFFEE, GROUP), (HIDDEN, OTHER), ("显卡风扇在私聊买的", PRIVATE)] + [
            (f"假想话题 {i}", GROUP) for i in range(16)
        ]:
            result = await self.memory.ingest_summary(text=text, session_id=sid)
            assert result["ok"]

    async def message(self, text: str, sid: str = GROUP, user: str = "103") -> None:
        self.index += 1
        platform, kind, target = parse_session_id(sid)
        await self.fm.ingest_event(
            InboundEvent(
                session_id=sid,
                platform=platform,
                chat_type=kind,
                target_id=target,
                sender_id=user,
                sender_name=user,
                platform_msg_id=str(self.index),
                plain_text=text,
                pure_text=text,
            )
        )

    async def wait(self, sid: str = GROUP, *, cold: bool = False) -> str:
        async def call(name: str, args: dict[str, Any]) -> dict[str, Any]:
            content = await self.proto.call_tool(
                name=name, grant=self.grant, arguments=args, cancel_event=asyncio.Event()
            )
            assert isinstance(content[0], types.TextContent)
            return json.loads(content[0].text)

        payload = await call("wait_events", {"session_id": sid, "timeout_seconds": 2})
        assert payload["status"] == "events", payload
        result = format_turn_message(
            session_id=sid,
            chat_type=parse_session_id(sid)[1],
            batch_payload=payload,
            attached_image_files=[],
            is_first_turn=cold,
        )
        settled = await call(
            "plan_reply",
            {
                "batch_id": payload["batch_id"],
                "action": "silence",
                "wait_after_action": False,
            },
        )
        assert settled["ok"], settled
        return result


@pytest.fixture
async def chat(tmp_path: Path) -> AsyncIterator[Chat]:
    env = Chat(tmp_path)
    try:
        yield env
    finally:
        await env.proto.close()
        await env.memory.stop()
        await env.fm.stop_all()
        await env.images.close()
        env.db.close()
        unbind_host_ports()


async def test_group_topic_graph_real_mcp_cold_hot_switch(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    # The original input strategy still has to isolate the two conversations before encoding.
    await chat.cm.update({"memory": {"topic_graph_input": "filtered"}})
    await chat.seed()
    fallback = AsyncMock(wraps=chat.memory.search_memory)
    monkeypatch.setattr(chat.memory, "search_memory", fallback)
    kernel = chat.memory._kernel
    assert kernel is not None
    embedding = cast(EmbeddingAPIAdapter | None, kernel.embedding_manager)
    assert embedding is not None
    encode = AsyncMock(wraps=embedding.encode_batch)
    monkeypatch.setattr(embedding, "encode_batch", encode)
    await chat.message("显卡风扇噪音太大")
    await chat.message("咖啡店营业吗", user="104")
    await chat.message("然后呢")
    first = await chat.wait(cold=True)
    fallback.assert_not_awaited()
    encode.assert_any_await(["显卡风扇噪音太大", "然后呢"])
    assert chat.memory._recent_chat_search.retriever is not None
    assert GPU in first and COFFEE not in first and HIDDEN not in first and "私聊买的" not in first
    second = await chat.memory.retrieve_recent_chat_context(
        session_id=GROUP,
        messages=["显卡风扇噪音太大", "然后呢"],
        window_size=12,
        limit=4,
    )
    assert second is not None and second["hits"][0]["text"] == GPU
    encode.reset_mock()
    await chat.message("那怎么办")
    assert GPU in await chat.wait()
    encode.assert_not_awaited()
    await chat.message("咖啡馆今晚见吗")
    assert GPU not in await chat.wait()
    await chat.message("显卡风扇还响")
    assert GPU in await chat.wait()
    fallback.assert_not_awaited()

    chat.memory.clear_delivered_profiles(GROUP)
    await chat.message("咖啡馆什么时候见？")
    switched = await chat.wait()
    assert COFFEE in switched and GPU not in switched
    await chat.message("显卡风扇噪音", OTHER)
    other = await chat.wait(OTHER, cold=True)
    assert HIDDEN in other and GPU not in other and COFFEE not in other
    fallback.assert_not_awaited()


async def test_full_window_default_and_live_mode_changes(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    await chat.seed()
    kernel = chat.memory.kernel
    assert kernel is not None and kernel.embedding_manager is not None
    encode = AsyncMock(wraps=kernel.embedding_manager.encode_batch)
    monkeypatch.setattr(kernel.embedding_manager, "encode_batch", encode)
    long_text = "昨天去医院了" + "路上堵车" * 70
    await chat.message(long_text)
    await chat.message("检查结果出来了吗？", user="104")
    await chat.message("医生说问题不大，显卡风扇现在还响")
    first = await chat.wait(cold=True)
    encode.assert_any_await([long_text, "检查结果出来了吗？", "医生说问题不大，显卡风扇现在还响"])
    assert GPU in first and HIDDEN not in first and "私聊买的" not in first
    encode.reset_mock()
    await chat.message("那怎么办")
    assert GPU in await chat.wait()
    encode.assert_not_awaited()
    await chat.cm.update({"memory": {"topic_graph_input": "filtered"}})
    await chat.message("显卡风扇还响")
    filtered = await chat.wait()
    encode.assert_any_await(["医生说问题不大，显卡风扇现在还响", "显卡风扇还响"])
    assert GPU in filtered and HIDDEN not in filtered
    encode.reset_mock()
    await chat.cm.update({"memory": {"topic_graph_input": "window", "heuristic_recall_window_size": 3}})
    await chat.message("显卡风扇怎么修")
    restored = await chat.wait()
    encode.assert_any_await(["那怎么办", "显卡风扇还响", "显卡风扇怎么修"])
    assert GPU in restored and HIDDEN not in restored and chat.memory.kernel is kernel


async def test_window_can_answer_follow_up_without_lexical_parent(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    await chat.seed()
    kernel = chat.memory.kernel
    assert kernel is not None and kernel.embedding_manager is not None
    encode = AsyncMock(wraps=kernel.embedding_manager.encode_batch)
    monkeypatch.setattr(kernel.embedding_manager, "encode_batch", encode)
    await chat.message("显卡风扇噪音太大", user="104")
    await chat.message("那怎么办", user="105")
    prompt = await chat.wait(cold=True)
    encode.assert_any_await(["显卡风扇噪音太大", "那怎么办"])
    assert GPU in prompt and HIDDEN not in prompt


async def test_window_expands_beyond_64_without_widening_visibility(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    await chat.seed()
    await chat.message("显卡风扇噪音")
    assert GPU in await chat.wait(cold=True)
    kernel = chat.memory.kernel
    assert kernel is not None and kernel.embedding_manager is not None
    encode = AsyncMock(wraps=kernel.embedding_manager.encode_batch)
    monkeypatch.setattr(kernel.embedding_manager, "encode_batch", encode)
    chat.memory.clear_delivered_profiles(GROUP)
    await chat.cm.update({"memory": {"heuristic_recall_window_size": 68}})
    expected = [f"显卡风扇转速记录{i}" for i in range(67)]
    with chat.db.session() as session:
        for i, line in enumerate(expected):
            session.add(MessageRecord(session_id=GROUP, sender_id="104", platform_msg_id=f"r{i}", plain_text=line))
        for kind in ("recalled", "self", "command", "notify", "game"):
            session.add(MessageRecord(
                session_id=GROUP, sender_id="105", platform_msg_id=f"hidden-{kind}", plain_text=f"不可见的咖啡消息{kind}",
                recalled=kind == "recalled", is_self=kind == "self", is_command=kind == "command",
                is_notify=kind == "notify", domain="example_game" if kind == "game" else "real_chat",
            ))
    await chat.message("显卡风扇再测一次")
    result = await chat.wait()
    encode.assert_any_await([*expected, "显卡风扇再测一次"])
    assert GPU in result and COFFEE not in result and HIDDEN not in result


@pytest.mark.parametrize("budget", [0, 1])
async def test_group_topic_snapshot_restart_and_corruption(chat: Chat, tmp_path: Path, budget: int) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    cfg = chat.cm.config.memory
    cfg.paragraph_index_cache_mib = cfg.graph_index_cache_mib = budget
    cfg.topic_index_snapshot = True
    cfg.topic_build_scratch_dir = str(scratch)
    await chat.seed()
    manager = chat.memory._recent_chat_search
    assert manager.retriever is None
    kernel = chat.memory._kernel
    assert kernel is not None and kernel.metadata_store is not None
    db = kernel.metadata_store.get_db_path()
    path = db.with_name(db.name + ".topic-index.npz")
    assert not path.exists()

    async def retrieve() -> float:
        # Kernel startup deliberately returns before its background fingerprint probe.
        live = chat.memory._kernel
        assert live is not None
        async with asyncio.timeout(10):
            while not live._runtime_capabilities["vector_read"] or live._vector_rebuild_lock.locked():
                await asyncio.sleep(0.01)
        result = await chat.memory.retrieve_recent_chat_context(
            session_id=GROUP, messages=["显卡风扇"], window_size=20, limit=3
        )
        assert result is not None
        assert result["hits"][0]["text"] == GPU
        return result["hits"][0]["score"]

    score = await retrieve()
    assert path.is_file()
    stamp = path.stat().st_mtime_ns
    assert not list(scratch.iterdir())
    await chat.memory.stop()
    assert manager.retriever is None and not manager._pending
    await chat.memory.start()
    assert manager.retriever is None
    assert await retrieve() == pytest.approx(score)
    assert path.stat().st_mtime_ns == stamp
    await chat.memory.stop()
    path.write_bytes(b"not a valid numeric snapshot")
    await chat.memory.start()
    assert await retrieve() == pytest.approx(score)
    assert path.read_bytes()[:2] == b"PK"
    assert not list(scratch.iterdir())


async def test_topic_slow_encode_finishes_off_path_and_stop_cancels(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await chat.seed()
    kernel = chat.memory._kernel
    assert kernel is not None
    embedding = cast(EmbeddingAPIAdapter | None, kernel.embedding_manager)
    assert embedding is not None
    manager = chat.memory._recent_chat_search
    gate = asyncio.Event()
    entered = asyncio.Event()
    original = embedding.encode_batch

    async def slow(texts: list[str]) -> Any:
        entered.set()
        await gate.wait()
        return await original(texts)

    async def request() -> dict[str, Any] | None:
        return await chat.memory.retrieve_recent_chat_context(
            session_id=GROUP, messages=["显卡风扇"], window_size=20, limit=2
        )

    monkeypatch.setattr(embedding, "encode_batch", slow)
    assert await request() is None
    assert entered.is_set()
    task = manager._pending[GROUP]
    assert await request() is None and manager._pending[GROUP] is task
    gate.set()
    await asyncio.wait_for(task, 10)
    assert not manager._pending
    assert manager.retriever is not None and manager.retriever._cached_index is not None
    index = manager.retriever._cached_index
    switched = await chat.memory.retrieve_recent_chat_context(
        session_id=GROUP, messages=["咖啡馆"], window_size=20, limit=2
    )
    assert switched is not None and switched["hits"][0]["text"] == COFFEE
    assert manager.retriever._cached_index is index
    gate.clear()
    entered.clear()
    assert await request() is None
    assert entered.is_set()
    stopping = manager._pending[GROUP]
    await asyncio.wait_for(chat.memory.stop(), 10)
    assert stopping.cancelled() and not manager._pending and manager.retriever is None


async def test_topic_graph_unavailable_private_and_retraction(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    await chat.seed()
    fallback = AsyncMock(wraps=chat.memory.search_memory)
    monkeypatch.setattr(chat.memory, "search_memory", fallback)
    await chat.message("显卡风扇", PRIVATE)
    private_prompt = await chat.wait(PRIVATE, cold=True)
    assert "私聊买的" in private_prompt and GPU not in private_prompt and HIDDEN not in private_prompt
    assert chat.memory._recent_chat_search.retriever is None
    fallback.assert_awaited_once()
    await chat.message("显卡风扇")
    assert GPU in await chat.wait(cold=True)
    kernel = chat.memory._kernel
    assert kernel is not None and kernel.metadata_store is not None
    with monkeypatch.context() as patch:
        patch.setitem(kernel._runtime_capabilities, "graph", False)
        await chat.message("然后呢")
        assert GPU in await chat.wait()
    with kernel.metadata_store.transaction() as conn:
        conn.execute("UPDATE paragraphs SET is_deleted=1 WHERE content=?", (GPU,))
    await chat.message("那怎么办")
    assert GPU not in await chat.wait()
    fallback.assert_awaited_once()
    chat.memory.clear_delivered_profiles(GROUP)
    with monkeypatch.context() as patch:
        patch.setitem(kernel._runtime_capabilities, "graph", False)
        await chat.message("咖啡馆")
        prompt = await chat.wait()
        assert COFFEE in prompt and GPU not in prompt
    assert fallback.await_count == 2
    chat.memory.clear_delivered_profiles(GROUP)
    retriever = chat.memory._recent_chat_search.retriever
    assert retriever is not None
    with monkeypatch.context() as patch:
        patch.setattr(retriever, "retrieve_from_messages", AsyncMock(side_effect=RuntimeError("offline")))
        await chat.message("咖啡馆营业吗")
        prompt = await chat.wait()
        assert COFFEE in prompt and GPU not in prompt
    assert fallback.await_count == 3


async def test_runtime_budget_switching_keeps_memory_and_scoped_batch(chat: Chat) -> None:
    chat.cm.register_reload_callback(chat.memory.on_config_reload)
    await chat.seed()
    for i in range(48):
        result = await chat.memory.ingest_summary(text=f"离线补充资料 {i}", session_id=GROUP)
        assert result["ok"]
    for para, graph in [(0, 0), (1, 0), (1, 2), (0, 2), (0, 0)]:
        if para or graph or chat.cm.config.memory.graph_index_cache_mib:
            previous = chat.memory.kernel
            await chat.cm.update({"memory": {"paragraph_index_cache_mib": para, "graph_index_cache_mib": graph}})
            assert chat.memory.kernel is not previous
        kernel = chat.memory.kernel
        assert kernel is not None and kernel.metadata_store is not None
        async with asyncio.timeout(12):
            while not kernel._runtime_capabilities["vector_read"] or kernel._vector_rebuild_lock.locked():
                await asyncio.sleep(.01)
        paragraphs, nodes = kernel.paragraph_vector_store, kernel.graph_vector_store
        assert paragraphs is not None and nodes is not None
        assert paragraphs.index_cache_bytes == para * 1024**2
        assert nodes.index_cache_bytes == graph * 1024**2
        assert kernel.metadata_store.cache_kib == (8192 if para else 64000)
        assert paragraphs.warmup_index(force_train=True)["trained"]
        assert (type(paragraphs._index).__name__ == "WindowedSQ8") == bool(para)
        batches = AsyncMock(wraps=chat.memory.search_memory)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(chat.memory, "search_memory", batches)
            await chat.message("显卡风扇噪音太大")
            await chat.message("显卡风扇怎么办")
            prompt = await chat.wait(cold=True)
            assert GPU in prompt and HIDDEN not in prompt and "私聊买的" not in prompt
            batches.assert_not_awaited()
        assert chat.memory.kernel is kernel


@pytest.mark.parametrize("budget", [0, 1])
async def test_topic_real_relation_links_and_incremental_index(chat: Chat, budget: int) -> None:
    chat.cm.config.memory.paragraph_index_cache_mib = budget
    chat.cm.config.memory.graph_index_cache_mib = budget
    await chat.seed()
    kernel = chat.memory._kernel
    assert kernel is not None
    inserted = await kernel.ingest_summary(
        external_id="relation-fixture",
        chat_id=GROUP,
        text="季风号由远航队维护",
        relations=[{"subject": "季风号", "predicate": "由", "object": "远航队"}],
    )
    paragraph, relation = inserted["stored_ids"]
    # Seed the relation embedding explicitly, as background encoding can lag behind ingestion.
    nodes = kernel.graph_vector_store
    assert nodes is not None
    key = f"relation:{relation}"
    if not nodes.get_vectors([key]):
        nodes.add(np.eye(1, 32, 4, dtype=np.float32), [key])
    assert key in nodes.get_vectors([key])
    # Grow the graph pool past the SQ8 training threshold without inventing new links.
    nodes.add(np.random.default_rng(55).standard_normal((64, 32), dtype=np.float32),
              [f"entity:other{i}" for i in range(64)])
    assert nodes.warmup_index(force_train=True)["trained"]
    assert (type(nodes._index).__name__ == "WindowedSQ8") == bool(budget)
    result = await chat.memory.retrieve_recent_chat_context(
        session_id=GROUP, messages=["显卡风扇"], window_size=8, limit=4
    )
    assert result is not None and result["hits"][0]["text"] == GPU
    engine = chat.memory._recent_chat_search.retriever
    assert engine is not None
    graph = engine._cached_index
    assert graph is not None and relation in graph.rel_hash_to_idx
    assert {"季风号", "远航队"} <= set(graph.node_names)
    assert graph.paragraph_relation_matrix[graph.paragraph_hash_to_idx[paragraph], graph.rel_hash_to_idx[relation]] > 0
    assert graph.norm_propagation.nnz > 0
    more = await chat.memory.ingest_summary(text="新增的一条历史记录", session_id=GROUP)
    assert more["ok"]
    updated = await chat.memory.retrieve_recent_chat_context(
        session_id=GROUP, messages=["显卡风扇"], window_size=8, limit=4
    )
    assert updated is not None and updated["hits"][0]["text"] == GPU
    current = engine._cached_index
    assert current is not None and current.incremental_update_count == 1 and current.full_build_count == 1
    assert len(current.paragraph_hashes) == len(graph.paragraph_hashes) + 1
    # Equal member counts and file sizes cannot prove stability during a solve.
    vectors = engine.paragraph_vector_store
    version = vectors.vector_source_version()
    assert vectors.delete([paragraph]) == 1
    assert vectors.restore([paragraph]) == 1
    assert vectors.vector_source_version() != version


def test_graph_window_preserves_more_than_three_related_messages_without_expanding_legacy_query() -> None:
    from maibot_mcp.memory.recent_topic import TopicLine, recent_query

    relevant = [TopicLine("103", str(i), "", f"显卡风扇第{i}次测温") for i in range(8)]
    other = TopicLine("104", "coffee", "", "咖啡馆营业吗")
    followup = TopicLine("103", "9", "", "然后呢")
    history = [*relevant, other, followup]
    original, _ = recent_query([followup], history)
    window: list[str] = []
    fallback, _ = recent_query([followup], history, messages=window)
    assert fallback == original
    assert window == [line.text for line in relevant] + [followup.text]
    assert len(" ".join(window)) <= 260
