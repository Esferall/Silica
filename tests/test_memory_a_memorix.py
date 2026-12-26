"""Integration tests for Milestone 2: vendored A_Memorix (schema v26) via 6 Host Ports."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
from mcp.types import TextContent
from PIL import Image
import pytest

import asyncio
import json
import time

from maibot_mcp.core.config import ConfigManager, ModelProviderConfig, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import PersonRecord
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.host_ports import unbind_host_ports
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent, InboundImage, make_session_id
from maibot_mcp.webui.app import create_webui_app


def _deterministic_vec(seed_text: str, dim: int = 32) -> List[float]:
    """Deterministic semantic-bucket vector so related test queries exceed dense similarity threshold."""
    vec = [0.01] * dim
    concepts = {
        "抹茶": 0,
        "拿铁": 0,
        "小书屋": 1,
        "聚餐": 1,
        "周末": 1,
        "蓝色": 2,
        "背景": 2,
        "海报": 2,
        "图片": 2,
    }
    matched = False
    for kw, bucket in concepts.items():
        if kw in seed_text:
            vec[bucket] += 4.0
            matched = True
    if not matched:
        digest = sha256(seed_text.encode("utf-8")).digest()
        vec[3 + (digest[0] % (dim - 3))] += 4.0
    norm = sum(v * v for v in vec) ** 0.5
    return [v / norm for v in vec]


class StubOpenAIClient(OpenAICompatClient):
    """Deterministic local stub for OpenAI-compatible chat, embedding, image_embedding, and VLM."""

    def __init__(self, config_manager: ConfigManager, *, dim: int = 32) -> None:
        super().__init__(config_manager)
        self.dim = dim
        self.chat_calls: List[str] = []
        self.vlm_calls: int = 0

    async def chat_completion(
        self,
        task_name: str,
        messages: List[Dict[str, Any]],
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[Dict[str, Any]] = None,
    ) -> str:
        _ = (temperature, max_tokens, response_format)
        self.chat_calls.append(task_name)
        return "小舟同学喜欢在周末喝抹茶拿铁，并打算和朋友去小书屋聚餐。"

    async def create_embeddings(self, task_name: str, texts: List[str]) -> List[List[float]]:
        _ = task_name
        return [_deterministic_vec(t, self.dim) for t in texts]

    async def create_image_embedding(
        self,
        task_name: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
    ) -> List[float]:
        _ = (task_name, mime_type)
        with Image.open(BytesIO(image_bytes)) as img:
            rgb = img.convert("RGB").resize((4, 4))
            pixels = list(rgb.get_flattened_data())
        r = sum(p[0] for p in pixels) / (len(pixels) * 255.0)
        g = sum(p[1] for p in pixels) / (len(pixels) * 255.0)
        b = sum(p[2] for p in pixels) / (len(pixels) * 255.0)
        vec = [0.05] * self.dim
        vec[0] = r + 0.1
        vec[1] = g + 0.1
        vec[2] = b + 0.1
        norm = sum(v * v for v in vec) ** 0.5
        return [v / norm for v in vec]

    async def describe_image(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        prompt: str = "",
        task_name: str = "vlm",
    ) -> str:
        _ = (image_bytes, mime_type, prompt, task_name)
        self.vlm_calls += 1
        return "一张蓝色背景的像素测试海报图"


def _make_event(
    *,
    session_id: str,
    target_id: str,
    msg_id: str,
    text: str,
    sender_id: str = "1000000001",
    sender_name: str = "小舟同学",
    images: Optional[List[InboundImage]] = None,
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type="private",
        target_id=target_id,
        display_name=f"{sender_name}的私聊",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        images=images or [],
        timestamp=now,
        received_at=now,
    )


async def test_a_memorix_sparse_boot_search_and_person_profile(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    with db.session() as s:
        s.add(
            PersonRecord(
                person_id="qq:1000000001",
                platform="qq",
                user_id="1000000001",
                nickname="小舟同学",
                cardname="小帆",
                profile_summary="喜欢二次元和抹茶拿铁",
            )
        )
    llm = OpenAICompatClient(cm)
    fm = FocusManager(cm, db)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    try:
        await ms.start()
        st = ms.status()
        assert st["state"] == "ready"
        assert str(tmp_path) in st["data_dir"]

        ing = await ms.ingest_summary(
            text="小舟同学最喜欢喝抹茶拿铁，周末常去小书屋聚餐。",
            session_id="qq:private:1000000001",
            participants=["小舟同学"],
        )
        assert ing["ok"] is True

        srch = await ms.search_memory("抹茶拿铁", session_id="qq:private:1000000001", limit=5)
        assert srch["ok"] is True
        assert len(srch["hits"]) >= 1
        assert "抹茶拿铁" in srch["hits"][0]["text"]

        prof = await ms.get_person_profile("小舟同学", session_id="qq:private:1000000001")
        assert prof["ok"] is True
        assert prof["person_id"] == "qq:1000000001"
        assert "抹茶拿铁" in prof["summary"]

        assert ms.status()["stats"]["paragraphs"] >= 1
    finally:
        await ms.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
        unbind_host_ports()


async def test_a_memorix_hybrid_vector_offline_summary_image_memory_and_mcp_preinject(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.memory.llm_executor = "api"
    cfg.memory.embedding_dimension = 32
    cfg.memory.ingest_message_threshold = 3
    cfg.models.providers = [
        ModelProviderConfig(name="mock", base_url="http://127.0.0.1:9999/v1", api_key="sk-secret-key-999")
    ]
    cfg.models.memory = ModelTaskConfig(provider="mock", model="mock-chat")
    cfg.models.embedding = ModelTaskConfig(provider="mock", model="mock-emb", dimension=32)
    cfg.models.image_embedding = ModelTaskConfig(provider="mock", model="mock-img-emb", dimension=32)
    cfg.models.vlm = ModelTaskConfig(provider="mock", model="mock-vlm")
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    llm = StubOpenAIClient(cm, dim=32)
    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
        bot_qq_getter=lambda: "3000000001",
    )
    fm.register_post_ingest_hook(ms.on_inbound_event)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(
        name="mem-agent",
        focus_group_id="default",
        allowed_chat_type="private",
        allowed_session_ids=[make_session_id("private", "1000000001")],
    )
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=ms,
    )
    proto.register_pre_injection_hook(ms.build_pre_injections)

    try:
        await ms.start()
        assert ms.status()["state"] == "ready"
        assert ms.status()["models_configured"]["embedding"] is True

        # 1. Verify MCP exposes all 9 tools (6 Milestone-1 + 3 Milestone-2 memory tools)
        tool_names = {t.name for t in proto.tool_definitions(grant)}
        assert {"search_memory", "search_person_profile", "search_image_memory"} <= tool_names

        # 2. Offline message ingestion + background summary commit (with zero Agent connected!)
        sid = make_session_id("private", "1000000001")
        for idx, body in enumerate(["周末去不去小书屋？", "我想顺路买杯抹茶拿铁", "好耶那就周六见"]):
            await fm.ingest_event(_make_event(session_id=sid, target_id="1000000001", msg_id=f"pm_{idx}", text=body))

        committed = await ms.run_summary_pass_once()
        assert committed == 1
        assert "memory" in llm.chat_calls

        # 3. Offline background image memory + VLM description
        sample_img_path = tmp_path / "sample.png"
        Image.new("RGB", (64, 64), (20, 80, 220)).save(sample_img_path, format="PNG")
        img_event = _make_event(
            session_id=sid,
            target_id="1000000001",
            msg_id="pm_img",
            text="[图片#0]",
            images=[InboundImage(index=0, local_path=str(sample_img_path), summary="测试图")],
        )
        await ms._process_single_image(img_event, img_event.images[0])
        assert llm.vlm_calls == 1

        # 4. MCP tool calls: search_memory & search_image_memory
        sm_res = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="search_memory",
                    arguments={"query": "抹茶拿铁", "session_id": sid, "limit": 5},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert sm_res["ok"] is True
        assert any("抹茶拿铁" in h["text"] for h in sm_res["hits"])

        im_res = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="search_image_memory",
                    arguments={"query": "蓝色背景", "session_id": sid, "limit": 5},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert im_res["ok"] is True
        assert any("蓝色背景" in h["text"] for h in im_res.get("hits", []))

        # 5. wait_events automatic pre_injections delivers relevant memories!
        wait_payload = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"timeout_seconds": 2},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert wait_payload["status"] == "events"
        assert "memories" in wait_payload["pre_injections"]
        assert len(wait_payload["pre_injections"]["memories"]) >= 1

        # 6. WebUI memory endpoints & provider secret preservation
        mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
        app = create_webui_app(
            config_manager=cm,
            db=db,
            onebot=snow,
            focus_manager=fm,
            grants=grants,
            mcp_server=mcp_server,
            memory_service=ms,
            llm_client=llm,
        )
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        assert client.get("/api/memory/status").json()["state"] == "ready"
        web_srch = client.post("/api/memory/search", json={"query": "小书屋", "limit": 5}).json()
        assert web_srch["ok"] is True
        assert len(web_srch["hits"]) >= 1

        # Masked provider api_key must NOT overwrite original secret on PUT /api/config
        pub_cfg = client.get("/api/config").json()["config"]
        assert "***" in pub_cfg["models"]["providers"][0]["api_key"]
        put_res = client.put("/api/config", json={"models": {"providers": pub_cfg["models"]["providers"]}})
        assert put_res.status_code == 200
        assert cm.config.models.providers[0].api_key == "sk-secret-key-999"
    finally:
        await ms.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
        unbind_host_ports()


@pytest.mark.parametrize("action", ["stored", "source", "both", "injection", "blocked", "ambiguous"])
async def test_image_memory_after_normalization_and_eviction(tmp_path: Path, action: str) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.llm_executor = "api"
    cfg.memory.embedding_dimension = 32
    cfg.memory.cross_chat_recall_enabled = False
    cfg.models.providers = [ModelProviderConfig(name="fake", base_url="http://127.0.0.1:9999/v1", api_key="fixture")]
    cfg.models.embedding = ModelTaskConfig(provider="fake", model="fixture-text", dimension=32)
    cfg.models.image_embedding = ModelTaskConfig(provider="fake", model="fixture-image", dimension=32)
    cfg.models.vlm = ModelTaskConfig(provider="fake", model="fixture-vlm")
    cm.save_sync(cfg)
    sid, peer = "qq:private:1000000001", "qq:private:1000000002"
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    client = StubOpenAIClient(cm)
    ms = MemoryService(
        config_manager=cm, db=db, llm_client=client, focus_manager=fm, image_pipeline=pipe,
        bot_qq_getter=lambda: "3000000001",
    )
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(
        name="image-lookup", focus_group_id="default", allowed_chat_type="private", allowed_session_ids=[sid],
    )
    proto = McpProtocolService(
        config_manager=cm, db=db, focus_manager=fm, onebot=OneBotClient(cm, on_event=fm.ingest_event),
        image_pipeline=pipe, memory_service=ms,
    )
    source = tmp_path / "test-image.png"
    Image.new("RGB", (64, 40), (20, 80, 220)).save(source)
    original = sha256(source.read_bytes()).hexdigest()

    def received(mid: str) -> InboundEvent:
        return _make_event(
            session_id=sid, target_id="1000000001", msg_id=mid, text="[图片#0]",
            images=[InboundImage(index=0, local_path=str(source), summary="测试图")],
        )

    async def query(digest: str, chat: str = sid) -> dict[str, Any]:
        blocks = await proto.call_tool(
            grant=grant, name="search_image_memory", arguments={"session_id": chat, "image_sha256": digest},
            cancel_event=asyncio.Event(),
        )
        assert isinstance(blocks[0], TextContent)
        return json.loads(blocks[0].text)

    try:
        await ms.start()
        event = received("p1")
        parsed = await ms._process_single_image(event, event.images[0])
        assert parsed and parsed["sha256"] == original and client.vlm_calls == 1
        cache = Path(parsed["local_path"])
        normalized = sha256(cache.read_bytes()).hexdigest()
        assert normalized != original
        first = await query(original)
        assert first["ok"] and first["result"]["hits"][0]["content_hash"] == normalized
        if action == "blocked":
            assert not (await query(original, peer))["ok"]
            hidden_cached = await ms.search_image_memory(image_sha256=original, session_id=peer)
            assert not hidden_cached["ok"] and normalized not in json.dumps(hidden_cached)
            cm.config.memory.chat_filter.enabled = True
            cm.config.memory.chat_filter.chats = [sid]
            assert not (await query(original))["ok"]
            return
        cache.unlink()
        if action == "ambiguous":
            # These are synthetic metadata labels for two unrelated assets.
            # Both agree with a short input. Only the full key identifies one.
            assert ms._kernel is not None
            for i, payload in enumerate((source.read_bytes(), _fixture_png()), start=1):
                link = f"chat:{sid}:pair:{i}"
                added = await ms._kernel.image_memory(
                    action="ingest", image_bytes=payload, chat_id=sid, external_ref=link, message_id="pair",
                )
                assert added["success"]
                saved = await ms.commit_image_caption(
                    image_sha256="f" * 16 + str(i) * 48, description=f"测试记录{i}", session_id=sid,
                    platform_msg_id="pair", external_ref=link,
                )
                assert saved["ok"]
            conflict = await query("f" * 16)
            assert not conflict["ok"] and "前缀" in conflict["error"]
            precise = await query("f" * 16 + "1" * 48)
            assert precise["ok"] and precise["result"]["hits"][0]["content_hash"] == original
            return
        if action == "both":
            assert ms._kernel is not None
            direct = await ms._kernel.image_memory(
                action="ingest", image_bytes=source.read_bytes(), chat_id=sid,
                external_ref=f"chat:{sid}:p0:0", message_id="p0", user_statement="未压缩的底稿",
            )
            assert direct["success"] and direct["content_hash"] == original
            for term in (original, original[:16]):
                answer = await query(term)
                assert answer["ok"], answer
                best = answer["result"]["hits"][0]
                assert best["content_hash"] == original and best["match_kind"] == "exact_hash"
                assert "未压缩的底稿" in json.dumps(best, ensure_ascii=False)
            return
        if action == "injection":
            current = received("p2")
            current.images[0].sha256 = original
            batch = FocusBatch("id", "default", time.time(), time.time() + 30, [current], {}, {})
            injected = await ms.build_pre_injections(batch)
            items = injected["image_memories"]
            assert any(it["match_kind"] == "同一图片" and "海报" in it["text"] for it in items)
            await ms._process_single_image(current, current.images[0])
            fresh = await ms.build_pre_injections(batch)
            assert fresh["image_memories"] == items
            batch.recalled_msg_ids.add((sid, "p2"))
            assert "image_memories" not in await ms.build_pre_injections(batch)
            return
        await ms.stop()
        await ms.start()
        key = original if action == "source" else normalized
        hits: list[dict[str, Any]] = []
        for term in (key, key[:16], key.upper()):
            actual = await query(term)
            assert actual["ok"], actual
            hits = actual["result"]["hits"]
            assert hits[0]["match_kind"] == "exact_hash" and hits[0]["content_hash"] == normalized
            assert all(o["chat_id"] == sid for o in hits[0]["occurrences"])
            assert "海报" in json.dumps(hits, ensure_ascii=False)
            hidden = await ms.search_image_memory(session_id=peer, image_sha256=term)
            assert not hidden["ok"] and normalized not in json.dumps(hidden)
        assert not (await query("e" * 64))["ok"]
        assert not cache.exists()
        assert ms._kernel is not None
        deleted = await ms._kernel.image_memory(
            action="delete_occurrence", occurrence_id=hits[0]["occurrences"][0]["occurrence_id"],
        )
        assert deleted["success"]
        assert not (await query(key))["ok"]
    finally:
        await proto.close()
        await ms.stop()
        await fm.stop_all()
        await pipe.close()
        db.close()
        unbind_host_ports()


def _fixture_png() -> bytes:
    data = BytesIO()
    Image.new("RGB", (20, 40), (160, 20, 40)).save(data, format="PNG")
    return data.getvalue()
