"""End-to-end tests for completed Bot Settings (Items 1, 2, 3, 4, 5, and 7)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import asyncio
import json
import os
import pytest
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.maibot_importer import parse_maibot_bot_config_toml
from maibot_mcp.core.models import EmojiRecord, MessageRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent
from maibot_mcp.webui.app import create_webui_app


def _make_event(
    *,
    session_id: str = "qq:group:1001",
    chat_type: str = "group",
    target_id: str = "1001",
    msg_id: str = "m1",
    text: str = "你好",
    sender_id: str = "2001",
    is_at_bot: bool = False,
) -> InboundEvent:
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,  # type: ignore[arg-type]
        target_id=target_id,
        display_name="测试群",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name="小明",
        sender_card="",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        timestamp=time.time(),
        received_at=time.time(),
    )


@pytest.mark.asyncio
async def test_item1_message_filter_ban_words_and_regex(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "message_filter": {
                "ban_words": ["加群领福利"],
                "ban_msgs_regex": [r"^/(签到|抽卡)\b", "[invalid-regex"],
            },
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    hook_hits: List[str] = []

    async def _hook(ev: InboundEvent) -> None:
        hook_hits.append(ev.platform_msg_id)

    fm.register_post_ingest_hook(_hook)
    try:
        await fm.ingest_event(_make_event(msg_id="m_word", text="快来加群领福利啦"))
        await fm.ingest_event(_make_event(msg_id="m_regex", text="/签到 每日打卡"))
        await fm.ingest_event(_make_event(msg_id="m_ok", text="今天天气真好"))

        rt = fm.get_runtime("default")
        assert rt is not None
        assert rt.has_ready_unconsidered()
        batch = await rt.wait_for_batch(grant_id="g1", deadline_monotonic=time.monotonic() + 1.0)
        assert batch is not None
        assert [ev.platform_msg_id for ev in batch.events] == ["m_ok"]
        assert hook_hits == ["m_ok"]
        with db.session(auto_commit=False) as session:
            from sqlmodel import select

            msgs = list(session.exec(select(MessageRecord)).all())
            assert [m.platform_msg_id for m in msgs] == ["m_ok"]
    finally:
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_item2_no_action_backoff_and_attention_drift(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "no_action_backoff_enabled": True,
                "no_action_backoff_base_seconds": 15.0,
                "no_action_backoff_cap_seconds": 60.0,
                "no_action_backoff_start_count": 2,
                "no_action_backoff_bypass_pending_count": 3,
                "group_attention_drift": {
                    "enabled": True,
                    "drift_level": "scattered",
                    "anchor_policy": "balanced",
                    "reaction_style": "lively",
                },
            }
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="AGY", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    rt = fm.get_runtime("default")
    assert rt is not None
    try:
        # 1st silence below start_count=2 -> 0s backoff; 2nd silence -> 15s backoff
        assert rt.record_silence() == 0.0
        assert rt.record_silence() == 15.0

        # Waiter should be woken immediately once 3 pending messages bypass backoff
        waiter = asyncio.create_task(rt.wait_for_batch(grant_id="g1", deadline_monotonic=time.monotonic() + 5.0))
        await asyncio.sleep(0.05)
        await fm.ingest_event(_make_event(msg_id="b1", text="消息1"))
        await fm.ingest_event(_make_event(msg_id="b2", text="消息2"))
        await asyncio.sleep(0.05)
        assert not waiter.done()
        await fm.ingest_event(_make_event(msg_id="b3", text="消息3触发绕过"))
        batch = await asyncio.wait_for(waiter, timeout=1.5)
        assert batch is not None
        assert len(batch.events) == 3

        # plan_reply(action="reply") returns attention_drift guidance and resets silence counter
        cancel = asyncio.Event()
        res_items = await proto.call_tool(
            grant=grant,
            name="plan_reply",
            arguments={"batch_id": batch.batch_id, "action": "reply", "session_id": "qq:group:1001"},
            cancel_event=cancel,
        )
        body = json.loads(res_items[0].text)  # type: ignore[union-attr]
        assert body["ok"] is True
        assert body["attention_drift"]["enabled"] is True
        assert body["attention_drift"]["drift_level"] == "scattered"
        assert "注意力漂移已开启" in body["attention_drift"]["hint"]
        assert rt.record_silence() == 0.0  # counter was reset on reply!
    finally:
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_item3_and_4_memory_kernel_config_filter_and_tool_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "models": {
                "providers": [{"name": "sf", "base_url": "https://api.example.com/v1", "api_key": "k"}],
                "embedding": {"provider": "sf", "model": "qwen-emb", "dimension": 2048},
            },
            "memory": {
                "enabled": True,
                "enable_memory_query_tool": False,
                "enable_person_profile_query_tool": False,
                "person_fact_writeback_enabled": False,
                "embedding_dimension": 4096,
                "embedding_dimension_request_mode": "never",
                "embedding_batch_size": 32,
                "embedding_max_concurrent": 5,
                "embedding_enable_cache": False,
                "retrieval_similarity_threshold": 0.31,
                "retrieval_max_threshold": 0.92,
                "retrieval_percentile": 70.0,
                "retrieval_min_results": 3,
                "retrieval_vector_weight": 0.65,
                "retrieval_bm25_weight": 0.35,
                "retrieval_rrf_k": 55,
                "retrieval_top_k_final": 8,
                "vector_pools_mode": "single",
                "image_memory_similarity_threshold": 0.78,
                "image_memory_candidate_limit": 6,
                "chat_filter": {
                    "enabled": True,
                    "mode": "blacklist",
                    "chats": ["qq:group:9999"],
                },
                "evolution_half_life_hours": 48.0,
            },
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    mem = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="AGY", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        llm_client=llm,
    )
    try:
        kcfg = mem._build_kernel_config()
        assert kcfg["embedding"]["dimension"] == 2048
        assert kcfg["embedding"]["dimension_request_mode"] == "never"
        assert kcfg["embedding"]["batch_size"] == 32
        assert kcfg["threshold"]["min_threshold"] == 0.31
        assert kcfg["threshold"]["max_threshold"] == 0.92
        assert kcfg["retrieval"]["fusion"]["vector_weight"] == 0.65
        assert kcfg["retrieval"]["vector_pools"]["mode"] == "single"
        assert kcfg["image_memory"]["similarity_threshold"] == 0.78
        assert kcfg["memory"]["half_life_hours"] == 48.0
        assert "stream:qq:group:9999" in kcfg["filter"]["chats"]
        assert "group:9999" in kcfg["filter"]["chats"]

        assert mem.is_chat_allowed_for_memory("qq:group:9999") is False
        assert mem.is_chat_allowed_for_memory("qq:group:1001") is True

        # Tool guards reject disabled tools
        cancel = asyncio.Event()
        r_mem = json.loads(
            (await proto.call_tool(grant=grant, name="search_memory", arguments={"query": "hello"}, cancel_event=cancel))[0].text  # type: ignore[union-attr]
        )
        assert r_mem["ok"] is False and "enable_memory_query_tool" in r_mem["error"]

        r_prof = json.loads(
            (await proto.call_tool(grant=grant, name="search_person_profile", arguments={"person_query": "2001"}, cancel_event=cancel))[0].text  # type: ignore[union-attr]
        )
        assert r_prof["ok"] is False

        r_fact = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="save_memory",
                    arguments={"text": "喜欢猫", "kind": "person_fact", "person_id": "qq:2001"},
                    cancel_event=cancel,
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert r_fact["ok"] is False and r_fact["error_type"] == "permission_denied"

        # Verify embedding_dimension_request_mode='never' omits 'dimensions' from OpenAI call
        captured_kwargs: List[Dict[str, Any]] = []

        class _FakeResp:
            data = [type("D", (), {"index": 0, "embedding": [0.1, 0.2]})()]

        class _FakeEmbeddings:
            async def create(self, **kwargs: Any) -> Any:
                captured_kwargs.append(kwargs)
                return _FakeResp()

        class _FakeClient:
            def __init__(self, **_kw: Any) -> None:
                self.embeddings = _FakeEmbeddings()

            async def close(self) -> None:
                return None

        monkeypatch.setattr("maibot_mcp.core.llm_client.AsyncOpenAI", _FakeClient)
        await llm.create_embeddings("embedding", ["测试"])
        assert "dimensions" not in captured_kwargs[-1]

        await cm.update({"memory": {"embedding_dimension_request_mode": "always"}})
        await llm.create_embeddings("embedding", ["测试"])
        assert captured_kwargs[-1]["dimensions"] == 2048
    finally:
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_item5_vector_expression_content_filtration_and_cache_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "models": {
                "providers": [{"name": "sf", "base_url": "https://api.example.com/v1", "api_key": "k"}],
                "embedding": {"provider": "sf", "model": "qwen-emb"},
            },
            "visual": {"image_cache_retention_days": 7},
            "learning": {
                "expression_self_reflect": True,
                "use_vector_expression": True,
                "expression_plan_limit": 2,
                "emoji_content_filtration": True,
                "emoji_retention_days": 7,
            },
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    mem = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        learning_service=learning,
        llm_client=llm,
    )
    try:
        # 1. expression_self_reflect drops trivial noise expressions
        inserted = learning._upsert_expressions_sync(
            "qq:group:1001",
            [
                {"situation": "啊", "style": "嗯"},  # too short -> filtered out
                {"situation": "有人分享美食照片", "style": "夸一句看着好香"},
                {"situation": "写代码遇到报错", "style": "调侃一句先看堆栈别慌"},
                {"situation": "深夜有人还没睡", "style": "催对方赶紧去睡觉"},
            ],
        )
        assert inserted == 3

        # 2. use_vector_expression ranks the coding expression #1 for a coding context
        async def _fake_embed(_task: str, texts: List[str]) -> List[List[float]]:
            out: List[List[float]] = []
            for t in texts:
                if "代码" in t or "报错" in t:
                    out.append([1.0, 0.0, 0.0])
                elif "美食" in t:
                    out.append([0.0, 1.0, 0.0])
                else:
                    out.append([0.0, 0.0, 1.0])
            return out

        monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_fake_embed))
        ranked = await proto._select_expressions_for_reply("qq:group:1001", "我这代码报错了怎么办", 2)
        assert len(ranked) == 2
        assert ranked[0]["situation"] == "写代码遇到报错"
        assert "vector_score" in ranked[0]

        # 3. emoji_content_filtration auto-bans inappropriate emoji_tag submission
        from PIL import Image

        e_path = emoji_mgr.emoji_dir / "bad_emoji.png"
        Image.new("RGB", (8, 8), (200, 50, 50)).save(e_path, format="PNG")
        with db.session() as session:
            session.add(
                EmojiRecord(
                    emoji_hash="bad_hash_1",
                    file_path=str(e_path),
                    is_registered=False,
                    is_banned=False,
                    created_at=time.time(),
                )
            )
        learning._enqueue_task_sync(
            task_type="emoji_tag",
            session_id="qq:group:1001",
            dedup_key="emoji_tag:bad_hash_1",
            payload={"emoji_hash": "bad_hash_1", "local_path": str(e_path)},
        )
        claimed, _ = await learning.claim_tasks(grant_id="g1", task_types=["emoji_tag"])
        assert "内容过滤" in claimed["submit_instructions"]
        tid = claimed["tasks"][0]["task_id"]
        sub = await learning.submit_results(
            grant_id="g1",
            results=[{"task_id": tid, "description": "违规广告", "appropriate": False}],
        )
        assert sub["receipts"][0]["filtered_out"] is True
        assert sub["receipts"][0]["banned"] is True

        # 4. Cache cleanup deletes expired media + unregistered emojis, NEVER registered emojis
        old_ts = time.time() - 20 * 86400
        old_img = (tmp_path / "data" / "media_cache") / "old_img.jpg"
        fresh_img = (tmp_path / "data" / "media_cache") / "fresh_img.jpg"
        old_img.write_bytes(b"old")
        fresh_img.write_bytes(b"fresh")
        os.utime(old_img, (old_ts, old_ts))

        old_unreg = emoji_mgr.emoji_dir / "old_unreg.png"
        old_reg = emoji_mgr.emoji_dir / "old_reg.png"
        old_unreg.write_bytes(b"u")
        old_reg.write_bytes(b"r")
        with db.session() as session:
            session.add(
                EmojiRecord(
                    emoji_hash="old_unreg",
                    file_path=str(old_unreg),
                    is_registered=False,
                    is_banned=False,
                    created_at=old_ts,
                )
            )
            session.add(
                EmojiRecord(
                    emoji_hash="old_reg",
                    file_path=str(old_reg),
                    is_registered=True,
                    is_banned=False,
                    created_at=old_ts,
                )
            )
        cleanup = await learning.run_cache_cleanup_now()
        assert cleanup["images_removed"] == 1
        assert cleanup["emojis_removed"] == 1
        assert not old_img.exists()
        assert fresh_img.exists()
        assert not old_unreg.exists()
        assert old_reg.exists()
        with db.session(auto_commit=False) as session:
            assert session.get(EmojiRecord, "old_unreg") is None
            assert session.get(EmojiRecord, "old_reg") is not None
    finally:
        await fm.stop_all()
        await emoji_mgr.close()
        await img_pipe.close()
        db.close()


def test_item7_maibot_toml_importer_preview_apply_and_real_config(tmp_path: Path) -> None:
    sample_toml = """
