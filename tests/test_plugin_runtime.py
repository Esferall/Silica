"""End-to-end tests for Stage 1 plugin runtime: trigger policies, MCP proxy tools, and unmodified maibot_sdk v2 worker bridge."""

from __future__ import annotations

import sys

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from PIL import Image

import asyncio
import httpx
import json
import pytest
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager
from maibot_mcp.onebot.models import InboundEvent, make_session_id
from maibot_mcp.webui.app import create_webui_app


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []
        self.forwards: List[Dict[str, Any]] = []
        self._seq = 0

    async def send_message(
        self,
        *,
        chat_type: str,
        target_id: str,
        text: str = "",
        quote_msg_id: str = "",
        mention_user_ids: Optional[List[str]] = None,
        image_bytes: Optional[bytes] = None,
        image_url: str = "",
        is_emoji: bool = False,
    ) -> Dict[str, Any]:
        self._seq += 1
        self.sent.append(
            {
                "chat_type": chat_type,
                "target_id": target_id,
                "text": text,
                "image_bytes": image_bytes,
                "image_url": image_url,
            }
        )
        return {"message_id": f"bot_msg_{self._seq}"}

    async def send_forward_messages(
        self,
        *,
        chat_type: str,
        target_id: str,
        nodes: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        self._seq += 1
        self.forwards.append(
            {
                "chat_type": chat_type,
                "target_id": target_id,
                "nodes": nodes,
            }
        )
        return {"message_id": f"bot_fwd_{self._seq}", "node_count": len(nodes)}


def _make_png(color: tuple[int, int, int] = (120, 180, 230), size: tuple[int, int] = (120, 160)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_event(
    *,
    session_id: str,
    target_id: str,
    msg_id: str,
    text: str,
    chat_type: str = "group",
    sender_id: str = "1000000001",
    is_at_bot: bool = False,
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="测试群" if chat_type == "group" else "测试私聊",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name="小舟同学",
        sender_card="小舟同学",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        segments=[{"type": "text", "data": {"text": text}}],
        timestamp=now,
        received_at=now,
    )


@pytest.mark.asyncio
async def test_unmodified_maibot_sdk_v2_worker_bridge_stdio_isolation_and_rollback(tmp_path: Path) -> None:
    sdk_py = Path(sys.executable)  # The official plugin SDK is a pinned dev dependency.

    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.group_debounce_mode = "off"
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")

    prm = PluginRuntimeManager(
        config_manager=cm,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
    )
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="ag-sdk", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        plugin_runtime=prm,
    )

    # Create a realistic official maibot_sdk v2 plugin that ALSO prints noise to stdout and attempts a forged cross-session send!
    pkg_dir = tmp_path / "sample_sdk_plugin"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "_manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "id": "test.sdk.demo_pic",
                "version": "1.0.0",
                "name": "SDK v2 测试示例插件",
                "description": "验证官方未修改 maibot_sdk 进程外桥接",
                "author": {"name": "tester"},
                "capabilities": ["send.text", "send.image", "config.get"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (pkg_dir / "config.toml").write_text(
        '[plugin]\nconfig_version = "1.0.0"\nenabled = true\n\n[general]\nprefix_tag = "ok"\nmax_count = 3\n',
        encoding="utf-8",
    )
    (pkg_dir / "plugin.py").write_text(
        '''
from __future__ import annotations
from pydantic import Field
from maibot_sdk import Command, MaiBotPlugin, PluginConfigBase, Tool
from maibot_sdk.types import ToolParameterInfo

print("NOISE_ON_IMPORT_MUST_NOT_BREAK_JSONL")

class PluginSection(PluginConfigBase):
    config_version: str = Field(default="1.0.0")
    enabled: bool = Field(default=True)

class GeneralSection(PluginConfigBase):
    prefix_tag: str = Field(default="ok")
    max_count: int = Field(default=3, ge=1, le=5)

class DemoConfig(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)
    general: GeneralSection = Field(default_factory=GeneralSection)

class DemoSdkPlugin(MaiBotPlugin):
    config_model = DemoConfig

    async def on_load(self) -> None:
        print("NOISE_IN_ON_LOAD_MUST_GO_TO_STDERR")
        self.ctx.logger.info("demo sdk plugin loaded")

    @Command("demo_pic", description="测试发图命令", pattern=r"^/demopic(?:\\s+(?P<arg>.*))?$")
    async def handle_cmd(self, stream_id: str = "", matched_groups=None, **kwargs):
        print("NOISE_IN_COMMAND_HANDLER")
        arg = (matched_groups or {}).get("arg", "").strip()
        if arg == "forge":
            try:
                await self.ctx.send.text("hijack", "qq:group:99999999")
                return True, "unexpected_allowed", 2
            except Exception as exc:
                await self.ctx.send.text(f"blocked:{exc}", stream_id)
                return True, "blocked", 2
        nick = await self.ctx.config.get("bot.nickname", "fallback")
        # Send valid 1x1 PNG via base64
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        ok = await self.ctx.send.image(tiny_png_b64, stream_id)
        await self.ctx.send.text(f"{nick}:{self.config.general.prefix_tag}:{ok}", stream_id)
        return True, "sent", 2

    @Tool(
        "send_demo",
        brief_description="通过 SDK v2 Tool 发送测试消息",
        parameters=[ToolParameterInfo(name="note", param_type="string", description="备注", required=True)],
    )
    async def handle_tool(self, note: str = "", stream_id: str = "", **kwargs):
        await self.ctx.send.text(f"tool:{note}", stream_id)
        return {"ok": True, "content": f"done:{note}"}

def create_plugin():
    return DemoSdkPlugin()
''',
        encoding="utf-8",
    )

    try:
        st = await prm.install_from_local_dir(pkg_dir, enabled=True, python_executable=sdk_py)
        assert st["status"] == "running"
        assert len(st["commands"]) == 1
        assert len(st["tools"]) == 1

        sid = make_session_id("group", "2000000001")

        # 1. Command execution with stdout noise immunity + ctx.send.image + ctx.config.get
        res = await prm.dispatch_inbound_command(
            _make_event(session_id=sid, target_id="2000000001", msg_id="s1", text="/demopic")
        )
        assert res.handled is True and res.block_propagation is True and res.sent_any is True
        assert len(snow.sent) == 2
        assert snow.sent[0]["image_bytes"] is not None
        assert ":ok:True" in snow.sent[1]["text"]

        # Confirm stdout noise went to stderr logs cleanly
        logs = prm.get_plugin_logs("test.sdk.demo_pic")
        assert any("NOISE_IN_COMMAND_HANDLER" in ln for ln in logs)

        # 2. Cross-session send forgery is strictly rejected by host ScopedSendGuard
        res_forge = await prm.dispatch_inbound_command(
            _make_event(session_id=sid, target_id="2000000001", msg_id="s2", text="/demopic forge")
        )
        assert res_forge.handled is True
        assert snow.sent[-1]["target_id"] == "2000000001"
        assert "blocked:" in snow.sent[-1]["text"] and "未授权会话" in snow.sent[-1]["text"]

        # 3. MCP proxy call_plugin_tool executes SDK v2 @Tool cleanly
        tl_raw = await proto.call_tool(
            grant=grant,
            name="call_plugin_tool",
            arguments={"tool_id": "test.sdk.demo_pic.send_demo", "arguments": {"note": "hello"}, "session_id": sid},
            cancel_event=asyncio.Event(),
        )
        tl_obj = json.loads(tl_raw[0].text)  # type: ignore[union-attr]
        assert tl_obj["ok"] is True and tl_obj["sent_any"] is True
        assert snow.sent[-1]["text"] == "tool:hello"

        # 4. Invalid config fails cleanly & rolls back leaving worker alive with old config!
        with pytest.raises((RuntimeError, ValueError)):
            await prm.update_plugin_config("test.sdk.demo_pic", config_data={"general": {"max_count": 999}})
        res_after = await prm.dispatch_inbound_command(
            _make_event(session_id=sid, target_id="2000000001", msg_id="s3", text="/demopic")
        )
        assert res_after.handled is True and res_after.sent_any is True

        # 5. Worker crash isolation: killing child process does not crash host
        worker = prm._sdk_workers["test.sdk.demo_pic"]
        assert worker._proc is not None
        worker._proc.kill()
        await asyncio.sleep(0.3)
        crashed_res = await prm.call_tool(
            tool_id="test.sdk.demo_pic.send_demo",
            arguments={"note": "after_crash"},
            grant_id=grant.grant_id,
            session_id=sid,
            display_name="测试群",
            allow_send=True,
        )
        assert crashed_res.ok is False
        # Restart recovers cleanly
        restarted = await prm.restart_plugin("test.sdk.demo_pic")
        assert restarted["status"] == "running"
    finally:
        await prm.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()


@pytest.mark.asyncio
async def test_stage2_sdk_plugin_version_lock_upgrade_auto_rollback_and_manual_rollback(tmp_path: Path) -> None:
    import io
    import tarfile

    sdk_py = Path(sys.executable)  # The official plugin SDK is a pinned dev dependency.

    def _build_tarball(version: str, tag_text: str, *, broken: bool = False) -> bytes:
        manifest = json.dumps(
            {
                "manifest_version": 2,
                "id": "test.sdk.lifecycle",
                "version": version,
                "name": "SDK 生命周期测试插件",
                "description": f"版本 {version}",
                "author": {"name": "tester"},
                "capabilities": ["send.text"],
            },
            ensure_ascii=False,
        ).encode("utf-8")
        cfg_toml = f'[plugin]\nconfig_version = "{version}"\nenabled = true\n'.encode("utf-8")
        if broken:
            plugin_py = b"raise RuntimeError('BROKEN_RELEASE_IMPORT_FAILURE')\n"
        else:
            plugin_py = (
                "from __future__ import annotations\n"
                "from pydantic import Field\n"
                "from maibot_sdk import Command, MaiBotPlugin, PluginConfigBase\n"
                "class PluginSection(PluginConfigBase):\n"
                f"    config_version: str = Field(default={version!r})\n"
                "    enabled: bool = Field(default=True)\n"
                "class Cfg(PluginConfigBase):\n"
                "    plugin: PluginSection = Field(default_factory=PluginSection)\n"
                "class LifePlugin(MaiBotPlugin):\n"
                "    config_model = Cfg\n"
                "    async def on_load(self) -> None:\n"
                "        return None\n"
                "    @Command('ver', description='版本回显', pattern=r'^/ver$')\n"
                "    async def cmd(self, stream_id: str = '', **kwargs):\n"
                f"        await self.ctx.send.text({tag_text!r}, stream_id)\n"
                "        return True, 'ok', 2\n"
                "def create_plugin():\n"
                "    return LifePlugin()\n"
            ).encode("utf-8")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            for rel, data in (
                ("repo-root/_manifest.json", manifest),
                ("repo-root/config.toml", cfg_toml),
                ("repo-root/plugin.py", plugin_py),
            ):
                ti = tarfile.TarInfo(name=rel)
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    class _FakeMarket:
        def __init__(self) -> None:
            self.version = "1.0.0"
            self.tag = "v1.0.0"
            self.commit = "1111111111111111111111111111111111111111"
            self.archive = _build_tarball("1.0.0", "reply:v1")

        def get_detail_sync(self, plugin_id: str, *, auto_scan: bool = True, force_refresh: bool = False) -> Dict[str, Any]:
            return {
                "ok": True,
                "plugin": {
                    "id": plugin_id,
                    "version": self.version,
                    "repository_url": "https://github.com/example/lifecycle-plugin",
                    "compatibility": {"status": "verified", "reasons": []},
                    "releases": {
                        "mode": "releases",
                        "recommended_version": self.version,
                        "target_ref": self.tag,
                        "versions": [{"version": self.version, "tag": self.tag, "commit": self.commit, "usable": True}],
                    },
                },
            }

        def download_plugin_archive_sync(self, *, repository_url: str, target_ref: str = "main"):
            return self.archive, f"{repository_url}/archive/{target_ref}.tar.gz", "cnb"

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    fake_market = _FakeMarket()

    prm = PluginRuntimeManager(
        config_manager=cm,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        plugin_market=fake_market,  # type: ignore[arg-type]
    )
    prm._sdk_python_overrides["test.sdk.lifecycle"] = sdk_py

    grants = GrantManager(db)
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        plugin_runtime=prm,
    )
    mcp_srv = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_srv,
        plugin_runtime=prm,
    )
    sid = make_session_id("group", "2000000001")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {app.state.webui_auth.token}"},
    ) as client:
        try:
            # 1. Market install v1.0.0 -> verifies lock fields persisted
            inst = await client.post("/api/plugins/install", json={"plugin_id": "test.sdk.lifecycle", "enabled": True})
            assert inst.status_code == 200, inst.text
            p1 = inst.json()["plugin"]
            assert p1["version"] == "1.0.0"
            assert p1["target_ref"] == "v1.0.0"
            assert p1["resolved_commit"] == fake_market.commit
            assert len(p1["archive_sha256"]) == 64
            assert p1["can_rollback"] is False
            assert len(p1["install_history"]) == 1 and p1["install_history"][0]["action"] == "install"

            await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="l1", text="/ver"))
            assert snow.sent[-1]["text"] == "reply:v1"

            # 2. Broken upgrade v1.1.0 -> fails cleanly and auto-rolls back to v1.0.0 still running!
            fake_market.version = "1.1.0"
            fake_market.tag = "v1.1.0"
            fake_market.commit = "bad0000000000000000000000000000000000000"
            fake_market.archive = _build_tarball("1.1.0", "reply:broken", broken=True)
            bad_up = await client.post("/api/plugins/test.sdk.lifecycle/upgrade", json={"force": False})
            assert bad_up.status_code == 400
            assert "已自动回滚" in bad_up.json()["detail"]

            lst_after_bad = (await client.get("/api/plugins")).json()["plugins"][0]
            assert lst_after_bad["version"] == "1.0.0"
            assert lst_after_bad["status"] == "running"
            await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="l2", text="/ver"))
            assert snow.sent[-1]["text"] == "reply:v1"

            # 3. Valid upgrade v2.0.0 -> succeeds, updates lock, creates rollback snapshot
            fake_market.version = "2.0.0"
            fake_market.tag = "v2.0.0"
            fake_market.commit = "2222222222222222222222222222222222222222"
            fake_market.archive = _build_tarball("2.0.0", "reply:v2")
            good_up = await client.post("/api/plugins/test.sdk.lifecycle/upgrade", json={"force": False})
            assert good_up.status_code == 200, good_up.text
            up_data = good_up.json()
            assert up_data["upgraded"] is True and up_data["already_latest"] is False
            assert up_data["plugin"]["version"] == "2.0.0"
            assert up_data["plugin"]["resolved_commit"] == fake_market.commit
            assert up_data["plugin"]["can_rollback"] is True
            assert up_data["plugin"]["previous_snapshot"]["version"] == "1.0.0"

            await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="l3", text="/ver"))
            assert snow.sent[-1]["text"] == "reply:v2"

            # 4. Repeat upgrade on same digest -> already_latest=True, keeps rollback snapshot intact
            noop_up = (await client.post("/api/plugins/test.sdk.lifecycle/upgrade", json={"force": False})).json()
            assert noop_up["upgraded"] is False and noop_up["already_latest"] is True
            assert noop_up["plugin"]["can_rollback"] is True

            # 5. Manual rollback v2.0.0 -> v1.0.0 restores code, metadata, and history
            rb = await client.post("/api/plugins/test.sdk.lifecycle/rollback")
            assert rb.status_code == 200, rb.text
            rb_data = rb.json()
            assert rb_data["rolled_back"] is True
            assert rb_data["from_version"] == "2.0.0" and rb_data["to_version"] == "1.0.0"
            assert rb_data["plugin"]["version"] == "1.0.0"
            assert rb_data["plugin"]["status"] == "running"
            assert rb_data["plugin"]["can_rollback"] is False
            actions = [h["action"] for h in rb_data["plugin"]["install_history"]]
            assert actions == ["install", "upgrade", "rollback"]

            await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="l4", text="/ver"))
            assert snow.sent[-1]["text"] == "reply:v1"
        finally:
            await prm.stop()
            await fm.stop_all()
            await img_pipe.close()
            db.close()


