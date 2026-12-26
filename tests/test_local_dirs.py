"""Tests for host local directory whitelist: config, security, MCP tools, bridge sync, and WebUI API."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterator
from uuid import uuid4

from fastapi.testclient import TestClient

import asyncio
import json
import os
import pytest
import shutil
import subprocess
import sys
import time
import tomlkit

from maibot_mcp.bridge.agy_process import build_scoped_settings
from maibot_mcp.bridge.manager import EmbeddedBridgeManager
from maibot_mcp.bridge.prompts import build_headless_channel_bootstrap
from maibot_mcp.core.config import AppConfig, ConfigManager, LocalDirRule, LocalDirsConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.local_dir_security import check_forbidden_local_dir_path
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.media.local_dirs import LocalDirectoryService, collect_session_local_dir_grants
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent, make_session_id
from maibot_mcp.webui.app import create_webui_app

_REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def safe_host_dir() -> Iterator[Path]:
    """Create a real non-AppData temporary directory for whitelist testing and clean it up afterwards."""
    base = _REPO_ROOT / f".pytest_local_dirs_{uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=False)
    try:
        yield base.resolve()
    finally:
        shutil.rmtree(base, ignore_errors=True)


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"

    def status(self) -> Dict[str, Any]:
        return {"enabled": False, "ws_connected": False}


def _make_private_event(sid: str, target_id: str, msg_id: str, text: str) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        platform="qq",
        chat_type="private",
        target_id=target_id,
        session_id=sid,
        display_name=f"私聊用户{target_id}",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=target_id,
        sender_name=f"用户{target_id}",
        sender_card="",
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        images=[],
        timestamp=now,
        received_at=now,
    )


def test_config_validation_and_toml_roundtrip(tmp_path: Path, safe_host_dir: Path) -> None:
    notes_dir = safe_host_dir / "notes"
    notes_dir.mkdir()

    # Forbidden paths must fail validation
    bad_paths = [
        "relative/path",
        r"\\server\share\docs",
        "C:\\",
        "D:\\",
        r"C:\Windows",
        r"C:\Windows\System32",
        r"C:\Program Files",
        r"C:\Users",
        str(Path.home()),
        str(Path.home() / ".ssh"),
        str(Path.home() / ".gemini" / "antigravity"),
        str(Path(os.environ.get("LOCALAPPDATA", Path.home() / ".ssh")) / "Temp" / tmp_path.name),
    ]
    for bad in bad_paths:
        assert check_forbidden_local_dir_path(bad) is not None, f"expected forbidden: {bad}"
        with pytest.raises(ValueError):
            LocalDirRule(path=bad)

    # Group chats & wildcards must be rejected in allow_sessions
    for bad_sid in ("qq:group:12345", "qq:private:*", "*:private:12345", "invalid"):
        with pytest.raises(ValueError):
            LocalDirsConfig(enabled=True, allow_sessions=[bad_sid])

    # Duplicate normalized paths must be rejected
    with pytest.raises(ValueError):
        LocalDirsConfig(
            enabled=True,
            allow_sessions=["qq:private:1000000001"],
            directories=[
                LocalDirRule(name="a", path=str(notes_dir)),
                LocalDirRule(name="b", path=str(notes_dir) + os.sep),
            ],
        )

    # App root / config / data must be rejected by ConfigManager runtime path check
    app_root = safe_host_dir / "app_root"
    (app_root / "config").mkdir(parents=True)
    (app_root / "data").mkdir(parents=True)
    cm = ConfigManager(app_root)
    for self_path in (
        app_root, app_root / "config", app_root / "data", app_root / ".silica-local",
        app_root / ".silica-local/transfer/input", app_root / "logs",
    ):
        assert check_forbidden_local_dir_path(self_path, app_root_dir=app_root) is not None
        with pytest.raises(ValueError):
            cm._apply_patch_and_save_sync(
                {
                    "files": {
                        "local_dirs": {
                            "enabled": True,
                            "allow_sessions": ["qq:private:1000000001"],
                            "directories": [{"name": "self", "path": str(self_path)}],
                        }
                    }
                }
            )

    # Valid path persists and round-trips through TOML cleanly
    cm._apply_patch_and_save_sync(
        {
            "files": {
                "local_dirs": {
                    "enabled": True,
                    "allow_sessions": ["qq:private:1000000001"],
                    "directories": [
                        {"name": "我的笔记", "path": str(notes_dir), "enabled": True, "writable": False, "note": "日常笔记"}
                    ],
                }
            }
        }
    )
    reloaded = ConfigManager(app_root)
    ld = reloaded.config.files.local_dirs
    assert ld.enabled is True
    assert ld.allow_sessions == ["qq:private:1000000001"]
    assert len(ld.directories) == 1
    assert ld.directories[0].name == "我的笔记"
    assert ld.directories[0].path == str(notes_dir)
    assert ld.directories[0].writable is False
    assert ld.directories[0].id.startswith("dir_")


def test_local_dir_service_browse_search_read_write_and_sandboxing(
    tmp_path: Path,
    safe_host_dir: Path,
) -> None:
    ro_dir = safe_host_dir / "ro_docs"
    rw_dir = safe_host_dir / "rw_drop"
    outside_dir = safe_host_dir / "outside_secret"
    ro_dir.mkdir()
    rw_dir.mkdir()
    outside_dir.mkdir()

    # Populate read-only dir with normal text, GBK text, image, binary, sensitive files, and skipped dir
    (ro_dir / "sub").mkdir()
    note_path = "\\".join(("C:", "Users", "Alice", "Documents", "note.txt"))
    (ro_dir / "sub" / "hello.md").write_text(f"第一行内容\n包含路径 {note_path}\n" + ("甲" * 900), encoding="utf-8")
    (ro_dir / "gbk.txt").write_bytes("中文GBK编码测试".encode("gb18030"))
    (ro_dir / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    (ro_dir / "raw.bin").write_bytes(b"\x00\x01\x02\x03binary")
    (ro_dir / "secret_inside.txt").write_text("token = sk-abcdef1234567890ABCDEF", encoding="utf-8")
    (ro_dir / "live_secret.txt").write_text("my_configured_token_xyz987", encoding="utf-8")
    (ro_dir / ".env").write_text("SECRET=123", encoding="utf-8")
    (ro_dir / "webui_auth.json").write_text('{"token":"mbui_xxx"}', encoding="utf-8")
    (ro_dir / "private.key").write_text("KEY", encoding="utf-8")
    (ro_dir / "node_modules").mkdir()
    (ro_dir / "node_modules" / "pkg.md").write_text("ignored", encoding="utf-8")
    (outside_dir / "leak.txt").write_text("outside data", encoding="utf-8")

    # Create Windows junction inside ro_dir pointing outside (no admin required on Windows)
    junction_path = ro_dir / "escape_link"
    junction_created = False
    if sys.platform == "win32":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(junction_path), str(outside_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        junction_created = proc.returncode == 0
    else:
        junction_path.symlink_to(outside_dir)
        junction_created = True

    cm = ConfigManager(tmp_path)
    cm._apply_patch_and_save_sync(
        {
            "files": {
                "local_dirs": {
                    "enabled": True,
                    "allow_sessions": ["qq:private:1000000001"],
                    "max_write_mib": 0.1,
                    "directories": [
                        {"id": "docs", "name": "文档库", "path": str(ro_dir), "enabled": True, "writable": False},
                        {"id": "drop", "name": "草稿箱", "path": str(rw_dir), "enabled": True, "writable": True},
                    ],
                }
            }
        }
    )
    svc = LocalDirectoryService(config_manager=cm)
    ok_sid = "qq:private:1000000001"
    other_priv = "qq:private:999999"
    group_sid = "qq:group:2000000001"

    assert svc.is_session_allowed(ok_sid) is True
    assert svc.is_session_allowed(other_priv) is False
    assert svc.is_session_allowed(group_sid) is False

    # Unauthorized sessions rejected
    with pytest.raises(PermissionError):
        svc.list_dir_sync(other_priv)
    with pytest.raises(PermissionError):
        svc.list_dir_sync(group_sid)

    # Root listing
    roots_res = svc.list_dir_sync(ok_sid)
    assert roots_res["mode"] == "roots"
    assert [r["id"] for r in roots_res["roots"]] == ["docs", "drop"]

    # Directory listing filters out sensitive files & junctions
    list_res = svc.list_dir_sync(ok_sid, root_id="docs")
    names = [e["name"] for e in list_res["entries"]]
    assert "sub" in names
    assert "cover.png" in names
    assert ".env" not in names
    assert "webui_auth.json" not in names
    assert "private.key" not in names
    if junction_created:
        assert "escape_link" not in names
        with pytest.raises(PermissionError):
            svc.read_file_sync(ok_sid, root_id="docs", path="escape_link/leak.txt")

    png_entry = next(e for e in list_res["entries"] if e["name"] == "cover.png")
    assert png_entry["is_media"] is True
    assert png_entry["read_file_path"].endswith("/cover.png")

    # Search finds glob & substring while skipping node_modules and sensitive files
    s_png = svc.search_files_sync(ok_sid, query="*.png")
    assert len(s_png["matches"]) == 1
    assert s_png["matches"][0]["rel_path"] == "cover.png"
    s_md = svc.search_files_sync(ok_sid, query=".md")
    assert [m["rel_path"] for m in s_md["matches"]] == ["sub/hello.md"]
    s_env = svc.search_files_sync(ok_sid, query=".env")
    assert s_env["matches"] == []

    # Read paginated UTF-8 (normal local path text is allowed, pagination works)
    r1 = svc.read_file_sync(ok_sid, root_id="docs", path="sub/hello.md", offset=0, max_chars=250)
    assert r1["ok"] is True and r1["is_text"] is True and r1["has_more"] is True
    assert note_path in r1["content"]
    r2 = svc.read_file_sync(ok_sid, root_id="docs", path="sub/hello.md", offset=r1["next_offset"], max_chars=2000)
    assert r2["ok"] is True and r2["has_more"] is False

    # Read GBK text
    r_gbk = svc.read_file_sync(ok_sid, root_id="docs", path="gbk.txt")
    assert r_gbk["content"] == "中文GBK编码测试"

    # Read image returns metadata + read_file_path
    r_png = svc.read_file_sync(ok_sid, root_id="docs", path="cover.png")
    assert r_png["is_media"] is True and r_png["is_text"] is False
    assert r_png["read_file_path"].endswith("/cover.png")

    # Read binary returns metadata summary
    r_bin = svc.read_file_sync(ok_sid, root_id="docs", path="raw.bin")
    assert r_bin["is_text"] is False and r_bin["is_media"] is False

    # Secret DLP blocks API key pattern & live configured secret
    with pytest.raises(PermissionError, match="敏感凭据保护"):
        svc.read_file_sync(ok_sid, root_id="docs", path="secret_inside.txt")
    with pytest.raises(PermissionError, match="敏感凭据保护"):
        svc.read_file_sync(ok_sid, root_id="docs", path="live_secret.txt", dlp_secrets=["my_configured_token_xyz987"])

    # Traversal and sensitive file reads rejected
    with pytest.raises(PermissionError):
        svc.read_file_sync(ok_sid, root_id="docs", path="../outside_secret/leak.txt")
    with pytest.raises(PermissionError):
        svc.read_file_sync(ok_sid, root_id="docs", path=".env")

    # Write rejected on read-only dir
    with pytest.raises(PermissionError, match="只读"):
        svc.write_file_sync(ok_sid, root_id="docs", path="test.txt", content="nope")

    # Write allowed on writable dir: overwrite, create_only, append, create_dirs, and size cap
    w1 = svc.write_file_sync(ok_sid, root_id="drop", path="nested/note.md", content="hello", create_dirs=True)
    assert w1["ok"] is True and w1["written_bytes"] == 5
    with pytest.raises(FileExistsError):
        svc.write_file_sync(ok_sid, root_id="drop", path="nested/note.md", content="dup", mode="create_only")
    w2 = svc.write_file_sync(ok_sid, root_id="drop", path="nested/note.md", content="\nworld", mode="append")
    assert w2["total_bytes"] == 11
    assert (rw_dir / "nested" / "note.md").read_text(encoding="utf-8") == "hello\nworld"

    # Sensitive filename write rejected even in writable dir
    with pytest.raises(PermissionError):
        svc.write_file_sync(ok_sid, root_id="drop", path=".env", content="A=1")
    with pytest.raises(PermissionError):
        svc.write_file_sync(ok_sid, root_id="drop", path="id_rsa", content="key")

    # Size limit enforced (max_write_mib = 0.1 MiB ~ 104857 bytes)
    with pytest.raises(ValueError, match="写入上限"):
        svc.write_file_sync(ok_sid, root_id="drop", path="huge.txt", content="x" * 200_000)


@pytest.mark.asyncio
async def test_mcp_protocol_local_dir_tools_isolation(tmp_path: Path, safe_host_dir: Path) -> None:
    target_dir = safe_host_dir / "outputs"
    target_dir.mkdir()
    (target_dir / "readme.txt").write_text("测试输出文件", encoding="utf-8")

    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {
                "group_debounce_mode": "off",
                "private_debounce_mode": "off",
                "group_dynamic_gate_enabled": False,
            },
            "files": {
                "local_dirs": {
                    "enabled": True,
                    "allow_sessions": ["qq:private:1000000001"],
                    "directories": [
                        {"id": "outputs", "name": "outputs", "path": str(target_dir), "enabled": True, "writable": False}
                    ],
                }
            },
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    focus = FocusManager(cm, db)
    grants = GrantManager(db)
    group_grant, _ = grants.create_grant_sync(
        name="group-only",
        focus_group_id="default",
        allowed_chat_type="group",
    )
    other_priv_grant, _ = grants.create_grant_sync(
        name="other-private",
        focus_group_id="default",
        allowed_chat_type="private",
        allowed_session_ids=["qq:private:111111"],
    )
    shared_grant, _ = grants.create_grant_sync(name="shared-all", focus_group_id="default")
    dedicated_priv_grant, _ = grants.create_grant_sync(
        name="dedicated-owner",
        focus_group_id="default",
        allowed_chat_type="private",
        allowed_session_ids=["qq:private:1000000001"],
    )

    local_dirs = LocalDirectoryService(config_manager=cm)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=focus,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=ImagePipeline(cm, tmp_path / "data" / "media_cache"),
        local_dirs=local_dirs,
    )

    # Tool visibility checks
    group_tool_names = {t.name for t in proto.tool_definitions(group_grant)}
    assert "list_local_files" not in group_tool_names
    assert "read_local_file" not in group_tool_names
    assert "write_local_file" not in group_tool_names

    other_tool_names = {t.name for t in proto.tool_definitions(other_priv_grant)}
    assert "list_local_files" not in other_tool_names

    owner_tool_names = {t.name for t in proto.tool_definitions(dedicated_priv_grant)}
    assert {"list_local_files", "search_local_files", "read_local_file"} <= owner_tool_names
    assert "write_local_file" not in owner_tool_names  # read-only -> write tool hidden

    # Shared grant without valid batch_id blocked by cross-session private isolation
    denied_no_batch = json.loads(
        (
            await proto.call_tool(
                grant=shared_grant,
                name="list_local_files",
                arguments={"session_id": "qq:private:1000000001"},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert denied_no_batch["ok"] is False
    assert denied_no_batch["error_type"] == "cross_session_denied"

    # Dedicated owner grant works directly
    listed = json.loads(
        (
            await proto.call_tool(
                grant=dedicated_priv_grant,
                name="list_local_files",
                arguments={"session_id": "qq:private:1000000001", "root_id": "outputs"},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert listed["ok"] is True
    assert listed["entries"][0]["name"] == "readme.txt"

    # Shared grant WITH valid batch_id from wait_events works
    ok_sid = make_session_id("private", "1000000001", "qq")
    await focus.ingest_event(_make_private_event(ok_sid, "1000000001", "pm1", "帮我看下 outputs"))
    wait_out = json.loads(
        (
            await proto.call_tool(
                grant=shared_grant,
                name="wait_events",
                arguments={"session_id": ok_sid, "timeout_seconds": 2.0, "compact_wait_result": True},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    bid = wait_out["batch_id"]
    read_out = json.loads(
        (
            await proto.call_tool(
                grant=shared_grant,
                name="read_local_file",
                arguments={"session_id": ok_sid, "batch_id": bid, "root_id": "outputs", "path": "readme.txt"},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert read_out["ok"] is True
    assert read_out["content"] == "测试输出文件"

    # Enable writable -> write_local_file appears & succeeds
    await cm.update(
        {
            "files": {
                "local_dirs": {
                    "enabled": True,
                    "allow_sessions": ["qq:private:1000000001"],
                    "directories": [
                        {"id": "outputs", "name": "outputs", "path": str(target_dir), "enabled": True, "writable": True}
                    ],
                }
            }
        }
    )
    assert "write_local_file" in {t.name for t in proto.tool_definitions(dedicated_priv_grant)}
    write_out = json.loads(
        (
            await proto.call_tool(
                grant=dedicated_priv_grant,
                name="write_local_file",
                arguments={
                    "session_id": ok_sid,
                    "root_id": "outputs",
                    "path": "written.txt",
                    "content": "写入成功",
                },
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    assert write_out["ok"] is True
    assert (target_dir / "written.txt").read_text(encoding="utf-8") == "写入成功"


def test_bridge_scoped_settings_prompts_and_reload_signature(tmp_path: Path, safe_host_dir: Path) -> None:
    share_dir = safe_host_dir / "outputs"
    share_dir.mkdir()

    cfg = AppConfig()
    sig_before = EmbeddedBridgeManager._structural_signature(cfg)
    cfg.files.local_dirs = LocalDirsConfig(
        enabled=True,
        allow_sessions=["qq:private:1000000001"],
        directories=[LocalDirRule(id="outputs", name="outputs", path=str(share_dir), enabled=True, writable=False)],
    )
    sig_after = EmbeddedBridgeManager._structural_signature(cfg)
    assert sig_before != sig_after

    read_map, summary_map = collect_session_local_dir_grants(cfg.files.local_dirs, app_root_dir=tmp_path)
    assert "qq:private:1000000001" in read_map
    assert "qq:group:2000000001" not in read_map

    # agy scoped settings allow read_file on whitelisted dir while keeping write_file(*) denied
    settings = build_scoped_settings(
        tmp_path / "data",
        workspace_dir=tmp_path / "ws",
        root_dir=tmp_path,
        session_id="qq:private:1000000001",
        extra_read_dirs=[Path(p) for p in read_map["qq:private:1000000001"]],
    )
    allow_rules = settings["permissions"]["allow"]
    deny_rules = settings["permissions"]["deny"]
    assert f"read_file({share_dir.resolve().as_posix()})" in allow_rules
    assert "write_file(*)" in deny_rules
    assert any("webui_auth.json" in rule for rule in deny_rules)

    # Prompts inject local dir guide ONLY for authorized private chat
    group_prompt = build_headless_channel_bootstrap(
        session_id="qq:group:2000000001",
        chat_type="group",
        local_dirs_summary=summary_map["qq:private:1000000001"],
    )
    assert "list_local_files" not in group_prompt

    priv_ro_prompt = build_headless_channel_bootstrap(
        session_id="qq:private:1000000001",
        chat_type="private",
        local_dirs_summary=summary_map["qq:private:1000000001"],
    )
    assert "list_local_files" in priv_ro_prompt
    assert "write_local_file" not in priv_ro_prompt

    rw_summary = [{**summary_map["qq:private:1000000001"][0], "writable": True}]
    priv_rw_prompt = build_headless_channel_bootstrap(
        session_id="qq:private:1000000001",
        chat_type="private",
        local_dirs_summary=rw_summary,
    )
    assert "write_local_file" in priv_rw_prompt


def test_webui_local_dirs_routes_and_auth(tmp_path: Path, safe_host_dir: Path) -> None:
    sub = safe_host_dir / "gallery"
    sub.mkdir()
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    grants = GrantManager(db)
    local_dirs = LocalDirectoryService(config_manager=cm)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=ImagePipeline(cm, tmp_path / "data" / "media_cache"),
        local_dirs=local_dirs,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        local_dirs=local_dirs,
    )

    try:
        # Unauthenticated requests rejected (even sensitive host browse!)
        anon = TestClient(app)
        assert anon.get("/api/modules/local-dirs/status").status_code == 401
        assert anon.get("/api/modules/local-dirs/browse").status_code == 401
        assert anon.post("/api/modules/local-dirs/validate", json={"path": str(sub)}).status_code == 401

        client = TestClient(app, headers={"Authorization": f"Bearer {app.state.webui_auth.token}"})

        # Validate valid & forbidden paths
        r_ok = client.post("/api/modules/local-dirs/validate", json={"path": str(sub)})
        assert r_ok.status_code == 200
        assert r_ok.json()["ok"] is True
        assert r_ok.json()["suggested_name"] == "gallery"

        r_bad = client.post("/api/modules/local-dirs/validate", json={"path": r"C:\Windows"})
        assert r_bad.status_code == 200
        assert r_bad.json()["ok"] is False

        # Browse host roots & subfolder
        r_drives = client.get("/api/modules/local-dirs/browse")
        assert r_drives.status_code == 200
        assert len(r_drives.json()["entries"]) >= 1

        r_browse = client.get("/api/modules/local-dirs/browse", params={"path": str(safe_host_dir)})
        assert r_browse.status_code == 200
        names = [e["name"] for e in r_browse.json()["entries"]]
        assert "gallery" in names

        # Save via PUT /api/config and verify live status
        r_patch = client.put(
            "/api/config",
            json={
                "patch": {
                    "files": {
                        "local_dirs": {
                            "enabled": True,
                            "allow_sessions": ["qq:private:1000000001"],
                            "directories": [{"name": "图库", "path": str(sub), "enabled": True, "writable": False}],
                        }
                    }
                }
            },
        )
        assert r_patch.status_code == 200

        r_status = client.get("/api/modules/local-dirs/status")
        assert r_status.status_code == 200
        st = r_status.json()
        assert st["active"] is True
        assert st["enabled_dir_count"] == 1
        assert st["directories"][0]["is_dir"] is True
    finally:
        db.engine.dispose()


def test_real_config_toml_parses_local_dirs(tmp_path: Path, safe_host_dir: Path) -> None:
    cfg_path = tmp_path / "config" / "config.toml"
    allowed_path = str(safe_host_dir / "outputs")
    cfg_path.parent.mkdir()
    cfg_path.write_text(tomlkit.dumps({"files": {"local_dirs": {
        "enabled": True,
        "allow_sessions": ["qq:private:1000000001"],
        "directories": [{"name": "output", "path": allowed_path, "enabled": True, "writable": False}],
    }}}), encoding="utf-8")
    cfg = ConfigManager(tmp_path).config
    assert cfg == AppConfig.model_validate(tomlkit.loads(cfg_path.read_text(encoding="utf-8")).unwrap())
    ld = cfg.files.local_dirs
    assert ld.enabled is True
    assert "qq:private:1000000001" in ld.allow_sessions
    assert any(r.path == allowed_path and r.enabled and not r.writable for r in ld.directories)
