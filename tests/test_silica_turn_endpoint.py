"""WebUI → embedded worker → loopback MCP → real delivery queue and SQLite."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlmodel import select

from maibot_mcp.bridge.codex_process import CodexSession
from maibot_mcp.bridge.manager import EmbeddedBridgeManager
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import McpOperationRecord, MessageRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.codecs import decode_message_event
from maibot_mcp.webui.app import create_webui_app


async def test_cancel_endpoint_drops_queued_tail_keeps_receipt_and_other_channel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, other = "qq:private:4101", "qq:private:4102"
    for env in ("LOCALAPPDATA", "HOME", "USERPROFILE"):
        monkeypatch.setenv(env, str(tmp_path))
    for env in ("ALL_PROXY", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "bridge": {
                "backend": "codex",
                "codex_model": "fixture",
                "sessions": [first, other],
                "auto_discover": False,
            },
            "reply_timing": {"private_debounce_mode": "off"},
            "post_process": {"typing_speed": 1.5, "splitter_enable": False, "async_bubble_pacer_enabled": True},
        }
    )
    db = DatabaseManager(cm.data_dir / "test.sqlite3")
    focus = FocusManager(cm, db)
    grants = GrantManager(db)
    _, token = grants.create_grant_sync(name="local")
    monkeypatch.setenv("MAIBOT_MCP_TOKEN", token)
    onebot = OneBotClient(cm, on_event=focus.ingest_event)
    images = ImagePipeline(cm, cm.data_dir / "media")
    service = McpProtocolService(config_manager=cm, db=db, focus_manager=focus, onebot=onebot, image_pipeline=images)
    server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=service)
    manager = EmbeddedBridgeManager(config_manager=cm, db=db, grants=grants, mcp_server=server)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=onebot,
        focus_manager=focus,
        grants=grants,
        mcp_server=server,
        bridge_manager=manager,
    )
    sent: list[tuple[str, str]] = []
    entered = asyncio.Event()
    queued = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()
    next_message = asyncio.Event()
    sessions_started = {first: 0, other: 0}

    async def transmit(**args: Any) -> dict[str, Any]:
        sent.append((args["target_id"], args["text"]))
        return {"message_id": str(9000 + len(sent)), "segments": []}

    monkeypatch.setattr(onebot, "send_message", transmit)

    async def local_agent(session: CodexSession) -> None:
        sid = session.session_id
        sessions_started[sid] += 1
        assert sessions_started[sid] <= (2 if sid == first else 1)
        initial = sid == first and sessions_started[sid] == 1
        rpc = Mock()
        session.rpc = rpc
        session.conversation_id = "agent"
        rpc.proc.returncode = None
        rpc.close = AsyncMock()
        rpc.seq = 0
        rpc.call = AsyncMock(return_value={"turn": {"id": "turn"}})
        rpc.write = AsyncMock()
        request_sent = False

        async def read() -> dict[str, Any]:
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                if sid == other:
                    entered.set()
                    await release.wait()
                bubbles = (
                    ["已发送", "这条还在排队取消后不应发出"]
                    if initial
                    else ["其他会话正常" if sid == other else "新消息正常"]
                )
                return {
                    "id": 1,
                    "method": "item/tool/call",
                    "params": {
                        "threadId": "agent",
                        "turnId": "turn",
                        "tool": "call_mcp_tool",
                        "arguments": {
                            "ServerName": "maibot-mcp",
                            "ToolName": "execute_reply",
                            "Arguments": {"bubbles": bubbles},
                        },
                    },
                }
            if initial:
                # Keep the provider turn active after the real MCP tool has
                # returned its first-send receipt. No sleep assumptions.
                queued.set()
                await asyncio.Event().wait()
            elif sid == other:
                completed.set()
            else:
                next_message.set()
            return {
                "method": "turn/completed",
                "params": {
                    "threadId": "agent",
                    "turn": {
                        "id": "turn",
                        "status": "completed",
                    },
                },
            }

        rpc.read = read

    monkeypatch.setattr(CodexSession, "start", local_agent)

    async def incoming(sid: str, mid: int) -> None:
        event = decode_message_event(
            {
                "self_id": 8801,
                "message_id": mid,
                "user_id": int(sid.split(":")[-1]),
                "post_type": "message",
                "message_type": "private",
                "message": [{"type": "text", "data": {"text": f"示例消息{mid}"}}],
            },
            bot_qq="8801",
        )
        assert event is not None
        await focus.ingest_event(event)

    try:
        await server.start(port_override=0)
        assert (await manager.start())["ok"]
        await incoming(other, 1)
        await asyncio.wait_for(entered.wait(), 8)
        await incoming(first, 2)
        await asyncio.wait_for(queued.wait(), 8)
        assert sent == [("4101", "已发送")]
        assert service._delivery_pacer.has_pending(first)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + app.state.webui_auth.token},
        ) as client:
            status = (await client.get("/api/bridge/status")).json()["bridge"]
            channels = {item["session_id"]: item for item in status["channels"]}
            active = channels[first]["active_turn"]
            bid = active["batch_id"]
            assert active["tools"] == ["execute_reply"] and channels[other]["active_turn"]["status"] == "running"
            request = {"session_id": first, "batch_id": bid, "attempt": active["attempt"]}
            response = await client.post("/api/bridge/cancel", json=request)
            assert response.status_code == 200 and response.json()["ok"]
            rt = focus.get_runtime("default")
            assert rt is not None
            async with asyncio.timeout(4):
                while service._delivery_pacer.has_pending(first) or not rt.is_batch_settled(bid):
                    await asyncio.sleep(0.01)
            batch = rt.get_batch(bid)
            assert batch and batch.interrupted and batch.control.stop.is_set()
            assert (await client.post("/api/bridge/cancel", json=request)).status_code == 409
            release.set()
            await asyncio.wait_for(completed.wait(), 5)
            await incoming(first, 3)
            await asyncio.wait_for(next_message.wait(), 5)
            assert sessions_started == {first: 2, other: 1}
            assert sent == [("4101", "已发送"), ("4102", "其他会话正常"), ("4101", "新消息正常")]
            with db.session(auto_commit=False) as records:
                outgoing = [row for row in records.exec(select(MessageRecord)).all() if row.is_self]
                assert sorted(row.plain_text for row in outgoing) == sorted(text for _, text in sent)
                saved = records.exec(
                    select(McpOperationRecord).where(McpOperationRecord.target_session_id == first)
                ).all()
                receipts = [json.loads(row.receipt_json) for row in saved]
                assert len(receipts) == 2
                original = next(item for item in receipts if item.get("queued_remaining") == 1)
                assert original["sent_count"] == 1 and original["messages"][0]["message_id"] == "9001"
    finally:
        release.set()
        await manager.stop()
        await server.stop()
        await service.close()
        await focus.stop_all()
        await images.close()
        db.close()
