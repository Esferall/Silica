"""API tests for standalone FastAPI WebUI."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

import asyncio
import httpx
import socket

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.main import AppRuntime
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.webui.app import create_webui_app


def test_webui_config_masking_grants_and_controls(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.onebot.http_token = "super_secret_token_999"
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
    )

    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # Static SPA loads
        r_home = client.get("/")
        assert r_home.status_code == 200
        assert "Silica" in r_home.text

        # Secret masked in GET /api/config
        r_cfg = client.get("/api/config")
        assert r_cfg.status_code == 200
        body = r_cfg.json()
        assert body["config"]["onebot"]["http_token_set"] is True
        assert "super_secret_token_999" not in body["config"]["onebot"]["http_token"]
        old_ver = body["prompt_version"]

        # Updating persona preserves masked secret and bumps prompt_version
        r_put = client.put(
            "/api/config",
            json={
                "onebot": {"http_token": body["config"]["onebot"]["http_token"]},
                "personality": {"nickname": "小麦测试"},
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["prompt_version"] != old_ver
        assert cm.config.onebot.http_token == "super_secret_token_999"

        # Create grant -> returns one-time plaintext token + Antigravity JSON snippet
        r_create = client.post("/api/grants", json={"name": "AG测试", "focus_group_id": "default"})
        assert r_create.status_code == 200
        created = r_create.json()
        token = created["token"]
        gid = created["grant"]["grant_id"]
        assert token.startswith("mbmcp_")
        assert token in created["snippets"]["antigravity_mcp_json"]

        # Verify grant list hides plaintext
        r_list = client.get("/api/grants")
        assert len(r_list.json()["grants"]) == 1
        assert token not in r_list.text

        # Toggle, rotate, delete
        assert client.patch(f"/api/grants/{gid}", json={"enabled": False}).json()["grant"]["enabled"] is False
        rotated = client.post(f"/api/grants/{gid}/rotate").json()
        assert rotated["token"] != token
        assert client.delete(f"/api/grants/{gid}").json()["ok"] is True

        # Focus pause/resume/reset & status & operations & logs
        assert client.post("/api/focus/default/pause").json()["group"]["paused"] is True
        assert client.post("/api/focus/default/resume").json()["group"]["paused"] is False
        assert client.post("/api/focus/default/reset").json()["ok"] is True
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/operations").status_code == 200
        assert client.get("/api/logs/recent").status_code == 200
    finally:
        db.close()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


async def test_app_runtime_start_and_graceful_stop(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.server.webui_port = _free_port()
    cfg.server.mcp_port = _free_port()
    cfg.onebot.enabled = False
    cm.save_sync(cfg)

    runtime = AppRuntime(tmp_path)
    await runtime.start()
    try:
        # Wait briefly for uvicorn WebUI listener readiness
        auth_headers = {"Authorization": f"Bearer {runtime.webui_app.state.webui_auth.token}"}
        async with httpx.AsyncClient(timeout=5.0, headers=auth_headers) as client:
            for _ in range(40):
                try:
                    resp = await client.get(f"http://127.0.0.1:{cfg.server.webui_port}/api/status")
                    if resp.status_code == 200:
                        data = resp.json()
                        assert data["mcp"]["running"] is True
                        assert data["mcp"]["port"] == cfg.server.mcp_port
                        break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                raise AssertionError("WebUI 未在预期时间内就绪")
    finally:
        await runtime.stop()
