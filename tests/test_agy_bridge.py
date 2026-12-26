"""Unit & protocol tests for the zero-token agy stream-json headless bridge and non-blocking plan_reply."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import asyncio
import json
import pytest
import sys
import time

from maibot_mcp.bridge.agy_process import AgyStreamSession, AgyTurnResult, build_scoped_settings
from maibot_mcp.bridge.mcp_client import merge_wait_event_pages, resolve_mcp_connection
from maibot_mcp.bridge.prompts import format_turn_message
from maibot_mcp.bridge.runner import AgyBridgeSupervisor, BridgeConfig, ChannelWorker
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.models import InboundEvent, make_session_id


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"

    def status(self) -> Dict[str, Any]:
        return {"enabled": False, "ws_connected": False}


def _make_group_event(sid: str, msg_id: str, text: str) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        platform="qq",
        chat_type="group",
        target_id="2000000001",
        session_id=sid,
        display_name="测试群",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id="10001",
        sender_name="群友甲",
        sender_card="群友甲",
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        images=[],
        timestamp=now,
        received_at=now,
    )


@pytest.mark.asyncio
async def test_plan_reply_nonblocking_wait_after_action_false(tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            }
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="bridge-test", focus_group_id="default")
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "media_cache")
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )

    sid = make_session_id("group", "2000000001", "qq")
    await focus.ingest_event(_make_group_event(sid, "m1", "测试静默非阻塞结算"))
    wait_out = json.loads(
        (
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": sid, "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert wait_out["status"] == "events"
    bid = wait_out["batch_id"]

    t0 = time.monotonic()
    plan_out = json.loads(
        (
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={
                    "batch_id": bid,
                    "action": "silence",
                    "session_id": sid,
                    "wait_after_action": False,
                    "wait_timeout_seconds": 30.0,
                    "intent": "headless_silence",
                },
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert plan_out["ok"] is True
    assert plan_out["action"] == "silence"
    assert "wait_result" not in plan_out
    assert sid in plan_out["acknowledged_watermarks"]


def test_merge_wait_event_pages_lossless() -> None:
    # 1. Idle multi-page chat_prompt with split string field
    idle_pages = [
        {
            "status": "idle",
            "prompt_version": "ver_123",
            "chat_prompt": {"nickname": "echo", "personality": "前半段人设"},
            "prompt_field_parts": {"personality": {"part_index": 0, "part_total": 2}},
            "continuation": {"batch_id": "cont_1", "offset": 0, "next_offset": 1, "has_more": True},
        },
        {
            "status": "idle",
            "prompt_version": "ver_123",
            "chat_prompt": {"personality": "后半段人设", "reply_style": "简短口语"},
            "prompt_field_parts": {"personality": {"part_index": 1, "part_total": 2}},
            "continuation": {"batch_id": "cont_1", "offset": 1, "next_offset": 2, "has_more": False},
        },
    ]
    merged_idle = merge_wait_event_pages(idle_pages)
    assert merged_idle["status"] == "idle"
    assert "continuation" not in merged_idle
    assert merged_idle["chat_prompt"] == {
        "nickname": "echo",
        "personality": "前半段人设后半段人设",
        "reply_style": "简短口语",
    }

    # 2. Event batch multi-page with split event text + recent_dialogue + pre_injections
    ev_pages = [
        {
            "status": "events",
            "batch_id": "bat_99",
            "sessions": [
                {
                    "session_id": "qq:group:2000000001",
                    "display_name": "测试群",
                    "events": [{"msg_id": "m1", "text": "超长消息A-", "part_index": 0, "part_total": 2}],
                    "recent_dialogue": ["[01] 甲: 第一句"],
                }
            ],
            "pre_injections": {"memories": ["记忆1"]},
            "continuation": {"batch_id": "bat_99", "offset": 0, "next_offset": 1, "has_more": True},
        },
        {
            "status": "events",
            "batch_id": "bat_99",
            "sessions": [
                {
                    "session_id": "qq:group:2000000001",
                    "display_name": "测试群",
                    "events": [
                        {"msg_id": "m1", "text": "超长消息B", "part_index": 1, "part_total": 2},
                        {"msg_id": "m2", "text": "第二条消息"},
                    ],
                    "recent_dialogue": ["[02] 乙: 第二句"],
                }
            ],
            "pre_injections": {"memories": ["记忆2"], "jargons": [{"term": "典"}]},
            "continuation": {"batch_id": "bat_99", "offset": 1, "next_offset": 2, "has_more": False},
        },
    ]
    merged_ev = merge_wait_event_pages(ev_pages)
    assert merged_ev["batch_id"] == "bat_99"
    assert "continuation" not in merged_ev
    sess = merged_ev["sessions"][0]
    assert [e["text"] for e in sess["events"]] == ["超长消息A-超长消息B", "第二条消息"]
    assert sess["recent_dialogue"] == ["[01] 甲: 第一句", "[02] 乙: 第二句"]
    assert merged_ev["pre_injections"] == {"memories": ["记忆1", "记忆2"], "jargons": [{"term": "典"}]}


def test_resolve_mcp_connection_and_scoped_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.plugin_runtime.native import AgentFeatures
    monkeypatch.setattr(
        "maibot_mcp.bridge.agy_process.agent_features",
        lambda: (AgentFeatures(preview_dirs=("sample_media", "plugins/sample/data/previews"),
                               protected_paths=("plugins/sample/data/oauth-client.json",)),),
    )
    monkeypatch.delenv("MAIBOT_MCP_URL", raising=False)
    monkeypatch.delenv("MAIBOT_MCP_TOKEN", raising=False)
    cfg_file = tmp_path / "mcp_config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "maibot-mcp": {
                        "serverUrl": "http://127.0.0.1:18781/mcp",
                        "headers": {"Authorization": "Bearer test_tok_abc"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    url, tok = resolve_mcp_connection(mcp_config_path=cfg_file)
    assert url == "http://127.0.0.1:18781/mcp"
    assert tok == "test_tok_abc"

    url2, tok2 = resolve_mcp_connection(mcp_url="http://127.0.0.1:19999/mcp", mcp_token="Bearer override_tok", mcp_config_path=cfg_file)
    assert url2 == "http://127.0.0.1:19999/mcp"
    assert tok2 == "override_tok"

    with pytest.raises(ValueError):
        resolve_mcp_connection(mcp_config_path=tmp_path / "missing.json")

    settings = build_scoped_settings(tmp_path / "data")
    assert "mcp(maibot-mcp/*)" in settings["permissions"]["allow"]
    assert any("sample_media" in r for r in settings["permissions"]["allow"])
    assert "command(*)" in settings["permissions"]["deny"]
    assert "write_file(*)" in settings["permissions"]["deny"]
    assert "mcp(chrome-devtools/*)" in settings["permissions"]["deny"]


@pytest.mark.asyncio
async def test_agy_stream_session_real_subprocess_protocol(tmp_path: Path) -> None:
    mock_agy = tmp_path / "mock_agy.py"
    mock_agy.write_text(
        """
import json, sys

