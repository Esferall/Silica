"""Comprehensive tests for v1.4.9-aligned enhancements:
1. Emoji lock protection (eviction, cache cleanup, ban/delete guards, WebUI API).
2. Per-chat jargon multi-meaning precedence, auto_update_paused, clues, and fork API.
3. Schedule creator tracking and automatic group @ mention on due reminder.
4. Plugin-level usage permission matrix (modules.usage_permissions) across commands, tools, and WebUI.
"""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi.testclient import TestClient
from PIL import Image

import asyncio
import base64
import json
import time

from maibot_mcp.core.config import ConfigManager, SharingGroupConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.maibot_importer import parse_maibot_bot_config_toml
from maibot_mcp.core.models import ChatSessionRecord, EmojiRecord, JargonRecord
from maibot_mcp.core.schedule import ScheduleService
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.plugin_runtime.contracts import (
    NativePlugin,
    NativePluginMeta,
    PluginCommandContext,
    PluginCommandResult,
    PluginCommandSpec,
    PluginToolContext,
    PluginToolResult,
    PluginToolSpec,
)
from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent, make_session_id
from maibot_mcp.webui.app import create_webui_app


def _make_png_bytes(rgb: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="PNG")
    return buf.getvalue()


def _make_png_b64(rgb: tuple[int, int, int]) -> str:
    return "data:image/png;base64," + base64.b64encode(_make_png_bytes(rgb)).decode("ascii")


def _make_event(
    *,
    session_id: str,
    target_id: str,
    msg_id: str,
    text: str,
    chat_type: str = "group",
    sender_id: str = "1000000001",
    sender_name: str = "小舟同学",
    is_at_bot: bool = False,
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="测试群" if chat_type == "group" else sender_name,
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        pure_text=text,
        timestamp=now,
        received_at=now,
    )


class _StubOneBot:
    def __init__(self, bot_qq: str = "3000000001") -> None:
        self.bot_qq = bot_qq
        self.sent: List[Dict[str, Any]] = []
        self._seq = 0

    async def send_message(
        self,
        *,
        chat_type: str,
        target_id: str,
        text: str = "",
        quote_msg_id: str = "",
        mention_user_ids: Optional[List[str]] = None,
        image_bytes: Optional[bytes] = None,
        image_url: str = "",
        is_emoji: bool = False,
    ) -> Dict[str, Any]:
        self._seq += 1
        self.sent.append(
            {
                "chat_type": chat_type,
                "target_id": target_id,
                "text": text,
                "quote_msg_id": quote_msg_id,
                "mention_user_ids": list(mention_user_ids or []),
                "image_bytes": image_bytes,
                "image_url": image_url,
                "is_emoji": is_emoji,
            }
        )
        return {"message_id": f"bot_msg_{self._seq}"}


class _DummyPermPlugin(NativePlugin):
    meta = NativePluginMeta(
        plugin_id="builtin.perm_test",
        name="权限测试插件",
        version="1.0.0",
        description="测试 usage_permissions 矩阵",
        author="test",
    )

    def get_commands(self) -> List[PluginCommandSpec]:
        return [
            PluginCommandSpec(
                plugin_id=self.meta.plugin_id,
                name="ping",
                pattern=r"^/ping\b",
                description="Ping 测试指令",
            )
        ]

    def get_tools(self) -> List[PluginToolSpec]:
        return [
            PluginToolSpec(
                plugin_id=self.meta.plugin_id,
                name="echo",
                description="回显测试工具",
                parameters_schema={
                    "type": "object",
                    "properties": {"msg": {"type": "string"}},
                    "required": ["msg"],
                },
                expose_via_proxy=True,
                requires_session=False,
                has_side_effects=False,
            )
        ]

    async def handle_command(self, command_name: str, ctx: PluginCommandContext) -> PluginCommandResult:
        return PluginCommandResult(handled=True, message=f"pong:{ctx.sender_id}", block_propagation=True)

    async def handle_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        ctx: PluginToolContext,
    ) -> PluginToolResult:
        return PluginToolResult(ok=True, text=f"echo:{arguments.get('msg', '')}", data={"sid": ctx.session_id})


