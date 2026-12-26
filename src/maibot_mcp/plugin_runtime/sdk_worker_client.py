"""Host-side supervisor for isolated per-plugin maibot_sdk v2 worker subprocesses."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional
from uuid import uuid4

import asyncio
import json
import os
import shutil
import subprocess
import sys
import time

from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.win_process import WindowsJobHandle, windows_no_window_kwargs

from .contracts import PluginCommandSpec, PluginToolSpec

logger = get_logger("plugin_runtime.sdk_worker")

MAX_RPC_FRAME_BYTES = 25 * 1024 * 1024
DEFAULT_SDK_PACKAGE = "maibot-plugin-sdk>=2.23.0"
_BOOTSTRAP_SCRIPT = Path(__file__).resolve().with_name("sdk_worker_bootstrap.py")

HostCapHandler = Callable[[str, str, Dict[str, Any]], Awaitable[Dict[str, Any]]]
_WindowsJobHandle = WindowsJobHandle


def ensure_plugin_venv_sync(
    *,
    plugin_dir: Path,
    venv_dir: Path,
    manifest_dependencies: List[Dict[str, Any]],
) -> Path:
    """Create or reuse a per-plugin isolated uv venv with unmodified official maibot-plugin-sdk + manifest deps."""
    py_exe = venv_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    marker_file = venv_dir / ".deps_stamp.json"

    req_pkgs: List[str] = [DEFAULT_SDK_PACKAGE]
    for dep in manifest_dependencies:
        if not isinstance(dep, dict):
            continue
        if str(dep.get("type") or "python_package").strip().lower() != "python_package":
            continue
        name = str(dep.get("name") or "").strip()
        spec = str(dep.get("version_spec") or "").strip()
        if not name or name.lower() in {"maibot-plugin-sdk", "maibot_sdk"}:
            continue
        req_pkgs.append(f"{name}{spec}" if spec else name)

    desired_stamp = {"packages": sorted(set(req_pkgs)), "py": f"{sys.version_info.major}.{sys.version_info.minor}"}
    if py_exe.is_file() and marker_file.is_file():
        try:
            if json.loads(marker_file.read_text(encoding="utf-8")) == desired_stamp:
                return py_exe
        except Exception:
            pass

    uv_bin = shutil.which("uv")
    if not uv_bin:
        raise RuntimeError("未找到 uv 命令，无法为市场插件创建独立虚拟环境")

    venv_dir.parent.mkdir(parents=True, exist_ok=True)
    if not py_exe.is_file():
        res = subprocess.run(
            [uv_bin, "venv", str(venv_dir), "--python", sys.executable],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            **windows_no_window_kwargs(),
        )
        if res.returncode != 0:
            raise RuntimeError(f"创建插件独立 venv 失败: {(res.stderr or res.stdout)[-400:]}")

    res_pip = subprocess.run(
        [uv_bin, "pip", "install", "--python", str(py_exe), *desired_stamp["packages"]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        **windows_no_window_kwargs(),
    )
    if res_pip.returncode != 0:
        raise RuntimeError(f"安装插件依赖失败 ({', '.join(desired_stamp['packages'])}): {(res_pip.stderr or res_pip.stdout)[-500:]}")

    marker_file.write_text(json.dumps(desired_stamp, ensure_ascii=False, indent=2), encoding="utf-8")
    return py_exe


@dataclass(slots=True)
class WorkerHandshake:
    plugin_id: str
    version: str
    commands: List[PluginCommandSpec] = field(default_factory=list)
    tools: List[PluginToolSpec] = field(default_factory=list)
    config_data: Dict[str, Any] = field(default_factory=dict)
    config_schema: Dict[str, Any] = field(default_factory=dict)


class SdkPluginWorker:
    """Manages one isolated subprocess running an unmodified maibot_sdk v2 plugin."""

    def __init__(
        self,
        *,
        plugin_id: str,
        plugin_dir: Path,
        data_dir: Path,
        runtime_dir: Path,
        python_executable: Path,
        cap_handler: HostCapHandler,
        startup_timeout: float = 25.0,
    ) -> None:
        self.plugin_id = plugin_id
        self.plugin_dir = plugin_dir.resolve()
        self.data_dir = data_dir.resolve()
        self.runtime_dir = runtime_dir.resolve()
        self.python_executable = python_executable
        self._cap_handler = cap_handler
        self._startup_timeout = startup_timeout

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._job: Optional[_WindowsJobHandle] = None
        self._stdout_task: Optional[asyncio.Task[None]] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._write_lock = asyncio.Lock()
        self._pending: Dict[str, asyncio.Future[Any]] = {}
        self._ready_future: Optional[asyncio.Future[WorkerHandshake]] = None
        self._bg_cap_tasks: set[asyncio.Task[None]] = set()
        self._stderr_logs: Deque[str] = deque(maxlen=150)
        self._handshake: Optional[WorkerHandshake] = None
        self._started_at: float = 0.0
        self._last_error: str = ""

    @property
    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    @property
    def handshake(self) -> Optional[WorkerHandshake]:
        return self._handshake

    @property
    def last_error(self) -> str:
        return self._last_error

    def recent_logs(self, limit: int = 80) -> List[str]:
        items = list(self._stderr_logs)
        return items[-limit:] if limit > 0 else items

    def _clean_env(self) -> Dict[str, str]:
        keep_keys = {
            "SYSTEMROOT",
            "WINDIR",
            "COMSPEC",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "HOMEDRIVE",
            "HOMEPATH",
            "HOME",
            "PATH",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
            "SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
            "LANG",
            "LC_ALL",
        }
        env = {k: v for k, v in os.environ.items() if k in keep_keys}
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUNBUFFERED"] = "1"
        return env

    async def start(self) -> WorkerHandshake:
        if self.is_alive and self._handshake is not None:
            return self._handshake

        self._last_error = ""
        loop = asyncio.get_running_loop()
        self._ready_future = loop.create_future()
        self._job = _WindowsJobHandle()

        self._proc = await asyncio.create_subprocess_exec(
            str(self.python_executable),
            "-u",
            str(_BOOTSTRAP_SCRIPT),
            str(self.plugin_dir),
            str(self.data_dir),
            str(self.runtime_dir),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.plugin_dir),
            env=self._clean_env(),
            limit=MAX_RPC_FRAME_BYTES,
            **windows_no_window_kwargs(),
        )
        if self._proc.pid is not None:
            self._job.assign_pid(self._proc.pid)

        self._started_at = time.time()
        self._stdout_task = asyncio.create_task(self._read_stdout_loop(), name=f"plugin.worker.out.{self.plugin_id}")
        self._stderr_task = asyncio.create_task(self._read_stderr_loop(), name=f"plugin.worker.err.{self.plugin_id}")

        try:
            hs = await asyncio.wait_for(self._ready_future, timeout=self._startup_timeout)
            self._handshake = hs
            return hs
        except Exception as exc:
            self._last_error = str(exc)
            await self.stop()
            raise RuntimeError(f"插件 {self.plugin_id} worker 启动失败: {exc}") from exc

    async def stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                await self._send_rpc_request({"op": "shutdown"}, timeout=3.0)
            except Exception:
                pass
            if proc.stdin is not None and not proc.stdin.is_closing():
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass

        for task in (self._stdout_task, self._stderr_task, *list(self._bg_cap_tasks)):
            if task is not None and not task.done():
                task.cancel()
        tasks_to_await = [t for t in (self._stdout_task, self._stderr_task, *list(self._bg_cap_tasks)) if t is not None]
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)

        self._stdout_task = None
        self._stderr_task = None
        self._bg_cap_tasks.clear()
        self._proc = None

        if self._job is not None:
            self._job.close()
            self._job = None

        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(f"插件 {self.plugin_id} worker 已停止"))
        self._pending.clear()
        if self._ready_future is not None and not self._ready_future.done():
            self._ready_future.set_exception(RuntimeError(f"插件 {self.plugin_id} worker 已停止"))

    async def _write_frame(self, frame: Dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise RuntimeError(f"插件 {self.plugin_id} worker 未运行")
        raw = (json.dumps(frame, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(raw) > MAX_RPC_FRAME_BYTES:
            raise ValueError("发往 worker 的 RPC 帧超出上限")
        async with self._write_lock:
            proc.stdin.write(raw)
            await proc.stdin.drain()

    async def _send_rpc_request(
        self,
        body: Dict[str, Any],
        *,
        req_id: Optional[str] = None,
        timeout: float = 30.0,
    ) -> Any:
        rid = req_id or f"w_{uuid4().hex[:12]}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._pending[rid] = fut
        try:
            await self._write_frame({"type": "request", "id": rid, **body})
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(rid, None)

    async def invoke_command(
        self,
        *,
        call_id: str,
        command_name: str,
        kwargs: Dict[str, Any],
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        res = await self._send_rpc_request(
            {"op": "invoke_command", "name": command_name, "kwargs": kwargs},
            req_id=call_id,
            timeout=timeout,
        )
        return res if isinstance(res, dict) else {"handled": bool(res), "message": "", "block_level": 0}

    async def invoke_tool(
        self,
        *,
        call_id: str,
        tool_name: str,
        kwargs: Dict[str, Any],
        timeout: float = 45.0,
    ) -> Any:
        return await self._send_rpc_request(
            {"op": "invoke_tool", "name": tool_name, "kwargs": kwargs},
            req_id=call_id,
            timeout=timeout,
        )

    async def validate_config(self, config_data: Dict[str, Any], *, timeout: float = 10.0) -> Dict[str, Any]:
        res = await self._send_rpc_request({"op": "validate_config", "config": config_data}, timeout=timeout)
        if isinstance(res, dict) and isinstance(res.get("config"), dict):
            return res["config"]
        return config_data

    async def _handle_host_call(self, msg: Dict[str, Any]) -> None:
        req_id = str(msg.get("id") or "")
        call_id = str(msg.get("call_id") or "")
        method = str(msg.get("method") or "")
        payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else {}
        try:
            if method != "cap.call":
                raise PermissionError(f"不支持的宿主 RPC 方法: {method}")
            capability = str(payload.get("capability") or "").strip()
            args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            res = await self._cap_handler(call_id, capability, args)
            await self._write_frame({"type": "host_response", "id": req_id, "ok": True, "result": res})
        except Exception as exc:
            await self._write_frame({"type": "host_response", "id": req_id, "ok": False, "error": str(exc)})

    async def _read_stdout_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line.decode("utf-8"))
                except Exception as exc:
                    self._stderr_logs.append(f"[host-proto-decode-error] {exc}")
                    continue
                mtype = msg.get("type")
                if mtype == "ready":
                    hs = self._parse_handshake(msg)
                    if self._ready_future is not None and not self._ready_future.done():
                        self._ready_future.set_result(hs)
                elif mtype == "boot_error":
                    err = str(msg.get("error") or "worker boot error")
                    self._last_error = err
                    if self._ready_future is not None and not self._ready_future.done():
                        self._ready_future.set_exception(RuntimeError(err))
                elif mtype == "response":
                    rid = str(msg.get("id") or "")
                    fut = self._pending.get(rid)
                    if fut is not None and not fut.done():
                        if msg.get("ok"):
                            fut.set_result(msg.get("result"))
                        else:
                            fut.set_exception(RuntimeError(str(msg.get("error") or "worker error")))
                elif mtype == "host_call":
                    task = asyncio.create_task(self._handle_host_call(msg))
                    self._bg_cap_tasks.add(task)
                    task.add_done_callback(self._bg_cap_tasks.discard)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._last_error = str(exc)
            logger.warning("插件 %s worker 协议读取异常: %s", self.plugin_id, exc)
        finally:
            tail_err = "; ".join(list(self._stderr_logs)[-3:]) if self._stderr_logs else "worker 意外退出"
            if self._ready_future is not None and not self._ready_future.done():
                self._ready_future.set_exception(RuntimeError(self._last_error or tail_err))
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(RuntimeError(f"插件 {self.plugin_id} worker 已退出: {tail_err}"))

    async def _read_stderr_loop(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    self._stderr_logs.append(text)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    def _parse_handshake(self, msg: Dict[str, Any]) -> WorkerHandshake:
        pid = str(msg.get("plugin_id") or self.plugin_id)
        cmds: List[PluginCommandSpec] = []
        for raw_c in msg.get("commands") or []:
            if not isinstance(raw_c, dict) or not raw_c.get("name"):
                continue
            cmds.append(
                PluginCommandSpec(
                    plugin_id=pid,
                    name=str(raw_c["name"]),
                    pattern=str(raw_c.get("pattern") or ""),
                    description=str(raw_c.get("description") or ""),
                    usage=str(raw_c.get("usage") or ""),
                    examples=tuple(str(x) for x in (raw_c.get("examples") or [])),
                    aliases=tuple(str(x) for x in (raw_c.get("aliases") or [])),
                )
            )
        tools: List[PluginToolSpec] = []
        for raw_t in msg.get("tools") or []:
            if not isinstance(raw_t, dict) or not raw_t.get("name"):
                continue
            scope = str(raw_t.get("chat_scope") or "all").strip().lower()
            if scope not in ("all", "group", "private"):
                scope = "all"
            tools.append(
                PluginToolSpec(
                    plugin_id=pid,
                    name=str(raw_t["name"]),
                    description=str(raw_t.get("description") or ""),
                    brief_description=str(raw_t.get("brief_description") or ""),
                    parameters_schema=(
                        raw_t["parameters_schema"]
                        if isinstance(raw_t.get("parameters_schema"), dict)
                        else {"type": "object", "properties": {}, "additionalProperties": False}
                    ),
                    chat_scope=scope,  # type: ignore[arg-type]
                    has_side_effects=True,
                    requires_session=True,
                )
            )
        return WorkerHandshake(
            plugin_id=pid,
            version=str(msg.get("version") or "0.0.0"),
            commands=cmds,
            tools=tools,
            config_data=msg.get("config_data") if isinstance(msg.get("config_data"), dict) else {},
            config_schema=msg.get("config_schema") if isinstance(msg.get("config_schema"), dict) else {},
        )
