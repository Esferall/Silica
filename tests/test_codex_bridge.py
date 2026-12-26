"""Exercise real channel and JSON-RPC boundaries with a stand-in for the external CLI."""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from maibot_mcp.bridge import codex_process as cp
from maibot_mcp.bridge.agy_process import AgyStreamSession
from maibot_mcp.bridge.runner import BridgeConfig, ChannelWorker
from maibot_mcp.core.config import BridgeSettingsConfig
from maibot_mcp.main import AppRuntime


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "primary"))
    monkeypatch.setenv("OPENAI_API_KEY", "parent")
    monkeypatch.setenv("CODEX_THREAD_ID", "unrelated")
    monkeypatch.setenv("MAIBOT_MCP_TOKEN", "private")
    script = tmp_path / "fake.py"
    script.write_text(r'''
import sys, os, json
from pathlib import Path
assert not any(x in os.environ for x in ("CODEX_THREAD_ID","OPENAI_API_KEY","MAIBOT_MCP_TOKEN"))
assert Path(os.environ["CODEX_HOME"]) == Path.cwd()
assert Path.cwd().name == "profile"
if sys.argv[1]=="login":
    Path("logged-in").touch()
    sys.exit()
def emit(**obj):
    print(json.dumps(obj), flush=True)
def note(method,**params):
    emit(method=method,params=dict(threadId=cid,turnId=turn,**params))
cid=str(os.getpid())
i=0
for line in sys.stdin:
    m=json.loads(line)
    method=m.get("method")
    p=m.get("params",{})
    if method=="initialized":continue
    if method=="initialize":
        assert p["capabilities"]["experimentalApi"]
        emit(id=m["id"],result={})
    elif method=="account/read":
        a=dict(type="chatgpt",email="sample87@example.invalid",planType="team") if Path("logged-in").is_file() else None
        emit(id=m["id"],result={"account":a})
    elif method=="account/rateLimits/read":
        if not Path("logged-in").exists() or Path("expired").exists():
            emit(id=m["id"],error=dict(code=-32000,message="token_revoked private@example.org"))
        else:
            emit(id=m["id"],result={"rateLimits":{"primary":{"usedPercent":24,"windowDurationMins":300,
                "resetsAt":2000000000},"secondary":{"usedPercent":100,"windowDurationMins":10080}}})
    elif method=="model/list":
        emit(id=m["id"],result=dict(data=[dict(model="model-1",displayName="Available",
             supportedReasoningEfforts=[dict(reasoningEffort="high"),dict(reasoningEffort="low")],
             defaultReasoningEffort="low",inputModalities=["text","image","audio"]),dict(hidden=True)]))
    elif method=="thread/start":
        assert p["ephemeral"] and p["approvalPolicy"]=="never" and p["environments"]==[]
        assert not p["config"]["features"]["shell_tool"] and not p["allowProviderModelFallback"]
        assert p["model"]=="model-1"
        Path("start").write_text(json.dumps(p))
        emit(id=m["id"],result={"thread":{"id":cid}})
    elif method=="turn/interrupt":
        assert p==dict(threadId=cid,turnId=turn)
        with open("interrupts","a") as log:log.write(turn+"\n")
        note("turn/completed",turn={"id":turn,"status":"interrupted"})
        emit(id=m["id"],result={})
    elif method=="turn/start":
        i+=1
        turn=str(i)
        assert p["threadId"]==cid
        with open("requests","a") as log: log.write(json.dumps(p)+"\n")
        emit(id=m["id"],result={"turn":{"id":turn}})
        if "block_until_cancelled" in line:continue
        if "simulate_filter" in line:
            note("turn/completed",turn={"id":turn,"status":"failed","error":{"codexErrorInfo":"misalignmentPolicyViolation"}})
            continue
        if "simulate_expired" in line:
            note("turn/completed",turn={"id":turn,"status":"failed","error":{"codexErrorInfo":"unauthorized"}})
            continue
        emit(id=101,method="item/tool/call",params=dict(threadId=cid,turnId=turn,tool="call_mcp_tool",
             arguments=dict(ServerName="maibot-mcp",ToolName="execute_reply",Arguments='{"bubbles":["ok"]}')))
    else:
        assert m["id"]==101 and m["result"]["success"]
        if Path("crash").exists():sys.exit(1)
        note("thread/tokenUsage/updated",tokenUsage=dict(total=dict(inputTokens=110*i,cachedInputTokens=100*i,
             outputTokens=12*i,reasoningOutputTokens=2*i,totalTokens=122*i),last=dict(totalTokens=122)))
        if not Path("manual-interrupt").exists():
            note("turn/completed",turn={"id":turn,"status":"completed"})
''', encoding="utf8")
    monkeypatch.setattr(cp, "codex_command", lambda: [sys.executable, "-X", "utf8", "-u", str(script)])
    return Path(cp.codex_env()["CODEX_HOME"])