turn = 0
cum_in = 0
cum_cache = 0
cum_out = 0
print(json.dumps({"event": "init", "conversation_id": "conv-mock-1", "init": {"model": "gemini-4-carbon-medium"}}), flush=True)
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    assert msg["event"] == "user"
    turn += 1
    if turn == 1:
        step_in, step_cache, step_out = 12000, 0, 80
        tool_out = json.dumps({"ok": True, "send_receipt": {"sent_count": 1}})
        tool_name = "execute_reply"
        tool_args = {"batch_id": "bat_1", "bubbles": ["你好"], "wait_after_send": False}
    else:
        step_in, step_cache, step_out = 900, 12500, 40
        tool_out = json.dumps({"ok": True, "action": "silence", "rotate_context": True})
        tool_name = "plan_reply"
        tool_args = {"batch_id": "bat_2", "action": "silence", "wait_after_action": False}
    cum_in += step_in
    cum_cache += step_cache
    cum_out += step_out
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "step_index": turn * 2,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "call_mcp_tool",
            "tool_info": {
                "name": "call_mcp_tool",
                "parameters": {"ServerName": "maibot-mcp", "ToolName": tool_name, "Arguments": tool_args},
                "output": tool_out,
            },
        },
    }), flush=True)
    print(json.dumps({
        "event": "step_update",
        "step_update": {
            "step_index": turn * 2 + 1,
            "state": "DONE",
            "step_type": "agent_response",
            "usage": {"input_tokens": step_in, "cache_read_tokens": step_cache, "output_tokens": step_out, "thinking_tokens": 0, "total_tokens": step_in + step_out},
        },
    }), flush=True)
    print(json.dumps({
        "event": "result",
        "result": {
            "conversation_id": "conv-mock-1",
            "status": "SUCCESS",
            "response": f"[DONE:bat_{turn}]",
            "num_turns": turn,
            "usage": {"input_tokens": cum_in, "cache_read_tokens": cum_cache, "output_tokens": cum_out, "thinking_tokens": 0, "total_tokens": cum_in + cum_out},
        },
    }), flush=True)
