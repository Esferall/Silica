"""Integration tests for Focus multi-session isolation, offline DB ingestion, and MCP protocol semantics."""

from __future__ import annotations

from pathlib import Path
from PIL import Image
from typing import Any, Dict, List, Optional

from sqlmodel import select

import asyncio
import io
import json
import time

from maibot_mcp.core.config import ConfigManager, FocusTargetRule, SharingGroupConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ExpressionRecord, McpPlanRecord, MessageRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.models import InboundEvent, InboundImage, make_session_id


class FakeOneBot:
    """In-memory OneBot stub capturing all outbound calls."""

    def __init__(self) -> None:
        self.bot_qq = "999000"
        self.sent: List[Dict[str, Any]] = []
        self.reactions: List[Dict[str, Any]] = []
        self.pokes: List[Dict[str, Any]] = []
        self.send_counter = 0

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
        self.send_counter += 1
        rec = {
            "message_id": f"sent_{self.send_counter}",
            "chat_type": chat_type,
            "target_id": target_id,
            "text": text,
            "quote_msg_id": quote_msg_id,
            "mention_user_ids": mention_user_ids,
            "has_image": image_bytes is not None,
            "is_emoji": is_emoji,
        }
        self.sent.append(rec)
        return {"message_id": rec["message_id"], "segments": [{"type": "text", "data": {"text": text}}]}

    async def set_msg_emoji_like(self, message_id: str, emoji_id: str, *, set_like: bool = True) -> Any:
        self.reactions.append({"message_id": message_id, "emoji_id": emoji_id, "set": set_like})
        return {"ok": True}

    async def send_poke(self, *, user_id: str, group_id: str = "") -> Any:
        self.pokes.append({"user_id": user_id, "group_id": group_id})
        return {"ok": True}

    async def get_forward_messages(self, forward_id: str, *, max_nodes: int = 50, max_chars: int = 12000) -> Dict[str, Any]:
        return {"forward_id": forward_id, "nodes": [{"sender": "Alice", "text": "forwarded line"}], "truncated": False}


def _make_event(
    *,
    chat_type: str,
    target_id: str,
    display_name: str,
    msg_id: str,
    sender_id: str = "10001",
    sender_name: str = "测试群友",
    text: str = "hello",
    is_at_bot: bool = False,
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=make_session_id(chat_type, target_id),
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name=display_name,
        account_id="999000",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        timestamp=now,
        received_at=now,
    )


def _setup_stack(tmp_path: Path, *, group_debounce: str = "off", private_debounce: str = "off", typing_speed: float = 0.0):
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.group_debounce_mode = group_debounce  # type: ignore[assignment]
    cfg.reply_timing.private_debounce_mode = private_debounce  # type: ignore[assignment]
    cfg.post_process.typing_speed = typing_speed
    cfg.sharing_groups = [
        SharingGroupConfig(
            id="friends",
            name="好友共享",
            targets=[
                FocusTargetRule(platform="qq", chat_type="group", item_id="100"),
                FocusTargetRule(platform="qq", chat_type="private", item_id="200"),
            ],
        )
    ]
    cm.save_sync(cfg)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="test-agent", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    return cm, db, fm, snow, grants, grant, proto


def _json_payload(contents: list[Any]) -> Dict[str, Any]:
    return json.loads(contents[0].text)


async def test_offline_persists_db_and_never_sends(tmp_path: Path) -> None:
    _cm, db, fm, snow, _grants, _grant, _proto = _setup_stack(tmp_path)
    try:
        ev = _make_event(chat_type="group", target_id="100", display_name="离线测试群", msg_id="m1", text="有人吗")
        await fm.ingest_event(ev)

        with db.session(auto_commit=False) as s:
            rows = list(s.exec(select(MessageRecord)).all())
        assert len(rows) == 1
        assert rows[0].plain_text == "有人吗"
        assert snow.sent == []  # strict silence while Agent offline
        assert fm.sharing.resolve_scopes("qq:group:100", "memory") == ["qq:group:100", "share:friends"]
    finally:
        await fm.stop_all()
        db.close()


