"""Unified async runtime supervisor and CLI entry point for Silica."""

from __future__ import annotations

from concurrent.futures import thread as _cf_thread
from pathlib import Path
from typing import Any, Dict, Optional

import asyncio
import signal
import uvicorn

from maibot_mcp.bridge.agy_process import resolve_agy_executable, sweep_orphaned_inflight_conversations
from maibot_mcp.bridge.manager import EmbeddedBridgeManager
from maibot_mcp.cli import cli_main as cli_main
from maibot_mcp.core.config import AppConfig, ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.event_loop_watchdog import EventLoopLagWatchdog, start_watchdog
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import apply_log_suppression, get_logger, setup_logging
from maibot_mcp.core.quota_fallback import QuotaFallbackBroker
from maibot_mcp.core.schedule import ScheduleService
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.files import ChatFileManager
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.media.local_dirs import LocalDirectoryService
from maibot_mcp.media.tts import VoiceTtsService
from maibot_mcp.media.voice import VoiceTranscriber
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.plugin_market.service import PluginMarketService
from maibot_mcp.plugin_runtime.host_embedding import LlmClientEmbeddingFacade
from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager
from maibot_mcp.plugin_runtime.extensions import local_factories
from maibot_mcp.plugin_runtime.native import PluginHost, bundled_factories
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.webui.app import create_webui_app

logger = get_logger("main")


