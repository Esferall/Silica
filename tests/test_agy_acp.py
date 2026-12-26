"""Verify the Antigravity ACP wire protocol through the Silica bridge."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from maibot_mcp.bridge.agy_acp import AgyAcpSession
from maibot_mcp.bridge import acp_policy
from maibot_mcp.bridge.agy_process import build_fallback_settings, build_scoped_settings
from maibot_mcp.bridge.runner import BridgeConfig, ChannelWorker

SID = "qq:private:42"


def worker_for(tmp_path: Path) -> ChannelWorker:
    return ChannelWorker(
        session_id=SID,
        config=BridgeConfig(
            data_dir=tmp_path / "data",
            workspace_root=tmp_path / "work",
            model="gemini-4-neon-high",
            mcp_url="http://127.0.0.1:9999/mcp",
            mcp_token="dummy",
            enable_hook_turn_termination=True,
        ),
    )


def test_default_uses_acp(tmp_path: Path) -> None:
    worker = worker_for(tmp_path)
    agent: Any = worker._agy
    cmd = agent._build_command()
    assert cmd[1] == "acp"
    assert "--dangerously-skip-permissions" not in cmd
    hooks = json.loads((worker.workspace_dir / ".agents" / "hooks.json").read_text("utf-8"))
    assert any("PreToolUse" in h for h in hooks.values())
    assert any("PostToolUse" in h for h in hooks.values())


# The child only speaks ACP over stdio. It cannot import the app or deliver to QQ.
_STUB = r"""
import json,sys,os
from pathlib import Path
log=Path(sys.argv[1])
sid="synthetic"
model,level="gemini-4-carbon","medium"
def send(**msg):
    print(json.dumps(dict(msg,jsonrpc="2.0")),flush=True)
def take():
    line=sys.stdin.buffer.readline()
    if not line:sys.exit()
    req=json.loads(line)
    with log.open("a",encoding="utf8") as fp:
        fp.write(json.dumps(req)+"\n")
    return req
def update(event,**fields):
    send(method="session/update",params={"sessionId":sid,"update":dict(fields,sessionUpdate=event)})
def choices():
    return {"sessionId":sid,"configOptions":[dict(id=k,currentValue=v,options=[{"value":x} for x in opts])
        for k,v,opts in (("model",model,["gemini-4-carbon","gemini-4-neon"]),("thought_level",level,["medium","high"]))]}
def tool(i,name,args,out,allowed=True):
    params=dict(ServerName="maibot-mcp",ToolName=name,Arguments=args)
    call=dict(toolCallId=str(i),name="call_mcp_tool",kind="execute",rawInput=params,status="in_progress")
    update("tool_call",**call)
    send(id=100+i,method="session/request_permission",params={"sessionId":sid,"toolCall":call,
        "options":[{"optionId":"always","kind":"allow_always"},{"optionId":"y","kind":"allow_once"},{"optionId":"n","kind":"reject_once"}]})
    decision=take()["result"]["outcome"]["optionId"]
    assert decision==("y" if allowed else "n")
    if out is None: return
    update("tool_call_update",toolCallId=str(i),status="completed" if allowed else "failed",rawOutput=json.dumps(out))
while True:
    req=take()
    action=req["method"]
    p=req["params"]
    if action=="session/cancel":break
    i=req["id"]
    if action=="initialize":
        assert p["protocolVersion"]==1
        send(id=i,result={"protocolVersion":1,"agentCapabilities":{"promptCapabilities":{"image":True}}})
    elif action=="session/new":
        assert Path(p["cwd"]).resolve()==Path.cwd() and p["mcpServers"]==[]
        send(id=i,result=choices())
    elif action=="session/set_config_option":
        if p["configId"]=="model":model=p["value"]
        else:level=p["value"]
        send(id=i,result=choices())
    elif action=="session/close":
        send(id=i,result={})
        break
    elif action=="session/prompt":
        assert p["sessionId"]==sid
        txt=p["prompt"][0]["text"]
        if "EXPIRED" in txt:
            send(id=i,error={"code":401,"message":"login required: DO_NOT_LOG"})
            continue
        if "WRONG" in txt:
            send(method="session/update",params={"sessionId":"another","update":{}})
            continue
        if "HANG" in txt or "EOF" in txt:
            tool(1,"execute_reply",{"batch_id":"b"},None)
            if "EOF" in txt:sys.exit()
            assert take()["method"]=="session/cancel"
            break
        update("agent_thought_chunk",content={"type":"text","text":"not final"})
        update("usage_update",used=300,_meta={})
        if "STALE" in txt:
            tool(1,"execute_reply",{"batch_id":"b"},{"stale":True,"updated_chat":{"batch_id":"b-new"}})
            tool(2,"send_voice",{"batch_id":"b-new"},{"ok":True,"batch_settled":True})
        elif "ROTATE" in txt:
            tool(1,"plan_reply",{"action":"silence","batch_id":"b"},{"ok":True,"rotate_context":True})
        elif "BLOCK" in txt:
            tool(1,"execute_reply",{"batch_id":"b"},{"ok":True},False)
        elif "SENT" in txt:
            tool(1,"execute_reply",{"batch_id":"b"},{"ok":True})
            sys.exit()
        elif "PLAIN" not in txt:
            tool(1,"wait_events",{},{"ok":True},False)
            tool(2,"execute_reply",{"batch_id":"b"},{"ok":True})
        update("agent_message_chunk",content={"type":"text","text":"final"})
        update("agent_message_chunk",content={"type":"text","text":"!"})
        send(id=i,result={"stopReason":"end_turn","usage":{"inputTokens":10,"outputTokens":5,"cachedReadTokens":285,"totalTokens":300}})
    else:
        raise ValueError(action)