async def test_multisession_isolation_group_a_does_not_block_or_stale_private_b(tmp_path: Path) -> None:
    # Group uses steady debounce (4s quiet), Private uses off (immediate)
    _cm, db, fm, snow, _grants, grant, proto = _setup_stack(tmp_path, group_debounce="steady", private_debounce="off")
    try:
        ev_group = _make_event(chat_type="group", target_id="100", display_name="热闹大群", msg_id="g1", text="刷屏1")
        ev_priv = _make_event(chat_type="private", target_id="200", display_name="小明的私聊", msg_id="p1", text="私聊找你")

        await fm.ingest_event(ev_group)
        await fm.ingest_event(ev_priv)

        # Private B flushes immediately without waiting 4s for Group A
        t0 = time.monotonic()
        res = _json_payload(
            await proto.call_tool(grant=grant, name="wait_events", arguments={"timeout_seconds": 2}, cancel_event=asyncio.Event())
        )
        assert time.monotonic() - t0 < 1.0
        assert res["status"] == "events"
        assert len(res["sessions"]) == 1
        assert res["sessions"][0]["session_id"] == "qq:private:200"
        assert res["sessions"][0]["display_name"] == "小明的私聊"
        batch_id = res["batch_id"]

        # While planning/sending to Private B, Group A gets MORE messages -> Private B must NOT become stale!
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="热闹大群", msg_id="g2", text="刷屏2")
        )
        plan = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": batch_id, "action": "reply", "session_id": "qq:private:200"},
                cancel_event=asyncio.Event(),
            )
        )
        assert plan["ok"] is True
        plan_id = plan["plan_id"]

        # Another Group A message right before send_and_wait -> Private B still sends cleanly!
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="热闹大群", msg_id="g3", text="刷屏3")
        )
        send_res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={
                    "plan_id": plan_id,
                    "idempotency_key": "idem_priv_1",
                    "text": "收到私聊啦",
                    "wait_timeout_seconds": 1.0,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert send_res["ok"] is True
        assert send_res["send_receipt"]["sent_count"] == 1
        assert snow.sent[0]["target_id"] == "200"
    finally:
        await fm.stop_all()
        db.close()


async def test_target_stale_detection_idempotency_and_draft_guard_recovery(tmp_path: Path) -> None:
    _cm, db, fm, snow, _grants, grant, proto = _setup_stack(tmp_path)
    try:
        await fm.ingest_event(_make_event(chat_type="group", target_id="100", display_name="开发群", msg_id="m1", text="问题1"))
        ev1 = _json_payload(
            await proto.call_tool(grant=grant, name="wait_events", arguments={"timeout_seconds": 2}, cancel_event=asyncio.Event())
        )
        plan1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": ev1["batch_id"], "action": "reply"},
                cancel_event=asyncio.Event(),
            )
        )
        assert plan1["ok"] is True

        # New message in SAME session before send -> stale abort with 0 sent
        await fm.ingest_event(_make_event(chat_type="group", target_id="100", display_name="开发群", msg_id="m2", text="补充问题2"))
        stale_res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={"plan_id": plan1["plan_id"], "idempotency_key": "idem_stale", "text": "旧回复"},
                cancel_event=asyncio.Event(),
            )
        )
        assert stale_res["ok"] is False
        assert stale_res["stale"] is True
        assert stale_res["sent_count"] == 0
        assert len(snow.sent) == 0

        # Re-plan using recovery batch returned in updated_chat
        recovery_batch_id = stale_res["updated_chat"]["batch_id"]
        plan2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": recovery_batch_id, "action": "reply"},
                cancel_event=asyncio.Event(),
            )
        )
        assert plan2["ok"] is True

        # Draft leak blocked without consuming plan2
        bad = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={"plan_id": plan2["plan_id"], "idempotency_key": "idem_bad", "text": "<think>未闭合思考"},
                cancel_event=asyncio.Event(),
            )
        )
        assert bad["ok"] is False
        assert bad["error_type"] == "draft_leak"
        assert len(snow.sent) == 0

        # Retry with clean text succeeds
        good = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={
                    "plan_id": plan2["plan_id"],
                    "idempotency_key": "idem_good",
                    "text": "收到补充了",
                    "wait_timeout_seconds": 1.0,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert good["ok"] is True
        assert len(snow.sent) == 1

        # Idempotent replay does NOT send a second message
        replay = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={
                    "plan_id": plan2["plan_id"],
                    "idempotency_key": "idem_good",
                    "text": "收到补充了",
                    "wait_timeout_seconds": 1.0,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert replay["ok"] is True
        assert replay["send_receipt"]["replayed"] is True
        assert len(snow.sent) == 1

        # Same idempotency_key with different payload raises conflict
        conflict = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={
                    "plan_id": plan2["plan_id"],
                    "idempotency_key": "idem_good",
                    "text": "不同内容",
                    "wait_timeout_seconds": 1.0,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert conflict["ok"] is False
        assert conflict["idempotency_conflict"] is True
    finally:
        await fm.stop_all()
        db.close()


async def test_mid_bubble_stale_abort_and_silence_in_place_wait(tmp_path: Path) -> None:
    _cm, db, fm, snow, _grants, grant, proto = _setup_stack(tmp_path, typing_speed=0.5)
    try:
        await fm.ingest_event(_make_event(chat_type="group", target_id="100", display_name="测试群", msg_id="m1", text="讲两句"))
        ev1 = _json_payload(
            await proto.call_tool(grant=grant, name="wait_events", arguments={"timeout_seconds": 2}, cancel_event=asyncio.Event())
        )
        plan = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": ev1["batch_id"], "action": "reply"},
                cancel_event=asyncio.Event(),
            )
        )

        # Schedule an incoming message while bubble 2 is sleeping in typing pacer
        async def interrupt_mid_bubble() -> None:
            await asyncio.sleep(0.25)
            await fm.ingest_event(
                _make_event(chat_type="group", target_id="100", display_name="测试群", msg_id="m2", text="等等先别说了")
            )

        interrupter = asyncio.create_task(interrupt_mid_bubble())
        res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_and_wait",
                arguments={
                    "plan_id": plan["plan_id"],
                    "idempotency_key": "idem_mid",
                    "bubbles": ["第一条很快发出", "第二条需要打字时间很久所以会被打断掉哦哦哦哦"],
                    "wait_timeout_seconds": 5.0,
                },
                cancel_event=asyncio.Event(),
            )
        )
        await interrupter
        assert res["ok"] is True
        assert res["send_receipt"]["sent_count"] == 1
        assert res["send_receipt"]["partial_sent"] is True
        assert res["send_receipt"]["aborted_stale"] is True
        # And the interrupting message is immediately returned in wait_result!
        assert res["wait_result"]["status"] == "events"
        assert res["wait_result"]["sessions"][0]["events"][0]["text"] == "等等先别说了"

        # Now test plan_reply(action="silence") in-place wait (1-turn silence)
        next_batch_id = res["wait_result"]["batch_id"]

        async def push_later() -> None:
            await asyncio.sleep(0.15)
            await fm.ingest_event(
                _make_event(chat_type="group", target_id="100", display_name="测试群", msg_id="m3", text="沉默后新消息")
            )

        pusher = asyncio.create_task(push_later())
        sil = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": next_batch_id, "action": "silence", "wait_timeout_seconds": 3.0},
                cancel_event=asyncio.Event(),
            )
        )
        await pusher
        assert sil["ok"] is True
        assert sil["action"] == "silence"
        assert sil["wait_result"]["status"] == "events"
        assert sil["wait_result"]["sessions"][0]["events"][0]["text"] == "沉默后新消息"
    finally:
        await fm.stop_all()
        db.close()