async def test_bot_codex_quota(tmp_path: Path, cli: Path) -> None:
    rt = AppRuntime(tmp_path / "bot")
    endpoint = "/api/bridge/codex/quota"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rt.webui_app), base_url="http://127.0.0.1") as web:
            assert (await web.get(endpoint)).status_code == 401
            web.headers.update({"Authorization": "Bearer " + rt.webui_app.state.webui_auth.token})
            assert (await web.post("/api/bridge/codex/login")).json()["state"] == "signed_in"
            result = await web.get(endpoint)
            assert result.status_code == 200 and result.json()["checked"] > 0
            assert result.json()["windows"] == [
                {"minutes": 300, "remaining": 76, "reset": 2000000000},
                {"minutes": 10080, "remaining": 0, "reset": 0},
            ]
            (cli / "expired").touch()
            denied = await web.get(endpoint)
            assert denied.json()["state"] == "signed_out" and "private" not in denied.text
            assert not (cli / "requests").exists()
    finally:
        rt.db.close()


async def test_login_and_manual_selection(tmp_path: Path, cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = AppRuntime(tmp_path / "bot")
    _, secret = rt.grants.create_grant_sync(name="test")
    monkeypatch.setenv("MAIBOT_MCP_TOKEN", secret)
    original = rt.config_manager.config.bridge.model
    assert rt.config_manager.config.bridge.backend == "agy"
    with pytest.raises(ValueError):
        BridgeSettingsConfig(backend="codex", codex_model=" ")
    auth = {"Authorization": "Bearer " + rt.webui_app.state.webui_auth.token}
    endpoint = "/api/bridge/codex/"
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rt.webui_app), base_url="http://127.0.0.1") as web:
            assert (await web.post(endpoint+"login")).status_code == 401
            assert (await web.get(endpoint+"account")).status_code == 401
            web.headers.update(auth)
            assert (await web.get(endpoint+"account")).json()["state"] == "signed_out"
            logged = (await web.post(endpoint+"login")).json()
            assert logged["account"] == "sa***87" and logged["plan"] == "team"
            assert [m["id"] for m in logged["models"]] == ["model-1"]
            assert logged["models"][0]["efforts"] == ["high","low"]
            assert (await web.get(endpoint+"account")).json() == logged
            assert rt.config_manager.config.bridge.backend == "agy"
            assert not rt.bridge_manager.is_running
            for backend in ("codex", "agy"):
                res = await web.put("/api/config",json={"bridge":{"backend":backend,"codex_model":"model-1","codex_effort":"high"}})
                assert res.status_code == 200 and res.json()["config"]["bridge"]["model"] == original
                assert rt.config_manager.config.bridge.backend == backend
                active = rt.bridge_manager._build_bridge_config_sync(rt.config_manager.config)
                assert active.backend == backend and active.model == ("model-1" if backend == "codex" else original)
                assert rt.bridge_manager.status_sync()["model"] == active.model
                assert active.mcp_token == secret
                assert active.effort == ("high" if backend == "codex" else "")
                assert rt.bridge_manager.status_sync()["effort"] == active.effort
        assert os.environ["CODEX_HOME"] == str(tmp_path / "primary")
    finally:
        rt.db.close()


