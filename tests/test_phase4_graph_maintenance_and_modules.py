"""End-to-end tests for Phase 4: A_Memorix Graph & Maintenance + Chat Files."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import List
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from PIL import Image

import asyncio
import json
import pytest
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.files import ChatFileManager
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.codecs import decode_message_event, decode_notice_event
from maibot_mcp.webui.app import create_webui_app


def _make_png(rgb: tuple[int, int, int]) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_phase4a_graph_and_maintenance_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "models": {
                "providers": [{"name": "mock", "base_url": "http://127.0.0.1:9999/v1", "api_key": "k"}],
                "embedding": {"provider": "mock", "model": "mock-emb", "dimension": 16},
            },
            "memory": {
                "enabled": True,
                "llm_executor": "agent",
                "embedding_dimension": 16,
                "person_profile_enabled": True,
                "episode_enabled": True,
                "sparse_only_when_no_embedding": True,
            },
        }
    )

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)

    async def _fake_emb(_task: str, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        for t in texts:
            vec = [0.0] * 16
            for ch in t:
                vec[ord(ch) % 16] += 1.0
            norm = sum(v * v for v in vec) ** 0.5 or 1.0
            out.append([v / norm for v in vec])
        return out

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_fake_emb))

    sl = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, cache_dir=tmp_path / "data" / "media_cache")
    mem = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
        bot_qq_getter=lambda: "10000",
    )
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=sl,
        image_pipeline=img_pipe,
        memory_service=mem,
        llm_client=llm,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=sl,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        memory_service=mem,
        llm_client=llm,
    )

    await mem.start()
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # 1. Graph Admin: create nodes & edge, query graph, search, node detail, weight, rename, delete
        r_n1 = client.post("/api/memory/graph/node", json={"name": "林小雨"})
        assert r_n1.status_code == 200 and r_n1.json()["success"] is True

        r_e = client.post(
            "/api/memory/graph/edge",
            json={"subject": "林小雨", "predicate": "喜欢", "object": "手冲咖啡", "confidence": 0.85},
        )
        assert r_e.status_code == 200 and r_e.json()["success"] is True
        rel_hash = r_e.json()["edge"]["hash"]
        assert rel_hash

        r_g = client.get("/api/memory/graph?limit=100")
        assert r_g.status_code == 200
        g_body = r_g.json()
        assert g_body["success"] is True
        node_names = {n["name"] for n in g_body["nodes"]}
        assert {"林小雨", "手冲咖啡"}.issubset(node_names)
        assert any(e["source"] == "林小雨" and e["target"] == "手冲咖啡" for e in g_body["edges"])

        r_s = client.get("/api/memory/graph/search?query=手冲")
        assert r_s.status_code == 200 and r_s.json()["count"] >= 1

        r_nd = client.get("/api/memory/graph/node-detail?node_id=林小雨")
        assert r_nd.status_code == 200
        nd_body = r_nd.json()
        assert nd_body["success"] is True
        assert nd_body["node"]["content"] == "林小雨"
        assert len(nd_body["relations"]) >= 1

        r_w = client.post("/api/memory/graph/edge/weight", json={"hash": rel_hash, "weight": 0.95})
        assert r_w.status_code == 200 and r_w.json()["success"] is True
        assert abs(r_w.json()["confidence"] - 0.95) < 1e-6

        # 2. V5 Relation Lifecycle + Recycle Bin + Restore + Maintenance
        r_pin = client.post(
            "/api/memory/v5/action",
            json={"action": "remember_forever", "target": rel_hash, "reason": "test_pin"},
        )
        assert r_pin.status_code == 200 and r_pin.json()["success"] is True

        r_st = client.get(f"/api/memory/v5/status?target={rel_hash}")
        assert r_st.status_code == 200 and r_st.json()["success"] is True
        assert any(item["hash"] == rel_hash and item["is_pinned"] for item in r_st.json()["items"])

        r_del_e = client.delete(f"/api/memory/graph/edge?hash={rel_hash}")
        assert r_del_e.status_code == 200 and r_del_e.json()["success"] is True

        r_bin = client.get("/api/memory/v5/recycle-bin")
        assert r_bin.status_code == 200
        assert any(item["hash"] == rel_hash for item in r_bin.json()["items"])

        r_res = client.post(
            "/api/memory/v5/action",
            json={"action": "restore", "target": rel_hash, "reason": "test_restore"},
        )
        assert r_res.status_code == 200 and r_res.json()["success"] is True

        r_maint = client.post("/api/memory/v5/maintain")
        assert r_maint.status_code == 200 and r_maint.json()["maintained"] is True

        r_ren = client.post(
            "/api/memory/graph/node/rename",
            json={"name": "林小雨", "new_name": "林小雨(架构师)", "reason": "test_rename"},
        )
        assert r_ren.status_code == 200 and r_ren.json()["success"] is True

        # 3. Profile Maintenance: manual override, aliases, evidence, delete override
        pid = "qq:1000000001"
        r_ov = client.post(
            f"/api/memory/profiles/{pid}/override",
            json={"profile_text": "手写画像：咖啡爱好者与后端架构师"},
        )
        assert r_ov.status_code == 200 and r_ov.json()["success"] is True
        assert "咖啡爱好者" in str(r_ov.json()["override"])

        r_al_set = client.put(
            f"/api/memory/profiles/{pid}/aliases",
            json={"aliases": ["小雨", "Rain"]},
        )
        assert r_al_set.status_code == 200 and r_al_set.json()["success"] is True

        r_al_get = client.get(f"/api/memory/profiles/{pid}/aliases")
        assert r_al_get.status_code == 200 and r_al_get.json()["success"] is True
        assert "小雨" in r_al_get.json().get("effective_aliases", [])
        assert "Rain" in r_al_get.json().get("manual_aliases", [])

        r_ev = client.get(f"/api/memory/profiles/{pid}/evidence")
        assert r_ev.status_code == 200
        assert r_ev.json()["has_manual_override"] is True
        assert "咖啡爱好者" in r_ev.json()["manual_override_text"]

        r_ov_del = client.delete(f"/api/memory/profiles/{pid}/override")
        assert r_ov_del.status_code == 200 and r_ov_del.json()["deleted"] is True

        # 4. Episodes & Feedback Corrections endpoints
        assert client.get("/api/memory/episodes/status").status_code == 200
        assert client.get("/api/memory/episodes").status_code == 200
        r_corr = client.get("/api/memory/corrections")
        assert r_corr.status_code == 200 and r_corr.json()["success"] is True
    finally:
        await mem.stop()
        await img_pipe.close()
        db.close()


@pytest.mark.asyncio
async def test_phase4b_chat_files_codec_mcp_and_webui(tmp_path: Path) -> None:
    # 1. OneBot group_upload & message file segment decoding
    up_ev = decode_notice_event(
        {
            "post_type": "notice",
            "notice_type": "group_upload",
            "group_id": 123456,
            "user_id": 778899,
            "file": {"id": "/abc.txt", "name": "design.md", "size": 256, "busid": 102},
            "time": 1700000100,
        },
        bot_qq="10000",
    )
    assert up_ev is not None
    assert up_ev.event_kind == "file"
    assert len(up_ev.files) == 1
    assert up_ev.files[0].file_name == "design.md"
    assert up_ev.files[0].busid == 102

    msg_ev = decode_message_event(
        {
            "post_type": "message",
            "message_type": "private",
            "user_id": 778899,
            "message_id": 9001,
            "sender": {"nickname": "测试同学"},
            "message": [
                {"type": "text", "data": {"text": "帮我看下这个文件"}},
                {"type": "file", "data": {"file": "spec.txt", "file_id": "f_99", "file_size": 120}},
            ],
            "time": 1700000120,
        },
        bot_qq="10000",
    )
    assert msg_ev is not None
    assert len(msg_ev.files) == 1 and msg_ev.files[0].file_name == "spec.txt"

    # 2. Full runtime wiring with ChatFileManager
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "files": {"enabled": True, "max_file_mib": 10, "max_text_mib": 2},
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    with db.session() as s:
        s.add(
            ChatSessionRecord(
                session_id="qq:group:123456",
                platform="qq",
                chat_type="group",
                target_id="123456",
                display_name="技术文档交流群",
                last_active_at=time.time(),
            )
        )
    fm = FocusManager(cm, db)
    sl = OneBotClient(cm, on_event=fm.ingest_event)
    sl.upload_chat_file = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]
    img_pipe = ImagePipeline(cm, cache_dir=tmp_path / "data" / "media_cache")
    files_mgr = ChatFileManager(config_manager=cm, db=db, onebot=sl)
    fm.register_post_ingest_hook(files_mgr.on_inbound_event)

    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="Agent", focus_group_id="default", allow_files=True, allow_send=True)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=sl,
        image_pipeline=img_pipe,
        chat_files=files_mgr,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=sl,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        chat_files=files_mgr,
    )

    try:
        # Local filesystem path in inbound file url MUST be rejected (not copied!)
        src_file = tmp_path / "incoming.md"
        src_file.write_text("# 项目计划\n第一阶段已完成。", encoding="utf-8")
        assert await files_mgr._download_bounded(str(src_file), max_bytes=1024 * 1024) is None

        # Serve over local HTTP origin listed in trusted_download_origins
        from aiohttp import web

        async def _serve_md(_req: object) -> web.Response:
            return web.Response(body=src_file.read_bytes(), content_type="text/markdown")

        file_app = web.Application()
        file_app.router.add_get("/incoming.md", _serve_md)
        runner = web.AppRunner(file_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
            await cm.update({"files": {"enabled": True, "trusted_download_origins": [f"http://127.0.0.1:{port}"]}})
            up_ev.files[0].url = f"http://127.0.0.1:{port}/incoming.md"
            await fm.ingest_event(up_ev)
        finally:
            await runner.cleanup()

        # Tool definitions include file tools
        tool_names = {t.name for t in proto.tool_definitions(grant)}
        assert {"list_chat_files", "read_chat_file", "send_chat_file"}.issubset(tool_names)

        # MCP list & read
        res_list = await proto.call_tool(
            grant=grant, name="list_chat_files", arguments={"session_id": "qq:group:123456"}, cancel_event=asyncio.Event()
        )
        listed = json.loads(res_list[0].text)  # type: ignore[union-attr]
        assert listed["ok"] is True and listed["count"] == 1
        fid = listed["files"][0]["file_id"]
        assert listed["files"][0]["display_name"] == "技术文档交流群"

        res_read = await proto.call_tool(
            grant=grant, name="read_chat_file", arguments={"file_id": fid}, cancel_event=asyncio.Event()
        )
        read_body = json.loads(res_read[0].text)  # type: ignore[union-attr]
        assert read_body["ok"] is True and read_body["is_text"] is True
        assert "项目计划" in read_body["content"]

        # MCP send_chat_file
        res_send = await proto.call_tool(
            grant=grant,
            name="send_chat_file",
            arguments={
                "session_id": "qq:group:123456",
                "file_name": "reply_notes.txt",
                "text_content": "收到文档，已审阅。",
            },
            cancel_event=asyncio.Event(),
        )
        send_body = json.loads(res_send[0].text)  # type: ignore[union-attr]
        assert send_body["ok"] is True
        assert sl.upload_chat_file.await_count == 1

        # WebUI download & delete
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})
        r_dl = client.get(f"/api/files/{fid}/download")
        assert r_dl.status_code == 200 and "项目计划" in r_dl.text
        r_del = client.delete(f"/api/files/{fid}")
        assert r_del.status_code == 200
    finally:
        await files_mgr.close()
        await img_pipe.close()
        await fm.stop_all()
        db.close()