class AppRuntime:
    """Supervises SQLite, OneBot, Focus runtimes, MCP server, and local WebUI in one process."""

    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir.resolve()
        self.config_manager = ConfigManager(self.root_dir)
        srv = self.config_manager.config.server
        setup_logging(
            self.config_manager.logs_dir,
            level=srv.log_level,
            max_bytes=srv.log_file_max_bytes,
            backup_count=srv.max_log_files,
            cleanup_days=srv.log_cleanup_days,
            suppress_libraries=srv.suppress_libraries,
        )

        extension_factories = local_factories(self.root_dir)
        self.db = DatabaseManager(self.config_manager.data_dir / "app.sqlite3")
        self.llm_client = OpenAICompatClient(self.config_manager)
        self.quota_fallback = QuotaFallbackBroker(self.config_manager)
        self.focus_manager = FocusManager(self.config_manager, self.db)
        self.onebot = OneBotClient(
            self.config_manager,
            on_event=lambda ev: self.focus_manager.ingest_event(ev, background_hooks=True),
        )
        self.image_pipeline = ImagePipeline(
            self.config_manager,
            cache_dir=self.config_manager.data_dir / "media_cache",
        )
        self.voice_transcriber = VoiceTranscriber(
            config_manager=self.config_manager,
            llm_client=self.llm_client,
            onebot=self.onebot,
        )
        self.voice_tts = VoiceTtsService(
            config_manager=self.config_manager,
        )
        self.chat_files = ChatFileManager(
            config_manager=self.config_manager,
            db=self.db,
            onebot=self.onebot,
        )
        self.local_dirs = LocalDirectoryService(
            config_manager=self.config_manager,
            app_root_dir=self.root_dir,
        )
        self.schedule_service = ScheduleService(
            config_manager=self.config_manager,
            db=self.db,
            focus_manager=self.focus_manager,
        )
        self.plugin_market = PluginMarketService(self.config_manager.data_dir)
        self.plugin_runtime = PluginRuntimeManager(
            config_manager=self.config_manager,
            onebot=self.onebot,
            focus_manager=self.focus_manager,
            plugin_market=self.plugin_market,
        )

        self.memory_service = MemoryService(
            config_manager=self.config_manager,
            db=self.db,
            llm_client=self.llm_client,
            focus_manager=self.focus_manager,
            image_pipeline=self.image_pipeline,
            bot_qq_getter=lambda: self.onebot.bot_qq,
            quota_fallback=self.quota_fallback,
        )

        self._syncing_plugin_toggles: set[str] = set()
        self.plugin_runtime.register_enabled_listener(self._on_plugin_enabled_changed)
        host = PluginHost(
            plugins_root=self.plugin_runtime.plugins_root,
            db=self.db, config_manager=self.config_manager, llm_client=self.llm_client,
            focus_manager=self.focus_manager, onebot=self.onebot, voice_tts=self.voice_tts,
            memory_service=self.memory_service,
            embedding=LlmClientEmbeddingFacade(config_manager=self.config_manager, llm_client=self.llm_client),
            session_allowed=self.plugin_runtime.is_plugin_session_allowed,
            suppress_idle=self.plugin_runtime.suppress_idle,
            higher_priority_active=self.plugin_runtime.higher_priority_active,
            notify_activity=self.plugin_runtime.notify_activity,
        )
        for factory in [*bundled_factories(), *extension_factories]:
            self.plugin_runtime.register_native_plugin(factory(host))
        self.voice_tts.set_session_rate_limit_exempt_checker(
            lambda sid: any(m.voice_exempt and m.active(sid) for m in self.plugin_runtime.session_modes)
        )
        self.emoji_manager = EmojiManager(
            config_manager=self.config_manager,
            db=self.db,
            llm_client=self.llm_client,
        )
        self.learning_service = LearningService(
            config_manager=self.config_manager,
            db=self.db,
            llm_client=self.llm_client,
            focus_manager=self.focus_manager,
            memory_service=self.memory_service,
            emoji_manager=self.emoji_manager,
            image_pipeline=self.image_pipeline,
            quota_fallback=self.quota_fallback,
        )
        self.memory_service.codex_pool = self.learning_service.codex_pool
        self.memory_service.register_caption_fallback_enqueuer(self.learning_service.enqueue_image_caption_fallback)
        self.focus_manager.register_pre_ingest_hook(self.voice_transcriber.on_before_ingest)
        self.focus_manager.register_post_ingest_hook(self.image_pipeline.prewarm_event_images)
        self.focus_manager.register_post_ingest_hook(self.memory_service.on_inbound_event)
        self.focus_manager.register_post_ingest_hook(self.learning_service.on_inbound_event)
        self.focus_manager.register_post_ingest_hook(self.chat_files.on_inbound_event)
        self.focus_manager.register_post_ingest_hook(self.plugin_runtime.observe_inbound_event)
        self.focus_manager.register_session_clear_hook(self.plugin_runtime.notify_session_cleared)

        self.focus_manager.register_session_domain_resolver(self.plugin_runtime.resolve_domain)
        self.focus_manager.set_command_denied_hook(self._notify_command_denied)
        self.focus_manager.set_plugin_command_hook(self._dispatch_plugin_command)
        self._watchdog: Optional[EventLoopLagWatchdog] = None
        self._watchdog_task: Optional[asyncio.Task[None]] = None
        self._auto_start_tts_task: Optional[asyncio.Task[None]] = None
        self.grants = GrantManager(self.db)
        self.protocol = McpProtocolService(
            config_manager=self.config_manager,
            db=self.db,
            focus_manager=self.focus_manager,
            onebot=self.onebot,
            image_pipeline=self.image_pipeline,
            memory_service=self.memory_service,
            emoji_manager=self.emoji_manager,
            learning_service=self.learning_service,
            llm_client=self.llm_client,
            chat_files=self.chat_files,
            local_dirs=self.local_dirs,
            schedule_service=self.schedule_service,
            plugin_runtime=self.plugin_runtime,
            voice_tts=self.voice_tts,
        )
        self.protocol.register_pre_injection_hook(self.memory_service.build_pre_injections)
        self.protocol.register_pre_injection_hook(self.learning_service.build_jargon_pre_injections)
        self.protocol.register_pre_injection_hook(self.plugin_runtime.build_pre_injections)
        self.mcp_server = McpHttpServer(
            config_manager=self.config_manager,
            grants=self.grants,
            protocol_service=self.protocol,
        )
        def _on_channel_rotated(sid: str, reason: str = "") -> None:
            self.plugin_runtime.notify_rotation(sid, reason)
            self.memory_service.clear_delivered_profiles(sid)
            self.learning_service.clear_delivered_jargons(sid)

        self.bridge_manager = EmbeddedBridgeManager(
            config_manager=self.config_manager,
            db=self.db,
            grants=self.grants,
            mcp_server=self.mcp_server,
            is_rotation_deferred=self.plugin_runtime.defer_rotation,
            bridge_hints=self.plugin_runtime.bridge_hints,
            on_session_rotated=_on_channel_rotated,
        )
        self.webui_app = create_webui_app(
            config_manager=self.config_manager,
            db=self.db,
            onebot=self.onebot,
            focus_manager=self.focus_manager,
            grants=self.grants,
            mcp_server=self.mcp_server,
            memory_service=self.memory_service,
            llm_client=self.llm_client,
            emoji_manager=self.emoji_manager,
            learning_service=self.learning_service,
            chat_files=self.chat_files,
            local_dirs=self.local_dirs,
            schedule_service=self.schedule_service,
            voice_tts=self.voice_tts,
            plugin_market=self.plugin_market,
            plugin_runtime=self.plugin_runtime,
            bridge_manager=self.bridge_manager,
            watchdog_status_getter=self.watchdog_status,
        )
        self._webui_server: Optional[uvicorn.Server] = None
        self._webui_task: Optional[asyncio.Task[None]] = None
        self._last_onebot_sig = self._onebot_signature(self.config_manager.config)
        self.config_manager.register_reload_callback(self._on_config_reload)

    async def _dispatch_plugin_command(self, event: Any) -> bool:
        res = await self.plugin_runtime.dispatch_inbound_command(event)
        return res.block_propagation

    async def _notify_command_denied(self, event: Any, message: str) -> None:
        await self.onebot.send_message(
            chat_type=event.chat_type,
            target_id=event.target_id,
            text=message,
        )

    def watchdog_status(self) -> Dict[str, Any]:
        if self._watchdog is not None:
            return self._watchdog.status()
        srv = self.config_manager.config.server
        return {
            "loop_name": "main",
            "enabled": bool(srv.event_loop_watchdog_enabled),
            "interval_seconds": 1.0,
            "warn_threshold_seconds": float(srv.event_loop_watchdog_warn_seconds),
            "lag_count": 0,
            "max_lag_seconds": 0.0,
            "last_lag_seconds": 0.0,
            "last_lag_at": None,
            "started_at": None,
            "recent_lags": [],
        }

    def _sync_watchdog(self, cfg: AppConfig) -> None:
        srv = cfg.server
        if self._watchdog is not None:
            self._watchdog.update_config(
                enabled=srv.event_loop_watchdog_enabled,
                warn_threshold_seconds=srv.event_loop_watchdog_warn_seconds,
            )
        elif srv.event_loop_watchdog_enabled:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return
            self._watchdog, self._watchdog_task = start_watchdog(
                "main",
                enabled=True,
                warn_threshold_seconds=srv.event_loop_watchdog_warn_seconds,
            )

    @staticmethod
    def _onebot_signature(cfg: AppConfig) -> tuple[bool, str, str, str, str]:
        sl = cfg.onebot
        return (sl.enabled, sl.http_url, sl.ws_url, sl.http_token, sl.ws_token)

    async def _on_plugin_enabled_changed(self, plugin_id: str, enabled: bool) -> None:
        if plugin_id in self._syncing_plugin_toggles:
            return
        path = self.plugin_runtime.enabled_bindings().get(plugin_id)
        if not path:
            return
        current: Any = self.config_manager.config
        for field in path:
            current = getattr(current, field)
        if current == enabled:
            return
        patch: Dict[str, Any] = {path[-1]: enabled}
        for field in reversed(path[:-1]):
            patch = {field: patch}
        self._syncing_plugin_toggles.add(plugin_id)
        try:
            await self.config_manager.update(patch)
        finally:
            self._syncing_plugin_toggles.discard(plugin_id)

    async def _on_config_reload(self, cfg: AppConfig) -> None:
        apply_log_suppression(cfg.server.suppress_libraries)
        self._sync_watchdog(cfg)
        await self.focus_manager.on_config_reload(cfg)
        await self.memory_service.on_config_reload(cfg)
        for pid, path in self.plugin_runtime.enabled_bindings().items():
            target_enabled: Any = cfg
            for field in path:
                target_enabled = getattr(target_enabled, field)
            if pid not in self._syncing_plugin_toggles and self.plugin_runtime.is_plugin_enabled(pid) != target_enabled:
                self._syncing_plugin_toggles.add(pid)
                try:
                    await self.plugin_runtime.set_plugin_enabled(pid, target_enabled, notify_listeners=False)
                finally:
                    self._syncing_plugin_toggles.discard(pid)
        sig = self._onebot_signature(cfg)
        if sig != self._last_onebot_sig:
            self._last_onebot_sig = sig
            await self.onebot.reload()
        await self.bridge_manager.on_config_reload(cfg)

    async def _auto_start_tts_server(self) -> None:
        try:
            # Boot local TTS HTTP server lazily (0 MB VRAM idle); weights load on first speech.
            res = await self.voice_tts.start_local_server(preload=False)
            state = res.get("process", {}).get("state", "ok") if isinstance(res.get("process"), dict) else "ok"
            logger.info("本地 GPT-SoVITS 服务自动启动完成: %s (0 MB 空闲显存按需载入)", state)
        except Exception as exc:
            logger.warning("本地 GPT-SoVITS 服务自动启动失败（可在 WebUI 手动启动）: %s", exc)

    async def start(self) -> None:
        cfg = self.config_manager.config
        self._watchdog, self._watchdog_task = start_watchdog(
            "main",
            enabled=cfg.server.event_loop_watchdog_enabled,
            warn_threshold_seconds=cfg.server.event_loop_watchdog_warn_seconds,
        )
        await self.memory_service.start()
        await self.learning_service.start()
        await self.schedule_service.start()
        await self.plugin_runtime.start()
        try:
            await sweep_orphaned_inflight_conversations(
                self.config_manager.data_dir,
                resolve_agy_executable(cfg.bridge.agy_executable),
            )
        except Exception as exc:
            logger.warning("启动巡检残留无头 agy 会话异常: %s", exc)
        if cfg.voice.tts.enabled and cfg.voice.tts.auto_start_server:
            self._auto_start_tts_task = asyncio.create_task(
                self._auto_start_tts_server(),
                name="tts.auto_start_server",
            )
        await asyncio.to_thread(self.protocol.warmup_recent_sessions_sync)
        await self.onebot.start()
        if cfg.server.mcp_enabled:
            await self.mcp_server.start()
            if cfg.bridge.enabled:
                await self.bridge_manager.start()

        uv_cfg = uvicorn.Config(
            self.webui_app,
            host=cfg.server.host,
            port=cfg.server.webui_port,
            log_config=None,
            access_log=False,
            timeout_graceful_shutdown=3,
        )
        self._webui_server = uvicorn.Server(uv_cfg)
        self._webui_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._webui_task = asyncio.create_task(self._webui_server.serve(), name="webui.http")
        webui_auth = self.webui_app.state.webui_auth
        logger.info(
            "WebUI 控制台已启动: http://%s:%d/ (管理登录凭据文件: %s)",
            cfg.server.host,
            cfg.server.webui_port,
            webui_auth.path,
        )

    async def stop(self) -> None:
        logger.info("正在优雅关闭 Silica ...")
        if self._auto_start_tts_task is not None:
            if not self._auto_start_tts_task.done():
                self._auto_start_tts_task.cancel()
            try:
                await asyncio.wait_for(self._auto_start_tts_task, timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            self._auto_start_tts_task = None
        if self._watchdog_task is not None:
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
            self._watchdog_task = None
        # 0. Stop embedded agy headless bridge first so child processes exit cleanly before MCP closes
        try:
            await asyncio.wait_for(self.bridge_manager.stop(), timeout=8.0)
        except asyncio.TimeoutError:
            logger.warning("EmbeddedBridgeManager 关闭超时 (8.0s)，继续退出")
        except Exception as exc:
            logger.warning("EmbeddedBridgeManager 关闭异常: %s", exc)

        # 1. Release all in-flight long-poll MCP waiters first so ASGI handlers return cleanly
        self.mcp_server.cancel_grant_calls(None)
        await self.focus_manager.stop_all()

        # 2. Stop HTTP servers (MCP + WebUI)
        await self.mcp_server.stop()
        if self._webui_server is not None:
            self._webui_server.should_exit = True
        if self._webui_task is not None:
            try:
                await asyncio.wait_for(self._webui_task, timeout=3.0)
            except asyncio.TimeoutError:
                if self._webui_server is not None:
                    self._webui_server.force_exit = True
                self._webui_task.cancel()
                try:
                    await asyncio.wait_for(self._webui_task, timeout=1.5)
                except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                    pass
            self._webui_task = None

        # 3. Stop connectors & background workers with bounded timeouts
        for name, coro, timeout_s in (
            ("McpProtocolPacer", self.protocol.close(), 3.0),
            ("PluginRuntime", self.plugin_runtime.stop(), 5.0),
            ("OneBot", self.onebot.stop(), 3.0),
            ("ScheduleService", self.schedule_service.stop(), 3.0),
            ("LearningService", self.learning_service.stop(), 6.0),
            ("MemoryService", self.memory_service.stop(), 8.0),
            ("QuotaFallbackBroker", self.quota_fallback.close(), 4.0),
        ):
            try:
                await asyncio.wait_for(coro, timeout=timeout_s)
            except asyncio.TimeoutError:
                logger.warning("%s 关闭超时 (%.1fs)，继续退出", name, timeout_s)
            except Exception as exc:
                logger.warning("%s 关闭异常: %s", name, exc)

        await self.emoji_manager.close()
        await self.chat_files.close()
        await self.voice_tts.close()
        await self.voice_transcriber.close()
        await self.image_pipeline.close()
        await self.llm_client.close()
        self.db.close()
        logger.info("Silica 已关闭")

        try:
            await asyncio.wait_for(asyncio.get_running_loop().shutdown_default_executor(timeout=2.0), timeout=2.5)
        except Exception:
            pass
        finally:
            _cf_thread._threads_queues.clear()

    async def run_forever(self) -> None:
        await self.start()
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        sig_count = 0

        def _handle_sig(_signum: int, _frame: object = None) -> None:
            nonlocal sig_count
            sig_count += 1
            if sig_count == 1:
                loop.call_soon_threadsafe(stop_event.set)
            else:
                raise KeyboardInterrupt

        prev_handlers = {}
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    prev_handlers[sig] = signal.signal(sig, _handle_sig)
                except (ValueError, OSError):
                    pass
        try:
            await stop_event.wait()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            for sig, prev in prev_handlers.items():
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
            await self.stop()


if __name__ == "__main__":
    cli_main()