async def test_codex_channel_protocol(tmp_path: Path, cli: Path) -> None:
    (cli / "logged-in").touch()
    cfg = BridgeConfig(mcp_url="local", mcp_token="private", model="model-1", backend="codex",
                       data_dir=tmp_path / "data", workspace_root=tmp_path / "ws")
    sid = "qq:private:101"
    worker = ChannelWorker(session_id=sid, config=cfg)
    client = AsyncMock()
    client.call_tool.return_value = {"ok":True}, []
    try:
        await worker.handle_wait_result(client, {"status":"idle"}, [])
        assert not worker._agy.is_running
        ids = []
        payload = {"status": "events", "sessions": [{"session_id": sid}], "session_id": sid,
                   "prompt_version": "p", "chat_prompt": {"nickname": "Bot"}}
        for i in range(3):
            if i == 2:
                await worker.rotate_session("manual")
            await worker.handle_wait_result(client, {**payload, "batch_id": f"b{i}"}, [(b"mock", "image/png")] if i == 0 else [])
            ids.append(worker._agy.conversation_id)
            client.call_tool.assert_awaited_with("execute_reply", {
                "bubbles":["ok"],"session_id":sid,"batch_id":f"b{i}","wait_after_send":False,
            })
        assert ids[0] and ids[0] == ids[1] and ids[1] != ids[2]
        assert worker.cum_input_tokens == 30 and worker.cum_cache_read_tokens == 300
        assert worker.cum_output_tokens == 30 and worker.cum_thinking_tokens == 6
        assert worker._agy.last_context_tokens == 122
        inputs = [json.loads(line)["input"] for line in (cli / "requests").read_text().splitlines()]
        assert inputs[0][1]["url"].startswith("data:image/png;base64,")
        assert ["无头单轮" in turn[0]["text"] for turn in inputs] == [True, False, True]
        assert "自动收尾 Hook" not in inputs[0][0]["text"]
        (cli / "crash").touch()
        await worker.handle_wait_result(client, {**payload,"batch_id":"last"}, [])
        assert client.call_tool.await_count == 4 and not worker._agy.is_running
        assert worker.retries == 0
    finally:
        await worker.stop()
    cfg.backend = "agy"
    assert isinstance(ChannelWorker(session_id=sid, config=cfg)._agy,AgyStreamSession)


async def test_codex_scope_and_cancel(tmp_path: Path, cli: Path) -> None:
    (cli / "logged-in").touch()
    client = AsyncMock()
    s = cp.CodexSession("qq:group:9","model-1",data_dir=tmp_path)
    try:
        await s.start()
        assert s.rpc and s.rpc.proc
        proc = s.rpc.proc
        result = cp.AgyTurnResult(status="SUCCESS",accepted_batch_ids=["b"])
        for tool,args in (("wait_events",{}), ("deliver_sample",{}), ("read_local_file",{}),
                          ("execute_reply",{"session_id":"qq:private:2"}), ("execute_reply",{"batch_id":"x"})):
            res = await s._tool(client, {"threadId":s.conversation_id,"tool":"call_mcp_tool","arguments":{
                "ServerName":"maibot-mcp","ToolName":tool,"Arguments":args}},result,0)
            assert not res["success"]
        client.call_tool.assert_not_called()
        pending = asyncio.create_task(s.send_turn("block_until_cancelled",client=client,images=[],
                                                  expected_batch_id="b",timeout_seconds=20))
        async with asyncio.timeout(5):
            while not (cli / "requests").exists() and not pending.done():
                await asyncio.sleep(0.02)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert proc.returncode is not None and not s.is_running
    finally:
        await s.close()


async def test_codex_stale_recovery_and_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.plugin_runtime.native import AgentFeatures
    monkeypatch.setattr(cp, "agent_features", lambda: (
        AgentFeatures(tools=("sample_preview",), preview_tools=("sample_preview",), preview_dirs=("sample_media",)),
    ))
    client = AsyncMock()
    session = cp.CodexSession("qq:private:4", "model-1", data_dir=tmp_path, settlement_tools=("deliver_sample",))
    session.conversation_id = "thread"
    result = cp.AgyTurnResult(status="SUCCESS", accepted_batch_ids=["batch"])

    async def invoke(tool: str, **args: str) -> dict:
        return await session._tool(client, {
            "threadId": "thread", "tool": "call_mcp_tool",
            "arguments": {"ServerName": "maibot-mcp", "ToolName": tool, "Arguments": json.dumps(args)},
        }, result, 0)

    try:
        outside = tmp_path / "private.png"
        outside.write_bytes(b"outside")
        client.call_tool.return_value = {"ok": True, "read_file_path": str(outside)}, []
        assert len((await invoke("sample_preview"))["contentItems"]) == 1
        preview = tmp_path / "sample_media" / "sample.png"
        preview.parent.mkdir()
        preview.write_bytes(b"sample")
        client.call_tool.return_value = {"ok": True, "read_file_path": str(preview)}, []
        assert (await invoke("sample_preview"))["contentItems"][1]["imageUrl"] == "data:image/png;base64,c2FtcGxl"
        client.call_tool.return_value = {"ok": False, "stale": True, "updated_chat": {"batch_id": "next"}}, []
        await invoke("execute_reply")
        assert not result.settled_batch
        client.call_tool.return_value = {"ok": True, "batch_settled": True}, []
        await invoke("deliver_sample", batch_id="next", action="deliver_sample_batch")
        assert result.settled_batch
        assert not (await invoke("execute_reply"))["success"]
        assert client.call_tool.await_count == 4
    finally:
        await session.close()