"""


def attach(agent: Any, path: Path) -> Path:
    stub = path / "stub.py"
    stub.write_text(_STUB, encoding="utf8")
    log = path / "packets.jsonl"
    agent._command_override = [sys.executable, "-I", "-u", str(stub), str(log)]
    agent._cleanup_interrupted = False
    return log


def packets(log: Path, method: str) -> list[Any]:
    return [
        obj["params"]
        for line in log.read_text("utf8").splitlines()
        if (obj := json.loads(line)).get("method") == method
    ]


def message(text: str) -> dict[str, Any]:
    return dict(
        status="events", batch_id="b", sessions=[dict(session_id=SID, recent_timeline=[text])], test_marker=text
    )


async def test_channel_multimodal_context_and_rotation(tmp_path: Path) -> None:
    w = worker_for(tmp_path)
    assert isinstance(w._agy, AgyAcpSession)
    log = attach(w._agy, tmp_path)
    remote = AsyncMock()
    try:
        await w.handle_wait_result(
            remote,
            dict(message("first"), chat_prompt={"persona": "original"}),
            [(b"image-a", "image/jpeg"), (b"image-b", "image/png")],
        )
        await w.handle_wait_result(remote, message("STALE"), [])
        assert w._agy.is_running and w._agy.turns_completed == 2 and w._agy.last_context_tokens == 300
        assert w.cum_input_tokens == 20 and w.cum_cache_read_tokens == 570
        assert w._recent_turns[0].settled and w._recent_turns[0].recovery_id == "b-new"
        assert "send_voice" in w._recent_turns[0].tools
        await w.handle_wait_result(remote, message("ROTATE"), [])
        assert not w._agy.is_running and w.rotations == 1
        await w.handle_wait_result(remote, message("next"), [])
        assert w._agy.turns_completed == 1 and w.retries == 0
        remote.call_tool.assert_not_awaited()
    finally:
        await w.stop()
    assert len(packets(log, "session/new")) == len(packets(log, "session/close")) == 2
    assert [p["value"] for p in packets(log, "session/set_config_option")] == ["gemini-4-neon", "high"] * 2
    prompts = [p["prompt"] for p in packets(log, "session/prompt")]
    first = prompts[0]
    assert (
        first[0]["type"] == "text" and "直接查看随消息附带的图" in first[0]["text"] and "original" in first[0]["text"]
    )
    assert "图片需要看图理解时用" not in first[0]["text"] and "inbound/" not in first[0]["text"]
    assert [base64.b64decode(part["data"]) for part in first[1:]] == [b"image-a", b"image-b"]
    assert [part["mimeType"] for part in first[1:]] == ["image/jpeg", "image/png"]
    assert all(len(p) == 1 for p in prompts[1:]) and "original" not in prompts[1][0]["text"]
    assert "original" in prompts[-1][0]["text"]
    assert not w.inbound_dir.exists()


async def test_cancel_during_delivery_and_resume(tmp_path: Path) -> None:
    w = worker_for(tmp_path)
    log = attach(w._agy, tmp_path)
    remote = AsyncMock()
    task = asyncio.create_task(w.handle_wait_result(remote, message("HANG"), []))
    try:
        async with asyncio.timeout(8):
            while not w._active_turn or not w._active_turn.pending_delivery:
                await asyncio.sleep(0.02)
        assert w.request_cancel("b", 1)
        await asyncio.wait_for(task, 6)
        assert not w._agy.is_running and w.retries == 0
        assert packets(log, "session/cancel") == [{"sessionId": "synthetic"}]
        assert remote.call_tool.await_args.args[1]["action"] == "silence"
        await w.handle_wait_result(remote, message("next"), [])
        assert len(packets(log, "session/new")) == 2
        assert w._recent_turns[0].status == "success"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await w.stop()


@pytest.mark.parametrize("marker", ["SENT", "EOF", "EXPIRED"])
async def test_no_replay(tmp_path: Path, marker: str) -> None:
    w = worker_for(tmp_path)
    log = attach(w._agy, tmp_path)
    remote = AsyncMock()
    try:
        await w.handle_wait_result(remote, message(marker), [])
        assert len(packets(log, "session/prompt")) == 1 and w.retries == 0 and not w._agy.is_running
        if marker == "EXPIRED":
            assert "登录失效" in w.last_error and "DO_NOT_LOG" not in w.last_error
        if marker == "SENT":
            remote.call_tool.assert_not_awaited()
        else:
            remote.call_tool.assert_awaited_once()
        await w.handle_wait_result(remote, message("next"), [])
        assert w._recent_turns[0].settled
    finally:
        await w.stop()


async def test_text_only_and_malformed_session(tmp_path: Path) -> None:
    session = AgyAcpSession(
        session_id=SID,
        workspace_dir=tmp_path / "ws",
        data_dir=tmp_path / "data",
        model="gemini-4-neon-high",
        text_only=True,
    )
    attach(session, tmp_path)
    try:
        result = await session.send_turn("BLOCK", expected_batch_id="b", timeout_seconds=5)
        assert result.response == "final!" and not result.settled_batch and result.status == "SUCCESS"
        bad = await session.send_turn("WRONG", timeout_seconds=5)
        assert bad.status == "ERROR" and not session.is_running
        session.model = "missing-model"
        assert (await session.send_turn("PLAIN", timeout_seconds=5)).status == "MODEL_UNAVAILABLE"
    finally:
        await session.close()


async def test_timeout_cancels_and_closes(tmp_path: Path) -> None:
    w = worker_for(tmp_path)
    session = w._agy
    assert isinstance(session, AgyAcpSession)
    log = attach(session, tmp_path)
    try:
        # Prime the process so a slow system cannot spend the deadline launching Python.
        assert (await session.send_turn("PLAIN", timeout_seconds=6)).status == "SUCCESS"
        result = await session.send_turn("HANG", expected_batch_id="b", timeout_seconds=1)
        assert result.status == "TIMEOUT" and not session.is_running
        assert packets(log, "session/cancel") == [{"sessionId":"synthetic"}]
        assert (await session.send_turn("PLAIN", timeout_seconds=6)).response == "final!"
        assert len(packets(log,"session/new")) == 2
    finally:
        await w.stop()


def test_guard(tmp_path: Path) -> None:
    data = tmp_path / "data"
    workspace = tmp_path / "ws"
    media = data / "media_cache" / "demo.png"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"demo")
    adjacent = data / "media_cache_other" / "private.txt"
    adjacent.parent.mkdir()
    adjacent.write_text("private")
    settings = build_scoped_settings(data, session_id="qq:group:42", private_tools=("deliver_sample",))
    fallback = build_fallback_settings(workspace, data_dir=data)
    assert acp_policy.permitted(settings, "read_file", {"Path": str(media)})
    assert not acp_policy.permitted(fallback, "read_file", {"Path": str(media)})
    assert not acp_policy.permitted(settings, "read_file", {"Path": str(adjacent)})
    assert not acp_policy.permitted(settings, "run_command", {})
    assert acp_policy.permitted(settings, "search_web", {"Query":"test"})
    assert not acp_policy.permitted(fallback, "search_web", {"Query":"test"})
    mcp = dict(ServerName="maibot-mcp", ToolName="execute_reply", Arguments={})
    assert acp_policy.permitted(settings, "call_mcp_tool", mcp)
    assert not acp_policy.permitted(fallback, "call_mcp_tool", mcp)
    assert not acp_policy.permitted(settings, "call_mcp_tool", dict(mcp, ServerName="unrelated"))
    for name in ("wait_events", "deliver_sample", "read_local_file", "clear_context", "save_memory"):
        assert not acp_policy.permitted(settings, "call_mcp_tool", dict(mcp, ToolName=name))
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps(settings))
    for path, expected in [(media, "allow"), (adjacent, "deny"), (None, "deny")]:
        src = json.dumps({"toolCall": {"name": "read_file", "args": {"Path": str(path)}}}) if path else "{"
        result = subprocess.run(
            [sys.executable, "-I", "-S", acp_policy.__file__, str(policy)],
            input=src.encode(),
            capture_output=True,
            timeout=5,
            check=True,
        )
        assert json.loads(result.stdout)["decision"] == expected