[bot]
nickname = "小测试"
alias_names = ["测试姬", "bot"]

[personality]
personality = "一个温柔的群友"
behavior_style = "自然接话"
reply_style = "简短口语"
multiple_reply_style = ["极简回复"]
multiple_probability = 0.2

[chat]
enable_reply_at = true
max_context_size = 42
max_private_context_size = 80

[chat.reply_timing]
message_debounce_mode = "steady"
private_message_debounce_mode = "fast"
talk_value = 0.0
mentioned_bot_reply = true
inevitable_at_reply = true
no_action_backoff_base_seconds = 15
no_action_backoff_cap_seconds = 300
no_action_backoff_start_count = 2
no_action_backoff_bypass_pending_count = 6

[chat.reply_timing.talk_rule_groups]
active_group = "默认"
[[chat.reply_timing.talk_rule_groups.groups]]
name = "默认"
[[chat.reply_timing.talk_rule_groups.groups.rules]]
enabled = true
platform = "qq"
item_id = "2000000001"
rule_type = "group"
time = "00:00-23:59"
value = 0.8

[experimental.group_attention_drift]
enabled = true
drift_level = "scattered"
anchor_policy = "balanced"
reaction_style = "lively"

[message_receive]
ban_words = ["违规词"]
ban_msgs_regex = ["^/cmd"]