async def test_emoji_lock_protection_eviction_cleanup_and_api(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.enabled = False
    cfg.learning.emoji_do_replace = True
    cm.save_sync(cfg)
    cm.config.learning.emoji_max_count = 2

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    llm = OpenAICompatClient(cm)
    mem = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    emoji = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=emoji,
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
        emoji_manager=emoji,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # Upload 2 emojis up to emoji_max_count=2
        r_a = client.post(
            "/api/emojis/upload",
            json={"data_base64": _make_png_b64((255, 0, 0)), "description": "红", "emotion_tags": ["开心"]},
        )
        assert r_a.status_code == 200
        h_a = r_a.json()["emoji"]["emoji_hash"]

        r_b = client.post(
            "/api/emojis/upload",
            json={"data_base64": _make_png_b64((0, 255, 0)), "description": "绿", "emotion_tags": ["惊讶"]},
        )
        assert r_b.status_code == 200
        h_b = r_b.json()["emoji"]["emoji_hash"]

        # Lock A -> eviction must strictly pick unlocked B
        r_lock_a = client.post(f"/api/emojis/{h_a}/lock", json={"is_locked": True})
        assert r_lock_a.status_code == 200
        assert r_lock_a.json()["emoji"]["is_locked"] is True

        r_c = client.post(
            "/api/emojis/upload",
            json={"data_base64": _make_png_b64((0, 0, 255)), "description": "蓝", "emotion_tags": ["淡定"]},
        )
        assert r_c.status_code == 200
        assert r_c.json()["evicted_hash"] == h_b
        h_c = r_c.json()["emoji"]["emoji_hash"]

        # Lock C as well -> all registered emojis are now locked, uploading D must fail with 400
        assert client.post(f"/api/emojis/{h_c}/lock", json={"is_locked": True}).status_code == 200
        r_d = client.post(
            "/api/emojis/upload",
            json={"data_base64": _make_png_b64((255, 255, 0)), "description": "黄", "emotion_tags": ["困"]},
        )
        assert r_d.status_code == 400
        assert "锁定" in r_d.json()["detail"]

        # Filter & stats check
        r_locked = client.get("/api/emojis?locked=locked")
        assert r_locked.status_code == 200
        assert r_locked.json()["total"] == 2
        assert r_locked.json()["stats"]["locked"] == 2

        # Locked emoji cannot be banned or deleted; batch delete skips locked and deletes unlocked B
        assert client.post(f"/api/emojis/{h_a}/ban").status_code == 400
        assert client.delete(f"/api/emojis/{h_a}").status_code == 400

        r_bdel = client.post("/api/emojis/batch/delete", json={"emoji_hashes": [h_a, h_b]})
        assert r_bdel.status_code == 200
        assert r_bdel.json()["deleted"] == 1
        assert r_bdel.json()["skipped_locked"] == 1

        # Cleanup skips old unregistered locked emojis while deleting old unregistered unlocked emojis
        old_ts = time.time() - 60 * 86400
        with db.session() as session:
            session.add(
                EmojiRecord(
                    emoji_hash="old_locked_cache",
                    file_path="",
                    description="旧锁定",
                    is_registered=False,
                    is_banned=False,
                    is_locked=True,
                    created_at=old_ts,
                )
            )
            session.add(
                EmojiRecord(
                    emoji_hash="old_unlocked_cache",
                    file_path="",
                    description="旧未锁",
                    is_registered=False,
                    is_banned=False,
                    is_locked=False,
                    created_at=old_ts,
                )
            )
        removed = emoji.cleanup_expired_cache_sync(retention_days=7, no_file_retention_days=7)
        assert removed == 1
        with db.session(auto_commit=False) as session:
            assert session.get(EmojiRecord, "old_locked_cache") is not None
            assert session.get(EmojiRecord, "old_unlocked_cache") is None
    finally:
        await llm.close()
        db.close()


async def test_jargon_per_chat_multi_meaning_precedence_and_auto_update_pause(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.enabled = False
    cfg.learning.jargon_min_count = 2
    cfg.sharing_groups = [
        SharingGroupConfig.model_validate(
            {
                "id": "sg_jargon",
                "name": "黑话测试互通组",
                "enabled": True,
                "share_jargon": True,
                "targets": [
                    {"platform": "qq", "chat_type": "group", "item_id": "1001"},
                    {"platform": "qq", "chat_type": "group", "item_id": "1002"},
                ],
            }
        )
    ]
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    sid_1 = make_session_id("group", "1001")
    sid_2 = make_session_id("group", "1002")
    sid_3 = make_session_id("group", "3003")
    with db.session() as session:
        session.add(ChatSessionRecord(session_id=sid_1, platform="qq", chat_type="group", target_id="1001", display_name="吹水一班"))
        session.add(ChatSessionRecord(session_id=sid_2, platform="qq", chat_type="group", target_id="1002", display_name="画画二班"))
        session.add(ChatSessionRecord(session_id=sid_3, platform="qq", chat_type="group", target_id="3003", display_name="独立三班"))

    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    llm = OpenAICompatClient(cm)
    mem = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    emoji = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=emoji,
        image_pipeline=img_pipe,
    )
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
        memory_service=mem,
        learning_service=learning,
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
        learning_service=learning,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # Create Group 1 meaning
        r1 = client.post(
            "/api/learning/jargons",
            json={"content": "开团", "meaning": "晚八点打本", "session_id": sid_1},
        )
        assert r1.status_code == 200
        j1_id = r1.json()["item"]["id"]

        # Exact duplicate in same scope must return 400
        r_dup = client.post(
            "/api/learning/jargons",
            json={"content": "开团", "meaning": "重复定义", "session_id": sid_1},
        )
        assert r_dup.status_code == 400

        # Fork same term to Group 2 with different meaning, and to Global with higher count
        r_fork = client.post(
            f"/api/learning/jargons/{j1_id}/fork",
            json={"session_id": sid_2, "meaning": "画师拼团约稿"},
        )
        assert r_fork.status_code == 200
        assert r_fork.json()["item"]["peer_count"] == 1
        assert r_fork.json()["item"]["peer_scopes"][0]["display_name"] == "吹水一班"

        r_glob = client.post(
            "/api/learning/jargons",
            json={"content": "开团", "meaning": "通用发起活动", "is_global": True},
        )
        assert r_glob.status_code == 200

        # Bump global count to 50 so count alone would beat local entries if precedence were broken
        with db.session() as session:
            glob_rec = session.get(JargonRecord, r_glob.json()["item"]["id"])
            assert glob_rec is not None
            glob_rec.count = 50
            session.add(glob_rec)

        # multi_scope filter shows all 3 entries
        r_ms = client.get("/api/learning/jargons?classification=multi_scope")
        assert r_ms.status_code == 200
        assert r_ms.json()["total"] == 3
        assert r_ms.json()["summary"]["multi_scope_count"] == 3

        # Precedence check: Group 1 -> local, Group 2 -> local, Group 3 -> global fallback
        for sid, tid, expected_meaning, expected_scope in (
            (sid_1, "1001", "晚八点打本", "local"),
            (sid_2, "1002", "画师拼团约稿", "local"),
            (sid_3, "3003", "通用发起活动", "global"),
        ):
            learning._delivered_jargons.clear()
            batch = FocusBatch(
                batch_id=f"b_{tid}",
                group_id="default",
                created_at=time.time(),
                expires_at=time.time() + 60.0,
                events=[_make_event(session_id=sid, target_id=tid, msg_id=f"m_{tid}", text="今晚开团吗")],
                session_watermarks={sid: 1},
                session_names={sid: tid},
            )
            inj = await learning.build_jargon_pre_injections(batch)
            assert len(inj.get("jargons", [])) == 1
            assert inj["jargons"][0]["meaning"] == expected_meaning
            assert inj["jargons"][0]["scope"] == expected_scope

        # Auto-update pause + learning clues preservation
        learning._upsert_jargons_sync(
            sid_1,
            [{"content": "翻车现场", "meaning": "初次含义", "_source_text": "昨晚抽卡又翻车现场了"}],
        )
        r_ai = client.get(f"/api/learning/jargons?session_id={sid_1}&search=翻车现场")
        assert r_ai.status_code == 200
        ai_item = r_ai.json()["items"][0]
        assert ai_item["clues"] == ["昨晚抽卡又翻车现场了"]

        # Pause auto-update -> AI upsert must NOT overwrite meaning, but still appends clue & increments count
        r_pause = client.patch(f"/api/learning/jargons/{ai_item['id']}", json={"auto_update_paused": True})
        assert r_pause.status_code == 200
        assert r_pause.json()["item"]["auto_update_paused"] is True

        learning._upsert_jargons_sync(
            sid_1,
            [{"content": "翻车现场", "meaning": "被AI改写的新含义", "_source_text": "今天代码也翻车现场"}],
        )
        r_after_paused = client.get(f"/api/learning/jargons?classification=paused&session_id={sid_1}")
        assert r_after_paused.status_code == 200
        item_paused = r_after_paused.json()["items"][0]
        assert item_paused["meaning"] == "初次含义"
        assert item_paused["count"] == 2
        assert "今天代码也翻车现场" in item_paused["clues"]

        # Unpause via batch API -> AI upsert can now update meaning
        r_unpause = client.post(
            "/api/learning/jargons/batch/set-paused",
            json={"ids": [ai_item["id"]], "auto_update_paused": False},
        )
        assert r_unpause.status_code == 200
        assert r_unpause.json()["updated"] == 1

        # Reset count <= min_count so AI refinement triggers cleanly
        with db.session() as session:
            rec = session.get(JargonRecord, ai_item["id"])
            assert rec is not None
            rec.count = 1
            rec.is_jargon = False
            session.add(rec)

        learning._upsert_jargons_sync(
            sid_1,
            [{"content": "翻车现场", "meaning": "恢复更新后的释义"}],
        )
        r_updated = client.get(f"/api/learning/jargons?session_id={sid_1}&search=翻车现场")
        assert r_updated.json()["items"][0]["meaning"] == "恢复更新后的释义"
    finally:
        await llm.close()
        db.close()


async def test_schedule_creator_tracking_and_group_at_mention(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.enabled = False
    cfg.modules.schedule_enabled = True
    cfg.reply_timing.enable_reply_at = True
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.onebot.bot_qq = "3000000001"
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    sid_g = make_session_id("group", "2000000001")
    with db.session() as session:
        session.add(
            ChatSessionRecord(
                session_id=sid_g,
                platform="qq",
                chat_type="group",
                target_id="2000000001",
                display_name="小书屋测试群",
            )
        )

    fm = FocusManager(cm, db)
    snow = _StubOneBot(bot_qq="3000000001")
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    sched = ScheduleService(config_manager=cm, db=db, focus_manager=fm)
    grants = GrantManager(db)
    grant, _raw_token = grants.create_grant_sync(name="test_sched", focus_group_id="default", allow_send=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        schedule_service=sched,
    )

    try:
        # Two users speak in the same group batch; user A asks for a reminder
        await fm.ingest_event(
            _make_event(
                session_id=sid_g,
                target_id="2000000001",
                msg_id="m_user_a",
                text="提醒我喝水",
                sender_id="1000000001",
                sender_name="小舟同学",
                is_at_bot=True,
            )
        )
        await fm.ingest_event(
            _make_event(
                session_id=sid_g,
                target_id="2000000001",
                msg_id="m_user_b",
                text="路过插一句话",
                sender_id="555666",
                sender_name="路人甲",
            )
        )
        w1 = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"session_id": sid_g, "timeout_seconds": 2, "known_prompt_version": "skip"},
            cancel_event=asyncio.Event(),
        )
        w1_obj = json.loads(w1[0].text)  # type: ignore[union-attr]
        assert w1_obj["status"] == "events"
        batch1_id = w1_obj["batch_id"]

        # Schedule bound specifically to m_user_a via requester_msg_id
        add_raw = await proto.call_tool(
            grant=grant,
            name="schedule",
            arguments={
                "action": "add",
                "session_id": sid_g,
                "batch_id": batch1_id,
                "requester_msg_id": "m_user_a",
                "text": "该喝水啦",
                "delay_seconds": 0.05,
            },
            cancel_event=asyncio.Event(),
        )
        add_obj = json.loads(add_raw[0].text)  # type: ignore[union-attr]
        assert add_obj["ok"] is True
        assert add_obj["item"]["creator_user_id"] == "1000000001"
        assert add_obj["item"]["creator_name"] == "小舟同学"

        # Settle batch 1 cleanly before due wakeup
        await proto.call_tool(
            grant=grant,
            name="plan_reply",
            arguments={"batch_id": batch1_id, "action": "silence", "wait_after_action": False},
            cancel_event=asyncio.Event(),
        )

        # Let schedule expire and dispatch wakeup
        await asyncio.sleep(0.08)
        dispatched = await sched.tick()
        assert dispatched == 1

        w2 = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"session_id": sid_g, "timeout_seconds": 2, "known_prompt_version": "skip"},
            cancel_event=asyncio.Event(),
        )
        w2_obj = json.loads(w2[0].text)  # type: ignore[union-attr]
        assert w2_obj["status"] == "events"
        ev0 = w2_obj["sessions"][0]["events"][0]
        assert ev0["schedule_event"] is True
        assert ev0["schedule_creator_user_id"] == "1000000001"
        assert ev0["schedule_creator_name"] == "小舟同学"
        assert ev0["auto_at_creator"] is True

        # Execute reply WITHOUT attach_at -> host must automatically @ 1000000001!
        exec_raw = await proto.call_tool(
            grant=grant,
            name="execute_reply",
            arguments={
                "batch_id": w2_obj["batch_id"],
                "session_id": sid_g,
                "a_reply_style": "简短表达",
                "bubbles": ["时间到了，记得喝水"],
                "wait_after_send": False,
            },
            cancel_event=asyncio.Event(),
        )
        exec_obj = json.loads(exec_raw[0].text)  # type: ignore[union-attr]
        assert exec_obj["ok"] is True
        assert len(snow.sent) == 1
        assert snow.sent[0]["mention_user_ids"] == ["1000000001"]

        # Passing bot's own QQ as creator_user_id must NOT record bot_qq as creator
        add_bot = await proto.call_tool(
            grant=grant,
            name="schedule",
            arguments={
                "action": "add",
                "session_id": sid_g,
                "creator_user_id": "3000000001",
                "text": "测试不记录bot自身",
                "delay_seconds": 60,
            },
            cancel_event=asyncio.Event(),
        )
        add_bot_obj = json.loads(add_bot[0].text)  # type: ignore[union-attr]
        assert add_bot_obj["ok"] is True
        assert add_bot_obj["item"]["creator_user_id"] != "3000000001"
    finally:
        db.close()


