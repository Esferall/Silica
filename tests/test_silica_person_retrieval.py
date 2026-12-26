"""Stable-person retrieval against isolated episodes and real paragraph evidence."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from maibot_mcp.memory.a_memorix.core.embedding.api_adapter import EmbeddingAPIAdapter
from maibot_mcp.memory.a_memorix.core.runtime.models import KernelSearchRequest
from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

GROUP = "qq:group:70001"
PRIVATE = "qq:private:10001"
PERSON = "qq:10001"
OTHER = "qq:100010"


@pytest.fixture
async def kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SDKMemoryKernel]:
    async def detect(self: Any) -> int:
        await asyncio.Event().wait()
        return 32

    async def encode(self: Any, texts: str | list[str], **kwargs: Any) -> np.ndarray:
        shape = (32,) if isinstance(texts, str) else (len(texts), 32)
        return np.ones(shape, dtype=np.float32)

    monkeypatch.setattr(EmbeddingAPIAdapter, "_detect_dimension", detect)
    monkeypatch.setattr(EmbeddingAPIAdapter, "encode", encode)
    instance = SDKMemoryKernel(
        plugin_root=tmp_path,
        config={
            "storage": {"data_dir": str(tmp_path / "memory")},
            "embedding": {"dimension": 32},
            "image_memory": {"enabled": False},
            "retrieval": {"sparse": {"enabled": False}},
            "episode": {"generation_enabled": False},
        },
    )
    await instance.initialize()
    try:
        yield instance
    finally:
        await instance.shutdown()


def _seed(
    kernel: SDKMemoryKernel,
    label: str,
    ids: list[str],
    *,
    chat: str = GROUP,
    nickname: str = "阿澈",
    also: str = "",
) -> str:
    store = kernel.metadata_store
    assert store is not None
    source = f"chat_summary:{chat}"
    key = store.add_paragraph(
        content=f"{label}，讨论了天文台。",
        source=source,
        metadata={"chat_id": chat, "person_ids": ids, "participants": [nickname]},
        time_meta={"event_time": 1760000000.0},
    )
    vectors = kernel._paragraph_store()
    assert vectors is not None
    vectors.add(vectors=np.ones((1, 32), dtype=np.float32), ids=[key])
    store.upsert_episode(
        {
            "episode_id": label,
            "title": "天文台",
            "summary": f"天文台活动 {label}",
            "source": source,
            "participants": [nickname],
            "event_time_start": 1760000000.0,
            "evidence_ids": [key, also] if also else [key],
        }
    )
    store.bind_episode_paragraphs(label, [key, also] if also else [key])
    return key


async def _find(
    kernel: SDKMemoryKernel, person: str = PERSON, chat: str = GROUP, **opts: Any
) -> dict[str, Any]:
    request = KernelSearchRequest(
        chat_id=chat, person_id=person, mode=opts.pop("mode", "episode"), limit=10, **opts
    )
    result = await kernel.search_memory(request)
    assert "error" not in result, result.get("error")
    return result


def _labels(result: dict[str, Any]) -> set[str]:
    return {item["episode_id"] for item in result["hits"]}


async def test_episode_exact_identity_cold_warm_switch_and_rename(kernel: SDKMemoryKernel) -> None:
    _seed(kernel, "旧名", [PERSON])
    _seed(kernel, "同名", [OTHER])
    _seed(kernel, "改名", [PERSON], nickname="阿星")
    _seed(kernel, "仅昵称", [], nickname=PERSON)
    _seed(kernel, "私聊内容", [PERSON], chat=PRIVATE)

    assert _labels(await _find(kernel, "")) == {"旧名", "同名", "改名", "仅昵称"}
    assert _labels(await _find(kernel, "阿澈")) == {"旧名", "同名"}
    assert _labels(await _find(kernel)) == {"旧名", "改名"}
    assert _labels(await _find(kernel, OTHER)) == {"同名"}
    assert _labels(await _find(kernel, chat=PRIVATE)) == {"私聊内容"}
    assert not _labels(await _find(kernel, "qq:1000"))
    again = await _find(kernel, query="天文台")
    assert _labels(again) == {"旧名", "改名"}
    assert "私聊内容" not in again["summary"] and "同名" not in again["summary"]
    assert _labels(await _find(kernel, shared_chat_ids=[PRIVATE])) == {"旧名", "改名", "私聊内容"}


async def test_mixed_scope_and_deleted_evidence_fail_closed(kernel: SDKMemoryKernel) -> None:
    private_key = _seed(kernel, "私聊内容", [PERSON], chat=PRIVATE)
    _seed(kernel, "混合", [OTHER], also=private_key)
    public = _seed(kernel, "本群", [PERSON])
    assert _labels(await _find(kernel, "")) == {"本群"}
    assert _labels(await _find(kernel)) == {"本群"}
    assert _labels(await _find(kernel, shared_chat_ids=[PRIVATE])) == {"本群", "混合", "私聊内容"}
    assert kernel.metadata_store is not None
    assert kernel.metadata_store.mark_as_deleted([public], "paragraph", reason="test") == 1
    assert not _labels(await _find(kernel))
    assert not _labels(await _find(kernel, query="天文台"))


async def test_participation_does_not_grant_fact_ownership(kernel: SDKMemoryKernel) -> None:
    key = _seed(kernel, "多人活动", [PERSON, OTHER])
    store = kernel.metadata_store
    assert store is not None
    store.upsert_fact_claim(
        scope_type="person", scope_id=OTHER, fact_key="hobby", value_text="喜欢观星",
        evidence_type="paragraph", evidence_id=key,
    )
    result = await _find(kernel)
    assert _labels(result) == {"多人活动"}
    assert result["hits"][0]["metadata"]["person_match"] == "source_participant"
    assert "仅关联来源" in result["summary"]
    assert store.list_current_person_fact_claims(PERSON) == []
    assert [row["value_text"] for row in store.list_current_person_fact_claims(OTHER)] == ["喜欢观星"]


@pytest.mark.parametrize("mode", ["search", "time", "hybrid", "aggregate"])
async def test_person_filter_across_retrieval_modes(kernel: SDKMemoryKernel, mode: str) -> None:
    key = _seed(kernel, "本群", [PERSON])
    _seed(kernel, f"冒名 {PERSON}", [OTHER])
    _seed(kernel, "私聊内容", [PERSON], chat=PRIVATE)
    opts: dict[str, Any] = {"mode": mode, "query": "" if mode == "time" else "天文台"}
    if mode != "search":
        opts["time_start"] = 1759990000.0
        opts["time_end"] = 1760010000.0
    found = await _find(kernel, **opts)
    assert found["hits"]
    assert all(item.get("hash") == key or item.get("episode_id") == "本群" for item in found["hits"])
    assert "冒名" not in found["summary"] and "私聊内容" not in found["summary"]
    missing = await _find(kernel, "qq:77777", **opts)
    assert missing["hits"] == [] and missing["summary"] == ""


async def test_mcp_reply_keeps_participant_context_and_scope(
    kernel: SDKMemoryKernel, tmp_path: Path
) -> None:
    import json

    from mcp.types import TextContent

    from maibot_mcp.core.config import ConfigManager
    from maibot_mcp.core.database import DatabaseManager
    from maibot_mcp.core.llm_client import OpenAICompatClient
    from maibot_mcp.focus.group_manager import FocusManager
    from maibot_mcp.mcp_gateway.auth import GrantManager
    from maibot_mcp.mcp_gateway.protocol import McpProtocolService
    from maibot_mcp.media.images import ImagePipeline
    from maibot_mcp.memory.service import MemoryService
    from maibot_mcp.onebot.client import OneBotClient

    _seed(kernel, "旧名", [PERSON])
    _seed(kernel, "多人活动", [PERSON, OTHER])
    _seed(kernel, "同名", [OTHER])
    _seed(kernel, "私聊内容", [PERSON], chat=PRIVATE)
    cfg = ConfigManager(tmp_path)
    db = DatabaseManager(cfg.data_dir / "app.sqlite3")
    try:
        focus = FocusManager(cfg, db)
        grant, _ = GrantManager(db).create_grant_sync(name="test")
        images = ImagePipeline(cfg, cfg.data_dir / "media")
        memory = MemoryService(
            config_manager=cfg, db=db, focus_manager=focus, image_pipeline=images, llm_client=OpenAICompatClient(cfg)
        )
        memory._kernel = kernel
        memory._state = "ready"
        protocol = McpProtocolService(
            config_manager=cfg, db=db, focus_manager=focus,
            onebot=OneBotClient(cfg, on_event=focus.ingest_event), image_pipeline=images,
            memory_service=memory,
        )

        async def lookup(person: str) -> dict[str, Any]:
            reply = await protocol.call_tool(
                grant=grant,
                name="search_memory",
                arguments={"session_id": GROUP, "mode": "episode", "query": "天文台", "person_id": person},
                cancel_event=asyncio.Event(),
            )
            assert isinstance(reply[0], TextContent)
            return json.loads(reply[0].text)

        first = await lookup(PERSON)
        assert first["ok"] and len(first["hits"]) == 2
        assert "私聊内容" not in str(first) and "同名" not in str(first)
        assert all("仅关联来源" in item["text"] for item in first["hits"])
        second = await lookup(OTHER)
        assert "同名" in str(second) and "旧名" not in str(second)
        again = await lookup(PERSON)
        assert first == again
    finally:
        db.close()


async def test_person_metadata_requires_arrays_and_complete_ids(kernel: SDKMemoryKernel) -> None:
    store = kernel.metadata_store
    assert store is not None
    _seed(kernel, "正常", [PERSON])
    for i, value in enumerate([PERSON, {"key": PERSON}, None, [OTHER]]):
        key = _seed(kernel, f"坏格式{i}", [])
        store.update_paragraph_metadata(key, {"chat_id": GROUP, "person_ids": value})
    assert _labels(await _find(kernel)) == {"正常"}
    assert _labels(await _find(kernel, query="天文台")) == {"正常"}