async def test_execute_reply_parallel_emoji_and_consecutive_stale_anti_livelock(tmp_path: Path) -> None:
    cm, db, fm, snow, _grants, grant, _proto = _setup_stack(tmp_path)
    llm = OpenAICompatClient(cm)
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        emoji_manager=emoji_mgr,
        llm_client=llm,
    )
    try:
        # Register a test sticker and an expression habit
        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
            b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        up = await emoji_mgr.upload_emoji(
            raw_bytes=tiny_png,
            description="委屈巴巴求安慰",
            emotion_tags=["委屈", "撒娇"],
            content_tags=["Q版女孩"],
        )
        assert up["ok"] is True

        with db.session() as s:
            s.add(
                ExpressionRecord(
                    session_id="qq:private:200",
                    situation="打招呼回应时",
                    style="在呢在呢",
                    count=3.0,
                )
            )

        # 1) Single-call execute_reply sends sticker (is_emoji=True) + split text in parallel and exits immediately
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="p1", text="在不在")
        )
        w1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert w1["status"] == "events"
        assert "chat_prompt" not in w1
        sess1 = w1["sessions"][0]
        assert sess1["target_msg_id"] == "p1"
        assert len(sess1["expression_candidates"]) == 1
        assert "quote_guidance" in sess1

        exec1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": w1["batch_id"],
                    "session_id": "qq:private:200",
                    "text": "在呢在呢，刚睡醒。",
                    "emoji_query": "委屈 撒娇",
                    "quote": False,
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert exec1["ok"] is True
        assert "wait_result" not in exec1
        assert exec1["send_receipt"]["emoji_matched"] is True
        assert exec1["send_receipt"]["sent_count"] >= 1
        assert any(item["is_emoji"] is True and item["has_image"] is True for item in snow.sent)
        assert any(item["is_emoji"] is False and "在呢在呢" in item["text"] for item in snow.sent)

        # 2) Scheme A default (max_consecutive_stale=0): ordinary follow-up messages NEVER discard generated reply!
        snow.sent.clear()
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="r1", text="连发第一句")
        )
        wb1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert wb1["sessions"][0]["recent_dialogue"]

        # 1 follow-up message arrives during thinking -> sends directly without aborting, leaves r2 for next wait_events
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="r2", text="顺手补一句")
        )
        direct_res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb1["batch_id"],
                    "session_id": "qq:private:200",
                    "text": "先把第一句回你哈",
                    "quote": False,
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert direct_res["ok"] is True
        assert direct_res["send_receipt"]["has_newer_events"] is True
        assert direct_res["send_receipt"]["sent_count"] == 1
        assert len(snow.sent) == 1

        # Next wait_events immediately delivers r2 AND recent_dialogue already contains the reply just sent!
        wb2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert wb2["status"] == "events"
        assert [e["msg_id"] for e in wb2["sessions"][0]["events"]] == ["r2"]
        assert any("先把第一句回你哈" in line for line in wb2["sessions"][0]["recent_dialogue"])

        # 3) Dislocation protection: 2+ newer messages in private chat auto-quotes target_msg_id even if quote=False
        snow.sent.clear()
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="r3", text="插话A")
        )
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="r4", text="插话B")
        )
        disloc_res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb2["batch_id"],
                    "session_id": "qq:private:200",
                    "text": "回刚才那句顺手补的话",
                    "quote": False,
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert disloc_res["ok"] is True
        assert disloc_res["send_receipt"]["quoted_msg_id"] == "r2"
        assert snow.sent[0]["quote_msg_id"] == "r2"

        # Consume r3, r4 batch, then verify MaiBot-aligned recall behavior:
        # recall notice does NOT abort replying, and drops recalled quote_msg_id cleanly instead.
        wb3 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert [e["msg_id"] for e in wb3["sessions"][0]["events"]] == ["r3", "r4"]

        snow.sent.clear()
        recall_ev = InboundEvent(
            event_kind="recall",
            session_id="qq:private:200",
            platform="qq",
            chat_type="private",
            target_id="200",
            display_name="小舟同学的私聊",
            account_id="99999",
            platform_msg_id="r4",
            sender_id="200",
            sender_name="小舟同学",
            sender_card="",
            is_self=False,
            is_at_bot=False,
            reply_to_msg_id="r4",
            plain_text="[撤回消息] 消息 r4 已被撤回",
            segments=[],
            timestamp=time.time(),
            received_at=time.time(),
            is_notify=True,
        )
        await fm.ingest_event(recall_ev)

        rec_res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb3["batch_id"],
                    "session_id": "qq:private:200",
                    "text": "撤回不会中止发送，但会去掉失效引用",
                    "quote": True,
                    "target_msg_id": "r4",
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert rec_res["ok"] is True
        assert rec_res["send_receipt"]["sent_count"] >= 1
        assert rec_res["send_receipt"]["quoted_msg_id"] == ""
        assert len(snow.sent) >= 1
        assert all(item["quote_msg_id"] == "" for item in snow.sent)

        # 4) stage_batch_notes lets Planner stage chat_anlyze/reply_style once so Replier calls minimal execute_reply
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="r5", text="再聊一句")
        )
        wb4 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        # Consecutive identical expression_candidates were deduplicated on wb4
        assert "expression_candidates" not in wb4["sessions"][0]

        staged = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="stage_batch_notes",
                arguments={
                    "batch_id": wb4["batch_id"],
                    "chat_anlyze": "对方随口接话，简短回应即可",
                    "reply_style": "简短表达",
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert staged["ok"] is True

        minimal_exec = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb4["batch_id"],
                    "text": "好呀",
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert minimal_exec["ok"] is True
        with db.session(auto_commit=False) as s:
            plan_row = s.get(McpPlanRecord, minimal_exec["send_receipt"]["plan_id"])
            assert plan_row is not None
            assert plan_row.intent == "对方随口接话，简短回应即可"
            assert plan_row.reply_style == "简短表达"
    finally:
        await emoji_mgr.close()
        await fm.stop_all()
        db.close()


async def test_after_batch_id_latch_and_image_prewarm_dedup(tmp_path: Path, monkeypatch: Any) -> None:
    """Verify pipelined wait_events(after_batch_id=...) and background image prewarming + RAM cache dedup."""
    cm, db, fm, snow, grants, grant, proto = _setup_stack(tmp_path)
    try:
        img_pipe = proto._image_pipeline
        fm.register_post_ingest_hook(img_pipe.prewarm_event_images)

        # Prepare a tiny valid PNG byte payload and count HTTP downloads
        buf = io.BytesIO()
        Image.new("RGB", (64, 48), color=(120, 160, 200)).save(buf, format="PNG")
        png_bytes = buf.getvalue()
        download_calls = 0

        async def _fake_download(url: str) -> Optional[bytes]:
            nonlocal download_calls
            download_calls += 1
            await asyncio.sleep(0.04)
            return png_bytes

        monkeypatch.setattr(img_pipe, "_download_bytes", _fake_download)

        ev1 = _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="p1", text="[图片]")
        ev1.images = [
            InboundImage(
                index=0,
                url="https://example.invalid/pic1.png",
                file_id="f1",
                summary="[动画表情]",
                is_emoji=False,
            )
        ]
        # Non-blocking background hook prewarms concurrently with a second caller
        t0 = time.monotonic()
        await fm.ingest_event(ev1, background_hooks=True)
        ingest_elapsed = time.monotonic() - t0
        assert ingest_elapsed < 0.035

        # Concurrent call shares in-flight download task instead of downloading twice
        dup_img = InboundImage(
            index=0,
            url="https://example.invalid/pic1.png",
            file_id="f1",
            summary="[动画表情]",
            is_emoji=False,
        )
        wb1_raw = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
            cancel_event=asyncio.Event(),
        )
        asset_dup = await img_pipe.fetch_and_normalize(dup_img)
        assert asset_dup is not None
        assert download_calls == 1
        wb1 = _json_payload(wb1_raw)
        assert wb1["status"] == "events"
        assert len(wb1_raw) == 2  # TextContent + ImageContent

        # Start pipelined wait_events(after_batch_id=wb1["batch_id"]) BEFORE execute_reply runs
        wait_task = asyncio.create_task(
            proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={
                    "after_batch_id": wb1["batch_id"],
                    "timeout_seconds": 5,
                    "known_prompt_version": "skip",
                },
                cancel_event=asyncio.Event(),
            )
        )
        await asyncio.sleep(0.02)
        # Follow-up arrives while Replier is still generating; wait_events must NOT return before batch settles
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="p2", text="顺便再问一句"),
            background_hooks=True,
        )
        await asyncio.sleep(0.03)
        assert not wait_task.done()

        # Replier finishes execute_reply -> settles wb1["batch_id"] and wakes wait_task immediately
        exec_res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb1["batch_id"],
                    "text": "看到这张图啦",
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert exec_res["ok"] is True

        wb2 = _json_payload(await asyncio.wait_for(wait_task, timeout=1.0))
        assert wb2["status"] == "events"
        assert [m["msg_id"] for m in wb2["sessions"][0]["events"]] == ["p2"]
        dialogue = "\n".join(wb2["sessions"][0]["recent_dialogue"])
        assert "看到这张图啦" in dialogue
    finally:
        await proto._image_pipeline.close()
        await fm.stop_all()
        db.close()


