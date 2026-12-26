"""Bridge-level tests with local event streams and no live provider credentials."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from maibot_mcp.bridge.agy_process import AgyStreamSession
from maibot_mcp.bridge.codex_process import CodexSession
from maibot_mcp.bridge.manager import EmbeddedBridgeManager
from maibot_mcp.bridge.runner import AgyBridgeSupervisor, BridgeConfig, ChannelWorker
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager


@pytest.fixture(autouse=True)
def _no_external_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def blocked(_session: CodexSession) -> None:
        raise AssertionError("live Codex is not a test endpoint")

    monkeypatch.setattr(CodexSession, "start", blocked)


def _config(tmp_path: Path) -> BridgeConfig:
    return BridgeConfig(
        mcp_url="http://127.0.0.1:1/mcp",
        mcp_token="fixture",
        data_dir=tmp_path,
        workspace_root=tmp_path / "workspaces",
        auto_discover=False,
        enable_instance_lock=False,
    )


def test_turn_idle_snapshot(tmp_path: Path) -> None:
    worker = ChannelWorker(session_id="qq:private:1001", config=_config(tmp_path))
    assert worker.snapshot()["active_turn"] is None
    assert worker.snapshot()["recent_turns"] == []


def _event(sid: str, bid: str) -> dict[str, Any]:
    return {
        "status": "events",
        "session_id": sid,
        "batch_id": bid,
        "sessions": [{"session_id": sid, "events": [{"text": "not-for-status"}]}],
    }


def _codex(worker: ChannelWorker) -> Mock:
    session = worker._agy
    assert isinstance(session, CodexSession)
    rpc = Mock()
    rpc.proc.returncode = None
    rpc.seq = 1
    rpc.call = AsyncMock(return_value={"turn": {"id": "t"}})
    rpc.write = AsyncMock()
    rpc.close = AsyncMock()
    session.rpc = rpc
    session.conversation_id = "fixture"
    return rpc


def _message(method: str, **params: Any) -> dict[str, Any]:
    return {"method": method, "params": {"threadId": "fixture", "turnId": "t", **params}}


def _tool(name: str) -> dict[str, Any]:
    return {
        "id": 1,
        **_message(
            "item/tool/call",
            tool="call_mcp_tool",
            arguments={
                "ServerName": "maibot-mcp",
                "ToolName": name,
                "Arguments": {"text": "hidden-payload"},
            },
        ),
    }


def _usage(n: int) -> dict[str, Any]:
    return _message(
        "thread/tokenUsage/updated",
        tokenUsage={
            "total": {
                "inputTokens": 500 * n,
                "cachedInputTokens": 450 * n,
                "outputTokens": 60 * n,
                "reasoningOutputTokens": 30 * n,
                "totalTokens": 560 * n,
            },
            "last": {"totalTokens": 560},
        },
    )


async def test_codex_usage_and_history_bound(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.backend = "codex"
    worker = ChannelWorker(session_id="qq:private:1001", config=cfg)
    client = AsyncMock()
    client.call_tool.return_value = ({"ok": True}, [])
    rpc = _codex(worker)
    try:
        for i in range(1, 23):
            rpc.read = AsyncMock(
                side_effect=[
                    _usage(i),
                    _tool("execute_reply"),
                    _message("turn/completed", turn={"status": "completed", "id": "t"}),
                ]
            )
            await worker.handle_wait_result(client, _event(worker.session_id, f"b{i}"), [])
        snap = worker.snapshot()
        assert snap["active_turn"] is None
        turns = snap["recent_turns"]
        assert len(turns) == 20 and turns[0]["batch_id"] == "b22" and turns[-1]["batch_id"] == "b3"
        assert {t["status"] for t in turns} == {"success"}
        assert all(t["tools"] == ["execute_reply"] for t in turns)
        assert all(
            t["usage"] == {"input_tokens": 50, "cache_read_tokens": 450, "output_tokens": 30, "thinking_tokens": 30}
            for t in turns
        )
        assert snap["cum_input_tokens"] == 1100 and snap["cum_cache_read_tokens"] == 9900
        assert snap["cum_output_tokens"] == 660 and snap["cum_thinking_tokens"] == 660
        turns[0]["tools"].clear()
        assert worker.snapshot()["recent_turns"][0]["tools"] == ["execute_reply"]
    finally:
        await worker.stop()


async def test_cancel_one_channel_then_next_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _config(tmp_path)
    cfg.backend = "codex"
    cfg.turn_idle_timeout_seconds = 0.15
    cfg.turn_timeout_seconds = 6.0
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "fixture.sqlite3")
    manager = EmbeddedBridgeManager(config_manager=cm, db=db)
    interrupted: list[tuple[str, str]] = []

    async def stop_tool(session_id: str, batch_id: str) -> bool:
        interrupted.append((session_id, batch_id))
        return True

    a, b = "qq:private:1001", "qq:private:1002"
    sup = AgyBridgeSupervisor(cfg, on_cancel_batch=stop_tool)
    manager._supervisor = sup
    manager._task = asyncio.create_task(asyncio.sleep(30))
    entered = {a: asyncio.Event(), b: asyncio.Event()}
    release = asyncio.Event()
    clients: dict[str, AsyncMock] = {}
    running: list[asyncio.Task[None]] = []

    async def fake_start(_self: CodexSession) -> None:
        raise AssertionError("the test must never start a real provider")

    monkeypatch.setattr(CodexSession, "start", fake_start)

    async def slow_voice(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
        assert name == "send_voice"
        entered[args["session_id"]].set()
        await release.wait()
        return {"ok": True, "batch_settled": True}, []

    try:
        for sid in (a, b):
            worker = ChannelWorker(session_id=sid, config=cfg, on_cancel_batch=stop_tool)
            sup.workers[sid] = worker
            rpc = _codex(worker)
            rpc.read = AsyncMock(
                side_effect=[
                    _usage(1),
                    _tool("send_voice"),
                    _message("turn/completed", turn={"id": "t", "status": "completed"}),
                ]
            )
            client = clients[sid] = AsyncMock()
            client.call_tool.side_effect = slow_voice
            running.append(asyncio.create_task(worker.handle_wait_result(client, _event(sid, "same"), [])))
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered.values())), 3)
        await asyncio.sleep(0.25)
        channels = manager.status_sync(include_sensitive_paths=False)["channels"]
        assert len(channels) == 2
        for channel in channels:
            active = channel["active_turn"]
            assert active["tool"] == "send_voice" and active["tools"] == ["send_voice"]
            assert active["attempt"] == 1 and active["status"] == "running" and active["backend"] == "codex"
            assert active["total_timeout_seconds"] == 6 and active["idle_timeout_seconds"] is None
            assert active["elapsed_seconds"] >= 0.2 and active["last_progress_at"] >= active["started_at"]
            assert "hidden-payload" not in str(active) and "not-for-status" not in str(active)
        assert not await manager.cancel_turn(a, "wrong", 1)
        assert not await manager.cancel_turn(a, "same", 2)
        assert not await manager.cancel_turn("qq:private:1003", "same", 1)
        assert await manager.cancel_turn(a, "same", 1)
        assert sup.workers[a].snapshot()["active_turn"]["status"] == "cancelling"
        assert not await manager.cancel_turn(a, "same", 1)
        await asyncio.wait_for(running[0], 3)
        assert not running[1].done()
        assert interrupted == [(a, "same")]
        assert clients[a].call_tool.await_count == 1 and sup.workers[a].retries == 0
        assert sup.workers[a].snapshot()["recent_turns"][0]["status"] == "cancelled"
        assert not await manager.cancel_turn(a, "same", 1)
        release.set()
        await asyncio.wait_for(running[1], 3)
        assert sup.workers[b].snapshot()["recent_turns"][0]["status"] == "success"
        next_rpc = _codex(sup.workers[a])
        next_rpc.read = AsyncMock(
            side_effect=[
                _tool("execute_reply"),
                _message("turn/completed", turn={"status": "completed", "id": "t"}),
            ]
        )
        clients[a].call_tool.side_effect = None
        clients[a].call_tool.return_value = ({"ok": True}, [])
        await sup.workers[a].handle_wait_result(clients[a], _event(a, "next"), [])
        recent = sup.workers[a].snapshot()["recent_turns"]
        assert [t["status"] for t in recent] == ["success", "cancelled"]
        assert all(value is None for value in recent[0]["usage"].values())
        assert recent[1]["usage"]["input_tokens"] == 50
        assert clients[a].call_tool.await_count == 2
    finally:
        release.set()
        for task in running:
            task.cancel()
        manager._task.cancel()
        await asyncio.gather(*running, manager._task, return_exceptions=True)
        for worker in sup.workers.values():
            await worker.stop()
        db.close()


async def test_agy_live_step_and_missing_usage(tmp_path: Path) -> None:
    # Drive the real stream-json parser with a fixture subprocess that only
    # reads/writes local stdio. It will block on a single test-controlled file.
    cfg = _config(tmp_path)
    sid = "qq:private:1003"
    ready = asyncio.Event()
    child = tmp_path / "agent.py"
    child.write_text(
        """
