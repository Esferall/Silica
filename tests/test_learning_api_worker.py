"""Tests for LearningService internal API worker, duplicate summary guard, and zero-message rotation fix."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from typing import Any, Callable, Dict, List, Optional

from PIL import Image
from sqlmodel import select

import asyncio
import httpx
import json
import openai
import pytest
import time

from maibot_mcp.core.config import ConfigManager, ModelProviderConfig, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import (
    BackgroundTaskRecord,
    ChatSessionRecord,
    ExpressionRecord,
    JargonRecord,
    MessageRecord,
)
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.models import InboundEvent, InboundImage, make_session_id


def _unit_vec(text: str, dim: int = 32) -> List[float]:
    vec = [0.02] * dim
    digest = sha256(text.encode("utf-8")).digest()
    vec[digest[0] % dim] += 4.0
    vec[(digest[1] + 7) % dim] += 2.0
    norm = sum(v * v for v in vec) ** 0.5
    return [v / norm for v in vec]


class StubApiLlmClient(OpenAICompatClient):
    """Scriptable OpenAI-compatible LLM stub for internal API worker tests."""

    def __init__(
        self,
        config_manager: ConfigManager,
        *,
        chat_handler: Optional[Callable[[str, List[Dict[str, Any]]], str]] = None,
        vision_handler: Optional[Callable[[bytes, str, str], str]] = None,
    ) -> None:
        super().__init__(config_manager)
        self.chat_handler = chat_handler
        self.vision_handler = vision_handler
        self.chat_calls: List[Dict[str, Any]] = []
        self.vision_calls: List[Dict[str, Any]] = []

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
        self.chat_calls.append({"task_name": task_name, "messages": messages})
        if self.chat_handler is None:
            raise AssertionError(f"Unexpected chat_completion call for {task_name}")
        return self.chat_handler(task_name, messages)

    async def describe_image(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        prompt: str = "",
        task_name: str = "vlm",
    ) -> str:
        self.vision_calls.append({"task_name": task_name, "mime_type": mime_type, "prompt": prompt, "size": len(image_bytes)})
        if self.vision_handler is None:
            raise AssertionError(f"Unexpected describe_image call for {task_name}")
        return self.vision_handler(image_bytes, mime_type, task_name)

    async def create_embeddings(self, task_name: str, texts: List[str]) -> List[List[float]]:
        _ = task_name
        return [_unit_vec(t) for t in texts]


class StubMemoryService:
    """Lightweight MemoryService recorder for verifying API worker writebacks."""

    def __init__(self) -> None:
        self.summaries: List[Dict[str, Any]] = []
        self.person_facts: List[Dict[str, Any]] = []
        self.image_captions: List[Dict[str, Any]] = []
        self.texts: List[Dict[str, Any]] = []

    async def ingest_summary(self, **kwargs: Any) -> Dict[str, Any]:
        self.summaries.append(dict(kwargs))
        return {"ok": True}

    async def save_person_fact(self, **kwargs: Any) -> Dict[str, Any]:
        self.person_facts.append(dict(kwargs))
        return {"ok": True}

    async def commit_image_caption(self, **kwargs: Any) -> Dict[str, Any]:
        self.image_captions.append(dict(kwargs))
        return {"ok": True, "canonical_description": kwargs.get("description", "")}

    async def ingest_text(self, **kwargs: Any) -> Dict[str, Any]:
        self.texts.append(dict(kwargs))
        return {"ok": True}


class StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"

    def status(self) -> Dict[str, Any]:
        return {"enabled": False, "ws_connected": False}


async def _configure_api_models(cfg_mgr: ConfigManager, *, executor: str = "api") -> None:
    await cfg_mgr.update(
        {
            "learning": {
                "enabled": True,
                "llm_executor": executor,
                "chat_learn_message_threshold": 3,
                "expression_self_reflect": True,
                "expression_blacklist_users": ["qq:99999"],
                "jargon_min_count": 1,
            },
            "memory": {
                "enabled": True,
                "llm_executor": executor,
                "person_fact_writeback_enabled": True,
            },
            "models": {
                "providers": [
                    ModelProviderConfig(
                        name="ExampleProvider",
                        base_url="http://127.0.0.1:8008/v1",
                        api_key="123456",
                    ).model_dump()
                ],
                "embedding": ModelTaskConfig(provider="ExampleProvider", model="embed-stub").model_dump(),
                "memory": ModelTaskConfig(provider="ExampleProvider", model="gpt-6.2-sol").model_dump(),
                "learner": ModelTaskConfig(provider="ExampleProvider", model="gpt-6.2-sol").model_dump(),
                "vlm": ModelTaskConfig(provider="ExampleProvider", model="gpt-6.2-sol").model_dump(),
                "emoji": ModelTaskConfig(provider="ExampleProvider", model="gpt-6.2-sol").model_dump(),
            },
        }
    )


@pytest.mark.asyncio
async def test_api_worker_chat_learn_and_source_line_guards(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")

    def _chat_handler(task_name: str, messages: List[Dict[str, Any]]) -> str:
        assert task_name == "learner"
        assert any("[#1]" in str(m.get("content") or "") for m in messages)
        payload = {
            "summary": "小舟同学和小明讨论了本地反代切换方案，决定把后台学习切到 gpt-6.2-sol。",
            "person_facts": [
                {"person_id": "qq:10001", "nickname": "小舟同学", "fact": "偏好用本地反代处理后台任务"},
                {"person_id": "qq:88888", "nickname": "陌生人", "fact": "不应被写入的非本窗口人物"},
            ],
            "expressions": [
                {"situation": "调侃朋友说到一半改了口", "style": "刚说完就真香了", "source_line": 1},
                {"situation": "不应从BOT发言学习", "style": "BOT自说自话", "source_line": 2},
                {"situation": "不应从黑名单用户学习", "style": "黑名单口头禅", "source_line": 3},
            ],
            "jargons": [
                {"content": "反代", "meaning": "本地反向代理转发接口", "is_jargon": True, "is_global": False, "source_line": 1},
            ],
        }
        return f"<think>分析中</think>\n```json\n{json.dumps(payload, ensure_ascii=False)}\n```"

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_chat_handler)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )

    sid = make_session_id("group", "2000000001", "qq")
    now = time.time()
    with db.session() as session:
        session.add(ChatSessionRecord(session_id=sid, platform="qq", chat_type="group", target_id="2000000001", display_name="测试群"))
        session.add(
            MessageRecord(
                session_id=sid,
                platform="qq",
                chat_type="group",
                target_id="2000000001",
                platform_msg_id="m1",
                sender_id="10001",
                sender_name="小舟同学",
                plain_text="我先把本地反代切到 gpt-6.2-sol，刚说完就真香了",
                is_self=False,
                timestamp=now - 30,
            )
        )
        session.add(
            MessageRecord(
                session_id=sid,
                platform="qq",
                chat_type="group",
                target_id="2000000001",
                platform_msg_id="m2",
                sender_id="3000000001",
                sender_name="echo",
                plain_text="BOT自说自话测试行",
                is_self=True,
                timestamp=now - 20,
            )
        )
        session.add(
            MessageRecord(
                session_id=sid,
                platform="qq",
                chat_type="group",
                target_id="2000000001",
                platform_msg_id="m3",
                sender_id="99999",
                sender_name="黑名单用户",
                plain_text="黑名单口头禅测试行",
                is_self=False,
                timestamp=now - 10,
            )
        )

    assert await learning.scan_and_enqueue_chat_windows() == 1
    stats = await learning.run_api_worker_once(limit=4)
    assert stats == {"claimed": 1, "completed": 1, "failed": 0, "transient_errors": 0}

    assert len(mem_stub.summaries) == 1
    assert mem_stub.summaries[0]["person_ids"] == ["qq:10001"]
    assert len(mem_stub.person_facts) == 1
    assert mem_stub.person_facts[0]["person_id"] == "qq:10001"

    with db.session(auto_commit=False) as session:
        exprs = list(session.exec(select(ExpressionRecord)).all())
        jargons = list(session.exec(select(JargonRecord)).all())
        tasks = list(session.exec(select(BackgroundTaskRecord)).all())

    assert [e.style for e in exprs] == ["刚说完就真香了"]
    assert [j.content for j in jargons] == ["反代"]
    assert len(tasks) == 1 and tasks[0].status == "COMPLETED"


@pytest.mark.asyncio
async def test_api_worker_emoji_tag_animated_gif_and_image_caption(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")

    # Create a real 2-frame animated GIF for emoji_tag and a PNG for image_caption
    gif_path = tmp_path / "animated_meme.gif"
    frame1 = Image.new("RGB", (96, 96), (220, 80, 90))
    frame2 = Image.new("RGB", (96, 96), (90, 120, 220))
    frame1.save(gif_path, format="GIF", save_all=True, append_images=[frame2], duration=100, loop=0)

    png_path = tmp_path / "scene.png"
    Image.new("RGB", (128, 128), (60, 180, 110)).save(png_path, format="PNG")

    def _chat_handler(task_name: str, messages: List[Dict[str, Any]]) -> str:
        assert task_name == "emoji"
        content = messages[0]["content"]
        img_parts = [p for p in content if isinstance(p, dict) and p.get("type") == "image_url"]
        assert len(img_parts) == 1
        # Animated GIF must be normalized to static JPEG data URI
        assert str(img_parts[0]["image_url"]["url"]).startswith("data:image/jpeg;base64,")
        return json.dumps(
            {
                "description": "一只瞪眼震惊的动漫小猫，图中文字“不是，哥们”",
                "emotion_tags": ["震惊", "无语", "吐槽"],
                "content_tags": ["猫猫", "图中文字“不是，哥们”"],
                "appropriate": True,
            },
            ensure_ascii=False,
        )

    def _vision_handler(image_bytes: bytes, mime_type: str, task_name: str) -> str:
        assert task_name == "vlm"
        assert mime_type == "image/jpeg"
        assert len(image_bytes) > 0
        return "一张绿色背景的测试截图"

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_chat_handler, vision_handler=_vision_handler)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )

    stolen = await emoji_mgr.steal_emoji(InboundImage(index=0, local_path=str(gif_path), is_emoji=True))
    assert stolen is not None
    emoji_rec, _ = stolen
    sid = make_session_id("group", "2000000001", "qq")
    learning._enqueue_task_sync(
        task_type="emoji_tag",
        session_id=sid,
        dedup_key=f"emoji_tag:{emoji_rec.emoji_hash}",
        payload={"emoji_hash": emoji_rec.emoji_hash, "local_path": emoji_rec.file_path, "session_id": sid},
    )
    learning._enqueue_task_sync(
        task_type="image_caption",
        session_id=sid,
        dedup_key="img_cap:abc123:m1",
        payload={
            "image_sha256": "abc123",
            "local_path": str(png_path),
            "mime_type": "image/png",
            "session_id": sid,
            "platform_msg_id": "m1",
            "sender_name": "小舟同学",
            "external_ref": f"chat:{sid}:m1:0",
        },
    )

    stats = await learning.run_api_worker_once(limit=4)
    assert stats == {"claimed": 2, "completed": 2, "failed": 0, "transient_errors": 0}

    assert emoji_mgr.stats_sync()["registered"] == 1
    assert len(mem_stub.image_captions) == 1
    assert mem_stub.image_captions[0]["description"] == "一张绿色背景的测试截图"


@pytest.mark.asyncio
async def test_api_worker_text_learn_and_memory_extract(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")

    def _chat_handler(task_name: str, messages: List[Dict[str, Any]]) -> str:
        sys_txt = str(messages[0].get("content") or "")
        if "候选" in sys_txt or "candidates" in sys_txt:
            assert task_name == "learner"
            return json.dumps(
                {
                    "candidates": [
                        {"title": "对抽象操作表示佩服", "description": "这波属于是开了", "evidence": "原句"}
                    ]
                },
                ensure_ascii=False,
            )
        assert task_name == "memory"
        return json.dumps(
            {
                "memories": [{"text": "服务器迁移到了新的本地反代端口 8008", "kind": "note", "tags": ["部署"]}],
                "person_facts": [{"person_id": "qq:1000000001", "nickname": "小舟同学", "fact": "使用 ExampleProvider"}],
            },
            ensure_ascii=False,
        )

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_chat_handler)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )

    tl_job = await learning.submit_text_learning_job(kind="expression", text="这波属于是开了", mode="queue")
    await learning.enqueue_memory_extract_text(
        text="今天把 ExampleProvider 跑在 8008 端口。",
        session_id="qq:private:1000000001",
        source_name="notes",
    )

    stats = await learning.run_api_worker_once(limit=4)
    assert stats == {"claimed": 2, "completed": 2, "failed": 0, "transient_errors": 0}

    refreshed_job = learning.get_text_learning_job_sync(tl_job["job_id"])
    assert refreshed_job is not None
    assert refreshed_job["status"] == "READY"
    assert len(refreshed_job["candidates"]) == 1
    assert len(mem_stub.texts) == 1
    assert len(mem_stub.person_facts) == 1


@pytest.mark.asyncio
async def test_api_worker_transient_releases_pending_and_permanent_fails_single(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")

    offline = True

    def _chat_handler(task_name: str, messages: List[Dict[str, Any]]) -> str:
        _ = (task_name, messages)
        if offline:
            raise openai.APIConnectionError(
                request=httpx.Request("POST", "http://127.0.0.1:8008/v1/chat/completions")
            )
        return json.dumps({"summary": "代理恢复后成功处理。", "person_facts": [], "expressions": [], "jargons": []}, ensure_ascii=False)

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_chat_handler)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )

    sid = make_session_id("group", "2000000001", "qq")
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=sid,
        dedup_key="chat_learn:t1",
        payload={"session_id": sid, "transcript": "[#1] [测试(qq:1)]: 你好", "participants": [], "line_meta": []},
    )
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=sid,
        dedup_key="chat_learn:t2",
        payload={"session_id": sid, "transcript": "[#1] [测试(qq:1)]: 世界", "participants": [], "line_meta": []},
    )

    # Proxy offline -> first task released back to PENDING, second task untouched, batch stops immediately
    stats_offline = await learning.run_api_worker_once(limit=4)
    assert stats_offline == {"claimed": 1, "completed": 0, "failed": 0, "transient_errors": 1}
    with db.session(auto_commit=False) as session:
        rows = list(session.exec(select(BackgroundTaskRecord).order_by(BackgroundTaskRecord.id.asc())).all())  # type: ignore[union-attr]
    assert [r.status for r in rows] == ["PENDING", "PENDING"]
    assert rows[0].claimed_by == ""
    assert rows[0].claimed_at is None
    assert rows[0].error_message.startswith("transient:")

    # Add a permanently broken missing-file image_caption task (older timestamp so it's claimed first)
    with db.session() as session:
        session.add(
            BackgroundTaskRecord(
                task_id="tsk_missing_img",
                task_type="image_caption",
                session_id=sid,
                dedup_key="img_cap:missing",
                status="PENDING",
                payload_json=json.dumps({"local_path": str(tmp_path / "does_not_exist.png"), "image_sha256": "deadbeef"}),
                created_at=1.0,
                updated_at=1.0,
            )
        )

    # Proxy comes back online -> missing-file task fails permanently, two chat_learn tasks succeed without blocking
    offline = False
    stats_online = await learning.run_api_worker_once(limit=4)
    assert stats_online == {"claimed": 3, "completed": 2, "failed": 1, "transient_errors": 0}
    with db.session(auto_commit=False) as session:
        by_key = {r.dedup_key: r.status for r in session.exec(select(BackgroundTaskRecord)).all()}
    assert by_key["img_cap:missing"] == "FAILED"
    assert by_key["chat_learn:t1"] == "COMPLETED"
    assert by_key["chat_learn:t2"] == "COMPLETED"


@pytest.mark.asyncio
async def test_quiet_channel_no_empty_rotation_and_api_mode_suppresses_bg_backlog(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            }
        }
    )
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="test", focus_group_id="default")
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")
    llm = StubApiLlmClient(cfg_mgr)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=None,
        learning_service=learning,
        emoji_manager=emoji_mgr,
    )

    grp_sid = make_session_id("group", "2000000001", "qq")
    runtime = focus.get_runtime("default")
    assert runtime is not None

    # Enqueue 1 pending task
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=grp_sid,
        dedup_key="chat_learn:backlog_test",
        payload={"session_id": grp_sid, "transcript": "[#1] [A(qq:1)]: hi"},
    )

    # Idle polls in api mode never emit bg_backlog_count and never emit server-side rotate_context
    ver = cfg_mgr.config.prompt_version()
    for _ in range(10):
        payload, _imgs = await proto._render_wait_outcome(
            grant=grant,
            runtime=runtime,
            batch=None,
            known_prompt_version=ver,
            compact=True,
            scope_sid=grp_sid,
            scope_type="",
        )
        assert payload["status"] == "idle"
        assert "rotate_context" not in payload
        assert "bg_backlog_count" not in payload

    # Switching learning.llm_executor to "agent" surfaces bg_backlog_count=1 immediately
    await cfg_mgr.update({"learning": {"llm_executor": "agent"}})
    # The monotonic clock can start at zero on a freshly booted machine.
    # Only replace the protocol's clock so asyncio can still advance normally.
    with patch("maibot_mcp.mcp_gateway.protocol.time", wraps=time) as clock:
        for now, expect_hint in ((0.0, True), (0.1, False), (599.9, False), (600.0, True)):
            clock.monotonic.return_value = now
            agent_idle, _imgs = await proto._render_wait_outcome(
                grant=grant,
                runtime=runtime,
                batch=None,
                known_prompt_version=ver,
                compact=True,
                scope_sid=grp_sid,
                scope_type="",
            )
            assert agent_idle["status"] == "idle"
            if expect_hint:
                assert agent_idle.get("bg_backlog_count") == 1
            else:
                assert "bg_backlog_count" not in agent_idle

    # Deliver 1 real message batch -> server still leaves context rotation to the bridge
    now_ts = time.time()
    ev = InboundEvent(
        event_kind="message",
        platform="qq",
        chat_type="group",
        target_id="2000000001",
        session_id=grp_sid,
        display_name="测试群",
        account_id="3000000001",
        platform_msg_id="real_1",
        sender_id="10001",
        sender_name="小舟同学",
        sender_card="小舟同学",
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text="来聊两句",
        segments=[{"type": "text", "data": {"text": "来聊两句"}}],
        images=[],
        timestamp=now_ts,
        received_at=now_ts,
    )
    await focus.ingest_event(ev)
    real_batch = await runtime.wait_for_batch(
        grant_id=grant.grant_id,
        deadline_monotonic=time.monotonic() + 2.0,
        session_id=grp_sid,
    )
    assert real_batch is not None
    ev_payload, _imgs = await proto._render_wait_outcome(
        grant=grant,
        runtime=runtime,
        batch=real_batch,
        known_prompt_version=ver,
        compact=True,
        scope_sid=grp_sid,
        scope_type="",
    )
    assert ev_payload["status"] == "events"
    assert "rotate_context" not in ev_payload

    post_idle, _imgs = await proto._render_wait_outcome(
        grant=grant,
        runtime=runtime,
        batch=None,
        known_prompt_version=ver,
        compact=True,
        scope_sid=grp_sid,
        scope_type="",
    )
    assert post_idle["status"] == "idle"
    assert "rotate_context" not in post_idle


@pytest.mark.asyncio
async def test_memory_summary_loop_skips_duplicate_when_learning_api_active(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    await cfg_mgr.update({"memory": {"ingest_interval_seconds": 10.0}})
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    llm = StubApiLlmClient(cfg_mgr)
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")
    ms = MemoryService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        image_pipeline=img_pipe,
        bot_qq_getter=lambda: "3000000001",
    )

    summary_calls = 0

    async def _fake_summary_pass() -> int:
        nonlocal summary_calls
        summary_calls += 1
        return 1

    monkeypatch.setattr(ms, "run_summary_pass_once", _fake_summary_pass)

    sleep_ticks = 0

    async def _fast_sleep(_sec: float) -> None:
        nonlocal sleep_ticks
        sleep_ticks += 1
        if sleep_ticks > 2:
            ms._stopping = True

    monkeypatch.setattr(asyncio, "sleep", _fast_sleep)

    ms._stopping = False
    await ms._summary_worker_loop()
    # With learning.enabled=True & learning.llm_executor="api", MemoryService must NOT run duplicate summaries
    assert summary_calls == 0

    # Once learning is disabled, MemoryService resumes its own API summary loop
    await cfg_mgr.update({"learning": {"enabled": False}})
    sleep_ticks = 0
    ms._stopping = False
    await ms._summary_worker_loop()
    assert summary_calls >= 1


@pytest.mark.asyncio
async def test_api_worker_quota_429_fallback_to_agy_neon_and_reset(tmp_path: Path) -> None:
    from maibot_mcp.bridge.agy_process import AgyTurnResult

    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    await cfg_mgr.update(
        {
            "learning": {
                "api_quota_fallback_to_agy": True,
                "api_quota_fallback_model": "gemini-4-neon-high",
                "api_quota_cooldown_minutes": 30,
            }
        }
    )
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")

    quota_exhausted = True
    primary_calls = 0

    def _chat_handler(task_name: str, messages: List[Dict[str, Any]]) -> str:
        nonlocal primary_calls
        _ = (task_name, messages)
        primary_calls += 1
        if quota_exhausted:
            resp = httpx.Response(429, request=httpx.Request("POST", "http://127.0.0.1:8008/v1/chat/completions"))
            raise openai.RateLimitError("Error code: 429 - The usage limit has been reached", response=resp, body=None)
        return json.dumps({"summary": "主 API 恢复后完成。", "person_facts": [], "expressions": [], "jargons": []}, ensure_ascii=False)

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_chat_handler)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )

    fallback_models_used: List[str] = []
    fallback_prompts: List[str] = []
    fallback_closed = 0

    class _FakeFallbackAgy:
        def __init__(self, model: str) -> None:
            self.model = model
            self.workspace_dir = tmp_path / "fallback_ws"
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            fallback_models_used.append(model)

        async def send_turn(self, prompt: str, **kwargs: Any) -> AgyTurnResult:
            _ = kwargs
            fallback_prompts.append(prompt)
            if "表情包" in prompt:
                return AgyTurnResult(
                    status="SUCCESS",
                    response=json.dumps(
                        {
                            "description": "Neon 退化识别的表情猫猫",
                            "emotion_tags": ["开心", "可爱"],
                            "content_tags": ["猫猫"],
                            "appropriate": True,
                        },
                        ensure_ascii=False,
                    ),
                )
            return AgyTurnResult(
                status="SUCCESS",
                response=json.dumps(
                    {"summary": "Neon 退化生成的客观摘要。", "person_facts": [], "expressions": [], "jargons": []},
                    ensure_ascii=False,
                ),
            )

        async def close(self) -> None:
            nonlocal fallback_closed
            fallback_closed += 1

    learning._agy_fallback_session_factory = _FakeFallbackAgy

    sid = make_session_id("group", "2000000001", "qq")
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=sid,
        dedup_key="chat_learn:fb1",
        payload={"session_id": sid, "transcript": "[#1] [甲(qq:1)]: 今天刷图真爽", "participants": [], "line_meta": []},
    )
    png_path = tmp_path / "fb_emoji.png"
    Image.new("RGB", (64, 64), (100, 140, 220)).save(png_path, format="PNG")
    stolen = await emoji_mgr.steal_emoji(InboundImage(index=0, local_path=str(png_path), is_emoji=True))
    assert stolen is not None
    emoji_rec, _ = stolen
    learning._enqueue_task_sync(
        task_type="emoji_tag",
        session_id=sid,
        dedup_key=f"emoji_tag:{emoji_rec.emoji_hash}",
        payload={"emoji_hash": emoji_rec.emoji_hash, "local_path": emoji_rec.file_path, "session_id": sid},
    )

    # First batch: task 1 hits 429 -> enters cooldown & immediately finishes task 1 + task 2 via agy gemini-4-neon-high
    stats = await learning.run_api_worker_once(limit=4)
    assert stats == {"claimed": 2, "completed": 2, "failed": 0, "transient_errors": 0}
    assert primary_calls == 1
    assert fallback_models_used == ["gemini-4-neon-high"]
    assert len(fallback_prompts) == 2
    assert fallback_closed == 1
    fb_st = learning.api_fallback_status()
    assert fb_st["active"] is True
    assert fb_st["fallback_completed_count"] == 2
    assert "429" in fb_st["reason"]
    assert emoji_mgr.stats_sync()["registered"] == 1

    # During cooldown, next task goes directly to agy fallback without hammering primary API
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=sid,
        dedup_key="chat_learn:fb2",
        payload={"session_id": sid, "transcript": "[#1] [甲(qq:1)]: 冷却期间", "participants": [], "line_meta": []},
    )
    stats2 = await learning.run_api_worker_once(limit=4)
    assert stats2["completed"] == 1
    assert primary_calls == 1  # Still 1: skipped primary during cooldown!

    # Reset cooldown manually + restore primary API -> next task uses primary API again
    quota_exhausted = False
    reset_st = learning.reset_api_quota_fallback()
    assert reset_st["active"] is False
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=sid,
        dedup_key="chat_learn:fb3",
        payload={"session_id": sid, "transcript": "[#1] [甲(qq:1)]: 恢复主API", "participants": [], "line_meta": []},
    )
    stats3 = await learning.run_api_worker_once(limit=4)
    assert stats3["completed"] == 1
    assert primary_calls == 2


@pytest.mark.asyncio
async def test_llm_client_passes_reasoning_effort_only_when_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "models": {
                "providers": [
                    ModelProviderConfig(name="Proxy", base_url="http://127.0.0.1:8008/v1", api_key="k").model_dump()
                ],
                "learner": ModelTaskConfig(
                    provider="Proxy", model="gpt-6.2-sol", reasoning_effort="high"
                ).model_dump(),
                "memory": ModelTaskConfig(provider="Proxy", model="gpt-6.2-sol", reasoning_effort="").model_dump(),
            }
        }
    )
    cli = OpenAICompatClient(cfg_mgr)
    seen_kwargs: List[Dict[str, Any]] = []

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            seen_kwargs.append(kwargs)

            class _Msg:
                content = "ok"

            class _Choice:
                message = _Msg()

            class _Resp:
                choices = [_Choice()]

            return _Resp()

    class _FakeChat:
        completions = _FakeCompletions()

    class _FakeClient:
        chat = _FakeChat()

    async def _fake_get_client(_prov: Any) -> Any:
        return _FakeClient()

    monkeypatch.setattr(cli, "_get_openai_client", _fake_get_client)

    assert await cli.chat_completion("learner", [{"role": "user", "content": "hi"}]) == "ok"
    assert await cli.chat_completion("memory", [{"role": "user", "content": "hi"}]) == "ok"
    assert seen_kwargs[0]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in seen_kwargs[1]



@pytest.mark.asyncio
async def test_quota_classifier_rejects_http_400_and_marks_402_transient() -> None:
    from maibot_mcp.core.quota_fallback import (
        AgyFallbackUnavailableError,
        is_quota_exhausted_error,
        is_transient_llm_error,
    )

    req = httpx.Request("POST", "http://127.0.0.1:8008/v1/chat/completions")
    bad_req = openai.BadRequestError(
        "context length limit exceeded: maximum context length is 128000",
        response=httpx.Response(400, request=req),
        body=None,
    )
    assert is_quota_exhausted_error(bad_req) is False

    pay_req = openai.APIStatusError(
        "Payment Required: credits exhausted",
        response=httpx.Response(402, request=req),
        body=None,
    )
    assert is_quota_exhausted_error(pay_req) is True
    assert is_transient_llm_error(pay_req) is True
    assert is_transient_llm_error(AgyFallbackUnavailableError("agy missing")) is True


@pytest.mark.asyncio
async def test_api_worker_missing_agy_binary_is_transient_not_queue_wipe(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    await cfg_mgr.update({"learning": {"api_quota_fallback_to_agy": True}})
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")

    def _hit_429(_task_name: str, _messages: List[Dict[str, Any]]) -> str:
        resp = httpx.Response(429, request=httpx.Request("POST", "http://127.0.0.1:8008/v1/chat/completions"))
        raise openai.RateLimitError("Error code: 429 - The usage limit has been reached", response=resp, body=None)

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_hit_429)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )

    class _MissingBinaryAgy:
        def __init__(self, _model: str) -> None:
            self.workspace_dir = tmp_path / "fb_ws"

        async def send_turn(self, _prompt: str, **_kwargs: Any) -> Any:
            raise FileNotFoundError("agy executable not found")

        async def close(self, **_kwargs: Any) -> None:
            return None

    learning._agy_fallback_session_factory = _MissingBinaryAgy
    sid = make_session_id("group", "2000000001", "qq")
    learning._enqueue_task_sync(
        task_type="chat_learn",
        session_id=sid,
        dedup_key="chat_learn:missing_bin",
        payload={"session_id": sid, "transcript": "[#1] [甲(qq:1)]: 测试退回", "participants": [], "line_meta": []},
    )

    stats = await learning.run_api_worker_once(limit=4)
    assert stats["transient_errors"] == 1
    assert stats["failed"] == 0
    # Task must remain PENDING (never permanently wiped to FAILED) and broken cooldown must be cleared
    with db.session(auto_commit=False) as session:
        rec = session.exec(select(BackgroundTaskRecord)).first()
        assert rec is not None
        assert rec.status == "PENDING"
    assert learning.api_fallback_status()["active"] is False


@pytest.mark.asyncio
async def test_api_worker_image_caption_grace_and_host_ports_fallback(tmp_path: Path) -> None:
    from maibot_mcp.bridge.agy_process import AgyTurnResult
    from maibot_mcp.core.quota_fallback import QuotaFallbackBroker
    from maibot_mcp.memory.host_ports import LLMServiceClient, bind_host_ports, unbind_host_ports

    cfg_mgr = ConfigManager(tmp_path)
    await _configure_api_models(cfg_mgr, executor="api")
    await cfg_mgr.update({"learning": {"api_quota_fallback_to_agy": True}})
    db = DatabaseManager(tmp_path / "data" / "maibot_mcp.db")
    focus = FocusManager(cfg_mgr, db)
    mem_stub = StubMemoryService()
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "img_cache")
    broker = QuotaFallbackBroker(cfg_mgr, workspace_root=tmp_path / "fb_root")

    def _hit_429(_task_name: str, _messages: List[Dict[str, Any]]) -> str:
        resp = httpx.Response(429, request=httpx.Request("POST", "http://127.0.0.1:8008/v1/chat/completions"))
        raise openai.RateLimitError("429 usage limit", response=resp, body=None)

    llm = StubApiLlmClient(cfg_mgr, chat_handler=_hit_429)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=mem_stub,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
        quota_fallback=broker,
    )

    # 1. Fresh image_caption task is deferred by image_caption_min_age_seconds=45.0
    sid = make_session_id("group", "2000000001", "qq")
    learning._enqueue_task_sync(
        task_type="image_caption",
        session_id=sid,
        dedup_key="img_cap:grace_test",
        payload={"image_sha256": "abc", "local_path": str(tmp_path / "x.jpg"), "session_id": sid},
    )
    deferred = await learning.run_api_worker_once(limit=4, image_caption_min_age_seconds=45.0)
    assert deferred["claimed"] == 0

    # 2. A_Memorix host_ports LLMServiceClient automatically falls back via shared QuotaFallbackBroker on 429
    class _StubFallbackSession:
        def __init__(self, _model: str) -> None:
            self.workspace_dir = tmp_path / "fb_root" / "learning_fallback_ws"

        async def send_turn(self, _prompt: str, **_kwargs: Any) -> AgyTurnResult:
            return AgyTurnResult(status="SUCCESS", response="A_Memorix 退化成功结果")

        async def close(self, **_kwargs: Any) -> None:
            return None

    broker.set_session_factory(_StubFallbackSession)
    bind_host_ports(config_manager=cfg_mgr, db=db, llm_client=llm, quota_fallback=broker)
    try:
        res = await LLMServiceClient(task_name="memory").generate_response(prompt="提取人物画像")
        assert res.success is True
        assert res.response == "A_Memorix 退化成功结果"
        assert res.model_name.startswith("agy:")
        assert broker.status()["active"] is True
        assert "ExampleProvider" in broker.status()["active_providers"]
    finally:
        unbind_host_ports()
        await broker.close()


@pytest.mark.asyncio
async def test_quota_fallback_broker_pools_rotates_and_expires_idle_session(tmp_path: Path) -> None:
    from maibot_mcp.bridge.agy_process import AgyTurnResult
    from maibot_mcp.core.quota_fallback import AgyFallbackUnavailableError, QuotaFallbackBroker

    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update({"learning": {"api_quota_fallback_to_agy": True, "api_quota_fallback_model": "gemini-4-neon-high"}})
    broker = QuotaFallbackBroker(
        cfg_mgr,
        workspace_root=tmp_path / "fb_pool_ws",
        max_session_turns=3,
        idle_ttl_seconds=0.08,
    )

    created = 0
    closed = 0
    fail_next = False

    class _PooledFakeAgy:
        def __init__(self, model: str) -> None:
            nonlocal created
            created += 1
            self.model = model
            self.turns = 0

        async def send_turn(self, _prompt: str, **_kwargs: Any) -> AgyTurnResult:
            nonlocal fail_next
            if fail_next:
                fail_next = False
                return AgyTurnResult(status="ERROR", error="simulated crash")
            self.turns += 1
            return AgyTurnResult(status="SUCCESS", response=f"ok:{self.turns}")

        async def close(self, **_kwargs: Any) -> None:
            nonlocal closed
            closed += 1

    broker.set_session_factory(_PooledFakeAgy)
    try:
        # 1. Consecutive turns reuse ONE session until max_session_turns=3 triggers rotation
        assert await broker.run_text_turn("turn 1") == "ok:1"
        assert await broker.run_text_turn("turn 2") == "ok:2"
        assert created == 1
        assert closed == 0
        assert await broker.run_text_turn("turn 3") == "ok:3"
        assert created == 1
        assert closed == 1  # Rotated cleanly at turn 3

        # 2. Next turn creates a fresh session; failure immediately evicts & closes it
        assert await broker.run_text_turn("turn 4") == "ok:1"
        assert created == 2
        assert closed == 1
        fail_next = True
        with pytest.raises(AgyFallbackUnavailableError):
            await broker.run_text_turn("turn 5 fail")
        assert closed == 2

        # 3. Idle TTL automatically reaps pooled session after 0.08s
        assert await broker.run_text_turn("turn 6") == "ok:1"
        assert created == 3
        assert closed == 2
        await asyncio.sleep(0.18)
        assert closed == 3
    finally:
        await broker.close()
