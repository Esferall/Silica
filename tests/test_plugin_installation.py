"""Exercise the actual application entry point in a checkout without bundled packages."""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import textwrap

import pytest


def test_host_accepts_empty_directory_and_drop_in_without_source_changes(tmp_path: Path) -> None:
    package = Path(__file__).resolve().parents[1] / "src" / "maibot_mcp"
    sandbox = tmp_path / "src"
    dest = sandbox / package.name
    shutil.copytree(package, dest, ignore=shutil.ignore_patterns("__pycache__", "plugins", "_release"))
    (tmp_path / "pyproject.toml").touch()
    shutil.copyfile(package.parents[1] / "examples/config.example.toml", tmp_path / "example.toml")
    sample = dest / "plugins" / "sample.py"
    program = """
        from pathlib import Path
        import sys, asyncio, tomllib
        from unittest.mock import patch
        sys.path.insert(0, str(Path('src').resolve()))
        from maibot_mcp import main
        from maibot_mcp.core.config import AppConfig
        import httpx
        async def run():
            stage = sys.argv[1]
            assert Path(main.__file__).is_relative_to(Path('src').resolve())
            with patch.object(main, 'setup_logging'):
                app = main.AppRuntime(Path.cwd())
            try:
                if stage == 'empty':
                    public = tomllib.loads(Path('example.toml').read_text('utf8'))
                    actual = tomllib.loads(app.config_manager.config_path.read_text('utf8'))
                    assert public == actual == AppConfig().model_dump(mode='json', exclude_none=True)
                manager = app.plugin_runtime
                await manager.start()
                from sqlalchemy import inspect
                from maibot_mcp.plugin_runtime.native import agent_features
                assert not agent_features()
                assert not manager.list_workspaces()
                assert not {n for n in inspect(app.db.engine).get_table_names() if n.startswith('sample_')}
                ids = {i['plugin_id'] for i in manager.list_plugins()}
                present = stage in ('install', 'restore')
                assert ids == ({'sample.new'} if present else set()), ids
                if stage == 'install':
                    await manager.set_plugin_enabled('sample.new',False)
                assert not manager.is_plugin_enabled('sample.new')
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.webui_app),base_url='http://127.0.0.1') as client:
                    client.headers['Authorization']='Bearer '+app.webui_app.state.webui_auth.token
                    assert (await client.get('/api/modules/uninstalled')).status_code == 404
                    assert (await client.get('/api/sample')).status_code == (200 if present else 404)
            finally:
                await app.plugin_runtime.stop()
                await app.image_pipeline.close()
                await app.llm_client.close()
                app.db.close()
        asyncio.run(run())
    """
    source = """
        from maibot_mcp.plugin_runtime.contracts import NativePlugin, NativePluginMeta
        class Sample(NativePlugin):
            meta = NativePluginMeta('sample.new', 'Sample', '1', 'Sample')
            def mount_routes(self, router):
                @router.get('/sample')
                def sample():
                    return {'ok': True}
        def create_plugin(host):
            assert not hasattr(host, 'webui_app') and not hasattr(host, 'plugin_runtime')
            return Sample(data_dir=host.data_dir_for('sample.new'))
    """
    for stage in ("empty", "install", "detach", "restore"):
        if stage in ("install", "restore"):
            sample.parent.mkdir(exist_ok=True)
            sample.write_text(textwrap.dedent(source), encoding="utf-8")
        if stage == "detach":
            sample.unlink()
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", textwrap.dedent(program), stage],
            cwd=tmp_path,
            capture_output=True,
            encoding="utf8",
            errors="replace",
            timeout=90,
            env={**os.environ, "PYTHONUTF8": "1"},
        )
        assert result.returncode == 0, (stage, result.stderr[-1800:])


async def test_uninstalled_settings_stay_private_and_survive_host_updates(tmp_path: Path) -> None:
    from maibot_mcp.core.config import AppConfig, ConfigManager

    manager = ConfigManager(tmp_path)
    original = manager.config.model_dump(mode="json")
    saved = {"api_key": "local-test-value", "enabled": True}
    original["modules"]["missing_addon"] = saved
    manager.save_sync(AppConfig.model_validate(original))
    manager = ConfigManager(tmp_path)
    assert "missing_addon" not in manager.to_public_dict()["modules"]
    assert saved["api_key"] in manager.collect_provider_keys()
    await manager.update({"modules": {"poke_enabled": False, "missing_addon": {"enabled": False}}})
    reloaded = ConfigManager(tmp_path)
    assert reloaded.config.modules.poke_enabled is False
    assert reloaded.config.modules.model_dump(mode="json")["missing_addon"] == saved
    assert "missing_addon" not in reloaded.to_public_dict()["modules"]


def test_plugin_declares_slow_tools_and_ambiguous_remote_outcomes(monkeypatch: pytest.MonkeyPatch) -> None:
    from maibot_mcp.bridge import turn_progress
    from maibot_mcp.mcp_gateway import server
    from maibot_mcp.plugin_runtime.native import AgentFeatures

    features = AgentFeatures(long_tools=("slow_job",), uncertain_timeout_tools=("slow_job",))
    for module in (turn_progress, server):
        monkeypatch.setattr(module, "agent_features", lambda: (features,))
    progress = turn_progress.TurnProgress("batch", 1, "codex", 300, 15, tool="slow_job")
    assert progress.idle_limit is None
    payload = server._timeout_payload(progress.tool)
    assert payload["error_type"] == "uncertain_outcome" and "请勿自动重试" in str(payload["error"])
    progress.tool = "ordinary"
    assert progress.idle_limit == 15
    assert "error_type" not in server._timeout_payload(progress.tool)
    for module in (turn_progress, server):
        monkeypatch.setattr(module, "agent_features", lambda: ())
    progress.tool = "slow_job"
    assert progress.idle_limit == 15
    assert "error_type" not in server._timeout_payload(progress.tool)