import json, sys, pathlib, time
def emit(event, data):
    print(json.dumps({"event":event,event:data}), flush=True)
for line in sys.stdin:
    emit("step_update",{"state":"DONE","step_type":"agent_response","usage":{"input_tokens":7}})
    info={"parameters":{"ToolName":"execute_reply","Arguments":{"batch_id":"b","text":"secret"}}}
    emit("step_update",{"state":"RUNNING","step_type":"tool","tool_name":"call_mcp_tool","tool_info":info})
    while not pathlib.Path("release").exists():
        time.sleep(.01)
    info["output"]={"ok":True}
    emit("step_update",{"state":"DONE","step_type":"tool","tool_name":"call_mcp_tool","tool_info":info})
    emit("result",{"status":"SUCCESS","usage":{"input_tokens":7,"output_tokens":0}})
""",
        encoding="utf-8",
    )
    workspace = tmp_path / "mock_agent"
    agent = AgyStreamSession(
        session_id=sid,
        workspace_dir=workspace,
        data_dir=tmp_path,
        agy_executable=sys.executable,
        command_override=[sys.executable, "-I", "-u", str(child)],
        on_step=lambda s: ready.set() if s["step_type"] == "tool" else None,
    )
    worker = ChannelWorker(session_id=sid, config=cfg, agy_factory=lambda: agent)
    task = asyncio.create_task(worker.handle_wait_result(AsyncMock(), _event(sid, "b"), []))
    try:
        await asyncio.wait_for(ready.wait(), 5)
        active = worker.snapshot()["active_turn"]
        assert active["tool"] == "execute_reply" and active["backend"] == "agy"
        assert "secret" not in json.dumps(active)
        assert active["usage"] == {
            "input_tokens": 7,
            "output_tokens": None,
            "cache_read_tokens": None,
            "thinking_tokens": None,
        }
        (workspace / "release").touch()
        await asyncio.wait_for(task, 4)
        done = worker.snapshot()["recent_turns"][0]
        assert done["tools"] == ["execute_reply"] and done["status"] == "success"
        assert done["usage"] == {
            "input_tokens": 7,
            "output_tokens": 0,
            "cache_read_tokens": None,
            "thinking_tokens": None,
        }
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await worker.stop()


@pytest.mark.parametrize("timeout_kind", ["total", "idle"])
async def test_timeout_retry_only_before_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timeout_kind: str,
) -> None:
    cfg = _config(tmp_path)
    cfg.backend = "codex"
    cfg.turn_idle_timeout_seconds = 0.1 if timeout_kind == "idle" else 0
    cfg.turn_timeout_seconds = 10 if timeout_kind == "idle" else 0.3
    sid = "qq:private:1103"
    interrupt = AsyncMock(return_value=True)
    worker = ChannelWorker(session_id=sid, config=cfg, on_cancel_batch=interrupt)
    client = AsyncMock()
    client.call_tool.return_value = ({"ok": True}, [])

    async def no_progress() -> None:
        await asyncio.Event().wait()

    first = _codex(worker)
    first.read = AsyncMock(side_effect=no_progress)

    async def restart(_self: CodexSession) -> None:
        second = _codex(worker)
        second.read = AsyncMock(
            side_effect=[
                _message("thread/tokenUsage/updated", tokenUsage={"total": {"inputTokens": 10, "outputTokens": 2}}),
                _tool("execute_reply"),
                _message("turn/completed", turn={"id": "t", "status": "completed"}),
            ]
        )

    monkeypatch.setattr(CodexSession, "start", restart)
    try:
        await asyncio.wait_for(worker.handle_wait_result(client, _event(sid, "retry"), []), 8)
        snap = worker.snapshot()
        assert [t["attempt"] for t in snap["recent_turns"]] == [2, 1]
        assert [t["status"] for t in snap["recent_turns"]] == ["success", "timeout"]
        assert snap["retries"] == 1 and client.call_tool.await_count == 1
        assert all(v is None for v in snap["recent_turns"][0]["usage"].values())
        assert snap["recent_turns"][1]["idle_timeout_seconds"] == (0.1 if timeout_kind == "idle" else None)
        interrupt.assert_not_awaited()
    finally:
        await worker.stop()


async def test_timeout_during_send_no_replay(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.backend = "codex"
    cfg.turn_idle_timeout_seconds = 0.1
    cfg.turn_timeout_seconds = 0.35
    sid = "qq:private:1123"
    interrupted = AsyncMock(return_value=True)
    worker = ChannelWorker(session_id=sid, config=cfg, on_cancel_batch=interrupted)
    rpc = _codex(worker)
    rpc.read = AsyncMock(side_effect=[_tool("execute_reply")])
    client = AsyncMock()

    async def delivering(_name: str, _params: dict[str, Any]) -> None:
        await asyncio.Event().wait()

    client.call_tool.side_effect = delivering
    try:
        await asyncio.wait_for(worker.handle_wait_result(client, _event(sid, "timeout"), []), 2)
        snap = worker.snapshot()
        assert snap["retries"] == 0 and snap["errors"] == 1
        assert snap["recent_turns"][0]["status"] == "timeout"
        assert snap["recent_turns"][0]["elapsed_seconds"] >= 0.30
        assert client.call_tool.await_count == 1
        interrupted.assert_awaited_once_with(sid, "timeout")
    finally:
        await worker.stop()


async def test_cancel_after_stale_recovery_fences_both_batches(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    cfg.backend = "codex"
    sid = "qq:private:1145"
    cancelled: list[str] = []
    sending = asyncio.Event()

    async def fence(session_id: str, batch_id: str) -> bool:
        assert session_id == sid
        cancelled.append(batch_id)
        return batch_id == "replacement"

    worker = ChannelWorker(session_id=sid, config=cfg, on_cancel_batch=fence)
    rpc = _codex(worker)
    rpc.read = AsyncMock(side_effect=[_tool("execute_reply"), _tool("execute_reply")])
    client = AsyncMock()

    async def dispatch(name: str, args: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
        assert name == "execute_reply"
        if args["batch_id"] == "stale":
            return {"ok": False, "stale": True, "updated_chat": {"batch_id": "replacement"}}, []
        assert args["batch_id"] == "replacement"
        sending.set()
        await asyncio.Event().wait()
        raise AssertionError("cancelled tool returned")

    client.call_tool.side_effect = dispatch
    task = asyncio.create_task(worker.handle_wait_result(client, _event(sid, "stale"), []))
    try:
        await asyncio.wait_for(sending.wait(), 2)
        assert worker.request_cancel("stale", 1)
        await asyncio.wait_for(task, 2)
        assert cancelled == ["stale", "replacement"]
        assert worker.retries == 0 and client.call_tool.await_count == 2
        assert worker.snapshot()["recent_turns"][0]["status"] == "cancelled"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await worker.stop()
