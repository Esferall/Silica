"""Embedded lifecycle manager for running AgyBridgeSupervisor inside Silica AppRuntime."""

from __future__ import annotations

from maibot_mcp.plugin_runtime.extensions import BridgeHints

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from sqlmodel import select

import asyncio
from datetime import datetime
import re
import time

from maibot_mcp.core.config import AppConfig, ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.core.win_process import windows_no_window_kwargs
from maibot_mcp.mcp_gateway.auth import AccessDeniedError
from maibot_mcp.media.local_dirs import collect_session_local_dir_grants

from . import first_login
from .agy_process import build_agy_subprocess_env, isolated_agy_home, resolve_agy_executable
from .codex_process import LoginRequired, codex_account, codex_login
from .mcp_client import resolve_mcp_connection
from .runner import AgyBridgeSupervisor, BridgeConfig, ChannelWorker

if TYPE_CHECKING:
    from maibot_mcp.mcp_gateway.auth import GrantManager
    from maibot_mcp.mcp_gateway.server import McpHttpServer

logger = get_logger("bridge.manager")


def _parse_agy_models_output(raw_text: str) -> List[Dict[str, str]]:
    """Parse `agy models` stdout lines (`slug\\tDisplay Name`) into structured options."""
    models: List[Dict[str, str]] = []
    seen: set[str] = set()
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("fetching ") or line.startswith("---"):
            continue
        if "\t" in line:
            slug, label = line.split("\t", 1)
        else:
            parts = line.split(None, 1)
            slug = parts[0]
            label = parts[1] if len(parts) > 1 else slug
        slug = slug.strip()
        label = label.strip() or slug
        if not slug or " " in slug or slug in seen:
            continue
        seen.add(slug)
        models.append({"id": slug, "name": label})
    return models


def _parse_agy_usage(output: str) -> List[Dict[str, Any]]:
    """Read only the known quota fields. CLI diagnostics may contain account details."""
    windows = []
    groups = {"gemini models": "Gemini", "claude and gpt models": "Claude / GPT"}
    durations = {"weekly limit remaining": 10080, "five hour limit remaining": 300}
    for line in output.splitlines():
        fields = [v.strip() for v in line.split("\t")]
        if len(fields) < 3:
            continue
        group = groups.get(fields[0].lower())
        minutes = durations.get(fields[1].lower())
        percent = re.fullmatch(r"(\d{1,3})%", fields[2])
        if not group or not minutes or not percent or int(percent[1]) > 100:
            continue
        reset = 0
        if len(fields) > 3 and fields[3]:
            try:
                reset = int(datetime.fromisoformat(fields[3]).timestamp())
            except (ValueError, OverflowError, OSError):
                pass
        windows.append({"group": group, "minutes": minutes, "remaining": int(percent[1]), "reset": reset})
    return windows


