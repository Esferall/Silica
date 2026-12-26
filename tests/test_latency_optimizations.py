"""Tests for per-session wait_events isolation, warm Replier handoff, and pre-injection compaction."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import asyncio
import json
import pytest
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import BackgroundTaskRecord, McpPlanRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import (
    _JARGON_PRE_INJECT_MEANING_MAX_CHARS,
    LearningService,
    _compact_jargon_meaning_for_inject,
)
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.files import ChatFileManager
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import (
    _PROFILE_PRE_INJECT_MAX_CHARS,
    _compact_profile_summary_for_inject,
)
from maibot_mcp.onebot.models import InboundEvent, make_session_id


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []
        self._seq = 0

    def status(self) -> Dict[str, Any]:
        return {"enabled": True, "ws_connected": True, "bot_qq": self.bot_qq, "bot_nickname": "echo"}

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
        mid = f"m_{self._seq}"
        self.sent.append(
            {
                "message_id": mid,
                "chat_type": chat_type,
                "target_id": target_id,
                "text": text,
                "quote_msg_id": quote_msg_id,
                "mention_user_ids": list(mention_user_ids or []),
            }
        )
        return {"message_id": mid, "segments": [{"type": "text", "data": {"text": text}}]}


def _build_event(
    *,
    session_id: str,
    msg_id: str,
    sender_id: str,
    sender_name: str,
    text: str,
    is_at_bot: bool = False,
) -> InboundEvent:
    platform, chat_type, target_id = session_id.split(":", 2)
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform=platform,
        chat_type=chat_type,
        target_id=target_id,
        display_name="测试会话",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        timestamp=now,
        received_at=now,
    )


async def _call(proto: McpProtocolService, grant: Any, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    res = await proto.call_tool(
        grant=grant,
        name=name,
        arguments=arguments,
        cancel_event=asyncio.Event(),
    )
    return json.loads(res[0].text)  # type: ignore[union-attr]


def test_pre_injection_compaction_preserves_confirmed_facts_and_caps_jargon() -> None:
    huge_kernel = "# 人物画像\n" + ("这是一段很长的历史互动描述，包含大量细节。" * 45)
    confirmed = "- 是机器人主人小舟同学\n- 喜欢简洁直接的对话节奏"
    raw_summary = f"{huge_kernel}\n\n## 已确认人物事实\n{confirmed}"

    compacted = _compact_profile_summary_for_inject(raw_summary)
    assert len(compacted) <= _PROFILE_PRE_INJECT_MAX_CHARS
    assert "## 已确认人物事实" in compacted
    assert "是机器人主人小舟同学" in compacted

    long_jargon = "哈基米原本来自赛马娘二创蜂蜜之歌空耳。\n后来在短视频平台演变为泛指可爱小猫咪或整活BGM的常见网络流行梗，语境非常广泛。" * 2
    short_jargon = _compact_jargon_meaning_for_inject(long_jargon)
    assert len(short_jargon) <= _JARGON_PRE_INJECT_MEANING_MAX_CHARS
    assert "\n" not in short_jargon


@pytest.mark.asyncio
async def test_concurrent_per_session_wait_events_never_head_of_line_blocks(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            },
            "files": {"enabled": True},
        }
    )
    db = DatabaseManager(cfg_mgr.data_dir / "maibot.db")
    onebot = _StubOneBot()
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    img_pipe = ImagePipeline(cfg_mgr, cfg_mgr.data_dir / "media_cache")
    chat_files = ChatFileManager(config_manager=cfg_mgr, db=db, onebot=onebot)  # type: ignore[arg-type]
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=onebot,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        chat_files=chat_files,
    )
    grant, _ = grants.create_grant_sync(name="test", allow_files=True)

    priv_sid = make_session_id("private", "1000000001")
    grp_sid = make_session_id("group", "2000000001")

    priv_wait_task = asyncio.create_task(
        _call(proto, grant, "wait_events", {"session_id": priv_sid, "timeout_seconds": 3.0, "known_prompt_version": "skip"})
    )
    grp_wait_task = asyncio.create_task(
        _call(proto, grant, "wait_events", {"session_id": grp_sid, "timeout_seconds": 3.0, "known_prompt_version": "skip"})
    )
    await asyncio.sleep(0.05)

    # Group arrives first and stays unsettled (simulating slow group image reasoning)
    await focus.ingest_event(
        _build_event(session_id=grp_sid, msg_id="g_1", sender_id="10001", sender_name="群友甲", text="@echo 看下这几张图", is_at_bot=True)
    )
    grp_batch = await asyncio.wait_for(grp_wait_task, timeout=1.0)
    assert grp_batch["status"] == "events"
    assert [s["session_id"] for s in grp_batch["sessions"]] == [grp_sid]
    assert not priv_wait_task.done()

    # Private message arrives while group batch is STILL unsettled — private waiter wakes immediately!
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="p_1", sender_id="1000000001", sender_name="小舟同学", text="在吗")
    )
    priv_batch = await asyncio.wait_for(priv_wait_task, timeout=1.0)
    assert priv_batch["status"] == "events"
    assert [s["session_id"] for s in priv_batch["sessions"]] == [priv_sid]

    # Batch-scoped cross-session isolation: group batch_id cannot read private history even while private batch is active!
    blocked = await _call(
        proto,
        grant,
        "get_recent_messages",
        {"session_id": priv_sid, "batch_id": grp_batch["batch_id"]},
    )
    assert blocked["ok"] is False
    assert blocked["error_type"] == "cross_session_denied"

    allowed = await _call(
        proto,
        grant,
        "get_recent_messages",
        {"session_id": priv_sid, "batch_id": priv_batch["batch_id"]},
    )
    assert allowed["ok"] is True


@pytest.mark.asyncio
async def test_warm_replier_zero_tail_handoff_settles_batch_before_waiting(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
            },
            "post_process": {"splitter_enable": False},
        }
    )
    db = DatabaseManager(cfg_mgr.data_dir / "maibot.db")
    onebot = _StubOneBot()
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    img_pipe = ImagePipeline(cfg_mgr, cfg_mgr.data_dir / "media_cache")
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=onebot,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    grant, _ = grants.create_grant_sync(name="test", allow_files=True)
    priv_sid = make_session_id("private", "1000000001")

    # Turn 1 (cold start): receive batch 1, Replier calls execute_reply with wait_next_task_seconds=120
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="p_10", sender_id="1000000001", sender_name="小舟同学", text="第一句")
    )
    w1 = await _call(proto, grant, "wait_events", {"session_id": priv_sid, "timeout_seconds": 2.0, "known_prompt_version": "skip"})
    assert w1["sessions"][0]["replier_warm_waiting"] is False
    b1 = w1["batch_id"]

    replier_exec_1 = asyncio.create_task(
        _call(
            proto,
            grant,
            "execute_reply",
            {
                "batch_id": b1,
                "session_id": priv_sid,
                "text": "收到第一句啦",
                "wait_next_task_seconds": 120.0,
            },
        )
    )
    # Planner pipelines wait_events(after_batch_id=b1) — must unblock as soon as bubble 1 is sent, even while replier_exec_1 stays parked!
    await asyncio.sleep(0.08)
    assert len(onebot.sent) == 1
    assert not replier_exec_1.done()
    assert proto.has_warm_replier(priv_sid) is True

    # Turn 2 (warm): second message arrives -> wait_events reports replier_warm_waiting=True -> dispatch_reply_task wakes replier_exec_1 in <5ms!
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="p_11", sender_id="1000000001", sender_name="小舟同学", text="第二句跟上")
    )
    w2 = await _call(
        proto,
        grant,
        "wait_events",
        {"session_id": priv_sid, "after_batch_id": b1, "timeout_seconds": 2.0, "known_prompt_version": "skip"},
    )
    assert w2["status"] == "events"
    assert w2["sessions"][0]["replier_warm_waiting"] is True
    b2 = w2["batch_id"]

    disp = await _call(
        proto,
        grant,
        "dispatch_reply_task",
        {
            "batch_id": b2,
            "session_id": priv_sid,
            "reply_style": "简短表达",
            "chat_anlyze": "对方继续打招呼测试第二句响应",
            "expect_warm": True,
        },
    )
    assert disp["ok"] is True
    assert disp["delivered_to_warm_replier"] is True

    exec_1_out = await asyncio.wait_for(replier_exec_1, timeout=1.0)
    assert exec_1_out["ok"] is True
    assert exec_1_out["next_reply_task"]["batch_id"] == b2
    assert exec_1_out["next_reply_task"]["reply_style"] == "简短表达"
    assert any("第二句跟上" in line for line in exec_1_out["next_reply_task"]["new_events"])


@pytest.mark.asyncio
async def test_option_a_execute_reply_wait_scope_compact_rotation_and_bg_gate(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            },
            "post_process": {"splitter_enable": False},
            "learning": {"enabled": True},
        }
    )
    db = DatabaseManager(cfg_mgr.data_dir / "maibot.db")
    onebot = _StubOneBot()
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    img_pipe = ImagePipeline(cfg_mgr, cfg_mgr.data_dir / "media_cache")
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=None,  # type: ignore[arg-type]
        focus_manager=focus,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=None,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=onebot,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        learning_service=learning,
    )
    grant, _ = grants.create_grant_sync(name="opt_a", allow_files=True)
    priv_sid = make_session_id("private", "1000000001")
    grp_sid = make_session_id("group", "2000000001")

    # 1. Private batch arrives -> Option A agent calls execute_reply(wait_after_send=True, wait_session_id=priv_sid, compact_wait_result=True)
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="pa_1", sender_id="1000000001", sender_name="小舟同学", text="测试单层直回")
    )
    w_priv = await _call(
        proto,
        grant,
        "wait_events",
        {"session_id": priv_sid, "timeout_seconds": 2.0, "known_prompt_version": "skip", "compact_wait_result": True},
    )
    assert w_priv["status"] == "events"
    assert "group_id" not in w_priv
    assert "replier_warm_waiting" not in w_priv["sessions"][0]

    priv_exec_task = asyncio.create_task(
        _call(
            proto,
            grant,
            "execute_reply",
            {
                "batch_id": w_priv["batch_id"],
                "session_id": priv_sid,
                "bubbles": ["收到单层直回"],
                "wait_after_send": True,
                "wait_session_id": priv_sid,
                "wait_timeout_seconds": 2.5,
                "compact_wait_result": True,
            },
        )
    )
    await asyncio.sleep(0.08)
    assert len(onebot.sent) == 1
    assert not priv_exec_task.done()

    # 2. Group message arrives while Private execute_reply is parked -> MUST NOT be stolen by Private waiter!
    await focus.ingest_event(
        _build_event(session_id=grp_sid, msg_id="ga_1", sender_id="10002", sender_name="群友乙", text="@echo 群里说话", is_at_bot=True)
    )
    await asyncio.sleep(0.08)
    assert not priv_exec_task.done()

    grp_batch = await _call(
        proto,
        grant,
        "wait_events",
        {"session_id": grp_sid, "timeout_seconds": 1.5, "known_prompt_version": "skip", "compact_wait_result": True},
    )
    assert grp_batch["status"] == "events"
    assert [s["session_id"] for s in grp_batch["sessions"]] == [grp_sid]

    # 3. Second private message arrives -> wakes Private execute_reply with compact receipt & compact wait_result!
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="pa_2", sender_id="1000000001", sender_name="小舟同学", text="私聊第二条")
    )
    priv_exec_out = await asyncio.wait_for(priv_exec_task, timeout=1.5)
    assert priv_exec_out["ok"] is True
    assert priv_exec_out["send_receipt"]["sent_count"] == 1
    assert "messages" not in priv_exec_out["send_receipt"]
    assert priv_exec_out["wait_result"]["status"] == "events"
    assert priv_exec_out["wait_result"]["sessions"][0]["session_id"] == priv_sid

    # 4. Zero-cron BG gate & quiet-window rotation check
    assert await learning.count_available_tasks() == 0
    with db.session() as session:
        session.add(
            BackgroundTaskRecord(
                task_id="bg_test_1",
                task_type="chat_learn",
                dedup_key="chat_learn:test:1",
                session_id=grp_sid,
                status="PENDING",
                payload_json="{}",
            )
        )
    assert await learning.count_available_tasks() == 1

    # Private idle timeout NEVER carries bg_backlog_count and never triggers server-side rotation
    priv_idle = await _call(
        proto,
        grant,
        "plan_reply",
        {
            "batch_id": priv_exec_out["wait_result"]["batch_id"],
            "action": "silence",
            "wait_session_id": priv_sid,
            "wait_timeout_seconds": 1.0,
            "compact_wait_result": True,
        },
    )
    assert priv_idle["wait_result"]["status"] == "idle"
    assert "bg_backlog_count" not in priv_idle["wait_result"]
    assert "rotate_context" not in priv_idle["wait_result"]

    # Group idle timeout DOES surface bg_backlog_count=1 when real backlog exists
    grp_idle = await _call(
        proto,
        grant,
        "plan_reply",
        {
            "batch_id": grp_batch["batch_id"],
            "action": "silence",
            "wait_session_id": grp_sid,
            "wait_timeout_seconds": 1.0,
            "compact_wait_result": True,
        },
    )
    assert grp_idle["wait_result"]["status"] == "idle"
    assert grp_idle["wait_result"]["bg_backlog_count"] == 1


@pytest.mark.asyncio
async def test_execute_reply_a_reply_style_alias_and_cjk_bubble_split(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            },
            "post_process": {"splitter_enable": True, "max_split_num": 4, "typing_speed": 0.0},
        }
    )

    db = DatabaseManager(cfg_mgr.data_dir / "maibot.db")
    focus = FocusManager(cfg_mgr, db)
    snow = _StubOneBot()
    grants = GrantManager(db)
    img_pipe = ImagePipeline(cfg_mgr, cfg_mgr.data_dir / "media_cache")
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=None,  # type: ignore[arg-type]
        focus_manager=focus,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=None,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        learning_service=learning,
    )
    grant, _ = grants.create_grant_sync(name="test_style")

    # Verify a_reply_style is declared before bubbles in execute_reply schema keys
    tools = proto.tool_definitions(grant)
    exec_tool = next(t for t in tools if t.name == "execute_reply")
    prop_keys = list(exec_tool.inputSchema["properties"].keys())
    assert "a_reply_style" in prop_keys
    assert prop_keys.index("a_reply_style") < prop_keys.index("bubbles")

    priv_sid = make_session_id("private", "1000000001")
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="p_s1", sender_id="1000000001", sender_name="小舟同学", text="还画啥不")
    )
    batch = await _call(proto, grant, "wait_events", {"session_id": priv_sid, "timeout_seconds": 2.0})
    out = await _call(
        proto,
        grant,
        "execute_reply",
        {
            "a_reply_style": "简短表达",
            "batch_id": batch["batch_id"],
            "session_id": priv_sid,
            "bubbles": ["我又看了眼昨天拍的山顶日出，前景的松树刚好挡住了太阳，打算周末换个角度重新拍一张"],
            "wait_after_send": False,
        },
    )
    assert out["ok"] is True
    assert [m["text"] for m in snow.sent] == [
        "我又看了眼昨天拍的山顶日出",
        "前景的松树刚好挡住了太阳",
        "打算周末换个角度重新拍一张",
    ]
    from sqlmodel import select

    with db.session(auto_commit=False) as session:
        plans = list(session.exec(select(McpPlanRecord).where(McpPlanRecord.target_session_id == priv_sid)).all())
    assert len(plans) == 1
    assert plans[0].reply_style == "简短表达"

    # Also verify a_reply_style="长回复" preserves the bubble unsplit
    snow.sent.clear()
    await focus.ingest_event(
        _build_event(session_id=priv_sid, msg_id="p_s2", sender_id="1000000001", sender_name="小舟同学", text="详细讲讲")
    )
    batch2 = await _call(proto, grant, "wait_events", {"session_id": priv_sid, "timeout_seconds": 2.0})
    long_text = "我又看了眼昨天拍的山顶日出，前景的松树刚好挡住了太阳，打算周末换个角度重新拍一张"
    out2 = await _call(
        proto,
        grant,
        "execute_reply",
        {
            "a_reply_style": "长回复",
            "batch_id": batch2["batch_id"],
            "session_id": priv_sid,
            "bubbles": [long_text],
            "wait_after_send": False,
        },
    )
    assert out2["ok"] is True
    assert [m["text"] for m in snow.sent] == [long_text]


@pytest.mark.asyncio
async def test_lossless_inline_payload_budget_and_delta_chat_prompt(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            },
            "personality": {
                "personality": "松弛直白的网友设定" * 80,
                "behavior_style": "有事说事不铺陈" * 70,
                "reply_style": "原版口语回复习惯",
                "group_chat_prompt": "群聊专属规则",
                "private_chat_prompt": "私聊专属规则",
            },
        }
    )
    v_init = cfg_mgr.config.prompt_version()

    # 1. Tuning server-only runtime knobs (talk_value / debounce / backoff) MUST NOT invalidate prompt_version
    await cfg_mgr.update(
        {
            "reply_timing": {
                "talk_value": 0.45,
                "no_action_backoff_base_seconds": 30.0,
                "group_quote_frequency": "never",
            }
        }
    )
    assert cfg_mgr.config.prompt_version() == v_init

    db = DatabaseManager(cfg_mgr.data_dir / "inline_budget.db")
    onebot = _StubOneBot()
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    img_pipe = ImagePipeline(cfg_mgr, cfg_mgr.data_dir / "media_cache")
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=None,  # type: ignore[arg-type]
        focus_manager=focus,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=None,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=onebot,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        learning_service=learning,
    )
    grant, _ = grants.create_grant_sync(name="inline_opt", allow_background_tasks=True)
    grp_sid = make_session_id("group", "2000000001")

    try:
        # 2. Updating reply_style bumps prompt_version, and compact mode with known v_init emits ONLY delta!
        await cfg_mgr.update({"personality": {"reply_style": "更新后的朴素短句习惯"}})
        v_new = cfg_mgr.config.prompt_version()
        assert v_new != v_init

        await focus.ingest_event(
            _build_event(session_id=grp_sid, msg_id="g_delta_1", sender_id="1001", sender_name="群友", text="@echo 测试增量", is_at_bot=True)
        )
        raw_items = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={
                "session_id": grp_sid,
                "timeout_seconds": 1.5,
                "known_prompt_version": v_init,
                "compact_wait_result": True,
            },
            cancel_event=asyncio.Event(),
        )
        raw_text = raw_items[0].text  # type: ignore[union-attr]
        assert ": " not in raw_text  # compact JSON separators
        parsed = json.loads(raw_text)
        assert parsed["prompt_version"] == v_new
        assert parsed["chat_prompt"] == {"updated_fields_only": True, "reply_style": "更新后的朴素短句习惯"}
        assert len(raw_text.encode("utf-8")) < 2000

        # Also verify unknown baseline on group channel still omits private_chat_prompt and reply_timing
        await focus.ingest_event(
            _build_event(session_id=grp_sid, msg_id="g_scoped_2", sender_id="1001", sender_name="群友", text="@echo 全量裁剪", is_at_bot=True)
        )
        scoped_out = await _call(
            proto,
            grant,
            "wait_events",
            {
                "session_id": grp_sid,
                "timeout_seconds": 1.5,
                "known_prompt_version": "",
                "compact_wait_result": True,
            },
        )
        cp = scoped_out["chat_prompt"]
        assert "group_chat_prompt" in cp
        assert "private_chat_prompt" not in cp
        assert "reply_timing" not in cp

        # 3. Background claim_tasks enforces 8 KiB lossless batching across sequential claims
        big_chat_payload = json.dumps({"dialogue": "群友发言内容测试行\n" * 130}, ensure_ascii=False)
        assert len(big_chat_payload.encode("utf-8")) > 3500
        with db.session() as session:
            for idx in range(3):
                session.add(
                    BackgroundTaskRecord(
                        task_id=f"big_bg_{idx}",
                        task_type="chat_learn",
                        dedup_key=f"chat_learn:big:{idx}",
                        session_id=grp_sid,
                        status="PENDING",
                        payload_json=big_chat_payload,
                    )
                )

        drained_ids: List[str] = []
        calls = 0
        while True:
            c_res = await proto.call_tool(
                grant=grant,
                name="claim_background_tasks",
                arguments={"limit": 6},
                cancel_event=asyncio.Event(),
            )
            c_bytes = len(c_res[0].text.encode("utf-8"))  # type: ignore[union-attr]
            c_json = json.loads(c_res[0].text)  # type: ignore[union-attr]
            assert c_bytes < 9500
            if c_json["claimed_count"] == 0:
                break
            calls += 1
            drained_ids.extend(t["task_id"] for t in c_json["tasks"])
        assert calls >= 2  # split across multiple <10KB claims rather than one >12KB spill
        assert drained_ids == ["big_bg_0", "big_bg_1", "big_bg_2"]

        # 4. Verify attach_at resolves msg_id -> sender_id AND preserves explicit @ even when quote=True
        onebot.sent.clear()
        await focus.ingest_event(
            _build_event(session_id=grp_sid, msg_id="g_at_msg_99", sender_id="1000000002", sender_name="示例成员乙", text="@echo 在吗", is_at_bot=True)
        )
        w_at = await _call(
            proto,
            grant,
            "wait_events",
            {"session_id": grp_sid, "timeout_seconds": 1.5, "known_prompt_version": "skip", "compact_wait_result": True},
        )
        r_at = await _call(
            proto,
            grant,
            "execute_reply",
            {
                "batch_id": w_at["batch_id"],
                "session_id": grp_sid,
                "target_msg_id": "g_at_msg_99",
                "quote": True,
                "attach_at": ["g_at_msg_99"],
                "bubbles": ["在呢"],
                "wait_after_send": False,
            },
        )
        assert r_at["ok"] is True
        assert onebot.sent[-1]["mention_user_ids"] == ["1000000002"]
    finally:
        await focus.stop_all()
        db.close()