async def test_missing_login_stays_on_selected_account(tmp_path: Path, cli: Path) -> None:
    cfg = BridgeConfig(mcp_url="local", mcp_token="private", model="model-1", backend="codex",
                       data_dir=tmp_path / "data", workspace_root=tmp_path / "ws")
    sid = "qq:private:101"
    worker = ChannelWorker(session_id=sid, config=cfg)
    client = AsyncMock()
    client.call_tool.return_value = {"ok": True}, []
    try:
        await worker.handle_wait_result(client, {"status": "events", "batch_id": "missing"}, [])
        assert not (cli / "requests").exists()
        assert worker.retries == 0 and "登录" in worker.last_error
        assert isinstance(worker._agy, cp.CodexSession) and not worker._agy.is_running
        assert client.call_tool.await_count == 1
        assert client.call_tool.await_args.args[0] == "plan_reply"
        assert client.call_tool.await_args.args[1]["action"] == "silence"
        (cli / "logged-in").touch()
        await worker.handle_wait_result(client, {"status": "events", "batch_id": "restored"}, [])
        assert client.call_tool.await_args.args[0] == "execute_reply"
        assert worker.last_error == "" and worker._agy.is_running
        await worker.handle_wait_result(client, {"status": "events", "batch_id": "simulate_expired"}, [])
        assert not worker._agy.is_running and "登录失效" in worker.last_error
        assert worker.retries == 0 and client.call_tool.await_count == 3
    finally:
        await worker.stop()


async def test_codex_continuity(tmp_path: Path, cli: Path) -> None:
    (cli / "logged-in").touch()
    (cli / "manual-interrupt").touch()
    sid = "qq:private:101"
    cfg = BridgeConfig(mcp_url="local", mcp_token="private", model="model-1", backend="codex",
                       data_dir=tmp_path / "data", workspace_root=tmp_path / "ws", turn_timeout_seconds=2,
                       session_local_dir_summaries={sid: [{"id":"docs"}]}, effort="high")
    worker = ChannelWorker(session_id=sid, config=cfg)
    client = AsyncMock()
    client.call_tool.return_value = {"ok":True}, []
    try:
        event = {"status":"events","sessions":[{"session_id":sid, "recent_dialogue":["蓝色杯子"],
                 "rotation_handoff":{"domain":"private"}}], "prompt_version":"p", "chat_prompt":{"nickname":"小雨"}}
        await worker.handle_wait_result(client, {**event,"batch_id":"one"}, [])
        cid = worker._agy.conversation_id
        assert cid and worker._agy.turns_completed == 1
        assert (cli / "interrupts").read_text().splitlines() == ["1"]
        for bid in ("simulate_filter", "next"):
            await worker.handle_wait_result(client, {"status":"events","batch_id":bid}, [])
            assert worker._agy.conversation_id == cid and worker.retries == 0
        assert [call.args[0] for call in client.call_tool.await_args_list] == ["execute_reply","plan_reply","execute_reply"]
        assert (cli / "interrupts").read_text().splitlines() == ["1","3"]
        requests = [json.loads(line) for line in (cli / "requests").read_text().splitlines()]
        assert len(requests) == 3 and all(req["effort"] == "high" for req in requests)
        first, _, last = [req["input"][0]["text"] for req in requests]
        assert "蓝色杯子" in first and "小雨" in first and "蓝色杯子" not in last
        assert "web_search" in first and "listen_voice" in first
        assert not any(token in first + last for token in ("[DONE", "read_file", ".gemini", "search_web"))
        assert ChannelWorker(session_id=sid, config=cfg).session_epoch != worker.session_epoch
        await worker.handle_wait_result(client, {"status":"idle","clear_context_triggered":True}, [])
        assert not worker._agy.is_running
        cfg.enable_hook_turn_termination = False
        (cli / "manual-interrupt").unlink()
        await worker.handle_wait_result(client, {"status":"events","batch_id":"fresh"}, [])
        assert worker._agy.conversation_id != cid
        assert "[DONE:fresh]" in json.loads((cli / "requests").read_text().splitlines()[-1])["input"][0]["text"]
        assert (cli / "interrupts").read_text().splitlines() == ["1","3"]
    finally:
        await worker.stop()


