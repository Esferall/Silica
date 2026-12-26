"""First-party extension boundary, permission checks and receipt handling."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from maibot_mcp.bridge.agy_process import _inspect_tool_step
from maibot_mcp.bridge.codex_process import CodexSession
from maibot_mcp.bridge.prompts import format_turn_message
from maibot_mcp.bridge.turn_hook import (
    HOOK_SCRIPT_FILENAME, HOOK_STATE_FILENAME, evaluate_hook_event, install_turn_settle_hook, reset_turn_settle_state,
)
from maibot_mcp.plugin_runtime import extensions
from maibot_mcp.plugin_runtime.extensions import BridgeHints, local_factories


def test_loader_does_not_execute_instance_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / ".silica-local/native_plugins"
    sample = folder / "test_only_sample"
    sample.mkdir(parents=True)
    (tmp_path / "pyproject.toml").touch()
    (sample / "__init__.py").write_text("def create_plugin(app): return app")
    declarations = folder / "enabled.txt"
    declarations.write_text("test_only_sample")
    assert not local_factories(tmp_path)
    monkeypatch.setattr(extensions, "__file__", str(tmp_path / "src/maibot_mcp/plugin_runtime/extensions.py"))
    try:
        factory, = local_factories(tmp_path)
        assert factory is local_factories(tmp_path)[0]
        assert not local_factories(tmp_path / "other-instance")
        for invalid in ("../other", "test_only_sample\ntest_only_sample", "missing"):
            declarations.write_text(invalid)
            with pytest.raises(ValueError):
                local_factories(tmp_path)
    finally:
        sys.modules.pop("_silica_local_test_only_sample", None)


def test_optional_tools_channel_scope_and_real_hook(tmp_path: Path) -> None:
    name = "deliver_demo"
    with pytest.raises(ValueError):
        BridgeHints(settlement_tools=("wild|card",))
    hints = BridgeHints(tools=name, settlement_tools=(name,))
    for chat, options, offered in (
        ("private", BridgeHints(), False), ("private", hints, True), ("group", hints, False)
    ):
        session = f"qq:{chat}:1"
        bootstrap = format_turn_message(
            session_id=session, batch_payload={}, attached_image_files=[], is_first_turn=True,
            chat_type=chat, bridge_hints=options,
        )
        assert (name in bootstrap) is offered
        client = CodexSession(session, "example", data_dir=tmp_path, settlement_tools=options.settlement_tools)
        assert (name in client.tools) is offered

    for allowed, receipt, expected in [((), True, False), ((name,), False, False), ((name,), True, True)]:
        args = {"batch_id": "current"}
        result = {"ok": True, "batch_settled": receipt}
        event: dict[str, Any] = {
            "hookEventName": "PostToolUse", "toolCall": {"name": name, "args": args}, "result": result,
        }
        _, state = evaluate_hook_event(event, {"expected_batch_id": "current"}, settlement_tools=allowed)
        assert state["settled"] is expected
        step = _inspect_tool_step(
            name, {"parameters": args, "output": result}, expected_batch_id="current", settlement_tools=allowed,
        )
        assert step["settled"] is expected
        install_turn_settle_hook(tmp_path, settlement_tools=allowed)
        reset_turn_settle_state(tmp_path, expected_batch_id="current")
        folder = tmp_path / ".agents"
        subprocess.run([sys.executable, str(folder / HOOK_SCRIPT_FILENAME)], input=json.dumps(event),
                       capture_output=True, text=True, timeout=10, check=True)
        assert json.loads((folder / HOOK_STATE_FILENAME).read_text())["settled"] is expected


@pytest.mark.asyncio
async def test_unmounted_native_keeps_settings_across_registry_writes(tmp_path: Path) -> None:
    from unittest.mock import Mock

    from maibot_mcp.core.config import ConfigManager
    from maibot_mcp.core.database import DatabaseManager
    from maibot_mcp.focus.group_manager import FocusManager
    from maibot_mcp.plugin_runtime.contracts import NativePlugin, NativePluginMeta
    from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    focus = FocusManager(cm, db)
    pid = "builtin.test_only"

    def create() -> PluginRuntimeManager:
        return PluginRuntimeManager(config_manager=cm, onebot=Mock(), focus_manager=focus)

    def attach(runtime: PluginRuntimeManager, name: str) -> None:
        plugin = NativePlugin(data_dir=runtime.plugins_root / name / "data")
        plugin.meta = NativePluginMeta(name, "Sample", "1", "Sample", default_enabled=False)
        runtime.register_native_plugin(plugin)

    try:
        first = create()
        attach(first, pid)
        await first.set_plugin_enabled(pid, True)
        await first.stop()
        second = create()
        attach(second, "builtin.another")
        await second.start()
        try:
            assert not second.is_plugin_enabled(pid)
            assert [row["plugin_id"] for row in second.list_plugins()] == ["builtin.another"]
            with pytest.raises(KeyError):
                await second.set_plugin_enabled(pid, False)
        finally:
            await second.stop()
        third = create()
        attach(third, pid)
        assert third.is_plugin_enabled(pid)
        assert [row["plugin_id"] for row in third.list_plugins()] == [pid]
    finally:
        db.close()