class EmbeddedBridgeManager:
    """Supervises AgyBridgeSupervisor inside AppRuntime with WebUI start/stop/reload and hot config sync."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        db: DatabaseManager,
        grants: Optional["GrantManager"] = None,
        mcp_server: Optional["McpHttpServer"] = None,
        bridge_hints: Callable[[], BridgeHints] = BridgeHints,
        is_rotation_deferred: Optional[Callable[[str], bool]] = None,
        on_session_rotated: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        self._config_manager = config_manager
        self._db = db
        self._grants = grants
        self._mcp_server = mcp_server
        self._bridge_hints = bridge_hints
        self._is_rotation_deferred = is_rotation_deferred
        self._on_session_rotated = on_session_rotated
        self._lock = asyncio.Lock()
        self._login_lock = asyncio.Lock()
        self._codex_login_lock = asyncio.Lock()
        self._models_lock = asyncio.Lock()
        self._supervisor: Optional[AgyBridgeSupervisor] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._started_at: Optional[float] = None
        self._last_error: str = ""
        self._active_sig: Optional[Tuple[Any, ...]] = None
        self._last_cfg_enabled: bool = bool(config_manager.config.bridge.enabled)
        self._cached_models: List[Dict[str, str]] = []
        self._cached_models_at: float = 0.0

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done() and self._supervisor is not None

    def active_channel(self, session_id: str) -> Optional[ChannelWorker]:
        """Return the live binding, so an in-flight console turn can detect a restart."""
        sup = self._supervisor
        return sup.workers.get(session_id) if self.is_running and sup is not None else None

    @staticmethod
    def _structural_signature(cfg: AppConfig) -> Tuple[Any, ...]:
        b = cfg.bridge
        ld = cfg.files.local_dirs
        return (
            b.backend,
            b.codex_model if b.backend == "codex" else b.model.strip(),
            "" if b.backend == "codex" else b.effort.strip(),
            b.agy_executable.strip(),
            tuple(b.sessions),
            bool(b.auto_discover),
            bool(b.dangerously_skip_permissions),
            bool(b.enable_hook_turn_termination),
            cfg.server.host,
            int(cfg.server.mcp_port),
            bool(ld.enabled),
            tuple(ld.allow_sessions),
            tuple((r.id, r.name, r.path, bool(r.enabled), bool(r.writable), r.note) for r in ld.directories),
        )

    def _resolve_default_mcp_url(self, cfg: AppConfig) -> str:
        if self._mcp_server is not None:
            st_url = str(self._mcp_server.status().get("url") or "").strip()
            if st_url:
                return st_url
        host = cfg.server.host.strip() or "127.0.0.1"
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        elif ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{cfg.server.mcp_port}/mcp"

    def _build_bridge_config_sync(self, cfg: AppConfig) -> BridgeConfig:
        default_url = self._resolve_default_mcp_url(cfg)
        mcp_url, mcp_token = resolve_mcp_connection(mcp_url=default_url)
        if self._grants is not None:
            try:
                self._grants.verify_token_sync(mcp_token)
            except AccessDeniedError as exc:
                raise ValueError(
                    "解析到的 MCP Token 无效或已被吊销，请在「MCP 授权与接入」生成有效授权并同步至 mcp_config.json / MAIBOT_MCP_TOKEN"
                ) from exc
        b = cfg.bridge
        session_read_dirs, session_summaries = collect_session_local_dir_grants(
            cfg.files.local_dirs,
            app_root_dir=self._config_manager.root_dir,
        )
        return BridgeConfig(
            bridge_hints=self._bridge_hints(),
            mcp_url=mcp_url,
            mcp_token=mcp_token,
            agy_executable=resolve_agy_executable(b.agy_executable),
            backend=b.backend,
            model=b.codex_model if b.backend == "codex" else b.model,
            effort=b.codex_effort if b.backend == "codex" else b.effort.strip(),
            data_dir=self._config_manager.data_dir.resolve(),
            sessions=list(b.sessions),
            auto_discover=bool(b.auto_discover) or (not b.sessions),
            wait_timeout_seconds=float(b.wait_timeout_seconds),
            turn_timeout_seconds=float(b.turn_timeout_seconds),
            turn_idle_timeout_seconds=float(b.turn_idle_timeout_seconds),
            max_turns_per_session=int(b.max_turns_per_session),
            soft_rotate_context_tokens=int(b.soft_rotate_context_tokens),
            soft_rotate_idle_seconds=float(b.soft_rotate_idle_seconds),
            max_context_tokens=int(b.max_context_tokens),
            max_idle_rotate_seconds=float(b.max_idle_rotate_seconds),
            dangerously_skip_permissions=bool(b.dangerously_skip_permissions),
            enable_hook_turn_termination=bool(b.enable_hook_turn_termination),
            session_extra_read_dirs=session_read_dirs,
            session_local_dir_summaries=session_summaries,
        )

    async def _start_locked(self) -> Dict[str, Any]:
        if self.is_running:
            return {"ok": True, "already_running": True}
        cfg = self._config_manager.config
        if not cfg.server.mcp_enabled:
            self._last_error = "MCP 服务未开启 (server.mcp_enabled=false)，无法启动内置无头桥接器"
            logger.warning("%s", self._last_error)
            return {"ok": False, "error": self._last_error}
        try:
            if cfg.bridge.backend == "agy" and self._grants is not None:
                home = await asyncio.to_thread(first_login.pending_profile, self._config_manager.data_dir, self._grants)
                if home is not None:
                    account = await self.agy_account()
                    if account.get("state") != "signed_in":
                        raise ValueError("请先在「MCP 接入与队列」登录 Antigravity Bot 账号。")
                    await asyncio.to_thread(
                        first_login.provision, home, cfg, self._resolve_default_mcp_url(cfg), self._grants,
                    )
            bridge_cfg = await asyncio.to_thread(self._build_bridge_config_sync, cfg)
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("启动内置无头桥接器失败: %s", exc)
            return {"ok": False, "error": self._last_error}

        sup = AgyBridgeSupervisor(
            bridge_cfg,
            is_rotation_deferred=self._is_rotation_deferred,
            on_session_rotated=self._on_session_rotated,
            on_cancel_batch=self._mcp_server.cancel_bridge_turn if self._mcp_server is not None else None,
        )
        ok_lock, lock_err = await asyncio.to_thread(sup.acquire_instance_lock)
        if not ok_lock:
            self._last_error = lock_err
            logger.warning("启动内置无头桥接器被实例锁阻止: %s", lock_err)
            return {"ok": False, "error": lock_err}

        self._supervisor = sup
        self._started_at = time.time()
        self._last_error = ""
        self._active_sig = self._structural_signature(cfg)
        self._task = asyncio.create_task(self._run_supervisor(sup), name="bridge.embedded")
        logger.info(
            "已启动内置 %s 无头值守桥接器 (model=%s, mcp_url=%s)",
            bridge_cfg.backend,
            bridge_cfg.model,
            bridge_cfg.mcp_url,
        )
        return {"ok": True, "model": bridge_cfg.model}

    async def _wait_for_active_turns_briefly(self, sup: AgyBridgeSupervisor, max_wait_s: float = 4.0) -> None:
        deadline = time.monotonic() + max_wait_s
        while time.monotonic() < deadline:
            if not any(w.state == "thinking" for w in list(sup.workers.values())):
                return
            await asyncio.sleep(0.25)

    async def _stop_locked(self, *, wait_turns: bool = False) -> Dict[str, Any]:
        task = self._task
        sup = self._supervisor
        if wait_turns and sup is not None:
            await self._wait_for_active_turns_briefly(sup, max_wait_s=4.0)
        self._task = None
        self._supervisor = None
        self._active_sig = None
        if sup is not None:
            try:
                await sup.stop(grace_seconds=1.5)
            except Exception as exc:
                logger.warning("停止内置 agy 桥接器异常: %s", exc)
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=6.0)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception as exc:
                logger.debug("等待内置桥接任务结束异常: %s", exc)
        logger.info("内置 agy 无头值守桥接器已停止")
        return {"ok": True}

    async def start(self) -> Dict[str, Any]:
        async with self._lock:
            return await self._start_locked()

    async def _run_supervisor(self, sup: AgyBridgeSupervisor) -> None:
        try:
            await sup.run_forever()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("内置 agy 无头桥接器异常退出: %s", exc)
        finally:
            if self._supervisor is sup:
                await sup.stop(grace_seconds=1.5)

    async def stop(self) -> Dict[str, Any]:
        async with self._lock:
            return await self._stop_locked(wait_turns=False)

    async def reload(self) -> Dict[str, Any]:
        async with self._lock:
            await self._stop_locked(wait_turns=True)
            return await self._start_locked()

    async def on_config_reload(self, cfg: AppConfig) -> None:
        async with self._lock:
            prev_enabled = self._last_cfg_enabled
            cur_enabled = bool(cfg.bridge.enabled)
            self._last_cfg_enabled = cur_enabled

            # Always stop if MCP server itself was disabled.
            if not cfg.server.mcp_enabled:
                if self.is_running:
                    await self._stop_locked(wait_turns=False)
                return

            # Only auto-stop/start when bridge.enabled actually toggled; preserve manual WebUI start/stop state.
            if not cur_enabled:
                if prev_enabled and self.is_running:
                    await self._stop_locked(wait_turns=True)
                elif self.is_running:
                    await self._apply_running_config_locked(cfg)
                return

            if not self.is_running:
                if not prev_enabled:
                    await self._start_locked()
                return

            await self._apply_running_config_locked(cfg)

    async def _apply_running_config_locked(self, cfg: AppConfig) -> None:
        new_sig = self._structural_signature(cfg)
        if new_sig != self._active_sig:
            await self._stop_locked(wait_turns=True)
            await self._start_locked()
            return

        # Hot-update numeric thresholds in-place without dropping active agy sessions
        sup = self._supervisor
        if sup is not None:
            b = cfg.bridge
            if b.backend == "codex":
                sup.config.effort = b.codex_effort
            sup.config.wait_timeout_seconds = float(b.wait_timeout_seconds)
            sup.config.turn_timeout_seconds = float(b.turn_timeout_seconds)
            sup.config.turn_idle_timeout_seconds = float(b.turn_idle_timeout_seconds)
            sup.config.max_turns_per_session = int(b.max_turns_per_session)
            sup.config.soft_rotate_context_tokens = int(b.soft_rotate_context_tokens)
            sup.config.soft_rotate_idle_seconds = float(b.soft_rotate_idle_seconds)
            sup.config.max_context_tokens = int(b.max_context_tokens)
            sup.config.max_idle_rotate_seconds = float(b.max_idle_rotate_seconds)
            sup.schedule_status_write()

    async def cancel_turn(self, session_id: str, batch_id: str, attempt: int) -> bool:
        sup = self._supervisor
        if sup is None or not self.is_running:
            return False
        worker = sup.workers.get(session_id)
        return worker is not None and worker.request_cancel(batch_id, attempt)

    async def rotate_channel(self, session_id: str) -> Dict[str, Any]:
        sup = self._supervisor
        if sup is None or not self.is_running:
            return {"ok": False, "error": "内置无头桥接器当前未运行"}
        worker = sup.workers.get(session_id.strip())
        if worker is None:
            return {"ok": False, "error": f"未找到正在值守的频道: {session_id}"}
        mode = await worker.request_rotate("manual_webui")
        return {"ok": True, "session_id": session_id, "deferred": mode == "deferred"}

    async def codex_identity(self, *, login: bool = False, quota: bool = False) -> Dict[str, Any]:
        if self._codex_login_lock.locked():
            return {"state": "pending"}
        try:
            if login:
                async with self._codex_login_lock:
                    if not await codex_login():
                        return {"state": "error", "message": "Codex 授权未完成，请检查浏览器提示。"}
            return await codex_account(models=not quota, quota=quota)
        except LoginRequired:
            return {"state": "signed_out", "message": "Codex 登录已失效，请重新登录。"}
        except FileNotFoundError:
            return {"state": "disabled", "message": "未找到 Codex CLI，请先安装。"}
        except (TimeoutError, OSError, RuntimeError, ValueError, KeyError):
            if quota:
                return {"state": "error", "message": "暂时无法读取 Codex 额度，请稍后刷新。"}
            return {"state": "error", "message": "无法核实 Bot 的 Codex 账号或模型列表，请检查登录和网络。"}

    async def agy_account(self, *, login: bool = False, quota: bool = False) -> Dict[str, Any]:
        """Only the isolated Bot may open OAuth. Never return CLI output or an authorization URL."""
        if self._login_lock.locked():
            return {"state": "pending"}
        try:
            home = isolated_agy_home()
            if home is None and not quota and first_login.new_profile_available():
                if not login:
                    return {"state": "signed_out", "message": "首次登录将创建独立 Bot 目录。启用值守时会按允许的私聊和群配置本机 MCP 授权。"}
                home = first_login.create_profile(self._config_manager.data_dir)
            env = build_agy_subprocess_env()
        except (RuntimeError, OSError):
            return {"state": "disabled"}
        if home is None or env.get("USERPROFILE") != str(home) or env.get("AGY_UNIFIED_LOGIN") != "false":
            return {"state": "disabled"}
        exe = resolve_agy_executable(self._config_manager.config.bridge.agy_executable)

        async def run(*args: str, timeout: float) -> tuple[int, str]:
            proc = await asyncio.create_subprocess_exec(
                exe, *args, cwd=home, env=env,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                **windows_no_window_kwargs(),
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            finally:
                if proc.returncode is None:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    await proc.wait()
            raw = out if quota else out + b"\n" + err
            return proc.returncode or 0, raw.decode("utf-8", errors="replace")

        try:
            if quota:
                code, text = await run("usage", timeout=40)
                windows = _parse_agy_usage(text) if code == 0 else []
                if not windows:
                    return {"state": "error", "message": "暂时无法读取 Antigravity 额度，请稍后刷新。"}
                return {"state": "ok", "windows": windows, "checked": time.time()}
            if login:
                async with self._login_lock:
                    code, _ = await run("login", timeout=300)
                    if code:
                        return {"state": "error", "message": "Google 授权未完成，请检查浏览器里的提示。"}
                    async with self._models_lock:
                        self._cached_models.clear()
                        self._cached_models_at = 0.0
                    return self._parse_agy_status(*await run("login", "--status", timeout=20))
            return self._parse_agy_status(*await run("login", "--status", timeout=20))
        except TimeoutError:
            if quota:
                return {"state": "error", "message": "Antigravity 额度查询超时，请稍后刷新。"}
            return {"state": "error", "message": "登录或状态查询超时，请刷新账号状态。"}
        except OSError:
            return {"state": "error", "message": "无法运行 agy，请检查安装路径。"}

    @staticmethod
    def _parse_agy_status(code: int, output: str) -> Dict[str, str]:
        if code:
            if "not signed in" in output.lower():
                return {"state": "signed_out"}
            return {"state": "error", "message": "暂时无法核实登录状态，请稍后刷新。"}
        match = re.search(r"Signed in as\s+([^\s@]+)@", output, re.IGNORECASE)
        name = match.group(1) if match else ""
        masked = name[:2] + "***" + name[-2:] if len(name) > 4 else (name[:1] + "***" if name else "")
        return {"state": "signed_in", "account": masked}

    async def list_agy_models(self, *, force_refresh: bool = False) -> Dict[str, Any]:
        async with self._models_lock:
            exe = resolve_agy_executable(self._config_manager.config.bridge.agy_executable)
            now = time.monotonic()
            if not force_refresh and self._cached_models and (now - self._cached_models_at) < 300.0:
                return {"ok": True, "models": list(self._cached_models), "agy_executable": exe, "cached": True}
            proc: Optional[asyncio.subprocess.Process] = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    exe,
                    "models",
                    env=build_agy_subprocess_env(),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    **windows_no_window_kwargs(),
                )
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
                stdout_txt = stdout_b.decode("utf-8", errors="replace")
                stderr_txt = stderr_b.decode("utf-8", errors="replace").strip()
                if proc.returncode != 0:
                    return {
                        "ok": False,
                        "models": list(self._cached_models),
                        "agy_executable": exe,
                        "error": stderr_txt or f"agy models 退出码 {proc.returncode}",
                    }
                parsed = _parse_agy_models_output(stdout_txt)
                self._cached_models = parsed
                self._cached_models_at = time.monotonic()
                return {"ok": True, "models": parsed, "agy_executable": exe, "cached": False}
            except FileNotFoundError:
                return {
                    "ok": False,
                    "models": list(self._cached_models),
                    "agy_executable": exe,
                    "error": f"未找到 agy 可执行文件: {exe}",
                }
            except asyncio.TimeoutError:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                return {
                    "ok": False,
                    "models": list(self._cached_models),
                    "agy_executable": exe,
                    "error": "拉取 agy models 超时 (20s)",
                }
            except Exception as exc:
                if proc is not None and proc.returncode is None:
                    try:
                        proc.kill()
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=1.0)
                    except asyncio.TimeoutError:
                        pass
                return {
                    "ok": False,
                    "models": list(self._cached_models),
                    "agy_executable": exe,
                    "error": str(exc),
                }

    def _session_name_map_sync(self, sids: List[str]) -> Dict[str, str]:
        if not sids:
            return {}
        with self._db.session(auto_commit=False) as session:
            stmt = select(ChatSessionRecord).where(ChatSessionRecord.session_id.in_(sids))  # type: ignore[union-attr]
            return {r.session_id: (r.display_name or r.session_id) for r in session.exec(stmt).all()}

    def status_sync(self, *, include_sensitive_paths: bool = True) -> Dict[str, Any]:
        cfg = self._config_manager.config
        b = cfg.bridge
        sup = self._supervisor
        running = self.is_running
        channels_out: List[Dict[str, Any]] = []
        tot_in = 0
        tot_cache = 0
        tot_out = 0
        tot_think = 0
        tot_turns = 0

        if sup is not None:
            worker_items = sorted(list(sup.workers.items()), key=lambda kv: kv[0])
            sids = [sid for sid, _w in worker_items]
            name_map = self._session_name_map_sync(sids)
            for sid, worker in worker_items:
                snap = worker.snapshot()
                snap["display_name"] = name_map.get(sid, sid)
                channels_out.append(snap)
                tot_in += int(snap.get("cum_input_tokens") or 0)
                tot_cache += int(snap.get("cum_cache_read_tokens") or 0)
                tot_out += int(snap.get("cum_output_tokens") or 0)
                tot_think += int(snap.get("cum_thinking_tokens") or 0)
                tot_turns += int(snap.get("turns_total") or 0)

        denom = tot_in + tot_cache
        cache_rate = round(tot_cache / denom, 4) if denom > 0 else 0.0
        effective_error = self._last_error or (sup.last_discovery_error if sup is not None else "")
        out: Dict[str, Any] = {
            "enabled": bool(b.enabled),
            "running": running,
            "backend": sup.config.backend if sup is not None else b.backend,
            "model": sup.config.model if sup is not None else (b.codex_model if b.backend == "codex" else b.model),
            "effort": sup.config.effort if sup is not None else (b.codex_effort if b.backend == "codex" else b.effort),
            "started_at": self._started_at if running else None,
            "last_error": effective_error,
            "max_turns_per_session": int(b.max_turns_per_session),
            "soft_rotate_context_tokens": int(b.soft_rotate_context_tokens),
            "soft_rotate_idle_seconds": float(b.soft_rotate_idle_seconds),
            "max_context_tokens": int(b.max_context_tokens),
            "max_idle_rotate_seconds": float(b.max_idle_rotate_seconds),
            "totals": {
                "turns": tot_turns,
                "input_tokens": tot_in,
                "cache_read_tokens": tot_cache,
                "output_tokens": tot_out,
                "thinking_tokens": tot_think,
                "cache_hit_rate": cache_rate,
            },
            "channels": channels_out,
        }
        if include_sensitive_paths:
            out["agy_executable"] = resolve_agy_executable(b.agy_executable)
        return out