async def test_codex_media(tmp_path: Path, cli: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.plugin_runtime.native import AgentFeatures
    monkeypatch.setattr(cp, "agent_features", lambda: (
        AgentFeatures(tools=("sample_preview",), preview_tools=("sample_preview",), preview_dirs=("sample_media",)),
    ))
    from PIL import Image
    from maibot_mcp.media.tts import session_voice_cache_slug
    (cli / "logged-in").touch()
    sid = "qq:private:5"
    local = tmp_path / "docs"
    local.mkdir()
    audio = tmp_path / "voice_cache" / session_voice_cache_slug(sid) / "in_1.wav"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"RIFFtest")
    client = AsyncMock()
    session = cp.CodexSession(sid,"model-1",data_dir=tmp_path,local_dirs=(local,))
    result = cp.AgyTurnResult(status="SUCCESS",accepted_batch_ids=["b"])

    async def invoke(name: str, **args: str | int) -> dict:
        return await session._tool(client, {"threadId":session.conversation_id,"tool":"call_mcp_tool","arguments":{
            "ServerName":"maibot-mcp","ToolName":name,"Arguments":json.dumps(args)}},result,0)
    try:
        await session.start()
        pdf = local / "book.pdf"
        pic = Image.new("RGB",(40,30),"red")
        pic.save(pdf,save_all=True,append_images=[Image.new("RGB",(30,40),"blue")])
        client.call_tool.return_value = {"ok":True,"read_file_path":str(pdf),"note":"use read_file"}, []
        page = await invoke("read_local_file",page=2)
        assert len(page["contentItems"]) == 2 and "page" not in client.call_tool.call_args.args[1]
        assert json.loads(page["contentItems"][0]["text"])["pages"] == 2
        assert "read_file" not in str(page) and str(local) not in str(page)
        assert len((await invoke("read_local_file", page=3))["contentItems"]) == 1
        gif = local / "pic.gif"
        pic.save(gif)
        client.call_tool.return_value = {"ok":True,"read_file_path":str(gif)}, []
        assert (await invoke("read_local_file"))["contentItems"][1]["imageUrl"].startswith("data:image/png;")
        client.call_tool.return_value = {"ok":True,"read_file_path":str(audio)}, []
        assert len((await invoke("read_local_file"))["contentItems"]) == 1
        assert not (await invoke("listen_voice", voice_id="voice-1"))["success"]
        session.bind_voice_refs({"sessions":[{"session_id":sid,"events":[{"audio_refs":[{"audio_path":str(audio)}]}]}]})
        assert (await invoke("listen_voice", voice_id="voice-1"))["contentItems"][1]["type"] == "inputAudio"
        assert len((await invoke("listen_voice", voice_id="voice-1"))["contentItems"]) == 1
        assert not (await invoke("listen_voice", audio_path=str(pdf)))["success"]
        client.call_tool.return_value = {"ok":True, "text":"use read_file", "data":{"preview_note":"try .gemini"},
                                         "read_file_path":str(gif)}, [(b"inline","image/png")]
        plugin = await invoke("sample_preview")
        assert "read_file" not in str(plugin) and ".gemini" not in str(plugin)
        assert len(plugin["contentItems"]) == 2
        session.bind_voice_refs({"sessions":[]})
        assert not (await invoke("listen_voice", voice_id="voice-1"))["success"]
    finally:
        await session.close()

async def test_codex_effort_and_voice_turns(tmp_path: Path, cli: Path) -> None:
    from maibot_mcp.media.tts import session_voice_cache_slug
    (cli / "logged-in").touch()
    sid = "qq:private:7"
    audio = tmp_path / "voice_cache" / session_voice_cache_slug(sid) / "in.wav"
    audio.parent.mkdir(parents=True)
    audio.write_bytes(b"RIFFtest")
    session = cp.CodexSession(sid,"model-1",data_dir=tmp_path)
    client = AsyncMock()
    client.call_tool.return_value = {"ok":True}, []
    try:
        payload = {"sessions":[{"session_id":sid,"events":[{"audio_refs":[{"audio_path":str(audio)}]}]}]}
        for i, level in enumerate(("high", "", "low")):
            wire = session.bind_voice_refs(payload if not i else {})
            if i == 0:
                assert "voice-1" in str(wire) and "audio_path" not in str(wire)
                assert "audio_path" in str(payload)
            if i == 2:
                session.tools.discard("listen_voice")
                session.bind_voice_refs(payload)
            res = await session.send_turn("test", client=client, images=[], expected_batch_id=str(i),
                                          timeout_seconds=5,effort=level)
            assert res.status == "SUCCESS" and res.settled_batch
        req = [json.loads(line) for line in (cli / "requests").read_text().splitlines()]
        assert len({r["threadId"] for r in req}) == 1
        assert [r["effort"] for r in req] == ["high","low","low"]
        assert req[0]["input"][-1]["url"].startswith("data:audio/wav;")
        assert all(len(r["input"]) == 1 for r in req[1:])
    finally:
        await session.close()
