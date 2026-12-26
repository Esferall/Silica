"""Integration tests for Milestone 3: Agent-managed learning queue, emoji stealing/FAISS, expressions, jargons, and inline image_captions."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
from PIL import Image

import asyncio
import json
import time

from maibot_mcp.core.config import ConfigManager, ModelProviderConfig, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.host_ports import unbind_host_ports
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.models import InboundEvent, InboundImage, make_session_id
from maibot_mcp.webui.app import create_webui_app


def _vec_for(text: str, dim: int = 32) -> List[float]:
    vec = [0.01] * dim
    buckets = {
        "开心": 0,
        "大笑": 0,
        "哈哈": 0,
        "猫": 1,
        "键盘": 1,
        "橘猫": 1,
        "小书屋": 2,
        "火锅": 2,
        "海滩": 3,
        "日落": 3,
    }
    hit = False
    for kw, idx in buckets.items():
        if kw in text:
            vec[idx] += 4.0
            hit = True
    if not hit:
        d = sha256(text.encode("utf-8")).digest()
        vec[4 + (d[0] % (dim - 4))] += 4.0
    norm = sum(v * v for v in vec) ** 0.5
    return [v / norm for v in vec]


class EmbeddingOnlyStubClient(OpenAICompatClient):
    """Simulates user setup: ONLY text embedding + image_embedding APIs configured; NO Chat/VLM APIs."""

    def __init__(self, config_manager: ConfigManager, *, dim: int = 32) -> None:
        super().__init__(config_manager)
        self.dim = dim

    async def chat_completion(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("在 agent 模式下不应调用外部 Chat/VLM API")

    async def describe_image(self, *args: Any, **kwargs: Any) -> str:
        raise AssertionError("在 agent 模式下不应调用外部 VLM API")

    async def create_embeddings(self, task_name: str, texts: List[str]) -> List[List[float]]:
        _ = task_name
        return [_vec_for(t, self.dim) for t in texts]

    async def create_image_embedding(
        self,
        task_name: str,
        image_bytes: bytes,
        mime_type: str = "image/jpeg",
    ) -> List[float]:
        _ = (task_name, mime_type)
        with Image.open(BytesIO(image_bytes)) as img:
            pixels = list(img.convert("RGB").resize((4, 4)).get_flattened_data())
        r = sum(p[0] for p in pixels) / (len(pixels) * 255.0)
        g = sum(p[1] for p in pixels) / (len(pixels) * 255.0)
        b = sum(p[2] for p in pixels) / (len(pixels) * 255.0)
        vec = [0.05] * self.dim
        vec[0], vec[1], vec[2] = r + 0.1, g + 0.1, b + 0.1
        norm = sum(v * v for v in vec) ** 0.5
        return [v / norm for v in vec]


class StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []

    def status(self) -> Dict[str, Any]:
        return {"enabled": False, "ws_connected": False}

    async def send_message(self, **kwargs: Any) -> Dict[str, Any]:
        self.sent.append(kwargs)
        return {"message_id": f"m_{len(self.sent)}", "segments": []}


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
        chat_type="group",
        target_id=target_id,
        display_name="小书屋测试群",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card=sender_name,
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        images=images or [],
        timestamp=now,
        received_at=now,
    )


async def test_agent_managed_learning_queue_emoji_faiss_and_jargon_preinject(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.memory.llm_executor = "agent"
    cfg.memory.embedding_dimension = 32
    cfg.learning.llm_executor = "agent"
    cfg.learning.chat_learn_message_threshold = 3
    cfg.learning.jargon_min_count = 1
    cfg.models.providers = [ModelProviderConfig(name="vec", base_url="http://127.0.0.1:9999/v1", api_key="sk-vec")]
    # Notice: ONLY embedding & image_embedding are configured; memory/vlm/learner are EMPTY!
    cfg.models.embedding = ModelTaskConfig(provider="vec", model="text-emb", dimension=32)
    cfg.models.image_embedding = ModelTaskConfig(provider="vec", model="img-emb", dimension=32)
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    llm = EmbeddingOnlyStubClient(cm, dim=32)
    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
        bot_qq_getter=lambda: snow.bot_qq,
    )
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=ms,
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    fm.register_post_ingest_hook(ms.on_inbound_event)
    fm.register_post_ingest_hook(learning.on_inbound_event)

    grants = GrantManager(db)
    chat_grant, _ = grants.create_grant_sync(name="ag-chat", focus_group_id="default")
    grant, _ = grants.create_grant_sync(name="ag-worker", focus_group_id="default", allow_background_tasks=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=ms,
        emoji_manager=emoji_mgr,
        learning_service=learning,
    )
    proto.register_pre_injection_hook(ms.build_pre_injections)
    proto.register_pre_injection_hook(learning.build_jargon_pre_injections)

    try:
        await ms.start()

        # Verify chat_grant hides background worker tools & save_memory, while worker grant exposes background tools
        chat_tool_names = {t.name for t in proto.tool_definitions(chat_grant)}
        assert "save_memory" not in chat_tool_names
        assert "claim_background_tasks" not in chat_tool_names
        assert "submit_background_results" not in chat_tool_names
        denied_claim = json.loads(
            (
                await proto.call_tool(
                    grant=chat_grant,
                    name="claim_background_tasks",
                    arguments={"limit": 5},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert denied_claim["ok"] is False and denied_claim["error_type"] == "permission_denied"

        tool_names = {t.name for t in proto.tool_definitions(grant)}
        assert "save_memory" not in tool_names
        assert {
            "search_emoji",
            "send_emoji",
            "claim_background_tasks",
            "submit_background_results",
        } <= tool_names

        sid = make_session_id("group", "2000000001")

        # 1. Offline ingestion: 3 chat messages + 1 emoji sticker + 1 photo (ZERO external Chat/VLM calls!)
        emoji_path = tmp_path / "laugh.png"
        Image.new("RGB", (64, 64), (240, 200, 30)).save(emoji_path, format="PNG")
        photo_path = tmp_path / "sunset.png"
        Image.new("RGB", (96, 64), (220, 90, 40)).save(photo_path, format="PNG")

        await fm.ingest_event(_make_event(session_id=sid, target_id="2000000001", msg_id="m1", text="今晚去小书屋吃火锅"))
        await fm.ingest_event(_make_event(session_id=sid, target_id="2000000001", msg_id="m2", text="草，又中杯了哈哈"))
        await fm.ingest_event(
            _make_event(
                session_id=sid,
                target_id="2000000001",
                msg_id="m3",
                text="[表情包]",
                images=[InboundImage(index=0, local_path=str(emoji_path), is_emoji=True)],
            )
        )
        await fm.ingest_event(
            _make_event(
                session_id=sid,
                target_id="2000000001",
                msg_id="m4",
                text="[图片]",
                images=[InboundImage(index=0, local_path=str(photo_path), is_emoji=False)],
            )
        )

        # Trigger periodic window scanner -> enqueues chat_learn
        enqueued = await learning.scan_and_enqueue_chat_windows()
        assert enqueued == 1

        # 2. Background Antigravity Worker claims all 3 tasks (chat_learn + image_caption + emoji_tag)
        claim_contents = await proto.call_tool(
            grant=grant,
            name="claim_background_tasks",
            arguments={"limit": 10},
            cancel_event=asyncio.Event(),
        )
        claim_data = json.loads(claim_contents[0].text)  # type: ignore[union-attr]
        assert claim_data["ok"] is True
        assert claim_data["claimed_count"] == 3
        assert claim_data["attached_image_count"] == 2  # emoji + photo attached as MCP ImageContent
        assert len(claim_contents) == 3  # 1 TextContent + 2 ImageContent

        by_type = {t["task_type"]: t for t in claim_data["tasks"]}
        assert set(by_type.keys()) == {"chat_learn", "image_caption", "emoji_tag"}

        # 3. Background Worker submits LLM/VLM outputs -> server embeds via user's Embedding API and persists!
        sub_res = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="submit_background_results",
                    arguments={
                        "results": [
                            {
                                "task_id": by_type["chat_learn"]["task_id"],
                                "summary": "群友约好今晚去小书屋吃火锅。",
                                "person_facts": [
                                    {"person_id": "qq:1000000001", "nickname": "小舟同学", "fact": "经常组织大家去小书屋吃火锅"}
                                ],
                                "expressions": [{"situation": "群友吐槽搞笑时", "style": "用'草'开头调侃接话"}],
                                "jargons": [{"content": "中杯", "meaning": "游戏里表现一般或略逊一筹的调侃", "is_jargon": True}],
                            },
                            {
                                "task_id": by_type["image_caption"]["task_id"],
                                "description": "一张温暖色调的海滩日落风景照片",
                            },
                            {
                                "task_id": by_type["emoji_tag"]["task_id"],
                                "description": "捂肚子哈哈大笑的黄色表情包",
                                "emotion_tags": ["开心", "大笑"],
                                "content_tags": ["笑脸", "黄色"],
                            },
                        ]
                    },
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert sub_res["ok"] is True
        assert all(r["ok"] for r in sub_res["receipts"])

        # 4. Verify semantic emoji FAISS search + send_emoji
        emoji_srch = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="search_emoji",
                    arguments={"query": "开心大笑", "limit": 5},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert emoji_srch["ok"] is True
        assert emoji_srch["mode"] == "dual_axis_cosine"
        assert len(emoji_srch["hits"]) == 1
        emoji_hash = emoji_srch["hits"][0]["emoji_hash"]

        send_em = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="send_emoji",
                    arguments={"session_id": sid, "emoji_hash": emoji_hash},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert send_em["ok"] is True
        assert len(snow.sent) == 1
        assert snow.sent[0]["image_bytes"] is not None

        # 5. Verify jargon pre-injection + expression delivery on next chat turn + inline image_captions!
        cat_path = tmp_path / "cat.png"
        Image.new("RGB", (64, 64), (210, 140, 60)).save(cat_path, format="PNG")
        await fm.ingest_event(
            _make_event(
                session_id=sid,
                target_id="2000000001",
                msg_id="m5",
                text="这把又中杯了看看我家橘猫",
                images=[InboundImage(index=0, local_path=str(cat_path), is_emoji=False)],
            )
        )
        wait_contents = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"timeout_seconds": 2},
            cancel_event=asyncio.Event(),
        )
        wait_data = json.loads(wait_contents[0].text)  # type: ignore[union-attr]
        assert wait_data["status"] == "events"
        assert any(j["term"] == "中杯" for j in wait_data["pre_injections"].get("jargons", []))

        # Find the new cat image sha256 from wait_events and submit inline image_captions on plan_reply!
        cat_sha = ""
        for ev in wait_data["sessions"][0]["events"]:
            if ev["msg_id"] == "m5":
                cat_sha = ev["image_refs"][0]["sha256"]
        assert cat_sha

        plan_data = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="plan_reply",
                    arguments={
                        "batch_id": wait_data["batch_id"],
                        "action": "reply",
                        "image_captions": {cat_sha: "一只趴在键盘上的橘猫"},
                    },
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert plan_data["ok"] is True
        assert plan_data["side_effects"]["image_captions_queued"] == 1
        assert any("调侃" in e["style"] for e in plan_data["expressions"])

        # Let the background inline caption task settle and verify it completed the queued image_caption task!
        if proto._bg_tasks:
            await asyncio.gather(*list(proto._bg_tasks))
        img_mem_res = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="search_image_memory",
                    arguments={"query": "橘猫", "session_id": sid, "limit": 5},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert img_mem_res["ok"] is True
        assert any("橘猫" in h["text"] for h in img_mem_res.get("hits", []))
        assert learning.status_sync()["pending_by_type"]["image_caption"] == 0

        # 6. Verify foreground save_memory is blocked (permission_denied) & duplicate/hijacked submit_background_results fails lease check!
        save_res = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="save_memory",
                    arguments={
                        "text": "周日打算去海滩看日落",
                        "session_id": sid,
                        "kind": "note",
                    },
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert save_res["ok"] is False
        assert save_res["error_type"] == "permission_denied"

        # Re-submitting an already COMPLETED task must fail closed with lease_invalid
        dup_sub = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="submit_background_results",
                    arguments={"results": [{"task_id": by_type["chat_learn"]["task_id"], "summary": "覆盖总结"}]},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert dup_sub["receipts"][0]["ok"] is False
        assert dup_sub["receipts"][0]["error_type"] == "lease_invalid"

        mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
        app = create_webui_app(
            config_manager=cm,
            db=db,
            onebot=snow,  # type: ignore[arg-type]
            focus_manager=fm,
            grants=grants,
            mcp_server=mcp_server,
            memory_service=ms,
            llm_client=llm,
            emoji_manager=emoji_mgr,
            learning_service=learning,
        )
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        assert client.get("/api/learning/status").json()["expressions_count"] == 1
        assert len(client.get("/api/learning/jargons").json()["jargons"]) == 1
        assert len(client.get("/api/emojis").json()["emojis"]) == 1
        assert client.get(f"/api/emojis/{emoji_hash}/file").status_code == 200
        assert client.post("/api/emojis/search", json={"query": "大笑"}).json()["ok"] is True
    finally:
        await learning.stop()
        await ms.stop()
        await emoji_mgr.close()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
        unbind_host_ports()


async def test_learning_hygiene_jargon_min_count_and_expr_dedup(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.learning.llm_executor = "agent"
    cfg.learning.use_vector_expression = False
    cfg.learning.expression_plan_limit = 4
    assert cfg.learning.jargon_min_count == 4
    assert cfg.learning.chat_learn_message_threshold == 36
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    llm = EmbeddingOnlyStubClient(cm, dim=32)
    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
        bot_qq_getter=lambda: snow.bot_qq,
    )
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=ms,
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="ag-chan", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        learning_service=learning,
    )
    proto.register_pre_injection_hook(learning.build_jargon_pre_injections)

    try:
        sid = make_session_id("group", "2000000001")

        # 1. Single-char AI jargons are blocked, while MANUAL single-char jargon is allowed
        learning._upsert_jargons_sync(
            sid,
            [
                {"content": "给", "meaning": "Gay", "is_jargon": True},
                {"content": "史", "meaning": "烂作", "is_jargon": True},
            ],
        )
        assert learning.list_jargons_sync(limit=20) == []
        learning.create_jargon_sync(content="典", meaning="经典名场面", session_id=sid)

        sample_batch = FocusBatch(
            batch_id="b_jargon",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
            events=[_make_event(session_id=sid, target_id="2000000001", msg_id="jm1", text="这只奇波真是典")],
            session_watermarks={sid: 1},
            session_names={sid: "小书屋测试群"},
        )

        # 2. Multi-char AI jargon requires count >= 4 before activating
        for idx in range(1, 4):
            learning._upsert_jargons_sync(
                sid,
                [{"content": "奇波", "meaning": "群内自造宠物怪兽代称", "is_jargon": True}],
            )
            learning._delivered_jargons.clear()
            matched_early = (await learning.build_jargon_pre_injections(sample_batch)).get("jargons", [])
            assert [m["term"] for m in matched_early] == ["典"], f"premature activation on count={idx}"

        learning._upsert_jargons_sync(
            sid,
            [{"content": "奇波", "meaning": "群内自造宠物怪兽代称", "is_jargon": True}],
        )
        learning._delivered_jargons.clear()
        matched_ready = (await learning.build_jargon_pre_injections(sample_batch)).get("jargons", [])
        assert {m["term"] for m in matched_ready} == {"奇波", "典"}

        # 3. Core-key expression dedup + bad-pattern / verbatim-copy rejection
        learning._upsert_expressions_sync(
            sid,
            [
                {"situation": "亲昵招呼熟人时", "style": "使用 “饱饱”称呼", "_source_text": "饱饱晚上好呀"},
                {"situation": "安慰群友时", "style": "用“饱饱”称呼对方", "_source_text": "摸摸饱饱别难过"},
                {"situation": "群友刷屏时", "style": "原句复读，接龙玩梗", "_source_text": "草"},
                {"situation": "日常吐槽时", "style": "句末加空括号（）表自嘲", "_source_text": "又歪了（）"},
                {"situation": "形容信息量过大时", "style": "突然变成了无量空处", "_source_text": "屏幕突然变成了无量空处"},
                {"situation": "反驳较真群友时", "style": "你先别急着下结论，听我说完嘛", "_source_text": "不是哥们你先别急着下结论，听我说完嘛"},
                {"situation": "群友熬夜发美食图时", "style": "大半夜发这个多少有点犯规", "_source_text": "深夜放毒"},
                {"situation": "看到离谱抽卡结果时", "style": "用“欧吃矛”调侃", "_source_text": "欧吃矛"},
            ],
        )
        expr_rows = learning.query_expressions_sync(session_id=sid, page=1, page_size=50)["items"]
        assert len(expr_rows) == 3
        by_style = {r["style"]: r for r in expr_rows}
        baobao_rows = [r for r in expr_rows if "饱饱" in r["style"]]
        assert len(baobao_rows) == 1
        assert baobao_rows[0]["count"] == 2.0
        assert "大半夜发这个多少有点犯规" in by_style
        assert any("欧吃矛" in s for s in by_style)

        # 4. Compact wait_events caps expression_candidates <= 2, never repeats within one channel lifetime,
        #    and clears per-channel expression dedup state when a rotated bridge polls with known_prompt_version="".
        seen_styles: List[str] = []
        for idx in range(1, 4):
            await fm.ingest_event(_make_event(session_id=sid, target_id="2000000001", msg_id=f"c{idx}", text=f"测试第{idx}句闲聊"))
            w_raw = await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={
                    "session_id": sid,
                    "timeout_seconds": 2,
                    "known_prompt_version": "skip",
                    "compact_wait_result": True,
                },
                cancel_event=asyncio.Event(),
            )
            w_obj = json.loads(w_raw[0].text)  # type: ignore[union-attr]
            assert w_obj["status"] == "events"
            cands = w_obj["sessions"][0].get("expression_candidates", [])
            assert len(cands) <= 2
            for cand in cands:
                assert cand not in seen_styles
                seen_styles.append(cand)
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={
                    "batch_id": w_obj["batch_id"],
                    "action": "silence",
                    "wait_session_id": sid,
                    "wait_timeout_seconds": 0.05,
                    "compact_wait_result": True,
                },
                cancel_event=asyncio.Event(),
            )
        # All 3 unique expressions delivered across batches 1..2 (2 + 1), batch 3 gets 0 repeats!
        assert len(seen_styles) == 3
        assert len(proto._channel_delivered_expr_ids.get((grant.grant_id, sid), set())) == 3

        # Fresh rotated bridge session polls with known_prompt_version="" -> resets per-channel dedup
        # state cleanly and immediately receives buffered message c4.
        await fm.ingest_event(_make_event(session_id=sid, target_id="2000000001", msg_id="c4", text="热聊不间断新消息"))
        fresh_raw = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={
                "session_id": sid,
                "timeout_seconds": 2,
                "known_prompt_version": "",
                "compact_wait_result": True,
            },
            cancel_event=asyncio.Event(),
        )
        fresh_obj = json.loads(fresh_raw[0].text)  # type: ignore[union-attr]
        assert fresh_obj["status"] == "events"
        assert fresh_obj["sessions"][0]["events"][0]["msg_id"] == "c4"
        assert len(proto._channel_delivered_expr_ids.get((grant.grant_id, sid), set())) <= 2
        await proto.call_tool(
            grant=grant,
            name="plan_reply",
            arguments={
                "batch_id": fresh_obj["batch_id"],
                "action": "silence",
                "wait_session_id": sid,
                "wait_timeout_seconds": 0.05,
                "compact_wait_result": True,
            },
            cancel_event=asyncio.Event(),
        )
        await fm.ingest_event(_make_event(session_id=sid, target_id="2000000001", msg_id="c5", text="轮换后第二句闲聊"))
        fresh2_raw = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={
                "session_id": sid,
                "timeout_seconds": 2,
                "known_prompt_version": "skip",
                "compact_wait_result": True,
            },
            cancel_event=asyncio.Event(),
        )
        fresh2_obj = json.loads(fresh2_raw[0].text)  # type: ignore[union-attr]
        assert fresh2_obj["status"] == "events"
        assert len(fresh2_obj["sessions"][0].get("expression_candidates", [])) == 2
    finally:
        await learning.stop()
        await ms.stop()
        await emoji_mgr.close()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
        unbind_host_ports()
