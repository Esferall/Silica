"""Default online startup and explicit offline console isolation for fresh and migrated instances."""

from __future__ import annotations

from pathlib import Path
import socket
import sys

from fastapi.testclient import TestClient
import pytest

from maibot_mcp.core.config import AppConfig, ConfigManager


def test_disable_person_fact_retries_survives_reload(tmp_path: Path) -> None:
    from maibot_mcp.webui.console import create_offline_app

    app = create_offline_app(ConfigManager(tmp_path))
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {app.state.webui_auth.token}"
        before = client.get("/api/config").json()["config"]["memory"]
        assert before["person_fact_retry_enabled"] is True
        patch = {"memory": {"person_fact_retry_enabled": False}}
        assert client.put("/api/config", json={"patch": patch}).json()["ok"]
    after = ConfigManager(tmp_path).config.memory.model_dump(mode="json")
    assert after == dict(before, person_fact_retry_enabled=False)


def test_topic_graph_input_defaults_to_window_and_persists_filtered(tmp_path: Path) -> None:
    from maibot_mcp.webui.console import create_offline_app

    app = create_offline_app(ConfigManager(tmp_path))
    with TestClient(app) as client:
        client.headers["Authorization"] = f"Bearer {app.state.webui_auth.token}"
        before = client.get("/api/config").json()["config"]["memory"]
        assert before["topic_graph_input"] == "window"
        assert client.put("/api/config", json={"patch": {"memory": {"topic_graph_input": "filtered"}}}).json()["ok"]
    assert ConfigManager(tmp_path).config.memory.model_dump(mode="json") == dict(before, topic_graph_input="filtered")


def test_topic_options_survive_config_roundtrip(tmp_path: Path) -> None:
    from maibot_mcp.webui.console import create_offline_app

    cm = ConfigManager(tmp_path)
    assert cm.config.memory.topic_index_snapshot is False
    assert cm.config.memory.topic_build_scratch_dir == ""
    for turn in range(3):
        app = create_offline_app(ConfigManager(tmp_path))
        with TestClient(app) as client:
            client.headers["Authorization"] = f"Bearer {app.state.webui_auth.token}"
            memory = client.get("/api/config").json()["config"]["memory"]
            assert memory["topic_index_snapshot"] == (turn >= 1)
            assert memory["topic_build_scratch_dir"] == ("临时索引" if turn >= 2 else "")
            assert memory["pre_inject_limit"] == 5
            if turn < 2:
                patch = {"topic_index_snapshot": True} if turn == 0 else {"topic_build_scratch_dir": "临时索引"}
                saved = client.put("/api/config", json={"patch": {"memory": patch}})
                assert saved.status_code == 200 and saved.json()["ok"]


def test_legacy_adapter_config_preserves_scope_and_rejects_ambiguity(tmp_path: Path) -> None:
    directory = tmp_path / "config"
    directory.mkdir()
    path = directory / "config.toml"
    legacy = """[snowluma]
enabled = true
http_token = "not-a-real-token-test"
allow_groups = ["1001"]
ban_user_ids = ["5001"]
[personality]
nickname = "北窗"
"""
    path.write_text(legacy, encoding="utf-8")
    cm = ConfigManager(tmp_path)
    assert cm.config.onebot.enabled
    assert cm.config.onebot.allow_groups == ["1001"]
    assert cm.config.onebot.ban_user_ids == ["5001"]
    assert cm.config.personality.nickname == "北窗"
    assert path.read_text(encoding="utf-8") == legacy
    assert cm.to_public_dict()["onebot"]["http_token"] == "no***st"
    cm.save_sync(cm.config)
    assert "[onebot]" in path.read_text(encoding="utf-8")
    assert "[snowluma]" not in path.read_text(encoding="utf-8")
    assert ConfigManager(tmp_path).config.onebot == cm.config.onebot
    with pytest.raises(ValueError, match="onebot"):
        AppConfig.model_validate({"snowluma": {"enabled": True}, "onebot": {"enabled": False}})