[expression]
expression_self_reflect = true
use_vector_expression = true

[[expression.expression_groups]]
[[expression.expression_groups.targets]]
platform = "qq"
item_id = "1000000001"
rule_type = "private"
[[expression.expression_groups.targets]]
platform = "qq"
item_id = "2000000001"
rule_type = "group"

[a_memorix.integration]
heuristic_memory_cross_chat_enabled = false
heuristic_memory_recall_max_chars = 900
person_profile_injection_max_profiles = 3

[a_memorix.embedding]
dimension = 4096
dimension_request_mode = "explicit"
batch_size = 32
"""
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    llm = OpenAICompatClient(cm)
    mem = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emoji_mgr,
        learning_service=learning,
        llm_client=llm,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        memory_service=mem,
        llm_client=llm,
        emoji_manager=emoji_mgr,
        learning_service=learning,
    )
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        # Dry-run preview must not modify active config
        r_prev = client.post("/api/config/import-maibot", json={"toml_content": sample_toml, "apply": False})
        assert r_prev.status_code == 200
        prev = r_prev.json()
        assert prev["applied"] is False
        assert len(prev["imported_items"]) >= 5
        assert cm.config.personality.nickname == "麦麦"

        # Apply updates config and persists cleanly
        r_apply = client.post("/api/config/import-maibot", json={"toml_content": sample_toml, "apply": True})
        assert r_apply.status_code == 200
        assert cm.config.personality.nickname == "小测试"
        assert cm.config.reply_timing.max_context_size == 42
        assert cm.config.reply_timing.no_action_backoff_enabled is True
        assert cm.config.reply_timing.no_action_backoff_base_seconds == 15.0
        assert cm.config.reply_timing.group_attention_drift.enabled is True
        assert cm.config.message_filter.ban_words == ["违规词"]
        assert cm.config.learning.expression_self_reflect is True
        assert cm.config.memory.embedding_dimension == 4096
        assert len(cm.config.sharing_groups) == 1
        assert cm.config.sharing_groups[0].share_expression is True

        # Manual maintenance cleanup endpoint works cleanly
        r_clean = client.post("/api/maintenance/cleanup-cache")
        assert r_clean.status_code == 200
        assert r_clean.json()["ok"] is True

        # Parse the on-disk upstream format independently of the import preview.
        source_cfg = tmp_path / "bot_config.toml"
        source_cfg.write_text(sample_toml.replace("小测试", "独立样例") + "\n[desktop_pet]\nenabled = false\n", encoding="utf-8")
        patch, imported_items, skipped_items = parse_maibot_bot_config_toml(source_cfg.read_text(encoding="utf-8"))
        assert patch["personality"]["nickname"] == "独立样例"
        assert patch["reply_timing"]["talk_value"] == 0.0
        assert patch["memory"]["embedding_dimension"] == 4096
        assert len(imported_items) >= 6
        assert len(skipped_items) >= 1
    finally:
        db.close()