""",
        encoding="utf-8",
    )

    session = AgyStreamSession(
        session_id="qq:group:2000000001",
        workspace_dir=tmp_path / "ws",
        data_dir=tmp_path / "data",
        command_override=[sys.executable, "-u", str(mock_agy)],
    )
    try:
        r1 = await session.send_turn("turn 1 prompt", expected_batch_id="bat_1", timeout_seconds=15.0)
        assert r1.status == "SUCCESS"
        assert r1.conversation_id == "conv-mock-1"
        assert r1.settled_batch is True
        assert r1.requested_rotation is False
        assert r1.last_context_tokens == 12000
        assert r1.turn_usage["input_tokens"] == 12000

        r2 = await session.send_turn("turn 2 prompt", expected_batch_id="bat_2", timeout_seconds=15.0)
        assert r2.status == "SUCCESS"
        assert r2.settled_batch is True
        assert r2.requested_rotation is True
        assert r2.last_context_tokens == 13400
        assert r2.turn_usage["input_tokens"] == 900
        assert r2.turn_usage["cache_read_tokens"] == 12500
    finally:
        await session.close()
    assert session.is_running is False


class _FakeAgySession:
    """In-memory programmable AgyStreamSession stub for ChannelWorker lifecycle tests."""

    def __init__(self, scripted_results: Sequence[AgyTurnResult]) -> None:
        self._queue = list(scripted_results)
        self.prompts_received: List[str] = []
        self.is_running = False
        self.conversation_id = ""
        self.turns_completed = 0
        self.last_context_tokens = 0
        self.last_turn_mono = 0.0
        self.close_count = 0

    async def send_turn(
        self,
        prompt: str,
        *,
        expected_batch_id: str = "",
        timeout_seconds: float = 300.0,
    ) -> AgyTurnResult:
        _ = (expected_batch_id, timeout_seconds)
        self.prompts_received.append(prompt)
        self.is_running = True
        self.conversation_id = "conv-fake"
        res = self._queue.pop(0)
        if res.status == "SUCCESS":
            self.turns_completed += 1
        self.last_context_tokens = res.last_context_tokens
        self.last_turn_mono = time.monotonic()
        return res

    async def close(self) -> None:
        self.close_count += 1
        self.is_running = False
        self.turns_completed = 0
        self.last_context_tokens = 0


class _FakeMcpClient:
    def __init__(self) -> None:
        self.tool_calls: List[Tuple[str, Dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Tuple[bytes, str]]]:
        self.tool_calls.append((name, arguments))
        return {"ok": True}, []


def _batch_json(message: str) -> str:
    return message.rsplit("```json\n", 1)[1].split("\n```", 1)[0]


def test_bridge_compact_wire_keeps_nondefault_fields_and_attachments() -> None:
    sid = "qq:private:123"
    text = '空 格:  原文, "引号"\n[语音消息: 留  白]'
    session = {
        "session_id": sid,
        "chat_type": "private",
        "events": [{
            "msg_id": "m1", "text": text,
            "audio_refs": [{"index": 0, "audio_path": "/a.wav", "transcript": "留  白"}],
        }],
        "quote_guidance": {"target_distance": 0, "recommended": False},
        "target_msg_id": "m1",
    }
    payload: Dict[str, Any] = {
        "batch_id": "bat_unique", "status": "events", "sessions": [session],
        "delivery_notices": [{"unsent_texts": ["没有送达"]}],
    }
    before = json.dumps(payload)
    marker = {"index": 0, "path": "/inbound/1.png", "mime_type": "image/png"}
    msg = format_turn_message(
        session_id=sid, chat_type="private", batch_payload=payload,
        attached_image_files=[marker], hook_turn_termination=True,
    )
    assert json.dumps(payload) == before
    assert msg.count("bat_unique") == 1
    raw = _batch_json(msg)
    wire = json.loads(raw)
    assert raw == json.dumps(wire, ensure_ascii=False, separators=(",", ":"))
    assert wire["attached_image_files"] == [marker]
    assert wire["delivery_notices"] == payload["delivery_notices"]
    compact = wire["sessions"][0]
    assert compact["session_id"] == sid
    assert "target_msg_id" not in compact and "quote_guidance" not in compact
    assert compact["events"] == [{"msg_id": "m1", "text": text, "audio_refs": [{"index": 0, "audio_path": "/a.wav"}]}]

    payload["sessions"][0].update(
        target_msg_id="old", quote_guidance={"target_distance": 2, "recommended": True},
    )
    payload["sessions"][0]["events"][0]["audio_refs"][0]["transcript"] = "另外的转写"
    msg = format_turn_message(
        session_id=sid, chat_type="private", batch_payload=payload,
        attached_image_files=[], is_first_turn=True, hook_turn_termination=False,
        pending_chat_prompt={"personality": "保留  空格"},
    )
    assert "[DONE:bat_unique]" in msg and "保留  空格" in msg
    assert json.loads(_batch_json(msg)) == payload
    assert "省略 `wait_after_send`" in msg and '"compact_wait_result": true' in msg

    group = "qq:group:999"
    emoji = {"index": 0, "sha256": "abc", "is_emoji": True, "known_description": "点头"}
    single = {"msg_id": "m2", "text": "[表情包: 点头]", "image_refs": [emoji]}
    multiple = {"msg_id": "m3", "text": "[表情包: 点头] [图片#1]", "image_refs": [emoji, {"index": 1}]}
    group_msg = format_turn_message(
        session_id=group, chat_type="group", attached_image_files=[],
        batch_payload={"sessions": [{
            "session_id": group, "chat_type": "group", "events": [single, multiple], "target_msg_id": "m3",
        }]},
    )
    group_session = json.loads(_batch_json(group_msg))["sessions"][0]
    assert group_session["target_msg_id"] == "m3"
    assert group_session["events"][0]["text"] == single["text"]
    assert group_session["events"][0]["image_refs"] == [{"index": 0, "sha256": "abc", "is_emoji": True}]
    assert group_session["events"][1] == multiple
    assert emoji["known_description"] == "点头"


@pytest.mark.asyncio
async def test_bridge_reuses_only_consecutive_settled_recall_in_same_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    sid = "qq:private:123"
    cfg = BridgeConfig(mcp_url="http://localhost/mcp", mcp_token="test", data_dir=tmp_path, workspace_root=tmp_path)
    results = [AgyTurnResult(status="SUCCESS", settled_batch=True) for _ in range(16)]
    results[10] = AgyTurnResult(status="ERROR", error="worker stopped")
    fake = _FakeAgySession(results)
    worker = ChannelWorker(session_id=sid, config=cfg, agy_factory=lambda: fake)  # type: ignore[arg-type]
    client = _FakeMcpClient()

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    await worker.handle_wait_result(client, {"status": "idle", "chat_prompt": {"personality": "测试人设"}}, [])

    async def turn(n: int, topic: str) -> Dict[str, Any]:
        pre: Dict[str, Any] = {"other": {"counter": n}}
        if topic:
            pre["memories"] = [{"session_id": sid, "score": 0.81, "text": topic * 30}]
        payload = {
            "status": "events", "batch_id": f"bat_{n}", "pre_injections": pre,
            "sessions": [{"session_id": sid, "events": [{"msg_id": str(n), "text": f"新消息{n}"}]}],
        }
        before = json.dumps(payload)
        await worker.handle_wait_result(client, payload, [])
        assert before == json.dumps(payload)
        wire = json.loads(_batch_json(fake.prompts_received[-1]))
        assert wire["sessions"] == payload["sessions"]
        inj = wire["pre_injections"]
        assert inj["other"] == {"counter": n}
        if topic:
            assert ("memories" in inj) != ("memories_from_batch" in inj)
        else:
            assert inj == pre
        if "memories" in inj:
            assert inj["memories"] == pre["memories"]
        return inj

    assert "memories" in await turn(1, "甲")
    assert "测试人设" in fake.prompts_received[0]
    assert (await turn(2, "甲"))["memories_from_batch"] == "bat_1"
    assert "甲" * 30 not in fake.prompts_received[-1] and "测试人设" not in fake.prompts_received[-1]
    assert "memories" in await turn(3, "乙")
    assert "甲" * 30 not in fake.prompts_received[-1]
    assert "memories" in await turn(4, "甲")
    await turn(5, "")
    assert "memories" in await turn(6, "甲")
    assert fake.close_count == 0
    await worker.handle_wait_result(client, {"status": "idle", "clear_context_triggered": True}, [])
    assert "memories" in await turn(7, "甲")
    assert "测试人设" in fake.prompts_received[-1]
    assert (await turn(8, "甲"))["memories_from_batch"] == "bat_7"
    fake.conversation_id = "different"
    assert "memories" in await turn(9, "甲")
    assert (await turn(10, "甲"))["memories_from_batch"] == "bat_9"
    assert "memories" in await turn(11, "甲")
    assert worker.retries == 1 and "测试人设" in fake.prompts_received[-1]
    assert (await turn(12, "甲"))["memories_from_batch"] == "bat_11"
    assert (await turn(13, "甲"))["memories_from_batch"] == "bat_11"
    assert (await turn(14, "甲"))["memories_from_batch"] == "bat_11"
    assert "memories" in await turn(15, "甲")


@pytest.mark.asyncio
async def test_bridge_recall_respects_group_and_hot_persona_changes(tmp_path: Path) -> None:
    for chat_type in ("group", "private"):
        sid = f"qq:{chat_type}:123"
        cfg = BridgeConfig(mcp_url="http://localhost/mcp", mcp_token="test", data_dir=tmp_path, workspace_root=tmp_path)
        fake = _FakeAgySession([AgyTurnResult(status="SUCCESS", settled_batch=True) for _ in range(4)])
        worker = ChannelWorker(session_id=sid, config=cfg, agy_factory=lambda session=fake: session)  # type: ignore[arg-type]
        client = _FakeMcpClient()
        for n in range(4):
            payload: Dict[str, Any] = {
                "status": "events", "batch_id": f"b{n}",
                "sessions": [{"session_id": sid, "chat_type": chat_type, "events": [{"text": "你好"}]}],
                "pre_injections": {"memories": [{"session_id": sid, "text": "同一段记忆"}]},
            }
            if n == 0:
                payload["chat_prompt"] = {"personality": "原人设", "nickname": "旧名字"}
            if n == 2:
                payload["chat_prompt"] = {"updated_fields_only": True, "nickname": "新名字"}
            await worker.handle_wait_result(client, payload, [])
            msg = fake.prompts_received[-1]
            assert ("原人设" in msg) == (n == 0)
            assert ("新名字" in msg) == (n == 2)
            if chat_type == "group" or n % 2 == 0:
                assert "同一段记忆" in msg and "memories_from_batch" not in _batch_json(msg)
            else:
                assert json.loads(_batch_json(msg))["pre_injections"] == {"memories_from_batch": f"b{n-1}"}


@pytest.mark.asyncio
async def test_channel_worker_idle_zero_tokens_images_rotation_and_circuit_breaker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok_test",
        data_dir=tmp_path / "data",
        workspace_root=tmp_path / "ws_root",
        max_turns_per_session=2,
        max_context_tokens=50_000,
    )
    scripted = [
        # Batch 1: normal settled turn
        AgyTurnResult(
            status="SUCCESS",
            response="[DONE:b1]",
            settled_batch=True,
            last_context_tokens=14_000,
            turn_usage={"input_tokens": 14_000, "cache_read_tokens": 0, "output_tokens": 60, "thinking_tokens": 0, "total_tokens": 14_060},
        ),
        # Batch 2: exceeds max_context_tokens -> triggers proactive rotation!
        AgyTurnResult(
            status="SUCCESS",
            response="[DONE:b2]",
            settled_batch=True,
            last_context_tokens=55_000,
            turn_usage={"input_tokens": 2_000, "cache_read_tokens": 53_000, "output_tokens": 50, "thinking_tokens": 0, "total_tokens": 2_050},
        ),
        # Batch 3 attempt 0 & attempt 1: both fail -> triggers circuit breaker silence!
        AgyTurnResult(status="ERROR", error="quota error", settled_batch=False, turn_usage={}),
        AgyTurnResult(status="ERROR", error="quota error 2", settled_batch=False, turn_usage={}),
    ]
    fake_agy = _FakeAgySession(scripted)
    fake_mcp = _FakeMcpClient()

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)

    worker = ChannelWorker(
        session_id="qq:private:1000000001",
        config=cfg,
        agy_factory=lambda: fake_agy,  # type: ignore[arg-type]
    )

    # 1. Idle poll delivers chat_prompt -> cached in Python with ZERO agy calls!
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "idle", "prompt_version": "v_init", "chat_prompt": {"nickname": "echo", "personality": "松弛随性"}},
        [],
    )
    assert worker.idle_polls == 1
    assert worker.known_prompt_version == "v_init"
    assert len(fake_agy.prompts_received) == 0
    assert worker.prompt_cache_path.is_file()

    # 2. First real event batch with attached JPEG -> saves file inside workspace & injects cached chat_prompt
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b1", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m1", "text": "看图"}]}]},
        [(b"\xff\xd8\xff\xe0fakejpeg", "image/jpeg")],
    )
    assert len(fake_agy.prompts_received) == 1
    assert "松弛随性" in fake_agy.prompts_received[0]
    assert "attached_image_files" in fake_agy.prompts_received[0]
    assert (worker.inbound_dir / "b1_0.jpg").is_file()
    assert worker.rotations == 0

    # 3. Second real batch hits max_context_tokens=50000 -> rotates session & resets known_prompt_version=""
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b2", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m2", "text": "长文"}]}]},
        [],
    )
    assert worker.rotations == 1
    assert worker.known_prompt_version == ""
    assert fake_agy.is_running is False
    assert worker.cum_cache_read_tokens == 53_000

    # 4. Third batch fails twice -> circuit breaker settles via non-blocking silence!
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b3", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m3", "text": "测试熔断"}]}]},
        [],
    )
    assert worker.retries == 1
    assert len(fake_mcp.tool_calls) == 1
    tool_name, tool_args = fake_mcp.tool_calls[0]
    assert tool_name == "plan_reply"
    assert tool_args["batch_id"] == "b3"
    assert tool_args["action"] == "silence"
    assert tool_args["wait_after_action"] is False


@pytest.mark.asyncio
async def test_bridge_supervisor_auto_discovers_channels_and_writes_status(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok_test",
        data_dir=tmp_path / "data",
    )

    class _DiscoverClient:
        async def __aenter__(self) -> "_DiscoverClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def list_focus_chats(self) -> Dict[str, Any]:
            return {
                "ok": True,
                "sessions": [
                    {"session_id": "qq:private:1000000001"},
                    {"session_id": "qq:group:2000000001"},
                ],
            }

    created: List[str] = []

    class _IdleWorker:
        def __init__(self, sid: str) -> None:
            self.session_id = sid
            self.chat_type = "private" if ":private:" in sid else "group"
            self._ev = asyncio.Event()
            created.append(sid)

        async def run_forever(self) -> None:
            await self._ev.wait()

        async def stop(self) -> None:
            self._ev.set()

        def snapshot(self) -> Dict[str, Any]:
            return {"session_id": self.session_id, "state": "waiting"}

    sup = AgyBridgeSupervisor(
        cfg,
        worker_factory=lambda sid: _IdleWorker(sid),  # type: ignore[arg-type]
        discover_client_factory=_DiscoverClient,
    )
    found = await sup.discover_channels_once()
    assert found == ["qq:private:1000000001", "qq:group:2000000001"]
    assert created == ["qq:private:1000000001", "qq:group:2000000001"]
    assert cfg.status_path.is_file()
    status_data = json.loads(cfg.status_path.read_text(encoding="utf-8"))
    assert set(status_data["channels"].keys()) == {"qq:private:1000000001", "qq:group:2000000001"}
    await sup.stop()


@pytest.mark.asyncio
async def test_parse_agy_models_output_and_webui_bridge_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from maibot_mcp.bridge.manager import EmbeddedBridgeManager, _parse_agy_models_output
    from maibot_mcp.core.llm_client import OpenAICompatClient
    from maibot_mcp.emoji.manager import EmojiManager
    from maibot_mcp.learning.service import LearningService
    from maibot_mcp.mcp_gateway.server import McpHttpServer
    from maibot_mcp.webui.app import create_webui_app

    parsed = _parse_agy_models_output(
        "Fetching available models...\n"
        "gemini-4-carbon-medium\tGemini 4 Carbon (Medium)\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "gemini-4-neon-high\tDuplicate\n"
    )
    assert parsed == [
        {"id": "gemini-4-carbon-medium", "name": "Gemini 4 Carbon (Medium)"},
        {"id": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
    ]

    cfg_mgr = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "media_cache")
    llm = OpenAICompatClient(cfg_mgr)
    emoji_mgr = EmojiManager(config_manager=cfg_mgr, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cfg_mgr,
        db=db,
        llm_client=llm,
        focus_manager=focus,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        learning_service=learning,
        emoji_manager=emoji_mgr,
    )
    mcp_srv = McpHttpServer(config_manager=cfg_mgr, grants=grants, protocol_service=proto)
    bridge_mgr = EmbeddedBridgeManager(config_manager=cfg_mgr, db=db)

    app = create_webui_app(
        config_manager=cfg_mgr,
        db=db,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        focus_manager=focus,
        grants=grants,
        mcp_server=mcp_srv,
        learning_service=learning,
        emoji_manager=emoji_mgr,
        bridge_manager=bridge_mgr,
    )
    client = TestClient(app)
    token = app.state.webui_auth.token
    headers = {"Authorization": f"Bearer {token}"}

    st = client.get("/api/bridge/status", headers=headers)
    assert st.status_code == 200
    body = st.json()
    assert body["ok"] is True
    assert body["bridge"]["running"] is False
    assert body["learning_fallback"]["model"] == "gemini-4-neon-high"

    # Unauthenticated access to /api/bridge/status and /api/learning/fallback/reset must be denied
    assert client.get("/api/bridge/status").status_code == 401
    assert client.post("/api/learning/fallback/reset").status_code == 401

    import httpx
    from unittest.mock import AsyncMock, Mock

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    home = tmp_path / "maibot-mcp-agy" / "bot-profile"
    home.mkdir(parents=True)
    account = "/api/bridge/agy/account"
    login = "/api/bridge/agy/login"
    calls: list[tuple[str, ...]] = []
    signed_in = False
    pending, release = asyncio.Event(), asyncio.Event()
    quota = "/api/bridge/agy/quota"

    async def fake_cli(exe: str, *args: str, **kwargs: Any) -> Any:
        nonlocal signed_in
        assert kwargs["env"]["AGY_UNIFIED_LOGIN"] == "false"
        assert Path(kwargs["env"]["USERPROFILE"]) == home == kwargs["cwd"]
        calls.append(args)
        process = Mock(returncode=0)
        if args == ("usage",):
            process.communicate = AsyncMock(return_value=(
                b"Gemini Models\tWeekly Limit Remaining\t61%\t2026-12-24T09:51:19Z\n"
                b"Gemini Models\tFive Hour Limit Remaining\t98%\t2026-12-22T15:30:04Z\n"
                b"Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
                b"Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n",
                b"private@example.org",
            ))
        elif args == ("login",):
            async def complete() -> tuple[bytes, bytes]:
                nonlocal signed_in
                pending.set()
                await release.wait()
                signed_in = True
                return b"private auth link", b""
            process.communicate = complete
        else:
            assert args == ("login", "--status")
            process.returncode = 0 if signed_in else 1
            msg = b"Signed in as sample87@example.invalid (Google OAuth)." if signed_in else b"Error: not signed in"
            process.communicate = AsyncMock(return_value=(msg, b""))
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_cli)
    assert client.get(account).status_code == client.post(login).status_code == 401
    assert client.get(quota).status_code == 401
    assert client.get(quota, headers=headers).json()["state"] == "disabled"
    assert client.post(login, headers=headers).status_code == 409
    assert client.get(account, headers=headers).json()["state"] == "disabled"
    assert not calls
    (home.parent / "isolated-login.enabled").touch()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=headers) as web:
        assert (await web.get(account)).json()["state"] == "signed_out"
        attempt = asyncio.create_task(web.post(login))
        await asyncio.wait_for(pending.wait(), 2)
        assert (await web.get(account)).json()["state"] == "pending"
        assert (await web.get(quota)).json()["state"] == "pending"
        assert (await web.post(login)).status_code == 409
        release.set()
        result = await attempt
        assert result.json() == {"state": "signed_in", "account": "sa***87"}
        assert (await web.get(account)).json() == result.json()
        usage = await web.get(quota)
        assert usage.status_code == 200 and "private" not in usage.text
        windows = usage.json()["windows"]
        assert {(w["group"], w["minutes"], w["remaining"]) for w in windows} == {
            ("Gemini", 300, 98), ("Gemini", 10080, 61), ("Claude / GPT", 300, 100), ("Claude / GPT", 10080, 100)
        }
        assert next(w for w in windows if w["remaining"] == 98)["reset"] == 1797953404
        assert all(w["reset"] == 0 for w in windows if w["remaining"] == 100)
        assert calls.count(("login",)) == 1
        assert not bridge_mgr.is_running

    # Failures, cancellation and timeouts never expose CLI output or leave a pending login.
    failed = Mock(returncode=1, communicate=AsyncMock(return_value=(b"", b"private auth link")))
    fake_spawn = AsyncMock(return_value=failed)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    assert (await bridge_mgr.agy_account())["state"] == "error"
    unavailable = client.get(quota, headers=headers)
    assert unavailable.json()["state"] == "error" and "private" not in unavailable.text
    rejected = await bridge_mgr.agy_account(login=True)
    assert rejected["state"] == "error" and "private" not in str(rejected)
    for error in (TimeoutError(), asyncio.CancelledError()):
        child = Mock(returncode=None, communicate=AsyncMock(side_effect=error), wait=AsyncMock())
        fake_spawn.return_value = child
        if isinstance(error, TimeoutError):
            assert "超时" in (await bridge_mgr.agy_account(login=True))["message"]
        else:
            with pytest.raises(asyncio.CancelledError):
                await bridge_mgr.agy_account(login=True)
        child.kill.assert_called_once()
        child.wait.assert_awaited_once()
    assert not bridge_mgr._login_lock.locked()

    # Reset fallback endpoint works cleanly
    await cfg_mgr.update({"learning": {"api_quota_fallback_to_agy": True}})
    learning._quota_fallback.arm_cooldown("ExampleProvider", RuntimeError("429 limit"))
    assert learning.api_fallback_status()["active"] is True
    rst = client.post("/api/learning/fallback/reset", headers=headers)
    assert rst.status_code == 200
    assert rst.json()["learning_fallback"]["active"] is False


@pytest.mark.asyncio
async def test_mcp_server_allows_concurrent_wait_events_same_grant_and_same_jsonrpc_id(tmp_path: Path) -> None:
    import httpx

    from maibot_mcp.bridge.mcp_client import McpBridgeClient
    from maibot_mcp.mcp_gateway.server import McpHttpServer

    cfg_mgr = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    _grant, raw_token = grants.create_grant_sync(name="multi-chan", focus_group_id="default")
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "media_cache")
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    mcp_srv = McpHttpServer(config_manager=cfg_mgr, grants=grants, protocol_service=proto)
    port = await mcp_srv.start(port_override=0)
    url = f"http://127.0.0.1:{port}/mcp"

    try:
        # 1. Two independent McpBridgeClient sessions concurrently waiting on different channels with same token
        async def _watch(sid: str) -> Dict[str, Any]:
            async with McpBridgeClient(url=url, token=raw_token, request_timeout_seconds=15.0) as cli:
                res, _imgs = await cli.wait_events_merged(
                    session_id=sid,
                    timeout_seconds=1.2,
                    known_prompt_version="",
                    compact_wait_result=True,
                )
                return res

        priv_res, grp_res = await asyncio.gather(
            _watch("qq:private:1000000001"),
            _watch("qq:group:2000000001"),
        )
        assert priv_res["status"] == "idle"
        assert grp_res["status"] == "idle"

        # 2. Even two raw HTTP clients sending the EXACT same JSON-RPC id=1 concurrently must NOT 409!
        headers = {
            "Authorization": f"Bearer {raw_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        body_a = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "wait_events", "arguments": {"session_id": "qq:private:1000000001", "timeout_seconds": 1.0}},
        }
        body_b = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "wait_events", "arguments": {"session_id": "qq:group:2000000001", "timeout_seconds": 1.0}},
        }
        async with httpx.AsyncClient(timeout=10.0) as http:
            resp_a, resp_b = await asyncio.gather(
                http.post(url, headers=headers, json=body_a),
                http.post(url, headers=headers, json=body_b),
            )
        assert resp_a.status_code == 200
        assert resp_b.status_code == 200
    finally:
        await mcp_srv.stop()


def test_bridge_instance_lock_prevents_concurrent_supervisors(tmp_path: Path) -> None:
    from maibot_mcp.core.win_process import BridgeInstanceLock

    lock_path = tmp_path / "agy_bridge" / "bridge.lock"
    lock_a = BridgeInstanceLock(lock_path)
    lock_b = BridgeInstanceLock(lock_path)
    assert lock_a.acquire() is True
    assert lock_b.acquire() is False
    assert "pid=" in lock_b.holder_info()
    lock_a.release()
    assert lock_b.acquire() is True
    lock_b.release()


def test_merge_wait_event_pages_chat_prompts_and_pre_injections_splits() -> None:
    pages = [
        {
            "status": "events",
            "batch_id": "bat_split",
            "chat_prompt": {"chat_prompts": {"qq:group:1": "前半段群规则-"}},
            "prompt_field_parts": {"chat_prompts": {"part_index": 0, "part_total": 2}},
            "sessions": [
                {
                    "session_id": "qq:group:1",
                    "display_name": "测试群",
                    "chat_type": "group",
                    "participants": ["甲"],
                    "events": [],
                }
            ],
            "pre_injections": {
                "person_profiles": [{"person_id": "qq:1", "summary": "画像A-", "part_index": 0, "part_total": 2}],
                "notes": {"long_note": "笔记前半-", "_part": {"field": "long_note", "part_index": 0, "part_total": 2}},
                "banner": "横幅前-",
                "banner_part": {"part_index": 0, "part_total": 2},
            },
            "continuation": {"batch_id": "bat_split", "offset": 0, "next_offset": 1, "has_more": True},
        },
        {
            "status": "events",
            "batch_id": "bat_split",
            "chat_prompt": {"chat_prompts": {"qq:group:1": "后半段群规则"}},
            "prompt_field_parts": {"chat_prompts": {"part_index": 1, "part_total": 2}},
            "sessions": [
                {
                    "session_id": "qq:group:1",
                    "display_name": "测试群",
                    "chat_type": "group",
                    "participants": ["乙"],
                    "events": [{"msg_id": "m1", "text": "hello"}],
                }
            ],
            "pre_injections": {
                "person_profiles": [{"person_id": "qq:1", "summary": "画像B", "part_index": 1, "part_total": 2}],
                "notes": {"long_note": "笔记后半", "_part": {"field": "long_note", "part_index": 1, "part_total": 2}},
                "banner": "横幅后",
                "banner_part": {"part_index": 1, "part_total": 2},
            },
            "continuation": {"batch_id": "bat_split", "offset": 1, "next_offset": 2, "has_more": False},
        },
    ]
    merged = merge_wait_event_pages(pages)
    assert merged["chat_prompt"]["chat_prompts"]["qq:group:1"] == "前半段群规则-后半段群规则"
    assert merged["sessions"][0]["participants"] == ["甲", "乙"]
    assert merged["pre_injections"]["person_profiles"] == [{"person_id": "qq:1", "summary": "画像A-画像B"}]
    assert merged["pre_injections"]["notes"]["long_note"] == "笔记前半-笔记后半"
    assert merged["pre_injections"]["banner"] == "横幅前-横幅后"


@pytest.mark.asyncio
async def test_channel_worker_delta_prompt_merges_and_rotation_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok_test",
        data_dir=tmp_path / "data",
        workspace_root=tmp_path / "ws_root",
    )
    scripted = [
        # Turn 1: full prompt + delta merged -> must include BOTH base personality and updated nickname
        AgyTurnResult(status="SUCCESS", response="[DONE:b1]", settled_batch=True, last_context_tokens=5000),
        # Turn 2: /clear mid-turn -> requested_rotation=True, settled_batch=False -> must NOT retry or call silence!
        AgyTurnResult(status="SUCCESS", response="[DONE:b2]", settled_batch=False, requested_rotation=True),
        # Turn 3: OneBot send error -> had_send_error=True -> must NOT trigger silence circuit breaker!
        AgyTurnResult(status="SUCCESS", response="[DONE:b3]", settled_batch=True, had_send_error=True),
    ]
    fake_agy = _FakeAgySession(scripted)
    fake_mcp = _FakeMcpClient()

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    worker = ChannelWorker(
        session_id="qq:group:2000000001",
        config=cfg,
        agy_factory=lambda: fake_agy,  # type: ignore[arg-type]
    )

    # Full prompt on idle 1
    await worker.handle_wait_result(
        fake_mcp,
        {
            "status": "idle",
            "prompt_version": "v1",
            "chat_prompt": {
                "nickname": "旧昵称",
                "personality": "核心人设文本",
                "obsolete_field": "会被移除",
                "chat_prompts": {"qq:group:2000000001": "群规则A"},
            },
        },
        [],
    )
    # Partial delta on idle 2 (must NOT clobber full cache!)
    await worker.handle_wait_result(
        fake_mcp,
        {
            "status": "idle",
            "prompt_version": "v2",
            "chat_prompt": {
                "updated_fields_only": True,
                "nickname": "新昵称",
                "removed_fields": ["obsolete_field"],
            },
        },
        [],
    )
    cached = json.loads(worker.prompt_cache_path.read_text(encoding="utf-8"))["chat_prompt"]
    assert cached["nickname"] == "新昵称"
    assert cached["personality"] == "核心人设文本"
    assert "obsolete_field" not in cached
    assert "updated_fields_only" not in cached

    # Turn 1 must receive BOTH updated nickname and original personality
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b1", "sessions": [{"session_id": "qq:group:2000000001", "events": [{"msg_id": "m1", "text": "hi"}]}]},
        [],
    )
    assert "新昵称" in fake_agy.prompts_received[0]
    assert "核心人设文本" in fake_agy.prompts_received[0]

    # Turn 2: mid-turn requested_rotation -> rotates cleanly WITHOUT silence breaker
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b2", "sessions": [{"session_id": "qq:group:2000000001", "events": [{"msg_id": "m2", "text": "/clear"}]}]},
        [],
    )
    assert worker.rotations == 1
    assert fake_mcp.tool_calls == []

    # Turn 3: had_send_error -> does NOT call silence breaker
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b3", "sessions": [{"session_id": "qq:group:2000000001", "events": [{"msg_id": "m3", "text": "fail send"}]}]},
        [],
    )
    assert fake_mcp.tool_calls == []


@pytest.mark.asyncio
async def test_stale_recovery_batch_settlement_and_already_settled_protocol_guard(tmp_path: Path) -> None:
    from maibot_mcp.bridge.agy_process import _inspect_tool_step

    # 1. Inspect stale=True -> extracts recovery batch_id -> subsequent execute_reply on recovery settles!
    stale_step = _inspect_tool_step(
        "call_mcp_tool",
        {
            "parameters": {
                "ServerName": "maibot-mcp",
                "ToolName": "execute_reply",
                "Arguments": {"batch_id": "bat_old", "bubbles": ["第一版"]},
            },
            "output": json.dumps(
                {
                    "ok": False,
                    "stale": True,
                    "updated_chat": {"status": "events", "batch_id": "bat_rec_2"},
                }
            ),
        },
        expected_batch_id="bat_old",
    )
    assert stale_step["settled"] is False
    assert stale_step["stale_recovery_batch_id"] == "bat_rec_2"

    rec_step = _inspect_tool_step(
        "call_mcp_tool",
        {
            "parameters": {
                "ServerName": "maibot-mcp",
                "ToolName": "execute_reply",
                "Arguments": {"batch_id": "bat_rec_2", "bubbles": ["修正版"]},
            },
            "output": json.dumps({"ok": True, "send_receipt": {"sent_count": 1}}),
        },
        expected_batch_id="bat_old",
        accepted_batch_ids=["bat_old", "bat_rec_2"],
    )
    assert rec_step["settled"] is True

    # 2. Protocol guard rejects duplicate non-replay plan_reply on already-settled batch
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update(
        {"reply_timing": {"group_debounce_mode": "off", "private_debounce_mode": "off", "group_dynamic_gate_enabled": False}}
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    focus = FocusManager(cfg_mgr, db)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="dup-guard", focus_group_id="default")
    img_pipe = ImagePipeline(cfg_mgr, tmp_path / "data" / "media_cache")
    proto = McpProtocolService(
        config_manager=cfg_mgr,
        db=db,
        focus_manager=focus,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    sid = make_session_id("group", "2000000001", "qq")
    await focus.ingest_event(_make_group_event(sid, "m_dup", "防重测试"))
    w = json.loads(
        (
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"session_id": sid, "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    bid = w["batch_id"]
    first = json.loads(
        (
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": bid, "action": "silence", "session_id": sid, "wait_after_action": False},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert first["ok"] is True
    dup = json.loads(
        (
            await proto.call_tool(
                grant=grant,
                name="plan_reply",
                arguments={"batch_id": bid, "action": "silence", "session_id": sid, "wait_after_action": False},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert dup["ok"] is False
    assert dup["already_settled"] is True


@pytest.mark.asyncio
async def test_embedded_bridge_preserves_manual_stop_deferred_rotate_and_config_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import ValidationError

    from maibot_mcp.bridge.agy_process import build_fallback_settings
    from maibot_mcp.bridge.manager import EmbeddedBridgeManager
    from maibot_mcp.core.config import BridgeSettingsConfig

    # 1. Config validation rejects arbitrary executable & invalid effort
    with pytest.raises(ValidationError):
        BridgeSettingsConfig(agy_executable="C:/Windows/System32/cmd.exe")
    with pytest.raises(ValidationError):
        BridgeSettingsConfig(effort="turbo")  # type: ignore[arg-type]
    example_exe = "\\".join(("C:", "Users", "u", "AppData", "Local", "agy", "bin", "agy.exe"))
    assert BridgeSettingsConfig(agy_executable=example_exe).agy_executable.endswith("agy.exe")

    from maibot_mcp.plugin_runtime.native import AgentFeatures
    monkeypatch.setattr(
        "maibot_mcp.bridge.agy_process.agent_features",
        lambda: (AgentFeatures(preview_dirs=("sample_media", "plugins/sample/data/previews"),
                               protected_paths=("plugins/sample/data/oauth-client.json",)),),
    )
    # 2. Scoped & fallback settings explicitly deny wait_events and sensitive project files
    scoped = build_scoped_settings(tmp_path / "data", workspace_dir=tmp_path / "ws")
    assert "mcp(maibot-mcp/wait_events)" in scoped["permissions"]["deny"]
    assert any("webui_auth.json" in r for r in scoped["permissions"]["deny"])
    assert any(r.endswith("/.silica-local)") for r in scoped["permissions"]["deny"])
    assert any("oauth-client.json" in r for r in scoped["permissions"]["deny"])
    assert not any(r.endswith("/plugins)") for r in scoped["permissions"]["allow"])
    assert any("sample/data/previews" in r for r in scoped["permissions"]["allow"])
    assert any("/config)" in r or "config)" in r for r in scoped["permissions"]["deny"])
    fb = build_fallback_settings(tmp_path / "fb_ws", data_dir=tmp_path / "data")
    assert "mcp(*)" in fb["permissions"]["deny"]
    assert all("media_cache" not in r for r in fb["permissions"]["allow"])

    # 3. on_config_reload must NOT resurrect a manually stopped bridge when unrelated config changes
    cfg_mgr = ConfigManager(tmp_path)
    await cfg_mgr.update({"bridge": {"enabled": True}})
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    mgr = EmbeddedBridgeManager(config_manager=cfg_mgr, db=db)

    start_calls = 0

    async def _fake_start() -> Dict[str, Any]:
        nonlocal start_calls
        start_calls += 1
        return {"ok": True}

    monkeypatch.setattr(mgr, "_start_locked", _fake_start)
    # Bridge is manually stopped while bridge.enabled is already True -> unrelated config save must NOT start it!
    await cfg_mgr.update({"personality": {"nickname": "测试改名"}})
    await mgr.on_config_reload(cfg_mgr.config)
    assert start_calls == 0

    # Toggling bridge.enabled False -> True DOES auto-start
    await cfg_mgr.update({"bridge": {"enabled": False}})
    await mgr.on_config_reload(cfg_mgr.config)
    await cfg_mgr.update({"bridge": {"enabled": True}})
    await mgr.on_config_reload(cfg_mgr.config)
    assert start_calls == 1

    # 4. ChannelWorker.request_rotate defers while state == 'thinking'
    w_cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok",
        data_dir=tmp_path / "data",
        workspace_root=tmp_path / "ws_root",
    )
    fake_agy = _FakeAgySession([])
    worker = ChannelWorker(session_id="qq:group:1", config=w_cfg, agy_factory=lambda: fake_agy)  # type: ignore[arg-type]
    worker.state = "thinking"
    assert await worker.request_rotate("manual_webui") == "deferred"
    assert worker._pending_rotate_reason == "manual_webui"
    assert fake_agy.close_count == 0


def test_agy_subprocess_env_disables_auto_update_and_win_kwargs_hides_console() -> None:
    import os
    import subprocess
    import sys

    from maibot_mcp.bridge.agy_process import build_agy_subprocess_env
    from maibot_mcp.core.win_process import windows_no_window_kwargs

    prev = os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE")
    env = build_agy_subprocess_env()
    assert env["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"
    assert os.environ.get("AGY_CLI_DISABLE_AUTO_UPDATE") == prev

    kwargs = windows_no_window_kwargs()
    if sys.platform == "win32":
        assert kwargs["creationflags"] == subprocess.CREATE_NO_WINDOW
        si = kwargs["startupinfo"]
        assert (si.dwFlags & subprocess.STARTF_USESHOWWINDOW) != 0
        assert si.wShowWindow == subprocess.SW_HIDE
    else:
        assert kwargs == {}


def test_bridge_turn_timeout_default_and_prompt_search_cap() -> None:
    from maibot_mcp.bridge.prompts import build_headless_channel_bootstrap
    from maibot_mcp.bridge.runner import BridgeConfig
    from maibot_mcp.core.config import BridgeSettingsConfig

    assert BridgeSettingsConfig().turn_timeout_seconds == 150.0
    assert BridgeConfig(mcp_url="http://127.0.0.1:18781/mcp", mcp_token="tok").turn_timeout_seconds == 150.0

    prompt = build_headless_channel_bootstrap(session_id="qq:group:2000000001", chat_type="group")
    assert "最多调用 **2 次**" in prompt
    assert "不超过 **3 步**" in prompt


@pytest.mark.asyncio
async def test_bridge_soft_hard_rotation_idle_opportunistic_and_audio_defer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pydantic import ValidationError

    from maibot_mcp.core.config import BridgeSettingsConfig

    # Validation: soft threshold cannot exceed hard threshold; 0 disables soft threshold or turn cap
    with pytest.raises(ValidationError):
        BridgeSettingsConfig(soft_rotate_context_tokens=400_000, max_context_tokens=350_000)
    default_cfg = BridgeSettingsConfig()
    assert default_cfg.max_turns_per_session == 0
    assert default_cfg.soft_rotate_context_tokens == 220_000
    assert default_cfg.soft_rotate_idle_seconds == 1200.0
    assert default_cfg.max_context_tokens == 350_000
    assert default_cfg.max_idle_rotate_seconds == 21600.0

    cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok_test",
        data_dir=tmp_path / "data",
        workspace_root=tmp_path / "ws_root",
        max_turns_per_session=0,
        soft_rotate_context_tokens=20_000,
        soft_rotate_idle_seconds=60.0,
        max_context_tokens=50_000,
        max_idle_rotate_seconds=3600.0,
    )
    scripted = [
        # Turn 1: exceeds soft (20K) but below hard (50K) -> MUST stay alive during active chat!
        AgyTurnResult(status="SUCCESS", response="[DONE:b1]", settled_batch=True, last_context_tokens=25_000),
        # Turn 2: exceeds hard (50K) -> MUST rotate immediately even if audio is active!
        AgyTurnResult(status="SUCCESS", response="[DONE:b2]", settled_batch=True, last_context_tokens=55_000),
    ]
    fake_agy = _FakeAgySession(scripted)
    fake_mcp = _FakeMcpClient()
    deferred = {"active": True}
    rotated_events: List[Tuple[str, str]] = []

    async def _no_sleep(_sec: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)
    worker = ChannelWorker(
        session_id="qq:private:1000000001",
        config=cfg,
        agy_factory=lambda: fake_agy,  # type: ignore[arg-type]
        is_rotation_deferred=lambda sid: deferred["active"] and sid == "qq:private:1000000001",
        on_session_rotated=lambda sid, reason: rotated_events.append((sid, reason)),
    )

    # 1. Turn 1 hits 25K (>= soft 20K, < hard 50K): no immediate rotation, soft_rotate_pending=True
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b1", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m1", "text": "继续聊"}]}]},
        [],
    )
    assert worker.rotations == 0
    assert fake_agy.is_running is True
    assert worker.snapshot()["soft_rotate_pending"] is True

    # 2. Legacy idle payload with rotate_context=True (without clear_context_triggered) MUST be ignored
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "idle", "rotate_context": True},
        [],
    )
    assert worker.rotations == 0

    # 3. Backdate last_turn_mono past soft_rotate_idle_seconds (60s), while audio is active -> STILL deferred!
    fake_agy.last_turn_mono = time.monotonic() - 120.0
    await worker._maybe_rotate_idle_session()
    assert worker.rotations == 0
    assert fake_agy.is_running is True

    # 4. audio finishes -> idle poll now triggers soft rotation cleanly and calls on_session_rotated!
    deferred["active"] = False
    await worker._maybe_rotate_idle_session()
    assert worker.rotations == 1
    assert fake_agy.is_running is False
    assert len(rotated_events) == 1
    assert rotated_events[0][0] == "qq:private:1000000001"
    assert rotated_events[0][1] == "soft_idle_ctx_25000"

    # 5. Turn 2 with audio active again hits HARD cap (55K >= 50K) -> rotates immediately & calls callback
    deferred["active"] = True
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "events", "batch_id": "b2", "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m2", "text": "超长上下文"}]}]},
        [],
    )
    assert worker.rotations == 2
    assert fake_agy.is_running is False
    assert rotated_events[-1] == ("qq:private:1000000001", "hard_context_55000")

    # 6. Idle payload with explicit /clear (`clear_context_triggered=True`) rotates immediately
    fake_agy.is_running = True
    await worker.handle_wait_result(
        fake_mcp,
        {"status": "idle", "rotate_context": True, "clear_context_triggered": True},
        [],
    )
    assert worker.rotations == 3
    assert rotated_events[-1] == ("qq:private:1000000001", "clear_context")

    # 7. Throwing is_rotation_deferred callback is caught safely (never crashes run_forever into disconnect)
    def _boom(_sid: str) -> bool:
        raise RuntimeError("transient callback failure")

    worker._is_rotation_deferred = _boom
    fake_agy.is_running = True
    fake_agy.turns_completed = 2
    fake_agy.last_context_tokens = 25_000
    fake_agy.last_turn_mono = time.monotonic() - 120.0
    await worker._maybe_rotate_idle_session()
    assert worker.rotations == 3

    # 8. Clear event arriving on status="events" rotates AND returns immediately without sending pre-clear turn
    prompts_before = len(fake_agy.prompts_received)
    await worker.handle_wait_result(
        fake_mcp,
        {
            "status": "events",
            "batch_id": "b_pre_clear",
            "clear_context_triggered": True,
            "sessions": [{"session_id": "qq:private:1000000001", "events": [{"msg_id": "m_old", "text": "旧消息"}]}],
        },
        [],
    )
    assert len(fake_agy.prompts_received) == prompts_before
    assert worker.rotations == 4
    assert rotated_events[-1] == ("qq:private:1000000001", "clear_context_on_event")


@pytest.mark.asyncio
async def test_agy_stream_session_cleans_interrupted_conversations_and_sweeps_orphans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys

    from maibot_mcp.bridge import agy_process as agy_mod
    from maibot_mcp.bridge.agy_process import (
        AgyStreamSession,
        inflight_conversations_path,
        record_inflight_conversation,
        sweep_orphaned_inflight_conversations,
    )

    cleaned_calls: List[str] = []
    fail_clean = {"flag": False}

    async def _fake_clean(_exe: str, cid: str, *, timeout_seconds: float = 12.0) -> Tuple[bool, str]:
        cleaned_calls.append(cid)
        if fail_clean["flag"]:
            return False, "simulated lock"
        return True, "ok"

    monkeypatch.setattr(agy_mod, "clean_agy_conversation", _fake_clean)

    # Fake stream-json worker script supporting normal, hang (mid-turn), and crash (EOF mid-turn) modes
    fake_worker = tmp_path / "fake_agy.py"
    fake_worker.write_text(
        "\n".join(
            [
                "import json, sys, time",
                "mode = sys.argv[1]",
                "cid = sys.argv[2]",
                "for line in sys.stdin:",
                "    if not line.strip(): continue",
                "    print(json.dumps({'event': 'init', 'conversation_id': cid}), flush=True)",
                "    if mode == 'ok':",
                "        print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'conversation_id': cid, 'response': '[DONE]'}}), flush=True)",
                "    elif mode == 'hang':",
                "        time.sleep(30)",
                "    elif mode == 'crash':",
                "        sys.exit(2)",
            ]
        ),
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    cid_ok = "11111111-1111-1111-1111-111111111111"
    cid_hang = "22222222-2222-2222-2222-222222222222"
    cid_crash = "33333333-3333-3333-3333-333333333333"
    cid_dead_orphan = "44444444-4444-4444-4444-444444444444"
    cid_live_orphan = "55555555-5555-5555-5555-555555555555"

    # 1. Normal completed turn -> clears inflight ledger and idle close() must NOT delete the conversation
    s_ok = AgyStreamSession(
        session_id="qq:private:1",
        workspace_dir=tmp_path / "ws_ok",
        data_dir=data_dir,
        command_override=[sys.executable, str(fake_worker), "ok", cid_ok],
        cleanup_interrupted_conversations=True,
    )
    res_ok = await s_ok.send_turn("hello", timeout_seconds=10.0)
    assert res_ok.status == "SUCCESS"
    assert res_ok.conversation_id == cid_ok
    await s_ok.close(grace_seconds=1.5)
    assert cleaned_calls == []
    assert json.loads(inflight_conversations_path(data_dir).read_text(encoding="utf-8")) == {}

    # 2. Mid-turn shutdown (close called while turn hangs) -> kills proc and cleans cid_hang immediately
    s_hang = AgyStreamSession(
        session_id="qq:private:1",
        workspace_dir=tmp_path / "ws_hang",
        data_dir=data_dir,
        command_override=[sys.executable, str(fake_worker), "hang", cid_hang],
        cleanup_interrupted_conversations=True,
    )
    turn_task = asyncio.create_task(s_hang.send_turn("stuck turn", timeout_seconds=30.0))
    for _ in range(50):
        if s_hang.conversation_id == cid_hang:
            break
        await asyncio.sleep(0.05)
    assert s_hang.conversation_id == cid_hang
    await s_hang.close(grace_seconds=0.3)
    turn_res = await turn_task
    assert turn_res.status == "ERROR"
    assert cleaned_calls == [cid_hang]
    assert json.loads(inflight_conversations_path(data_dir).read_text(encoding="utf-8")) == {}

    # 3. Abrupt crash mid-turn (process exits without result) -> cleans cid_crash AND preserves conversation_id on result
    cleaned_calls.clear()
    s_crash = AgyStreamSession(
        session_id="qq:private:1",
        workspace_dir=tmp_path / "ws_crash",
        data_dir=data_dir,
        command_override=[sys.executable, str(fake_worker), "crash", cid_crash],
        cleanup_interrupted_conversations=True,
    )
    crash_res = await s_crash.send_turn("crash turn", timeout_seconds=10.0)
    assert crash_res.status == "ERROR"
    assert crash_res.conversation_id == cid_crash
    assert cleaned_calls == [cid_crash]

    # 4. Startup orphan sweep cleans ONLY dead-PID entries and leaves live-PID entries untouched
    cleaned_calls.clear()
    record_inflight_conversation(data_dir, cid_dead_orphan, session_id="qq:private:1", pid=999_999_999)
    record_inflight_conversation(data_dir, cid_live_orphan, session_id="qq:private:2", pid=os.getpid())
    swept = await sweep_orphaned_inflight_conversations(data_dir, "agy")
    assert swept == [cid_dead_orphan]
    assert cleaned_calls == [cid_dead_orphan]
    remaining = json.loads(inflight_conversations_path(data_dir).read_text(encoding="utf-8"))
    assert cid_dead_orphan not in remaining
    assert cid_live_orphan in remaining


@pytest.mark.asyncio
async def test_supervisor_run_forever_sweeps_orphans_without_attribute_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from maibot_mcp.bridge import runner as runner_mod

    sweep_calls: List[Tuple[Path, str]] = []

    async def _fake_sweep(data_dir: Path, agy_executable: str) -> List[str]:
        sweep_calls.append((data_dir, agy_executable))
        return []

    class _StopAfterDiscoverClient:
        def __init__(self, sup_ref: Dict[str, AgyBridgeSupervisor]) -> None:
            self._sup_ref = sup_ref

        async def __aenter__(self) -> "_StopAfterDiscoverClient":
            return self

        async def __aexit__(self, *_exc: object) -> None:
            return None

        async def list_focus_chats(self) -> Dict[str, Any]:
            # Stop right after discovery succeeds so run_forever() exits cleanly without spawning real agy.
            self._sup_ref["sup"]._stopping = True
            return {"sessions": []}

    monkeypatch.setattr(runner_mod, "sweep_orphaned_inflight_conversations", _fake_sweep)

    cfg = BridgeConfig(
        mcp_url="http://127.0.0.1:18781/mcp",
        mcp_token="tok_test",
        agy_executable="agy-test",
        data_dir=tmp_path / "data",
        workspace_root=tmp_path / "ws_root",
        auto_discover=True,
        enable_instance_lock=False,
    )
    sup_holder: Dict[str, AgyBridgeSupervisor] = {}
    sup = AgyBridgeSupervisor(
        cfg,
        discover_client_factory=lambda: _StopAfterDiscoverClient(sup_holder),
    )
    sup_holder["sup"] = sup
    await sup.run_forever()
    assert sweep_calls == [(tmp_path / "data", "agy-test")]