def test_offline_restart_config_and_denials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.webui.console import create_offline_app

    cm = ConfigManager(tmp_path)
    assert not cm.config.onebot.enabled
    assert not cm.config.onebot.allow_users
    assert not cm.config.onebot.allow_all_users
    assert not cm.config.voice.tts.server_voices_config
    assert not cm.config.voice.tts.server_script_path
    old = cm.config
    old.server.host = "0.0.0.0"
    old.onebot.enabled = old.bridge.enabled = old.voice.tts.enabled = old.voice.tts.auto_start_server = True
    old.onebot.ws_token = "secret-test-value"
    old.personality.nickname = "山风"
    cm.save_sync(old)
    outgoing: list[object] = []
    original = socket.socket.connect

    def audit_connect(sock: socket.socket, address: tuple[str, int]) -> None:
        # On Windows, asyncio uses Python's loopback socket pair to wake the event loop.
        if sys._getframe(1).f_code.co_name == "_fallback_socketpair":
            return original(sock, address)
        outgoing.append(address)
        raise AssertionError("offline console requested an outbound connection")

    monkeypatch.setattr(socket.socket, "connect", audit_connect)
    for turn in range(2):
        app = create_offline_app(ConfigManager(tmp_path))
        with TestClient(app) as client:
            assert client.get("/api/config").status_code == 401
            client.headers["Authorization"] = f"Bearer {app.state.webui_auth.token}"
            assert client.get("/api/status", headers={"Host": "external.invalid"}).status_code == 403
            status = client.get("/api/status").json()
            assert status["offline"] is True and not status["onebot"]["connected"]
            assert not status["bridge"]["running"] and not status["mcp"]["running"]
            res = client.get("/api/config")
            assert res.status_code == 200 and "secret-test-value" not in res.text
            public = res.json()["config"]
            assert public["personality"]["nickname"] == "山风"
            assert public["onebot"]["enabled"]
            if turn == 0:
                public["onebot"]["allow_groups"] = ["4002"]
                saved = client.put("/api/config", json={"patch": {"onebot": public["onebot"]}})
                assert saved.status_code == 200
            else:
                assert public["onebot"]["allow_groups"] == ["4002"]
            for method, endpoint in [
                ("GET", "/api/onebot/directory"), ("GET", "/api/bridge/codex/quota"),
                ("POST", "/api/bridge/start"), ("POST", "/api/maintenance/cleanup-cache"),
                ("POST", "/api/monitor/agent"),
                ("POST", "/api/models/test"), ("POST", "/api/onebot/test"), ("GET", "/api/grants"),
            ]:
                assert client.request(method, endpoint).status_code == 409
        assert not (tmp_path / "data/app.sqlite3").exists()
        assert ConfigManager(tmp_path).config.onebot.ws_token == "secret-test-value"
    assert outgoing == []


def test_cli_online_by_default_and_offline_on_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp import cli, main

    online: list[Path] = []
    offline: list[tuple[Path, int | None]] = []

    class Runtime:
        def __init__(self, root: Path) -> None:
            self.root = root

        async def run_forever(self) -> None:
            online.append(self.root)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main, "AppRuntime", Runtime)
    monkeypatch.setattr(cli, "serve_offline", lambda cfg, *, port: offline.append((cfg.root_dir, port)))
    instance = tmp_path / "instance"
    for argv in (["silica"], ["silica", "--root", str(instance)], ["maibot-mcp", "--online"]):
        monkeypatch.setattr(sys, "argv", argv)
        cli.cli_main()
    assert online == [tmp_path, instance, tmp_path]
    assert not offline

    for opts in ([], ["--port", "18880"]):
        monkeypatch.setattr(sys, "argv", ["silica", "--root", str(instance), "--offline", *opts])
        cli.cli_main()
    assert offline == [(instance, None), (instance, 18880)]
    assert len(online) == 3
    assert not (instance / "data/app.sqlite3").exists()


@pytest.mark.parametrize("opts", [
    ["--online", "--offline"], ["--port", "18880"], ["--online", "--port", "18880"],
    ["--offline", "--port", "1023"], ["--offline", "--port", "65536"],
])
def test_invalid_modes_never_start_services(opts: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp import cli, main

    monkeypatch.setattr(main, "AppRuntime", lambda root: pytest.fail("unexpected online startup"))
    monkeypatch.setattr(cli, "serve_offline", lambda *a, **kw: pytest.fail("unexpected offline startup"))
    monkeypatch.setattr(sys, "argv", ["silica", "--root", str(tmp_path), *opts])
    with pytest.raises(SystemExit) as exc:
        cli.cli_main()
    assert exc.value.code == 2
