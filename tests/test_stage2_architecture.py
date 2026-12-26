"""Comprehensive unit & integration tests for Stage 2 architecture optimizations."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import asyncio
import json
import subprocess
import sys
import time

import pytest
from sqlmodel import select

from maibot_mcp.bridge.agy_process import build_scoped_settings
from maibot_mcp.bridge.prompts import build_headless_channel_bootstrap, format_turn_message
from maibot_mcp.bridge.turn_hook import (
    HOOK_SCRIPT_FILENAME,
    evaluate_hook_event,
    install_turn_settle_hook,
    reset_turn_settle_state,
)
from maibot_mcp.core.config import ConfigManager, FocusGroupConfig, FocusTargetRule
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import ExpressionRecord, McpGrantRecord, MessageRecord
from maibot_mcp.focus.debouncer import MessageDebouncer
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.wait_delivery import apply_context_budget
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.media.tts import TtsSynthesisResult
from maibot_mcp.media.tts_router import RoutingDecision
from maibot_mcp.plugin_runtime.contracts import PluginToolSpec
from maibot_mcp.onebot.client import OneBotError
from maibot_mcp.onebot.models import InboundEvent


def _make_event(
    *,
    chat_type: str = "private",
    target_id: str = "1000000001",
    msg_id: str = "m1",
    text: str = "你好呀",
    sender_id: str = "1000000001",
    sender_name: str = "小舟",
) -> InboundEvent:
    sid = f"qq:{chat_type}:{target_id}"
    now = time.time()
    return InboundEvent(
        session_id=sid,
        event_kind="message",
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="小舟" if chat_type == "private" else "测试群",
        account_id="99999",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        plain_text=text,
        pure_text=text,
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        timestamp=now,
        received_at=now,
    )


class _FakeOneBot:
    def __init__(self, *, fail_on_call: Optional[int] = None) -> None:
        self.bot_qq = "99999"
        self.sent: List[Dict[str, Any]] = []
        self.sent_voices: List[Dict[str, Any]] = []
        self._fail_on_call = fail_on_call
        self._seq = 1000

    async def send_message(self, **kwargs: Any) -> Dict[str, Any]:
        self._seq += 1
        call_num = len(self.sent) + 1
        if self._fail_on_call is not None and call_num == self._fail_on_call:
            raise OneBotError("mock send failed")
        self.sent.append(dict(kwargs))
        return {"message_id": str(self._seq), "display_text": kwargs.get("text", ""), "segments": []}

    async def send_voice(self, **kwargs: Any) -> Dict[str, Any]:
        self._seq += 1
        self.sent_voices.append(dict(kwargs))
        return {
            "message_id": str(self._seq),
            "display_text": f"[语音消息: {kwargs.get('transcript', '')}]",
            "segments": [],
        }


def _json_payload(contents: List[Any]) -> Dict[str, Any]:
    return json.loads(contents[0].text)


def _setup_proto(
    tmp_path: Path,
    *,
    onebot: Optional[_FakeOneBot] = None,
    llm_client: Optional[Any] = None,
    voice_tts: Optional[Any] = None,
    plugin_runtime: Optional[Any] = None,
) -> tuple[ConfigManager, DatabaseManager, FocusManager, McpProtocolService, McpGrantRecord]:
    cm = ConfigManager(tmp_path / "config.toml")
    cfg = cm.config
    cfg.focus_groups = [
        FocusGroupConfig(
            id="default",
            name="默认",
            targets=[
                FocusTargetRule(platform="qq", chat_type="private", target_id="*"),
                FocusTargetRule(platform="qq", chat_type="group", target_id="*"),
            ],
        )
    ]
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.post_process.typing_speed = 1.0
    cfg.post_process.async_bubble_pacer_enabled = True
    cfg.memory.enabled = False
    cfg.learning.use_expression = False
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    sl = onebot if onebot is not None else _FakeOneBot()
    img_pipe = ImagePipeline(cm, cache_dir=tmp_path / "media")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=sl,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        llm_client=llm_client,
        voice_tts=voice_tts,
        plugin_runtime=plugin_runtime,
    )
    grant = McpGrantRecord(
        grant_id="gr_s2",
        name="s2",
        token_hash="h",
        focus_group_id="default",
        allow_send=True,
        allow_images=True,
    )
    return cm, db, fm, proto, grant


@pytest.mark.asyncio
async def test_outbound_pacer_returns_fast_and_interrupts_with_truncation_notice(tmp_path: Path) -> None:
    sl = _FakeOneBot()
    _cm, db, fm, proto, grant = _setup_proto(tmp_path, onebot=sl)
    try:
        await fm.ingest_event(_make_event(msg_id="m1", text="跟我讲讲两件事"))
        ev1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": "qq:private:1000000001", "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )
        assert ev1["status"] == "events"

        t0 = time.monotonic()
        res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": ev1["batch_id"],
                    "session_id": "qq:private:1000000001",
                    "bubbles": [
                        "第一条立刻发出",
                        "第二条是一段很长很长需要几秒打字时间才能发出的尾巴内容哦哦哦",
                        "第三条也是排在后面的尾巴内容",
                    ],
                    "wait_after_send": False,
                    "compact_wait_result": True,
                },
                cancel_event=asyncio.Event(),
            )
        )
        elapsed_s = time.monotonic() - t0
        assert res["ok"] is True
        assert elapsed_s < 0.8
        assert res["send_receipt"]["sent_count"] == 1
        assert res["send_receipt"]["queued_remaining"] == 2
        assert res["send_receipt"]["delivery_mode"] == "async_pacer"
        assert res["send_receipt"].get("partial_sent") is not True
        assert len(sl.sent) == 1

        # User interrupts before bubble 2 finishes sleeping
        await asyncio.sleep(0.08)
        await fm.ingest_event(_make_event(msg_id="m2", text="先等等不用说了"))
        await asyncio.sleep(0.12)

        # Bubbles 2 & 3 MUST NOT have been sent or written to DB
        assert len(sl.sent) == 1
        with db.session(auto_commit=False) as session:
            self_rows = list(
                session.exec(
                    select(MessageRecord).where(
                        MessageRecord.session_id == "qq:private:1000000001",
                        MessageRecord.is_self == True,  # noqa: E712
                    )
                ).all()
            )
        assert [r.plain_text for r in self_rows] == ["第一条立刻发出"]

        # Next wait_events MUST deliver explicit delivery_notices
        ev2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": "qq:private:1000000001", "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )
        notices = ev2["sessions"][0].get("delivery_notices") or []
        assert len(notices) == 1
        assert notices[0]["reason"] == "interrupted_by_user"
        assert notices[0]["delivered_texts"] == ["第一条立刻发出"]
        assert len(notices[0]["unsent_texts"]) == 2
    finally:
        await proto.close()
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_outbound_pacer_records_send_failed_notice(tmp_path: Path) -> None:
    sl = _FakeOneBot(fail_on_call=2)
    cm, db, fm, proto, grant = _setup_proto(tmp_path, onebot=sl)
    cm.config.post_process.typing_speed = 0.05  # fast sleep so bubble 2 runs quickly
    try:
        await fm.ingest_event(_make_event(msg_id="m1", text="发两条"))
        ev1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": "qq:private:1000000001", "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )
        res = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": ev1["batch_id"],
                    "session_id": "qq:private:1000000001",
                    "bubbles": ["一", "二"],
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert res["ok"] is True
        # Wait for pacer to attempt bubble 2 and fail
        for _ in range(30):
            if not proto._delivery_pacer.has_pending("qq:private:1000000001"):
                break
            await asyncio.sleep(0.1)
        notices = proto._delivery_pacer.pop_notices("qq:private:1000000001")
        assert len(notices) == 1
        assert notices[0]["reason"] == "send_failed"
        assert "mock send failed" in notices[0]["error"]
        assert notices[0]["unsent_texts"] == ["二"]
    finally:
        await proto.close()
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_send_voice_batch_clips_and_fail_closed_guard(tmp_path: Path) -> None:
    sl = _FakeOneBot()

    class _FakeRouter:
        def get_catalog(self, _voice: str) -> Dict[str, Any]:
            return {"ok": True}

        def commit_decision(self, *_a: Any, **_kw: Any) -> None:
            return None

    class _FakeVoiceTts:
        def __init__(self) -> None:
            self.router = _FakeRouter()
            self._lock = asyncio.Lock()
            self.synth_calls: List[str] = []

        def session_lock(self, _sid: str) -> asyncio.Lock:
            return self._lock

        def plan_route(self, *, session_id: str, text: str, tone: str, **kwargs: Any) -> RoutingDecision:
            return RoutingDecision(
                session_id=session_id,
                chat_type="private",
                voice_id="sample_a",
                text=text,
                raw_tone=tone,
                raw_intensity=str(kwargs.get("intensity") or "normal"),
                raw_scene=str(kwargs.get("scene") or ""),
                raw_heat=str(kwargs.get("heat") or ""),
                effective_scene=str(kwargs.get("scene") or "daily"),
                scene_source="default",
                heat_eff=0,
                next_heat=0,
                clamp_reason="",
                bucket="daily_plain",
                ref_id="ref_1",
                breath_level=0,
                infer_overrides={},
                rule_note="",
                next_sticky_scene="daily",
                next_prev_scene="daily",
                decided_at=time.time(),
            )

        def reserve_send_slot(self, _sid: str) -> tuple[bool, str, Dict[str, Any]]:
            return True, "", {}

        def release_send_slot(self, _sid: str) -> None:
            return None

        async def synthesize(self, text: str, **kw: Any) -> TtsSynthesisResult:
            self.synth_calls.append(text)
            return TtsSynthesisResult(
                audio_bytes=b"OggSfake",
                mime_type="audio/ogg",
                model="gpt-sovits-local",
                voice="sample_a",
                ref_id="ref_1",
                text=text,
                style=str(kw.get("style") or "daily"),
                duration_seconds=0.2,
                sample_rate=32000,
                latency_ms=15,
            )

        async def cache_audio(self, *_a: Any, **_kw: Any) -> str:
            return str(tmp_path / "cached.ogg")

        async def record_sent(self, *_a: Any, **_kw: Any) -> None:
            return None

    vt = _FakeVoiceTts()
    cm, db, fm, proto, grant = _setup_proto(tmp_path, onebot=sl, voice_tts=vt)
    cm.config.voice.tts.enabled = True
    try:
        await fm.ingest_event(_make_event(msg_id="m1", text="发两句语音"))
        ev1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": "qq:private:1000000001", "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )
        # Fail-closed validation on clip 2 empty text prevents clip 1 from synthesizing
        bad = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_voice",
                arguments={
                    "session_id": "qq:private:1000000001",
                    "batch_id": ev1["batch_id"],
                    "clips": [{"text": "第一句", "tone": "laugh"}, {"text": "", "tone": "tease"}],
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert bad["ok"] is False
        assert vt.synth_calls == []

        ok = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="send_voice",
                arguments={
                    "session_id": "qq:private:1000000001",
                    "batch_id": ev1["batch_id"],
                    "clips": [
                        {"text": "第一句开心说", "tone": "laugh"},
                        {"text": "第二句接着吐槽", "tone": "tease"},
                    ],
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert ok["ok"] is True
        assert ok["batch_settled"] is True
        assert ok["queued_clips"] == 1
        assert ok["total_clips"] == 2
        assert len(sl.sent_voices) == 1

        # Wait for tail clip to finish
        for _ in range(30):
            if not proto._delivery_pacer.has_pending("qq:private:1000000001"):
                break
            await asyncio.sleep(0.1)
        assert [v["transcript"] for v in sl.sent_voices] == ["第一句开心说", "第二句接着吐槽"]
    finally:
        await proto.close()
        await fm.stop_all()
        db.close()


def test_turn_hook_evaluator_and_standalone_script(tmp_path: Path) -> None:
    ws = tmp_path / "ws_hook"
    install_turn_settle_hook(ws, enabled=True)
    hooks_json = json.loads((ws / ".agents" / "hooks.json").read_text(encoding="utf-8"))
    assert "maibot-turn-settle" in hooks_json
    script_path = ws / ".agents" / HOOK_SCRIPT_FILENAME
    assert script_path.is_file()
    # agy rejects the entire workspace file if a lifecycle command is wrapped in a matcher.
    configured = hooks_json["maibot-turn-settle"]
    command = configured["PostToolUse"][0]["hooks"][0]
    assert command["type"] == "command" and script_path.as_posix() in command["command"]
    assert "call_mcp_tool" in configured["PostToolUse"][0]["matcher"]
    assert configured["PreInvocation"] == [command]
    assert configured["Stop"] == [command]

    # 1. Pure evaluator edge cases
    state: Dict[str, Any] = {"expected_batch_id": "bat_1", "accepted_batch_ids": ["bat_1"], "settled": False}
    # Stale reply must NOT terminate and must learn recovery batch_id
    out, state = evaluate_hook_event(
        {
            "hookEventName": "PostToolUse",
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "maibot-mcp", "ToolName": "execute_reply", "Arguments": {"batch_id": "bat_1"}}},
            "result": 'Created At: x\nCompleted At: y\n{"ok": false, "stale": true, "updated_chat": {"batch_id": "bat_2"}}',
        },
        state,
    )
    assert out == {} and state["settled"] is False and "bat_2" in state["accepted_batch_ids"]

    # send_voice with batch_settled=False must NOT terminate
    out, state = evaluate_hook_event(
        {
            "hookEventName": "PostToolUse",
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "maibot-mcp", "ToolName": "send_voice", "Arguments": {"batch_id": "bat_2"}}},
            "result": '{"ok": true, "batch_settled": false}',
        },
        state,
    )
    assert state["settled"] is False

    # draft_leak error must NOT terminate
    out, state = evaluate_hook_event(
        {
            "hookEventName": "PostToolUse",
            "toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "maibot-mcp", "ToolName": "execute_reply", "Arguments": {"batch_id": "bat_2"}}},
            "result": '{"ok": false, "error_type": "draft_leak", "error": "leak", "send_receipt": {}}',
        },
        state,
    )
    assert state["settled"] is False

    # 2. End-to-end standalone script execution with real agy PostToolUse header format
    reset_turn_settle_state(ws, expected_batch_id="bat_9")

    def _run_hook(ev: Dict[str, Any]) -> Dict[str, Any]:
        proc = subprocess.run(
            [sys.executable, str(script_path)],
            input=json.dumps(ev, ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            check=True,
        )
        return json.loads(proc.stdout)

    assert _run_hook({"hookEventName": "PreInvocation", "invocationNum": 0}) == {}
    assert _run_hook(
        {
            "hookEventName": "PostToolUse",
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {"ServerName": "maibot-mcp", "ToolName": "execute_reply", "Arguments": {"batch_id": "bat_9"}},
            },
            "result": 'Created At: 2026-12-13\nCompleted At: 2026-12-13\n{"ok":true,"send_receipt":{"sent_count":1}}',
            "error": "",
        }
    ) == {}
    assert _run_hook({"hookEventName": "PreInvocation", "invocationNum": 1}) == {"terminationBehavior": "terminate"}
    assert _run_hook({"hookEventName": "Stop"}) == {"decision": "allow"}
    reset_turn_settle_state(ws, expected_batch_id="bat_10")
    assert _run_hook({"hookEventName": "PreInvocation", "invocationNum": 0}) == {}
    voice = {
        "hookEventName": "PostToolUse",
        "toolCall": {"name": "send_voice", "args": {"batch_id": "bat_10", "text": "继续聊 ☕"}},
        "result": {"ok": True, "batch_settled": False},
    }
    assert _run_hook(voice) == {}
    assert _run_hook({"hookEventName": "PreInvocation", "invocationNum": 1}) == {}
    assert _run_hook({**voice, "result": {"ok": True, "batch_settled": True}}) == {}
    assert _run_hook({"hookEventName": "PreInvocation", "invocationNum": 2}) == {"terminationBehavior": "terminate"}

    # Disabling removes our entry cleanly
    install_turn_settle_hook(ws, enabled=False)
    assert not (ws / ".agents" / "hooks.json").exists()


@pytest.mark.asyncio
async def test_session_epoch_delta_context_and_context_budget(tmp_path: Path) -> None:
    _cm, db, fm, proto, grant = _setup_proto(tmp_path)
    board_state = {"mode": "active", "floor": 1, "summary": "固定状态不变"}

    async def _board_hook(_batch: Any) -> Dict[str, Any]:
        return {"sample_board": dict(board_state)}

    proto.register_pre_injection_hook(_board_hook, state_key="sample_board")
    try:
        # Seed prior history before Turn 1
        await fm.ingest_event(_make_event(msg_id="m0", text="更早之前的历史对话"))
        await fm.record_self_message(
            session_id="qq:private:1000000001",
            platform="qq",
            chat_type="private",
            target_id="1000000001",
            display_name="小舟",
            account_id="99999",
            platform_msg_id="bot0",
            text="机器人之前的历史回复",
            segments=[],
        )
        # Drain m0 first cleanly by acknowledging or just ingesting m1 after settling
        ev0 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": "qq:private:1000000001", "timeout_seconds": 1.0, "compact_wait_result": True, "session_epoch": 1},
                cancel_event=asyncio.Event(),
            )
        )
        assert ev0["status"] == "events"
        # Epoch 1 Turn 1: full baseline (has sample_board and recent_dialogue)
        assert "sample_board" in (ev0.get("pre_injections") or {})
        assert len(ev0["sessions"][0].get("recent_dialogue") or []) >= 1
        await proto.call_tool(
            grant=grant,
            name="execute_reply",
            arguments={"batch_id": ev0["batch_id"], "session_id": "qq:private:1000000001", "bubbles": ["收到一"], "wait_after_send": False},
            cancel_event=asyncio.Event(),
        )

        # Epoch 1 Turn 2: unchanged sample_board omitted & old history NOT re-sent!
        await fm.ingest_event(_make_event(msg_id="m1", text="第二轮新问题"))
        ev1 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={
                    "session_id": "qq:private:1000000001",
                    "timeout_seconds": 1.0,
                    "known_prompt_version": ev0.get("prompt_version", ""),
                    "compact_wait_result": True,
                    "session_epoch": 1,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert "sample_board" not in (ev1.get("pre_injections") or {})
        assert not (ev1["sessions"][0].get("recent_dialogue") or [])
        await proto.call_tool(
            grant=grant,
            name="execute_reply",
            arguments={"batch_id": ev1["batch_id"], "session_id": "qq:private:1000000001", "bubbles": ["收到二"], "wait_after_send": False},
            cancel_event=asyncio.Event(),
        )

        # Epoch 2 Turn 1 (after rotation): full baseline restored!
        await fm.ingest_event(_make_event(msg_id="m2", text="轮换后的新问题"))
        ev2 = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={
                    "session_id": "qq:private:1000000001",
                    "timeout_seconds": 1.0,
                    "known_prompt_version": "",
                    "compact_wait_result": True,
                    "session_epoch": 2,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert "sample_board" in (ev2.get("pre_injections") or {})
        assert len(ev2["sessions"][0].get("recent_dialogue") or []) >= 2

        # ContextBudget preserves Priority 1 (events & delivery_notices) while trimming lower tiers
        bloated = {
            "status": "events",
            "batch_id": "bat_b",
            "pre_injections": {
                "jargons": [{"term": f"j{i}", "meaning": "x" * 200} for i in range(10)],
                "memories": [f"mem_{i}_" + ("y" * 400) for i in range(6)],
            },
            "sessions": [
                {
                    "session_id": "qq:private:1000000001",
                    "events": [{"text": "核心消息不可裁剪"}],
                    "delivery_notices": [{"reason": "interrupted_by_user", "unsent_texts": ["未发气泡"]}],
                    "attention_drift": "漂移提示" * 30,
                    "expression_candidates": [f"sit{i} -> sty{i}" for i in range(10)],
                    "recent_dialogue": [f"历史行{i}: " + ("z" * 180) for i in range(15)],
                }
            ],
        }
        trimmed_payload, stats = apply_context_budget(bloated, max_total_chars=2400)
        assert stats["after_chars"] <= 2400
        assert stats["trimmed"]
        s0 = trimmed_payload["sessions"][0]
        assert s0["events"] == [{"text": "核心消息不可裁剪"}]
        assert s0["delivery_notices"][0]["reason"] == "interrupted_by_user"
        assert "attention_drift" not in s0
        assert "expression_candidates" not in s0
    finally:
        await proto.close()
        await fm.stop_all()
        db.close()


def test_channel_tool_scoping_and_prompt_conflict_cleanup(tmp_path: Path) -> None:
    from maibot_mcp.plugin_runtime.extensions import BridgeHints
    hints = BridgeHints(tools="deliver_sample", settlement_tools=("deliver_sample",))
    grp_settings = build_scoped_settings(tmp_path / "data", private_tools=hints.settlement_tools, session_id="qq:group:2000000001")
    grp_deny = grp_settings["permissions"]["deny"]
    assert "mcp(maibot-mcp/deliver_sample)" in grp_deny
    assert "mcp(maibot-mcp/list_local_files)" in grp_deny
    assert "mcp(maibot-mcp/claim_background_tasks)" in grp_deny
    assert "mcp(maibot-mcp/submit_background_results)" in grp_deny

    priv_settings = build_scoped_settings(tmp_path / "data", private_tools=hints.settlement_tools, session_id="qq:private:1000000001")
    priv_deny = priv_settings["permissions"]["deny"]
    assert "mcp(maibot-mcp/deliver_sample)" not in priv_deny
    assert "mcp(maibot-mcp/claim_background_tasks)" in priv_deny

    # Group bootstrap omits private-only audio & heat instructions; hook mode omits trailing [DONE] demand
    grp_boot = build_headless_channel_bootstrap(
        bridge_hints=hints,
        session_id="qq:group:2000000001",
        chat_type="group",
        hook_turn_termination=True,
    )
    assert "deliver_sample" not in grp_boot
    assert "L0`–`L4" not in grp_boot
    assert "自动终止" in grp_boot

    priv_boot = build_headless_channel_bootstrap(
        bridge_hints=hints,
        session_id="qq:private:1000000001",
        chat_type="private",
        hook_turn_termination=True,
    )
    assert "deliver_sample" in priv_boot
    assert "clips:" in priv_boot

    turn_msg = format_turn_message(
        session_id="qq:private:1000000001",
        chat_type="private",
        batch_payload={"batch_id": "bat_x", "sessions": []},
        attached_image_files=[],
        is_first_turn=False,
        hook_turn_termination=True,
    )
    assert "自动结束本轮" in turn_msg

    # tool_definitions filters private-only top-level plugin tools out of group grants
    class _FakePluginRuntime:
        def reply_attachments(self) -> dict:
            return {}

        def list_top_level_tool_specs(self) -> List[PluginToolSpec]:
            return [
                PluginToolSpec(
                    plugin_id="builtin.sample_audio",
                    name="deliver_sample",
                    top_level_name="deliver_sample",
                    chat_scope="private",
                    description="private only",
                ),
                PluginToolSpec(
                    plugin_id="builtin.sample_media",
                    name="sample_preview",
                    top_level_name="sample_preview",
                    chat_scope="all",
                    description="shared",
                ),
            ]

    _cm, db, fm, proto, _grant = _setup_proto(tmp_path, plugin_runtime=_FakePluginRuntime())
    try:
        grp_grant = McpGrantRecord(
            grant_id="g_grp", name="g", token_hash="h", focus_group_id="default", allowed_chat_type="group"
        )
        priv_grant = McpGrantRecord(
            grant_id="g_priv", name="p", token_hash="h2", focus_group_id="default", allowed_chat_type="private"
        )
        grp_names = {t.name for t in proto.tool_definitions(grp_grant)}
        priv_names = {t.name for t in proto.tool_definitions(priv_grant)}
        assert "deliver_sample" not in grp_names
        assert "sample_preview" in grp_names
        assert "deliver_sample" in priv_names
    finally:
        db.close()


def test_adaptive_private_debouncer() -> None:
    d = MessageDebouncer()
    t0 = 100.0
    # Complete private question flushes fast (0.8s in natural mode)
    r1 = d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t0,
        wall_time=t0,
        now=t0,
        mode="natural",
        chat_type="private",
        text="今天晚饭打算吃什么呀？",
    )
    assert "私聊完整句快速开批" in r1
    assert d.deadline == pytest.approx(t0 + 0.8)

    # Next private turn within 30s (active window) STILL does NOT pay 5.0s group penalty
    d.consume()
    t1 = t0 + 10.0
    d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t1,
        wall_time=t1,
        now=t1,
        mode="natural",
        chat_type="private",
        text="好呀那就吃拉面吧！",
    )
    assert d.deadline == pytest.approx(t1 + 0.8)

    # Short fragment / trailing comma still waits normal quiet time & coalesces burst
    d.consume()
    t2 = t1 + 5.0
    d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t2,
        wall_time=t2,
        now=t2,
        mode="natural",
        chat_type="private",
        text="对了，",
    )
    assert d.deadline == pytest.approx(t2 + 2.0)

    # Voice message in private chat flushes in 0.5s
    d.consume()
    t3 = t2 + 5.0
    d.observe(
        author="u1",
        is_bare_image=False,
        is_pure_emoji=False,
        at_bot=False,
        received_at=t3,
        wall_time=t3,
        now=t3,
        mode="natural",
        chat_type="private",
        text="[语音消息: 晚安]",
        is_voice=True,
    )
    assert d.deadline == pytest.approx(t3 + 0.5)


@pytest.mark.asyncio
async def test_write_time_expression_preembed_and_single_query_foreground(tmp_path: Path) -> None:
    embed_batches: List[List[str]] = []

    class _FakeTask:
        model = "text-embedding-test"

    class _FakeProvider:
        name = "mock_emb"

    class _FakeLLM:
        def is_task_configured(self, task: str) -> bool:
            return task == "embedding"

        def resolve_task_info(self, task: str) -> Optional[tuple[Any, Any]]:
            if task == "embedding":
                return _FakeProvider(), _FakeTask()
            return None

        async def create_embeddings(self, _task: str, texts: List[str]) -> List[List[float]]:
            embed_batches.append(list(texts))
            return [[1.0, 0.0, 0.0, float(idx + 1) * 0.1] for idx, _t in enumerate(texts)]

    fake_llm = _FakeLLM()
    cm, db, fm, proto, _grant = _setup_proto(tmp_path, llm_client=fake_llm)
    cm.config.learning.use_expression = True
    cm.config.learning.use_vector_expression = True
    try:
        with db.session() as session:
            for idx in range(5):
                session.add(
                    ExpressionRecord(
                        session_id="qq:private:1000000001",
                        situation=f"打招呼场景{idx}",
                        style=f"活泼口吻{idx}",
                        count=2.0,
                    )
                )

        # Write-time pre-embedding persists vectors into SQLite
        ls = LearningService(
            config_manager=cm,
            db=db,
            llm_client=fake_llm,  # type: ignore[arg-type]
            focus_manager=fm,
            memory_service=None,  # type: ignore[arg-type]
            emoji_manager=None,  # type: ignore[arg-type]
            image_pipeline=ImagePipeline(cm, cache_dir=tmp_path / "m2"),
        )
        saved = await ls.preembed_missing_expressions(limit=10)
        assert saved == 5

        # Foreground selection with EMPTY in-memory cache MUST hydrate from SQLite & only embed the 1 query string!
        embed_batches.clear()
        proto._expr_vec_cache.clear()
        chosen = await proto._select_expressions_for_reply(
            "qq:private:1000000001",
            "晚上好呀打个招呼",
            limit=2,
            apply_anti_slop=False,
        )
        assert len(chosen) == 2
        assert len(embed_batches) == 1
        assert len(embed_batches[0]) == 1  # ONLY query text, NOT 5 expression texts!
        assert "embedding_json" not in chosen[0]
        assert "embedding_model" not in chosen[0]
    finally:
        await proto.close()
        await fm.stop_all()
        db.close()


@pytest.mark.asyncio
async def test_private_switch_note_delivery(tmp_path: Path) -> None:
    from maibot_mcp.bridge.prompts import format_turn_message
    sl = _FakeOneBot()
    _, db, fm, proto, grant = _setup_proto(tmp_path, onebot=sl)
    sid = "qq:private:1000000001"
    note = {"topic":"选杯子", "agreed":"蓝色", "pending":"等对方决定尺寸"}
    ver = ""

    async def receive(i: int, epoch: int) -> dict:
        nonlocal ver
        await fm.ingest_event(_make_event(msg_id=f"test{i}", text=f"消息{i}"))
        payload = _json_payload(await proto.call_tool(grant=grant, name="wait_events", arguments={
            "session_id":sid, "timeout_seconds":1.0, "known_prompt_version":ver,
            "compact_wait_result":True, "session_epoch":epoch,
        }, cancel_event=asyncio.Event()))
        ver = payload.get("prompt_version") or ver
        return payload

    async def reply(ev: dict, **kw: Any) -> None:
        data = _json_payload(await proto.call_tool(grant=grant,name="execute_reply",arguments={
            "batch_id":ev["batch_id"],"session_id":sid,"bubbles":["好呀"],"wait_after_send":False,**kw,
        },cancel_event=asyncio.Event()))
        assert data["ok"]

    try:
        first = await receive(1,17)
        await reply(first, conversation_note=note)
        assert sl.sent and "选杯子" not in str(sl.sent)
        hot = await receive(2,17)
        assert "选杯子" not in str(hot)
        await reply(hot)
        switched = await receive(3,58)
        assert switched["sessions"][0]["rotation_handoff"]["conversation_note"] == note
        for codex in (True,False):
            prompt = format_turn_message(session_id=sid,chat_type="private",batch_payload=switched,
                                        is_first_turn=True,attached_image_files=[],codex=codex)
            assert prompt.count("等对方决定尺寸") == 1 and "消息3" in prompt
        await reply(switched,conversation_note={})
        cleared = await receive(4,59)
        assert "选杯子" not in str(cleared)
        await reply(cleared,conversation_note=note)
        proto.on_session_cleared(sid)
        assert "选杯子" not in str(await receive(5,60))
    finally:
        db.close()
