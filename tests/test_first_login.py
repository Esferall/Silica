"""Fresh Windows profile: only an explicit login and start can set up a local grant."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from maibot_mcp.bridge import first_login
from maibot_mcp.bridge.manager import EmbeddedBridgeManager
from maibot_mcp.bridge.mcp_client import resolve_mcp_connection
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.mcp_gateway.auth import GrantManager


@pytest.mark.asyncio
async def test_new_profile_login_and_first_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    local = tmp_path / "local"
    local.mkdir()
    home = local / "maibot-mcp-agy" / "bot-profile"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.delenv("MAIBOT_MCP_TOKEN", raising=False)
    cm = ConfigManager(tmp_path / "instance")
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    grants = GrantManager(db)
    manager = EmbeddedBridgeManager(config_manager=cm, db=db, grants=grants)
    profile = home / ".gemini" / "config" / "mcp_config.json"
    calls = []

    async def cli(exe: str, *args: str, **kwargs: Any) -> Any:
        assert kwargs["cwd"] == home
        assert kwargs["env"]["HOME"] == kwargs["env"]["USERPROFILE"] == str(home)
        assert kwargs["env"]["AGY_UNIFIED_LOGIN"] == "false"
        calls.append(args)
        process = Mock(returncode=0)
        process.communicate = AsyncMock(return_value=(b"Signed in as user@example.invalid (Google OAuth).", b""))
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cli)
    monkeypatch.setattr("maibot_mcp.bridge.manager.AgyBridgeSupervisor.run_forever", AsyncMock())
    try:
        assert (await manager.agy_account())["state"] == "signed_out"
        assert not calls and not home.exists()
        assert (await manager.agy_account(login=True))["state"] == "signed_in"
        assert calls[0] == ("login",) and home.is_dir()
        assert not profile.exists() and not grants.list_grants_sync()
        assert not (await manager.start())["ok"]
        assert not grants.list_grants_sync()
        await cm.update(
            {
                "onebot": {
                    "enabled": True,
                    "allow_users": ["103", "104"],
                    "ban_user_ids": ["104"],
                    "allow_groups": ["205"],
                }
            }
        )
        assert (await manager.start())["ok"]
        await manager.stop()
        url, token = resolve_mcp_connection()
        assert url == "http://127.0.0.1:18781/mcp"
        current = grants.verify_token_sync(token)
        assert set(json.loads(current.allowed_session_ids)) == {"qq:private:103", "qq:group:205"}
        assert not current.allow_background_tasks and current.allow_send
        raw = profile.read_bytes()
        assert (await manager.start())["ok"]
        await manager.stop()
        assert len(grants.list_grants_sync()) == 1 and profile.read_bytes() == raw
        assert grants.delete_grant_sync(current.grant_id)
        assert not (await manager.start())["ok"]
        assert not grants.list_grants_sync() and profile.read_bytes() == raw
    finally:
        await manager.stop()
        db.close()


def test_existing_connection_wins_even_during_provision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("MAIBOT_MCP_TOKEN", raising=False)
    cm = ConfigManager(tmp_path / "instance")
    cfg = cm.config
    cfg.onebot.enabled = True
    cfg.onebot.allow_users = ["109"]
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    grants = GrantManager(db)
    try:
        home = first_login.create_profile(cm.data_dir)
        assert first_login.pending_profile(tmp_path / "other", grants) is None
        assert first_login.pending_profile(cm.data_dir, grants) == home
        with pytest.raises(ValueError, match="本机"):
            first_login.provision(home, cfg, "http://example.invalid/mcp", grants)
        assert not grants.list_grants_sync()
        target = home / ".gemini" / "config" / "mcp_config.json"
        target.parent.mkdir(parents=True)
        custom = b'{"mcpServers":{"another":{}}}'
        target.write_bytes(custom)
        with pytest.raises(FileExistsError):
            first_login.provision(home, cfg, "http://127.0.0.1:18781/mcp", grants)
        assert target.read_bytes() == custom and not grants.list_grants_sync()
        assert first_login.pending_profile(cm.data_dir, grants) is None
        target.unlink()
        assert first_login.pending_profile(cm.data_dir, grants) is None
    finally:
        db.close()