@pytest.mark.asyncio
async def test_stage3_sdk_v2_send_forward_capability_with_dlp_and_image_validation(tmp_path: Path) -> None:
    sdk_py = Path(sys.executable)  # The official plugin SDK is a pinned dev dependency.

    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "reply_timing": {"group_debounce_mode": "off"},
            "onebot": {"http_token": "test-forward-token-999"},
        }
    )
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")

    prm = PluginRuntimeManager(
        config_manager=cm,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
    )

    pkg_dir = tmp_path / "fwd_sdk_plugin"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "_manifest.json").write_text(
        json.dumps(
            {
                "manifest_version": 2,
                "id": "test.sdk.forward_demo",
                "version": "1.0.0",
                "name": "合并转发能力测试插件",
                "description": "验证 send.forward 能力与 DLP/图片校验",
                "author": {"name": "tester"},
                "capabilities": ["send.text", "send.forward"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (pkg_dir / "config.toml").write_text('[plugin]\nconfig_version = "1.0.0"\nenabled = true\n', encoding="utf-8")
    (pkg_dir / "plugin.py").write_text(
        '''
from __future__ import annotations
from pydantic import Field
from maibot_sdk import Command, MaiBotPlugin, PluginConfigBase

class PluginSection(PluginConfigBase):
    config_version: str = Field(default="1.0.0")
    enabled: bool = Field(default=True)

class Cfg(PluginConfigBase):
    plugin: PluginSection = Field(default_factory=PluginSection)

class ForwardPlugin(MaiBotPlugin):
    config_model = Cfg

    async def on_load(self) -> None:
        return None

    @Command("fwd", description="发送合并转发测试", pattern=r"^/fwd(?:\\s+(?P<mode>\\S+))?$")
    async def handle_cmd(self, stream_id: str = "", matched_groups=None, **kwargs):
        mode = (matched_groups or {}).get("mode", "").strip()
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        if mode == "dlp":
            try:
                await self.ctx.send.forward(
                    [{"nickname": "测试", "segments": [{"type": "text", "content": "leak test-forward-token-999"}]}],
                    stream_id,
                )
                return True, "unexpected", 2
            except Exception as exc:
                await self.ctx.send.text(f"dlp_blocked:{exc}", stream_id)
                return True, "blocked", 2
        if mode == "forge":
            try:
                await self.ctx.send.forward(
                    [{"nickname": "测试", "segments": [{"type": "text", "content": "hi"}]}],
                    "qq:group:99999999",
                )
                return True, "unexpected", 2
            except Exception as exc:
                await self.ctx.send.text(f"forge_blocked:{exc}", stream_id)
                return True, "blocked", 2
        ok = await self.ctx.send.forward(
            [
                {"user_id": "3000000001", "nickname": "echo", "segments": [{"type": "text", "content": "示例合集 #1"}]},
                {"user_id": "3000000001", "nickname": "echo", "segments": [{"type": "image", "content": tiny_png_b64}]},
            ],
            stream_id,
        )
        return True, f"fwd:{ok}", 2

def create_plugin():
    return ForwardPlugin()
''',
        encoding="utf-8",
    )

    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="ag-fwd", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        plugin_runtime=prm,
    )
    sid = make_session_id("group", "2000000001")

    try:
        st = await prm.install_from_local_dir(pkg_dir, enabled=True, python_executable=sdk_py)
        assert st["status"] == "running"

        # 1. Valid text + image forward succeeds, sends 2 OneBot nodes, writes history summary
        res = await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="f1", text="/fwd"))
        assert res.handled is True and res.sent_any is True and res.block_propagation is True
        assert len(snow.forwards) == 1
        nodes = snow.forwards[0]["nodes"]
        assert len(nodes) == 2
        assert nodes[0]["type"] == "node" and nodes[0]["data"]["content"][0]["type"] == "text"
        assert nodes[1]["type"] == "node" and nodes[1]["data"]["content"][0]["type"] == "image"
        assert nodes[1]["data"]["content"][0]["data"]["file"].startswith("base64://")

        # Main LLM sees [已发送合并转发] in recent_dialogue
        await fm.ingest_event(_make_event(session_id=sid, target_id="2000000001", msg_id="f2", text="图不错"))
        w = json.loads(
            (
                await proto.call_tool(
                    grant=grant,
                    name="wait_events",
                    arguments={"session_id": sid, "timeout_seconds": 1.0, "known_prompt_version": "skip", "compact_wait_result": True},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert any("[已发送合并转发" in line for line in w["sessions"][0]["recent_dialogue"])

        # 2. DLP secret inside forward text node is blocked!
        await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="f3", text="/fwd dlp"))
        assert len(snow.forwards) == 1
        assert "dlp_blocked:" in snow.sent[-1]["text"]

        # 3. Cross-session forged forward target is blocked by ScopedSendGuard!
        await prm.dispatch_inbound_command(_make_event(session_id=sid, target_id="2000000001", msg_id="f4", text="/fwd forge"))
        assert len(snow.forwards) == 1
        assert "forge_blocked:" in snow.sent[-1]["text"] and "未授权会话" in snow.sent[-1]["text"]
    finally:
        await prm.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
