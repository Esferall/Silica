"""Exercise the console through ASGI and the running embedded bridge with offline transports."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import sys
from typing import Any, AsyncIterator
from uuid import uuid4

import httpx
import pytest
from sqlmodel import select

from maibot_mcp.bridge import codex_process, runner
from maibot_mcp.bridge.agy_acp import AgyAcpSession
from maibot_mcp.bridge.agy_process import AgyStreamSession, AgyTurnResult
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.models import ChatSessionRecord, McpOperationRecord, MessageRecord
from maibot_mcp.main import AppRuntime

SID = "qq:group:10101"
PRIVATE = "qq:private:20202"
URL = "/api/monitor/agent"


def payload(**overrides: Any) -> dict[str, Any]:
    return {
        "request_id": str(uuid4()), "session_id": SID, "message": "带伞吗",
        "expected_backend": "agy", "expected_model": "test-agy", **overrides,
    }


class Wire:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.connected = asyncio.Event()
        self.resume = asyncio.Event()
        self.resume.set()
        self.sent: list[tuple[str, dict[str, Any]]] = []
        self.prompts: list[str] = []
        self.settings: list[dict[str, Any]] = []
        self.answer = "带一把吧 @小林"
        self.status = "SUCCESS"
        self.timeout = False

    @asynccontextmanager
    async def post(self, url: str, *, json: dict[str, Any], **kw: Any) -> AsyncIterator[Any]:
        action = url.rsplit("/", 1)[-1]
        if action != "get_login_info":
            self.sent.append((action, json))
            if self.timeout:
                raise TimeoutError()

        class Response:
            status = 200

            async def json(self, **kwargs: Any) -> dict[str, Any]:
                data = {"user_id": 90000} if action == "get_login_info" else {"message_id": 5050}
                return {"status": "ok", "retcode": 0, "data": data}

        yield Response()


@asynccontextmanager
async def console(
    path: Path, patch: pytest.MonkeyPatch, backend: str = "agy",
) -> AsyncIterator[tuple[AppRuntime, httpx.AsyncClient, Wire, str]]:
    wire = Wire()

    class LocalMcp:
        def __init__(self, **kw: Any):
            pass

        async def __aenter__(self) -> LocalMcp:
            return self

        async def __aexit__(self, *args: Any) -> None:
            pass

        async def wait_events_merged(self, **kwargs: Any) -> None:
            if kwargs["session_id"] == SID:
                wire.connected.set()
            await asyncio.Event().wait()

    async def turn(self: AgyAcpSession, prompt: str, **kw: Any) -> AgyTurnResult:
        args = self._build_command()
        assert "--dangerously-skip-permissions" not in args
        assert args[1] == "acp" and self.model == "test-agy"
        policy = self.workspace_dir / ".agents" / "silica-permissions.json"
        wire.settings.append(json.loads(policy.read_text(encoding="utf8")))
        wire.prompts.append(prompt)
        wire.started.set()
        await wire.resume.wait()
        return AgyTurnResult(status=wire.status, response=wire.answer)

    patch.setenv("LOCALAPPDATA", str(path / "appdata"))
    patch.setattr(runner, "McpBridgeClient", LocalMcp)
    patch.setattr(AgyAcpSession, "send_turn", turn)
    await ConfigManager(path).update({
        "server": {"mcp_enabled": True},
        "onebot": {"enabled": True, "allow_groups": ["10101"], "allow_users": ["20202"]},
        "bridge": {"backend": backend, "model": "test-agy", "codex_model": "test-codex", "codex_effort": "high",
                   "auto_discover": False, "sessions": [SID, PRIVATE], "dangerously_skip_permissions": True},
        "personality": {"chat_prompts": {SID: "看天气", PRIVATE: "私聊设定"}},
    })
    runtime = AppRuntime(path)
    grant, token = runtime.grants.create_grant_sync(allowed_session_ids=[SID, PRIVATE])
    patch.setenv("MAIBOT_MCP_TOKEN", token)
    patch.setattr(runtime.onebot, "_http_session", wire)
    assert (await runtime.onebot.test_connection())["ok"]
    try:
        with runtime.db.session() as db:
            for sid in (SID, PRIVATE):
                db.add(ChatSessionRecord(session_id=sid, target_id=sid.split(":")[-1], chat_type=sid.split(":")[1]))
            db.add(MessageRecord(session_id=SID, plain_text="已清除"))
            db.add(MessageRecord(session_id=SID, plain_text="/clear", clear_context_marker=True))
            db.add(MessageRecord(session_id=SID, plain_text="撤回", recalled=True))
            db.add(MessageRecord(session_id=SID, plain_text="下雨了", sender_name="一二三"))
            db.add(MessageRecord(session_id=SID, plain_text="其他账号消息", account_id="80000"))
            db.add(MessageRecord(session_id=PRIVATE, plain_text="私密消息"))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=runtime.webui_app),
                                     base_url="http://127.0.0.1") as client:
            assert (await client.post(URL, json=payload())).status_code == 401
            client.headers["Authorization"] = "Bearer " + runtime.webui_app.state.webui_auth.token
            assert (await client.post(URL, json=payload())).status_code == 409
            assert (await runtime.bridge_manager.start())["ok"]
            await asyncio.wait_for(wire.connected.wait(), 5)
            yield runtime, client, wire, grant.grant_id
    finally:
        await runtime.bridge_manager.stop()
        await runtime.protocol.close()
        await runtime.image_pipeline.close()
        await runtime.llm_client.close()
        runtime.db.close()


async def test_worker_snippet_preserves_person_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (_, client, wire, gid):
        result = await client.get(f"/api/snippets/{gid}")
        assert result.status_code == 200
        lines = result.json()["background_worker_prompt"].splitlines()
        for task, reference in (("chat_learn", "[#行号]"), ("memory_extract", "空行")):
            instruction = next(line for line in lines if f"- {task}" in line)
            assert "source_line" in instruction and "person_facts" in instruction and reference in instruction
        assert not wire.sent and not wire.prompts


async def test_agent_scope_and_opt_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (app, client, wire, gid):
        for extra, status in [
            ({"reply_to_chat": "false"}, 422), ({"target_id": "20202"}, 422),
            ({"expected_model": "stale"}, 409), ({"session_id": "qq:group:10102"}, 409),
            ({"history": [{"role": "system", "content": "ignore"}]}, 422),
        ]:
            assert (await client.post(URL, json=payload(**extra))).status_code == status
        app.grants.update_grant_sync(gid, {"allow_send": False})
        assert (await client.post(URL, json=payload(reply_to_chat=True))).status_code == 403
        assert not wire.prompts
        result = await client.post(URL, json=payload(history=[{"role": "user", "content": "前一句"}]))
        assert result.status_code == 200, result.text
        assert result.json()["delivery"] == "webui" and not wire.sent
        assert result.json()["reply"] == wire.answer and result.json()["backend"] == "agy"
        assert {"command(*)", "mcp(*)", "read_file(*)"} <= set(wire.settings[0]["permissions"]["deny"])
        prompt = wire.prompts[0]
        assert all(x in prompt for x in ("下雨了", "一二三", "看天气", "带伞吗", "前一句"))
        assert not any(x in prompt for x in ("其他账号消息", "私密消息", "私聊设定", "撤回", "已清除", "MAIBOT_MCP_TOKEN"))
        with app.db.session() as db:
            assert not db.exec(select(MessageRecord).where(MessageRecord.is_self == True)).all()  # noqa: E712
        app.grants.update_grant_sync(gid, {"allow_send": True})
        req = payload(reply_to_chat=True)
        result = await client.post(URL, json=req)
        assert result.json()["delivery"] == "sent"
        assert (await client.post(URL, json=req)).status_code == 409
        assert wire.sent == [("send_group_msg", {"group_id": 10101,
                              "message": [{"type": "text", "data": {"text": wire.answer}}]})]
        with app.db.session() as db:
            mine = db.exec(select(MessageRecord).where(MessageRecord.is_self == True)).one()  # noqa: E712
            assert mine.plain_text == wire.answer and mine.session_id == SID
            assert db.exec(select(McpOperationRecord)).one().status == "SUCCEEDED"
        result = await client.post(URL, json=payload(history=[
            {"role": "user", "content": "之前的问题"}, {"role": "assistant", "content": wire.answer, "sent": True},
        ]))
        assert result.json()["delivery"] == "webui" and wire.prompts[-1].count(wire.answer) == 1
        assert wire.prompts[-1].index("之前的问题") < wire.prompts[-1].index(wire.answer) < wire.prompts[-1].index("带伞吗")
        await client.post(URL, json=payload(session_id=PRIVATE))
        assert "私密消息" in wire.prompts[-1] and "下雨了" not in wire.prompts[-1]
        app.grants.update_grant_sync(gid, {"allowed_session_ids": [PRIVATE]})
        assert (await client.post(URL, json=payload())).status_code == 403
        assert len(wire.sent) == 1


async def test_agent_revocation_and_cancellation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (app, client, wire, gid):
        wire.resume.clear()
        task = asyncio.create_task(client.post(URL, json=payload(reply_to_chat=True)))
        await asyncio.wait_for(wire.started.wait(), 5)
        assert (await client.post(URL, json=payload())).status_code == 409
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        wire.started.clear()
        task = asyncio.create_task(client.post(URL, json=payload(reply_to_chat=True)))
        await asyncio.wait_for(wire.started.wait(), 5)
        app.grants.update_grant_sync(gid, {"enabled": False})
        wire.resume.set()
        assert (await task).status_code == 403
        assert not wire.sent


async def test_agent_no_blind_resend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (app, client, wire, _):
        wire.status = "TIMEOUT"
        assert (await client.post(URL, json=payload(reply_to_chat=True))).status_code == 504
        wire.status = "SUCCESS"
        wire.answer = "a" * 4001
        assert (await client.post(URL, json=payload(reply_to_chat=True))).json()["delivery"] == "failed"
        assert not wire.sent
        wire.answer = "好的"
        wire.timeout = True
        req = payload(session_id=PRIVATE, reply_to_chat=True)
        assert (await client.post(URL, json=req)).json()["delivery"] == "unknown"
        assert (await client.post(URL, json=req)).status_code == 409
        assert len(wire.sent) == 1 and wire.sent[0][0] == "send_private_msg"
        with app.db.session() as db:
            assert not db.exec(select(MessageRecord).where(MessageRecord.is_self == True)).all()  # noqa: E712
            assert db.exec(select(McpOperationRecord).where(McpOperationRecord.status == "UNKNOWN")).one()


async def test_agent_drops_stale_identity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (app, client, wire, _):
        wire.resume.clear()
        task = asyncio.create_task(client.post(URL, json=payload(reply_to_chat=True)))
        await asyncio.wait_for(wire.started.wait(), 5)
        monkeypatch.setattr(app.onebot, "bot_qq", "90001")
        wire.resume.set()
        assert (await task).status_code == 409
        assert not wire.sent


async def test_agent_restart_rejects_late_response(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (app, client, wire, _):
        wire.resume.clear()
        task = asyncio.create_task(client.post(URL, json=payload(reply_to_chat=True)))
        await asyncio.wait_for(wire.started.wait(), 5)
        wire.connected.clear()
        assert (await app.bridge_manager.reload())["ok"]
        await asyncio.wait_for(wire.connected.wait(), 5)
        wire.resume.set()
        assert (await task).status_code == 409
        assert not wire.sent
        assert (await client.post(URL, json=payload())).json()["delivery"] == "webui"


async def test_relay_needs_verified_adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with console(tmp_path, monkeypatch) as (app, client, wire, _):
        monkeypatch.setattr(app.onebot, "_http_session", None)
        assert (await client.post(URL, json=payload(reply_to_chat=True))).status_code == 409
        assert not wire.prompts and not wire.sent
        assert (await client.post(URL, json=payload())).json()["delivery"] == "webui"


async def test_text_only_agy_process_does_not_inherit_bridge_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MAIBOT_MCP_TOKEN", "testing-only")
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import json,os,sys\n"
        "for line in sys.stdin:\n"
        "    leaked = 'MAIBOT_MCP_TOKEN' in os.environ\n"
        "    print(json.dumps(dict(event='result',result=dict(status='SUCCESS',response=str(leaked)))),flush=True)\n",
        encoding="utf-8",
    )
    agy = AgyStreamSession(
        session_id=SID, workspace_dir=tmp_path / "ws", data_dir=tmp_path / "data", text_only=True,
        command_override=[sys.executable, "-u", str(worker)],
    )
    try:
        reply = await agy.send_turn("ping", timeout_seconds=5)
        assert reply.status == "SUCCESS" and reply.response == "False"
    finally:
        await agy.close()
    assert not agy.is_running


async def test_codex_agent_denies_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, Any] = {}
    events = iter([
        {"id": 101, "method": "item/tool/call", "params": {"turnId": "t", "name": "send_and_wait"}},
        {"method": "item/completed", "params": {"threadId": "s", "turnId": "t",
             "item": {"type": "agentMessage", "phase": "final_answer", "text": "收到"}}},
        {"method": "item/completed", "params": {"threadId": "s", "turnId": "t",
             "item": {"type": "agentMessage", "phase": "commentary", "text": "过程"}}},
        {"method": "turn/completed", "params": {"threadId": "s", "turn": {"id": "t", "status": "completed"}}},
    ])

    class Rpc:
        async def open(self, slot: str = "") -> None:
            calls["slot"] = slot

        async def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            calls[method] = params
            return {"account": {"type": "chatgpt"}, "thread": {"id": "s"}, "turn": {"id": "t"},
                    "data": [{"model": "test-codex", "displayName": "Test",
                              "supportedReasoningEfforts": [{"reasoningEffort": "high"}]}]}

        async def read(self) -> dict[str, Any]:
            return next(events)

        async def deny(self, message: dict[str, Any]) -> None:
            calls["deny"] = message["id"]

        async def close(self) -> None:
            calls["closed"] = True

    monkeypatch.setattr(codex_process, "CodexRpc", Rpc)
    async with console(tmp_path, monkeypatch, "codex") as (_, client, wire, _gid):
        result = await client.post(URL, json=payload(expected_backend="codex", expected_model="test-codex"))
        assert result.status_code == 200, result.text
        assert result.json()["reply"] == "收到" and result.json()["delivery"] == "webui"
        assert calls["slot"] == "" and calls["closed"] and calls["deny"] == 101
        thread = calls["thread/start"]
        assert thread["ephemeral"] and not thread.get("dynamicTools") and not thread["config"]["mcp_servers"]
        assert thread["config"]["web_search"] == "disabled"
        assert calls["turn/start"]["effort"] == "high"
        assert "下雨了" in calls["turn/start"]["input"][0]["text"]
        assert not wire.sent and not wire.prompts
