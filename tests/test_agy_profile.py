"""Exercise the bridge's login selection without an actual Google account."""

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from maibot_mcp.bridge.agy_process import (
    AgyStreamSession,
    build_agy_subprocess_env,
    build_fallback_settings,
    build_scoped_settings,
    clean_agy_conversation,
)
from maibot_mcp.bridge.manager import EmbeddedBridgeManager
from maibot_mcp.bridge.mcp_client import resolve_mcp_connection
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from scripts import agy_bot


def _profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "desktop"))
    monkeypatch.setenv("HOME", str(tmp_path / "desktop"))
    for name in ("MAIBOT_MCP_TOKEN", "MAIBOT_MCP_URL"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / "maibot-mcp-agy"
    root.mkdir()
    return root / "bot-profile"


def test_bot_login_helper_never_opens_desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    home = _profile(tmp_path, monkeypatch)
    home.mkdir()
    run = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(agy_bot.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["agy_bot.py", "login"])
    with pytest.raises(SystemExit, match="2"):
        agy_bot.main()
    run.assert_not_called()
    (home.parent / "isolated-login.enabled").touch()
    assert agy_bot.main() == 0
    assert run.call_args.args[0][1:] == ["login"]
    assert run.call_args.kwargs["env"]["USERPROFILE"] == str(home)
    assert run.call_args.kwargs["env"]["AGY_UNIFIED_LOGIN"] == "false"
    assert run.call_args.kwargs["cwd"] == home


def test_profile_opt_in_and_missing_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _profile(tmp_path, monkeypatch)
    monkeypatch.setenv("AGY_UNIFIED_LOGIN", "true")
    original = os.environ.copy()
    assert build_agy_subprocess_env()["USERPROFILE"] == original["USERPROFILE"]
    assert build_agy_subprocess_env()["AGY_UNIFIED_LOGIN"] == "true"
    (home.parent / "isolated-login.enabled").touch()
    with pytest.raises(RuntimeError, match="独立"):
        build_agy_subprocess_env()
    home.mkdir()
    # Even if the new profile is logged out, never borrow the desktop credential or MCP grants.
    desktop = Path(original["USERPROFILE"])
    for directory, grant in ((desktop, "desktop"), (home, "bot")):
        config = directory / ".gemini" / "config" / "mcp_config.json"
        config.parent.mkdir(parents=True)
        entry = {"serverUrl": "http://127.0.0.1:18781/mcp", "headers": {"Authorization": f"Bearer {grant}"}}
        config.write_text(json.dumps({"mcpServers": {"maibot-mcp": entry}}), encoding="utf-8")
        if directory == desktop:
            with pytest.raises(ValueError, match="Token"):
                resolve_mcp_connection()
    assert resolve_mcp_connection()[1] == "bot"
    assert resolve_mcp_connection(mcp_token="manual")[1] == "manual"
    assert build_agy_subprocess_env()["HOME"] == str(home)
    assert build_agy_subprocess_env()["AGY_UNIFIED_LOGIN"] == "false"
    for settings in (build_scoped_settings(tmp_path / "data"), build_fallback_settings(tmp_path / "ws")):
        deny = str(settings["permissions"]["deny"])
        for directory in (home, desktop):
            assert (directory / ".gemini").resolve().as_posix() in deny
    assert os.environ.copy() == original


async def test_bot_login_shared_by_workers_models_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _profile(tmp_path, monkeypatch)
    home.mkdir()
    (home.parent / "isolated-login.enabled").touch()
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import json,os,sys\n"
        "for line in sys.stdin:\n"
        "    env = [os.environ['USERPROFILE'],os.environ['HOME'],os.environ.get('AGY_UNIFIED_LOGIN')]\n"
        "    print(json.dumps(dict(event='result',result=dict(status='SUCCESS',response=json.dumps(env)))),flush=True)\n",
        encoding="utf-8",
    )
    for i in range(2):
        session = AgyStreamSession(
            session_id="qq:private:1", workspace_dir=tmp_path / "ws", data_dir=tmp_path / "data",
            command_override=[sys.executable, "-u", str(worker)],
        )
        try:
            result = await session.send_turn("ping", expected_batch_id=f"batch_{i}", timeout_seconds=5)
            assert json.loads(result.response) == [str(home), str(home), "false"]
        finally:
            await session.close()
    seen: list[str] = []
    spawn = asyncio.create_subprocess_exec

    async def fake_cli(exe: str, action: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        seen.append(action)
        assert kwargs["env"]["USERPROFILE"] == kwargs["env"]["HOME"] == str(home)
        assert kwargs["env"]["AGY_UNIFIED_LOGIN"] == "false"
        return await spawn(sys.executable, "-c", "print('test-model\\tTest')", **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_cli)
    cm = ConfigManager(tmp_path / "app")
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    try:
        manager = EmbeddedBridgeManager(config_manager=cm, db=db)
        assert (await manager.list_agy_models())["models"] == [{"id": "test-model", "name": "Test"}]
        ok, message = await clean_agy_conversation("agy", "11111111-1111-1111-1111-111111111111")
        assert ok, message
        assert seen == ["models", "conversations"]
    finally:
        db.close()