async def test_plugin_usage_permission_matrix_commands_tools_and_webui(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.enabled = False
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    sid_g1 = make_session_id("group", "1001")
    sid_g2 = make_session_id("group", "2002")
    sid_p_ok = make_session_id("private", "1000000001")
    sid_p_no = make_session_id("private", "888888")
    with db.session() as session:
        session.add(ChatSessionRecord(session_id=sid_g1, platform="qq", chat_type="group", target_id="1001", display_name="白名单群"))
        session.add(ChatSessionRecord(session_id=sid_g2, platform="qq", chat_type="group", target_id="2002", display_name="限制外群"))

    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    prm = PluginRuntimeManager(
        config_manager=cm,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        plugins_root=tmp_path / "data" / "plugins",
    )
    prm.register_native_plugin(_DummyPermPlugin(data_dir=tmp_path / "data" / "plugins" / "builtin.perm_test"))
    await prm.start()

    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        plugin_runtime=prm,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        plugin_runtime=prm,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        pid = "builtin.perm_test"
        tid = f"{pid}.echo"

        # 1. Initially unrestricted -> all groups & unscoped calls pass
        res_open = await prm.call_tool(
            tool_id=tid,
            arguments={"msg": "hi"},
            grant_id="g1",
            session_id=sid_g2,
            display_name="限制外群",
            allow_send=True,
        )
        assert res_open.ok is True

        # 2. Restrict via WebUI PUT /api/plugins/{pid}/usage-permission
        r_set = client.put(
            f"/api/plugins/{pid}/usage-permission",
            json={
                "enabled": True,
                "allow_chats": [sid_g1],
                "allow_users": ["qq:1000000001"],
            },
        )
        assert r_set.status_code == 200
        assert r_set.json()["usage_permission"]["enabled"] is True

        # Verify plugin list API reflects usage_permission
        r_list = client.get("/api/plugins")
        assert r_list.status_code == 200
        plug_row = next(p for p in r_list.json()["plugins"] if p["plugin_id"] == pid)
        assert plug_row["usage_permission"]["enabled"] is True
        assert plug_row["usage_permission"]["allow_chats"] == [sid_g1]

        # 3. Tool discovery & execution enforcement
        assert [t["tool_id"] for t in prm.list_tools(session_id=sid_g1)] == [tid]
        assert prm.list_tools(session_id=sid_g2) == []
        assert prm.describe_tool(tid, session_id=sid_g2) is None
        assert [t["tool_id"] for t in prm.list_tools(session_id=sid_p_ok)] == [tid]
        assert prm.list_tools(session_id=sid_p_no) == []

        # Allowed group chat succeeds
        ok_g1 = await prm.call_tool(
            tool_id=tid, arguments={"msg": "g1"}, grant_id="g1", session_id=sid_g1, display_name="白名单群", allow_send=True
        )
        assert ok_g1.ok is True

        # Disallowed group chat fails
        deny_g2 = await prm.call_tool(
            tool_id=tid, arguments={"msg": "g2"}, grant_id="g1", session_id=sid_g2, display_name="限制外群", allow_send=True
        )
        assert deny_g2.ok is False
        assert "使用范围限制" in deny_g2.error

        # Unscoped call fails closed when usage_permissions enabled
        deny_unscoped = await prm.call_tool(
            tool_id=tid, arguments={"msg": "none"}, grant_id="g1", session_id="", display_name="", allow_send=True
        )
        assert deny_unscoped.ok is False

        # Private chat allowed via allow_users, denied for other user
        ok_p = await prm.call_tool(
            tool_id=tid, arguments={"msg": "p1"}, grant_id="g1", session_id=sid_p_ok, display_name="小舟同学", allow_send=True
        )
        assert ok_p.ok is True
        deny_p = await prm.call_tool(
            tool_id=tid, arguments={"msg": "p2"}, grant_id="g1", session_id=sid_p_no, display_name="陌生人", allow_send=True
        )
        assert deny_p.ok is False

        # 4. Inbound @Command enforcement (allow_chats OR allow_users)
        cmd_g1_other = await prm.dispatch_inbound_command(
            _make_event(session_id=sid_g1, target_id="1001", msg_id="c1", text="/ping", sender_id="999999")
        )
        assert cmd_g1_other.handled is True

        cmd_g2_allowed_user = await prm.dispatch_inbound_command(
            _make_event(session_id=sid_g2, target_id="2002", msg_id="c2", text="/ping", sender_id="1000000001")
        )
        assert cmd_g2_allowed_user.handled is True

        cmd_g2_denied_user = await prm.dispatch_inbound_command(
            _make_event(session_id=sid_g2, target_id="2002", msg_id="c3", text="/ping", sender_id="999999")
        )
        assert cmd_g2_denied_user.handled is False

        # 5. Dynamic send guard immediately revokes when permission changes
        guard, err = prm.authorize_attachment_send(pid, session_id=sid_g1, display_name="白名单群", allow_send=True)
        assert err is None and guard is not None
        assert guard.is_still_allowed is not None and guard.is_still_allowed() is True
        client.put(
            f"/api/plugins/{pid}/usage-permission",
            json={"enabled": True, "allow_chats": [], "allow_users": []},
        )
        assert guard.is_still_allowed() is False

        # 6. MaiBot importer maps plugin.usage_permissions cleanly
        toml_src = """
[plugin.usage_permissions."builtin.sample_media"]
enabled = true
allow_users = ["qq:1000000001"]
allow_chats = ["qq:group:2000000001"]
"""
        patch, imported, _skipped = parse_maibot_bot_config_toml(toml_src, base_config=cm.config)
        assert patch["modules"]["usage_permissions"]["builtin.sample_media"]["enabled"] is True
        assert patch["modules"]["usage_permissions"]["builtin.sample_media"]["allow_chats"] == ["qq:group:2000000001"]
        assert any("权限策略" in item for item in imported)
    finally:
        await prm.stop()
        db.close()