async def test_group_dynamic_reply_gate_and_per_session_backoff_isolation(tmp_path: Path) -> None:
    """Verify MaiBot-aligned group DynamicReplyTurnGate holds low-likelihood noise and isolates per-session backoff."""
    cm, db, fm, snow, _grants, grant, proto = _setup_stack(tmp_path)
    cfg = cm.config
    cfg.reply_timing.talk_value = 0.8
    cfg.reply_timing.no_action_backoff_enabled = True
    cfg.reply_timing.no_action_backoff_start_count = 2
    cfg.reply_timing.no_action_backoff_base_seconds = 10.0
    cfg.reply_timing.no_action_backoff_bypass_pending_count = 6
    cm.save_sync(cfg)
    try:
        # 1) Bare image & @other in group (talk_value=0.8 -> threshold=0.25) have P ~ 0.10 < 0.25 -> gated locally!
        ev_img = _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="g1", text="[图片#0]")
        ev_img.is_bare_image = True
        await fm.ingest_event(ev_img)

        ev_at_other = _make_event(
            chat_type="group",
            target_id="100",
            display_name="小书屋",
            msg_id="g2",
            text="@1000000004 同学你喜欢咖啡吗",
        )
        await fm.ingest_event(ev_at_other)

        runtime = fm.get_runtime("default")
        assert runtime is not None
        assert runtime.snapshot()["gated_count"] == 2
        assert runtime.snapshot()["ready_count"] == 0

        idle_check = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 0.15, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert idle_check["status"] == "idle"

        # 2) Private chat bypasses dynamic gate and does NOT pull un-triggered group messages
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="p1", text="在吗")
        )
        w_priv = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert w_priv["status"] == "events"
        assert [s["session_id"] for s in w_priv["sessions"]] == ["qq:private:200"]
        assert runtime.snapshot()["gated_count"] == 2

        exec_priv = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={"batch_id": w_priv["batch_id"], "text": "在呢"},
                cancel_event=asyncio.Event(),
            )
        )
        assert exec_priv["ok"] is True

        # 3) Follow-up discussion + question in group lifts combined batch probability >= 0.25 -> releases all in ONE batch!
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="g3", text="你们觉得这个建模怎么样？")
        )
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="g3b", text="这次换成了水彩风格")
        )
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="g3c", text="到底好不好看啊？")
        )
        w_grp1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert w_grp1["status"] == "events"
        assert [m["msg_id"] for m in w_grp1["sessions"][0]["events"]] == ["g1", "g2", "g3", "g3b", "g3c"]

        # Silence #1 on group (below start_count=2 -> 0s backoff)
        sil1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": w_grp1["batch_id"], "action": "silence", "wait_timeout_seconds": 0.1},
                cancel_event=asyncio.Event(),
            )
        )
        assert sil1["ok"] is True
        assert "no_action_backoff_seconds" not in sil1["side_effects"]

        # Mention triggers a second group batch -> Silence #2 triggers 10s per-session backoff on group 100
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="g4", text="麦麦 看看这个")
        )
        w_grp2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert w_grp2["status"] == "events"
        sil2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": w_grp2["batch_id"], "action": "silence", "wait_timeout_seconds": 0.1},
                cancel_event=asyncio.Event(),
            )
        )
        assert sil2["side_effects"]["no_action_backoff_seconds"] == 10.0

        # 4) Replying in private chat MUST NOT reset group 100's 10s backoff!
        await fm.ingest_event(
            _make_event(chat_type="private", target_id="200", display_name="小舟同学的私聊", msg_id="p2", text="再回一句")
        )
        w_priv2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        await proto.call_tool(
            grant=grant,
            name="execute_reply",
            arguments={"batch_id": w_priv2["batch_id"], "text": "好嘞"},
            cancel_event=asyncio.Event(),
        )

        # Normal question in group 100 is STILL delayed by group 100's active 10s backoff
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="g5", text="有人知道吗？")
        )
        still_backed_off = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 0.15, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert still_backed_off["status"] == "idle"

        # Explicit @bot in group 100 immediately bypasses backoff and releases g5 + g6!
        ev_at_bot = _make_event(
            chat_type="group",
            target_id="100",
            display_name="小书屋",
            msg_id="g6",
            text="出来聊聊",
            is_at_bot=True,
        )
        await fm.ingest_event(ev_at_bot)
        w_forced = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert w_forced["status"] == "events"
        assert [m["msg_id"] for m in w_forced["sessions"][0]["events"]] == ["g5", "g6"]

        # 5) Regression: multi-sender group batch MUST NOT guess last bystander msg_id ("笑了") as quote target!
        cfg.reply_timing.no_action_backoff_enabled = False
        cfg.reply_timing.talk_value = 1.0
        cm.save_sync(cfg)
        await proto.call_tool(
            grant=grant,
            name="plan_reply",
            arguments={"batch_id": w_forced["batch_id"], "action": "silence", "wait_timeout_seconds": 0.05},
            cancel_event=asyncio.Event(),
        )
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="m_speaker", text="他在翻书找答案呢")
        )
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="m_bystander", text="笑了")
        )
        w_multi = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert "target_msg_id" not in w_multi["sessions"][0]
        # Another message arrives before execute_reply -> without target_msg_id, must NOT quote m_bystander!
        await fm.ingest_event(
            _make_event(chat_type="group", target_id="100", display_name="小书屋", msg_id="m_newer", text="开个价吧")
        )
        exec_no_target = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={"batch_id": w_multi["batch_id"], "text": "你小子怎么把后台截图发群里"},
                cancel_event=asyncio.Event(),
            )
        )
        assert exec_no_target["ok"] is True
        assert exec_no_target["send_receipt"]["quoted_msg_id"] == ""

        # When Planner/Replier explicitly specifies target_msg_id="m_speaker", quotes m_speaker (never m_newer)
        w_next = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        exec_exact_target = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": w_next["batch_id"],
                    "target_msg_id": "m_speaker",
                    "quote": True,
                    "text": "补一句精准引用",
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert exec_exact_target["ok"] is True
        assert exec_exact_target["send_receipt"]["quoted_msg_id"] == "m_speaker"
    finally:
        await proto._image_pipeline.close()
        await fm.stop_all()
        db.close()
