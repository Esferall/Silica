"""Persistent Antigravity CLI (agy) stream-json subprocess manager for one channel."""

from __future__ import annotations

from maibot_mcp.plugin_runtime.native import agent_features

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import asyncio
import json
import os
import re
import sys
import threading
import time

from maibot_mcp.core.local_dir_security import check_forbidden_local_dir_path, is_link_or_junction
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.win_process import WindowsJobHandle, is_pid_running, windows_no_window_kwargs
from maibot_mcp.media.tts import session_voice_cache_slug

from .turn_progress import current_turn
from .turn_hook import install_turn_settle_hook, reset_turn_settle_state

logger = get_logger("bridge.agy")

_STREAM_BUFFER_LIMIT = 8 * 1024 * 1024  # 8 MiB per NDJSON line
_CONVERSATION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_INFLIGHT_STORE_LOCK = threading.Lock()
_MCP_ERROR_HINTS = (
    "connection refused",
    "session not found",
    "mcp server",
    "broken pipe",
    "eof",
    "connecterror",
    "remoteprotocolerror",
    "502 bad gateway",
    "503 service unavailable",
)


def resolve_agy_executable(explicit_path: str = "") -> str:
    """Resolve agy CLI binary path across explicit flag, PATH, and standard Windows install location."""
    if explicit_path.strip():
        return explicit_path.strip()
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        win_candidate = Path(local_app_data) / "agy" / "bin" / "agy.exe"
        if win_candidate.is_file():
            return str(win_candidate)
    return "agy"


def inflight_conversations_path(data_dir: Path) -> Path:
    return data_dir.resolve() / "agy_bridge" / "inflight_conversations.json"


def _read_inflight_map_locked(path: Path) -> Dict[str, Dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for cid, entry in raw.items():
        if isinstance(cid, str) and _CONVERSATION_UUID_RE.match(cid.strip()) and isinstance(entry, dict):
            out[cid.strip().lower()] = dict(entry)
    return out


def _write_inflight_map_locked(path: Path, data: Dict[str, Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass


def record_inflight_conversation(
    data_dir: Path,
    conversation_id: str,
    *,
    session_id: str = "",
    pid: int = 0,
) -> None:
    """Persist an in-flight headless agy conversation ID so hard crashes can clean it on restart."""
    cid = (conversation_id or "").strip().lower()
    if not _CONVERSATION_UUID_RE.match(cid):
        return
    path = inflight_conversations_path(data_dir)
    with _INFLIGHT_STORE_LOCK:
        items = _read_inflight_map_locked(path)
        items[cid] = {
            "session_id": session_id,
            "pid": int(pid or 0),
            "updated_at": time.time(),
        }
        try:
            _write_inflight_map_locked(path, items)
        except OSError as exc:
            logger.debug("写入 inflight_conversations.json 失败: %s", exc)


def clear_inflight_conversation(data_dir: Path, conversation_id: str) -> None:
    """Remove a completed or cleaned headless agy conversation ID from the in-flight ledger."""
    cid = (conversation_id or "").strip().lower()
    if not cid:
        return
    path = inflight_conversations_path(data_dir)
    with _INFLIGHT_STORE_LOCK:
        if not path.is_file():
            return
        items = _read_inflight_map_locked(path)
        if cid not in items:
            return
        items.pop(cid, None)
        try:
            _write_inflight_map_locked(path, items)
        except OSError as exc:
            logger.debug("更新 inflight_conversations.json 失败: %s", exc)


async def clean_agy_conversation(
    agy_executable: str,
    conversation_id: str,
    *,
    timeout_seconds: float = 12.0,
) -> Tuple[bool, str]:
    """Delete one interrupted headless agy conversation via the official `agy conversations clean` CLI."""
    cid = (conversation_id or "").strip().lower()
    if not _CONVERSATION_UUID_RE.match(cid):
        return False, f"非法 conversation_id: {conversation_id!r}"
    proc: Optional[asyncio.subprocess.Process] = None
    try:
        proc = await asyncio.create_subprocess_exec(
            agy_executable,
            "conversations",
            "clean",
            "--yes",
            cid,
            env=build_agy_subprocess_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **windows_no_window_kwargs(),
        )
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=max(2.0, float(timeout_seconds)))
        out_txt = (stdout_b or b"").decode("utf-8", errors="replace").strip()
        err_txt = (stderr_b or b"").decode("utf-8", errors="replace").strip()
        combined = " | ".join(part for part in (out_txt, err_txt) if part)
        if proc.returncode == 0 or "not found" in combined.lower():
            return True, combined or "ok"
        return False, combined or f"exit={proc.returncode}"
    except FileNotFoundError:
        return False, f"未找到 agy 可执行文件: {agy_executable}"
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
        return False, f"agy conversations clean 超时 ({timeout_seconds:.0f}s)"
    except Exception as exc:
        return False, str(exc)


async def sweep_orphaned_inflight_conversations(data_dir: Path, agy_executable: str) -> List[str]:
    """Clean up headless agy conversations left in-flight by a previous hard-killed bridge process."""
    path = inflight_conversations_path(data_dir)

    def _collect_stale() -> List[Tuple[str, str]]:
        with _INFLIGHT_STORE_LOCK:
            items = _read_inflight_map_locked(path)
        stale: List[Tuple[str, str]] = []
        for cid, meta in items.items():
            pid = int(meta.get("pid") or 0)
            if pid > 0 and is_pid_running(pid):
                continue
            stale.append((cid, str(meta.get("session_id") or "")))
        return stale

    stale_items = await asyncio.to_thread(_collect_stale)
    if not stale_items:
        return []

    cleaned: List[str] = []
    for cid, sid in stale_items:
        ok, detail = await clean_agy_conversation(agy_executable, cid, timeout_seconds=12.0)
        if ok:
            await asyncio.to_thread(clear_inflight_conversation, data_dir, cid)
            cleaned.append(cid)
            logger.info("启动巡检已清理上次异常中断的无头 agy 会话 (session=%s, cid=%s)", sid or "unknown", cid)
        else:
            logger.warning("启动巡检清理中断 agy 会话失败 (session=%s, cid=%s): %s", sid or "unknown", cid, detail)
    return cleaned


def isolated_agy_home() -> Optional[Path]:
    """Use the local user's explicit opt-in, independent of the worker's cwd."""
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        return None
    root = Path(local) / "maibot-mcp-agy"
    if not (root / "isolated-login.enabled").is_file():
        return None
    home = root / "bot-profile"
    if not home.is_absolute() or not home.is_dir() or any(
        is_link_or_junction(path) for path in (root, home, home / ".gemini")
    ):
        raise RuntimeError(f"Bot 独立登录目录缺失或为链接，已阻止回退至桌面账号：{home}")
    return home


def build_agy_subprocess_env() -> Dict[str, str]:
    """Build subprocess env for headless agy workers with auto-update disabled.

    On Windows, agy's 15-minute auto-updater (`auto_updater_windows.go`) spawns
    `agy.exe --bg-updater` with `DETACHED_PROCESS` (without `CREATE_NO_WINDOW`),
    whose child process allocates a brief visible `conhost.exe` console window.
    `AGY_CLI_DISABLE_AUTO_UPDATE=true` short-circuits that updater before spawn.
    """
    env = dict(os.environ)
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    home = isolated_agy_home()
    if home is not None:
        # On Windows the unified session file is only a marker. The credential
        # is shared across homes, so the Bot must use CLI-specific OAuth.
        env["USERPROFILE"] = env["HOME"] = str(home)
        env["AGY_UNIFIED_LOGIN"] = "false"
    return env


def default_agy_workspace_root() -> Path:
    """Return an isolated workspace root outside any git repository so repo GEMINI.md is never loaded."""
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return (Path(local_app_data) / "maibot-mcp-agy" / "workspaces").resolve()
    return (Path.home() / ".cache" / "maibot-mcp-agy" / "workspaces").resolve()


def _posix_path(path: Path) -> str:
    return path.resolve().as_posix()


def _path_permission_variants(path: Path) -> List[str]:
    """Return POSIX path plus drive-less Windows variant so agy path matchers always match."""
    posix = _posix_path(path)
    out = [posix]
    if len(posix) >= 3 and posix[1] == ":" and posix[2] == "/":
        driveless = posix[2:]
        if driveless not in out:
            out.append(driveless)
    return out


def _read_file_rules(paths: Sequence[Path]) -> List[str]:
    rules: List[str] = []
    seen: set[str] = set()
    for p in paths:
        for variant in _path_permission_variants(p):
            rule = f"read_file({variant})"
            if rule not in seen:
                seen.add(rule)
                rules.append(rule)
    return rules


def _sensitive_read_deny_paths(data_dir: Optional[Path], root_dir: Optional[Path] = None) -> List[Path]:
    deny_paths: List[Path] = [Path.home() / ".gemini"]
    home = isolated_agy_home()
    if home is not None:
        deny_paths.append(home / ".gemini")
    if data_dir is not None:
        resolved_data = data_dir.resolve()
        eff_root = root_dir.resolve() if root_dir is not None else resolved_data.parent
        deny_paths.extend(
            [
                eff_root / "config",
                eff_root / "src",
                eff_root / ".silica-local",
                eff_root / "logs",
                *(resolved_data / path for f in agent_features() for path in f.protected_paths),
                resolved_data / "webui_auth.json",
                resolved_data / "app.sqlite3",
                resolved_data / "app.sqlite3-wal",
                resolved_data / "app.sqlite3-shm",
            ]
        )
    return deny_paths


def build_scoped_settings(
    data_dir: Path,
    *,
    workspace_dir: Optional[Path] = None,
    root_dir: Optional[Path] = None,
    session_id: str = "",
    chat_type: str = "",
    extra_read_dirs: Sequence[Path] = (),
    private_tools: tuple[str, ...] = (),
) -> Dict[str, Any]:
    """Build least-privilege Antigravity CLI permissions for a QQ channel worker."""
    resolved = data_dir.resolve()
    eff_root = root_dir.resolve() if root_dir is not None else resolved.parent
    eff_chat_type = chat_type.strip().lower()
    if eff_chat_type not in ("group", "private"):
        if ":private:" in session_id:
            eff_chat_type = "private"
        elif ":group:" in session_id:
            eff_chat_type = "group"
    allow_dirs: List[Path] = [
        resolved / "media_cache",
        *(resolved / path for f in agent_features() for path in f.preview_dirs),
        resolved / "emojis",
        resolved / "chat_files",
    ]
    if session_id.strip():
        allow_dirs.append(resolved / "voice_cache" / session_voice_cache_slug(session_id))
    authorized_extra_dirs: List[Path] = []
    for extra in extra_read_dirs:
        candidate = Path(extra)
        if not candidate.exists() or is_link_or_junction(candidate) or not candidate.is_dir():
            continue
        if check_forbidden_local_dir_path(candidate, app_root_dir=eff_root) is not None:
            continue
        resolved_extra = candidate.resolve()
        allow_dirs.append(resolved_extra)
        authorized_extra_dirs.append(resolved_extra)
    if workspace_dir is not None:
        allow_dirs.insert(0, workspace_dir.resolve() / "inbound")
    allow_rules = ["mcp(maibot-mcp/*)", *_read_file_rules(allow_dirs)]
    deny_rules = [
        "command(*)",
        "write_file(*)",
        "execute_url(*)",
        "mcp(maibot-mcp/wait_events)",
        "mcp(maibot-mcp/save_memory)",
        "mcp(maibot-mcp/clear_context)",
        "mcp(maibot-mcp/dispatch_reply_task)",
        "mcp(maibot-mcp/stage_batch_notes)",
        "mcp(maibot-mcp/claim_background_tasks)",
        "mcp(maibot-mcp/submit_background_results)",
        "mcp(chrome-devtools/*)",
        "mcp(colab-mcp/*)",
        "mcp(gimp/*)",
        "mcp(mc-companion/*)",
        "mcp(usage-monitor/*)",
        "mcp(gemini-api_gemini-api-docs/*)",
        *_read_file_rules(_sensitive_read_deny_paths(resolved, root_dir=root_dir)),
    ]
    if eff_chat_type == "group":
        deny_rules.extend(
            [
                *(f"mcp(maibot-mcp/{name})" for name in private_tools),
                "mcp(maibot-mcp/list_local_files)",
                "mcp(maibot-mcp/search_local_files)",
                "mcp(maibot-mcp/read_local_file)",
                "mcp(maibot-mcp/write_local_file)",
            ]
        )
    elif eff_chat_type == "private" and not authorized_extra_dirs:
        deny_rules.extend(
            [
                "mcp(maibot-mcp/list_local_files)",
                "mcp(maibot-mcp/search_local_files)",
                "mcp(maibot-mcp/read_local_file)",
                "mcp(maibot-mcp/write_local_file)",
            ]
        )
    return {
        "permissions": {
            "allow": allow_rules,
            "deny": deny_rules,
        }
    }


def build_fallback_settings(
    workspace_dir: Path,
    *,
    data_dir: Optional[Path] = None,
    root_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Build ultra-strict permissions for background learning/memory agy fallback (zero MCP, inbound-only read)."""
    inbound_dir = workspace_dir.resolve() / "inbound"
    allow_rules = _read_file_rules([inbound_dir])
    deny_rules = [
        "command(*)",
        "write_file(*)",
        "execute_url(*)",
        "mcp(*)",
        *_read_file_rules(_sensitive_read_deny_paths(data_dir, root_dir=root_dir)),
    ]
    return {
        "permissions": {
            "allow": allow_rules,
            "deny": deny_rules,
        }
    }


@dataclass
class AgyTurnResult:
    status: str
    response: str = ""
    error: str = ""
    conversation_id: str = ""
    num_turns: int = 0
    duration_seconds: float = 0.0
    usage: Dict[str, int] = field(default_factory=dict)
    turn_usage: Dict[str, int] = field(default_factory=dict)
    last_context_tokens: int = 0
    tools_called: List[Dict[str, Any]] = field(default_factory=list)
    settled_batch: bool = False
    requested_rotation: bool = False
    mcp_connection_error: bool = False
    had_send_error: bool = False
    accepted_batch_ids: List[str] = field(default_factory=list)
    llm_calls: int = 0
    first_tool_elapsed_s: Optional[float] = None


def _parse_json_maybe(raw: Any) -> Optional[Dict[str, Any]]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    idx = text.find("{")
    if idx < 0:
        return None
    try:
        parsed, _end = json.JSONDecoder().raw_decode(text, idx)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


def _inspect_tool_step(
    tool_name: str,
    tool_info: Dict[str, Any],
    *,
    settlement_tools: tuple[str, ...] = (),
    expected_batch_id: str = "",
    accepted_batch_ids: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Inspect one DONE tool step to detect batch settlement, stale recovery, rotation, or MCP transport errors."""
    params = tool_info.get("parameters") if isinstance(tool_info.get("parameters"), dict) else {}
    output_raw = tool_info.get("output")
    error_obj = tool_info.get("error")
    err_msg = ""
    if isinstance(error_obj, dict):
        err_msg = str(error_obj.get("message") or error_obj.get("type") or "")
    elif error_obj:
        err_msg = str(error_obj)

    effective_tool = tool_name
    tool_args: Dict[str, Any] = params
    if tool_name == "call_mcp_tool":
        effective_tool = str(params.get("ToolName") or params.get("tool_name") or tool_name)
        raw_args = params.get("Arguments") if isinstance(params.get("Arguments"), dict) else params.get("arguments")
        if isinstance(raw_args, dict):
            tool_args = raw_args

    valid_batch_ids = {b.strip() for b in (accepted_batch_ids or ()) if str(b or "").strip()}
    if expected_batch_id.strip():
        valid_batch_ids.add(expected_batch_id.strip())

    out_obj = _parse_json_maybe(output_raw)
    settled = False
    rotation = False
    mcp_conn_err = False
    send_error = False
    stale_recovery_batch_id = ""

    if out_obj is not None:
        wait_res = out_obj.get("wait_result") if isinstance(out_obj.get("wait_result"), dict) else None
        if (
            out_obj.get("rotate_context") is True
            or out_obj.get("clear_context_triggered") is True
            or (
                wait_res is not None
                and (wait_res.get("rotate_context") is True or wait_res.get("clear_context_triggered") is True)
            )
        ):
            rotation = True

        arg_bid = str(tool_args.get("batch_id") or "").strip()
        batch_matches = (not valid_batch_ids) or (not arg_bid) or (arg_bid in valid_batch_ids)

        if out_obj.get("stale") is True:
            updated_chat = out_obj.get("updated_chat")
            if isinstance(updated_chat, dict):
                rec_bid = str(updated_chat.get("batch_id") or "").strip()
                if rec_bid:
                    stale_recovery_batch_id = rec_bid

        if batch_matches:
            if out_obj.get("ok") is True or out_obj.get("already_settled") is True:
                if effective_tool in ("execute_reply", "send_and_wait"):
                    settled = True
                elif effective_tool in ("send_voice", *settlement_tools):
                    if out_obj.get("batch_settled") is True or out_obj.get("already_settled") is True:
                        settled = True
                elif effective_tool == "plan_reply":
                    action = str(tool_args.get("action") or "reply").strip().lower()
                    if action in ("silence", "wait") or out_obj.get("already_settled") is True:
                        settled = True
            elif (
                effective_tool in ("execute_reply", "send_and_wait")
                and out_obj.get("ok") is False
                and out_obj.get("stale") is not True
                and isinstance(out_obj.get("send_receipt"), dict)
                and out_obj.get("error")
                and str(out_obj.get("error_type") or "") not in ("sensitive_leak", "draft_leak", "empty_reply")
            ):
                # Server settled the batch and returned a concrete OneBot transport send failure.
                send_error = True
                settled = True

        out_err = str(out_obj.get("error") or "").lower()
        if any(h in out_err for h in _MCP_ERROR_HINTS):
            mcp_conn_err = True

    if err_msg and any(h in err_msg.lower() for h in _MCP_ERROR_HINTS):
        mcp_conn_err = True

    return {
        "tool_name": tool_name,
        "mcp_tool": effective_tool,
        "settled": settled,
        "rotation": rotation,
        "mcp_connection_error": mcp_conn_err,
        "send_error": send_error,
        "stale_recovery_batch_id": stale_recovery_batch_id,
        "error": err_msg,
    }


class AgyStreamSession:
    """Manages one persistent `agy --input-format stream-json --output-format stream-json` process."""

    def __init__(
        self,
        *,
        session_id: str,
        workspace_dir: Path,
        data_dir: Path,
        model: str = "gemini-4-carbon-medium",
        effort: str = "",
        agy_executable: str = "",
        dangerously_skip_permissions: bool = False,
        enable_hook_turn_termination: bool = False,
        extra_read_dirs: Sequence[Path] = (),
        settlement_tools: tuple[str, ...] = (),
        settings_override: Optional[Dict[str, Any]] = None,
        text_only: bool = False,
        command_override: Optional[Sequence[str]] = None,
        on_step: Optional[Callable[[Dict[str, Any]], None]] = None,
        cleanup_interrupted_conversations: Optional[bool] = None,
    ) -> None:
        self.session_id = session_id
        self._private_tools = settlement_tools
        self._settlement_tools = settlement_tools if ":private:" in session_id and not text_only else ()
        self.workspace_dir = workspace_dir.resolve()
        self.data_dir = data_dir.resolve()
        self.model = model
        self.effort = effort.strip()
        self.agy_executable = resolve_agy_executable(agy_executable)
        self.dangerously_skip_permissions = dangerously_skip_permissions
        self.enable_hook_turn_termination = bool(enable_hook_turn_termination)
        self._extra_read_dirs: List[Path] = [Path(p) for p in extra_read_dirs]
        self._settings_override = settings_override
        self._text_only = text_only
        if text_only:
            self.dangerously_skip_permissions = False
            self.enable_hook_turn_termination = False
            self._settings_override = {
                "permissions": {"allow": [], "deny": [
                    "command(*)", "read_file(*)", "write_file(*)", "execute_url(*)", "mcp(*)",
                ]},
            }
        self._command_override = list(command_override) if command_override is not None else None
        self._on_step = on_step
        self._cleanup_interrupted = (
            bool(cleanup_interrupted_conversations)
            if cleanup_interrupted_conversations is not None
            else (self._command_override is None)
        )

        self._proc: Optional[asyncio.subprocess.Process] = None
        self._job: Optional[WindowsJobHandle] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._stderr_tail: List[str] = []
        self._conversation_id: str = ""
        self._turn_active: bool = False
        self._turns_completed: int = 0
        self._last_context_tokens: int = 0
        self._prev_usage: Dict[str, int] = {}
        self._started_mono: float = 0.0
        self._last_turn_mono: float = 0.0
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.returncode is None

    @property
    def conversation_id(self) -> str:
        return self._conversation_id

    @property
    def turns_completed(self) -> int:
        return self._turns_completed

    @property
    def last_context_tokens(self) -> int:
        return self._last_context_tokens

    @property
    def last_turn_mono(self) -> float:
        return self._last_turn_mono

    def _build_command(self) -> List[str]:
        if self._command_override is not None:
            self.workspace_dir.mkdir(parents=True, exist_ok=True)
            return list(self._command_override)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        settings_path = self.workspace_dir / "bridge_settings.json"
        effective_settings = (
            self._settings_override
            if self._settings_override is not None
            else build_scoped_settings(
                self.data_dir,
                private_tools=self._private_tools,
                workspace_dir=self.workspace_dir,
                session_id=self.session_id,
                extra_read_dirs=self._extra_read_dirs,
            )
        )
        tmp_path = settings_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(effective_settings, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, settings_path)
        install_turn_settle_hook(self.workspace_dir, enabled=self.enable_hook_turn_termination,
                                 settlement_tools=self._settlement_tools)
        cmd = [
            self.agy_executable,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--model",
            self.model,
            "--disable-slash-commands",
        ]
        if self.effort:
            cmd.extend(["--effort", self.effort])
        if self.dangerously_skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        else:
            cmd.extend(["--settings", str(settings_path)])
        return cmd

    async def _drain_stderr(self, stream: asyncio.StreamReader) -> None:
        buf = ""
        try:
            while True:
                chunk = await stream.read(65536)
                if not chunk:
                    break
                text = chunk.decode("utf-8", errors="replace")
                buf += text
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    cleaned = line.rstrip("\r ")
                    if not cleaned:
                        continue
                    self._stderr_tail.append(cleaned[:2000])
                    if len(self._stderr_tail) > 40:
                        del self._stderr_tail[:-40]
                    logger.debug("[agy:%s stderr] %s", self.session_id, cleaned[:2000])
                if len(buf) > 8192:
                    clipped = buf[:2000].rstrip()
                    if clipped:
                        self._stderr_tail.append(clipped)
                        if len(self._stderr_tail) > 40:
                            del self._stderr_tail[:-40]
                    buf = ""
            if buf.strip():
                self._stderr_tail.append(buf.strip()[:2000])
                if len(self._stderr_tail) > 40:
                    del self._stderr_tail[:-40]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("[agy:%s stderr] 读取异常: %s", self.session_id, exc)

    async def start(self) -> None:
        if self.is_running:
            return
        cmd = await asyncio.to_thread(self._build_command)
        self._stderr_tail.clear()
        self._conversation_id = ""
        self._turn_active = False
        self._turns_completed = 0
        self._last_context_tokens = 0
        self._prev_usage = {}
        self._started_mono = time.monotonic()
        self._last_turn_mono = self._started_mono

        job = WindowsJobHandle()
        env = build_agy_subprocess_env()
        if self._text_only:
            env = {k: v for k, v in env.items() if not k.upper().startswith("MAIBOT_MCP_")}
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.workspace_dir),
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_STREAM_BUFFER_LIMIT,
                **windows_no_window_kwargs(),
            )
        except Exception:
            job.close()
            raise

        self._job = job
        self._proc = proc
        if proc.pid is not None:
            job.assign_pid(proc.pid)
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(
                self._drain_stderr(proc.stderr),
                name=f"agy.stderr.{self.session_id}",
            )
        logger.info("已启动 agy 无头通道进程 (session=%s, pid=%s, model=%s)", self.session_id, proc.pid, self.model)

    async def send_turn(
        self,
        prompt: str,
        *,
        expected_batch_id: str = "",
        timeout_seconds: float = 300.0,
    ) -> AgyTurnResult:
        """Send one user turn over stream-json stdin and read events until the turn's result arrives."""
        async with self._lock:
            if not self.is_running:
                await self.start()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.stdout is None:
                return AgyTurnResult(status="ERROR", error="agy 进程未能建立标准输入输出管道")

            if self.enable_hook_turn_termination and self._command_override is None:
                await asyncio.to_thread(
                    reset_turn_settle_state,
                    self.workspace_dir,
                    expected_batch_id=expected_batch_id,
                )

            self._turn_active = True
            if self._cleanup_interrupted and self._conversation_id:
                await asyncio.to_thread(
                    record_inflight_conversation,
                    self.data_dir,
                    self._conversation_id,
                    session_id=self.session_id,
                    pid=int(proc.pid or 0),
                )

            payload = {"event": "user", "message": {"content": prompt}}
            raw_line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
            try:
                proc.stdin.write(raw_line)
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                await self.close()
                return AgyTurnResult(status="ERROR", error=f"写入 agy stdin 失败: {exc}")

            t0 = time.monotonic()
            deadline = t0 + max(10.0, float(timeout_seconds))
            tools_called: List[Dict[str, Any]] = []
            accepted_batch_ids: List[str] = [expected_batch_id.strip()] if expected_batch_id.strip() else []
            settled_batch = False
            requested_rotation = False
            mcp_conn_err = False
            had_send_error = False
            step_last_ctx = self._last_context_tokens
            llm_calls = 0
            first_tool_elapsed_s: Optional[float] = None

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    await self.close(grace_seconds=1.5)
                    return AgyTurnResult(
                        status="TIMEOUT",
                        error=f"agy 单轮执行超过 {timeout_seconds:.0f}s 超时上限",
                        conversation_id=self._conversation_id,
                        num_turns=self._turns_completed,
                        duration_seconds=round(time.monotonic() - t0, 2),
                        tools_called=tools_called,
                        settled_batch=settled_batch,
                        requested_rotation=requested_rotation,
                        mcp_connection_error=mcp_conn_err,
                        had_send_error=had_send_error,
                        accepted_batch_ids=accepted_batch_ids,
                        llm_calls=llm_calls,
                        first_tool_elapsed_s=first_tool_elapsed_s,
                    )
                try:
                    raw_out = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
                except asyncio.TimeoutError:
                    await self.close(grace_seconds=1.5)
                    return AgyTurnResult(
                        status="TIMEOUT",
                        error=f"agy 单轮执行超过 {timeout_seconds:.0f}s 超时上限",
                        conversation_id=self._conversation_id,
                        num_turns=self._turns_completed,
                        duration_seconds=round(time.monotonic() - t0, 2),
                        tools_called=tools_called,
                        settled_batch=settled_batch,
                        requested_rotation=requested_rotation,
                        mcp_connection_error=mcp_conn_err,
                        had_send_error=had_send_error,
                        accepted_batch_ids=accepted_batch_ids,
                        llm_calls=llm_calls,
                        first_tool_elapsed_s=first_tool_elapsed_s,
                    )
                except (ValueError, asyncio.LimitOverrunError) as exc:
                    await self.close(grace_seconds=1.5)
                    return AgyTurnResult(
                        status="ERROR",
                        error=f"agy stdout 单行超限 ({_STREAM_BUFFER_LIMIT}B): {exc}",
                        conversation_id=self._conversation_id,
                        num_turns=self._turns_completed,
                        duration_seconds=round(time.monotonic() - t0, 2),
                        tools_called=tools_called,
                        settled_batch=settled_batch,
                        requested_rotation=requested_rotation,
                        mcp_connection_error=mcp_conn_err,
                        had_send_error=had_send_error,
                        accepted_batch_ids=accepted_batch_ids,
                        llm_calls=llm_calls,
                        first_tool_elapsed_s=first_tool_elapsed_s,
                    )

                if not raw_out:
                    rc = proc.returncode
                    if rc is None:
                        try:
                            rc = await asyncio.wait_for(proc.wait(), timeout=2.0)
                        except asyncio.TimeoutError:
                            rc = None
                    stderr_hint = " | ".join(self._stderr_tail[-5:])
                    await self.close(grace_seconds=1.5)
                    return AgyTurnResult(
                        status="ERROR",
                        error=f"agy 进程意外结束 (exit={rc}): {stderr_hint or 'no stderr'}",
                        conversation_id=self._conversation_id,
                        num_turns=self._turns_completed,
                        duration_seconds=round(time.monotonic() - t0, 2),
                        tools_called=tools_called,
                        settled_batch=settled_batch,
                        requested_rotation=requested_rotation,
                        mcp_connection_error=mcp_conn_err,
                        had_send_error=had_send_error,
                        accepted_batch_ids=accepted_batch_ids,
                        llm_calls=llm_calls,
                        first_tool_elapsed_s=first_tool_elapsed_s,
                    )

                line_str = raw_out.decode("utf-8", errors="replace").strip()
                if not line_str:
                    continue
                try:
                    ev = json.loads(line_str)
                except ValueError:
                    logger.debug("[agy:%s non-json] %s", self.session_id, line_str[:200])
                    continue
                if not isinstance(ev, dict):
                    continue

                ev_name = str(ev.get("event") or "")
                progress = current_turn.get()
                if ev_name == "init":
                    if progress is not None:
                        progress.advance("已连接模型")
                    cid = str(ev.get("conversation_id") or "").strip()
                    if cid:
                        self._conversation_id = cid
                        if self._cleanup_interrupted and self._turn_active:
                            await asyncio.to_thread(
                                record_inflight_conversation,
                                self.data_dir,
                                cid,
                                session_id=self.session_id,
                                pid=int(proc.pid or 0),
                            )
                    continue

                if ev_name == "step_update":
                    raw_step = ev.get("step_update")
                    su = raw_step if isinstance(raw_step, dict) else {}
                    if progress is not None:
                        progress.agy_step(su)
                    if self._on_step is not None:
                        self._on_step(su)
                    usage = su.get("usage") if isinstance(su.get("usage"), dict) else None
                    if usage is not None:
                        in_tok = int(usage.get("input_tokens") or 0)
                        cache_tok = int(usage.get("cache_read_tokens") or 0)
                        if in_tok + cache_tok > 0:
                            step_last_ctx = in_tok + cache_tok
                        if su.get("state") == "DONE" and su.get("step_type") == "agent_response":
                            llm_calls += 1
                    if su.get("step_type") == "tool" and first_tool_elapsed_s is None:
                        first_tool_elapsed_s = round(time.monotonic() - t0, 2)
                    if su.get("state") == "DONE" and su.get("step_type") == "tool":
                        tname = str(su.get("tool_name") or "")
                        tinfo = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
                        inspected = _inspect_tool_step(
                            tname,
                            tinfo,
                            settlement_tools=self._settlement_tools,
                            expected_batch_id=expected_batch_id,
                            accepted_batch_ids=accepted_batch_ids,
                        )
                        tools_called.append(inspected)
                        if progress is not None:
                            progress.end_tool(inspected)
                        rec_bid = str(inspected.get("stale_recovery_batch_id") or "").strip()
                        if rec_bid and rec_bid not in accepted_batch_ids:
                            accepted_batch_ids.append(rec_bid)
                        if inspected["settled"]:
                            settled_batch = True
                        if inspected["rotation"]:
                            requested_rotation = True
                        if inspected["mcp_connection_error"]:
                            mcp_conn_err = True
                        if inspected["send_error"]:
                            had_send_error = True
                    continue

                if ev_name == "result":
                    raw_result = ev.get("result")
                    res = raw_result if isinstance(raw_result, dict) else {}
                    status = str(res.get("status") or "ERROR").upper()
                    cid = str(res.get("conversation_id") or self._conversation_id).strip()
                    if cid:
                        self._conversation_id = cid
                    self._turn_active = False
                    if self._cleanup_interrupted and self._conversation_id:
                        await asyncio.to_thread(
                            clear_inflight_conversation,
                            self.data_dir,
                            self._conversation_id,
                        )
                    raw_usage = res.get("usage")
                    cum_usage_raw = raw_usage if isinstance(raw_usage, dict) else {}
                    cum_usage = {
                        "input_tokens": int(cum_usage_raw.get("input_tokens") or 0),
                        "output_tokens": int(cum_usage_raw.get("output_tokens") or 0),
                        "thinking_tokens": int(cum_usage_raw.get("thinking_tokens") or 0),
                        "cache_read_tokens": int(cum_usage_raw.get("cache_read_tokens") or 0),
                        "total_tokens": int(cum_usage_raw.get("total_tokens") or 0),
                    }
                    turn_usage = {
                        k: max(0, cum_usage[k] - self._prev_usage.get(k, 0))
                        for k in cum_usage if cum_usage_raw.get(k) is not None
                    }
                    self._prev_usage.update({k: cum_usage[k] for k in turn_usage})
                    self._last_context_tokens = step_last_ctx
                    self._last_turn_mono = time.monotonic()
                    if status == "SUCCESS":
                        self._turns_completed = max(self._turns_completed + 1, int(res.get("num_turns") or 0))
                    return AgyTurnResult(
                        status=status,
                        response=str(res.get("response") or "").strip(),
                        error=str(res.get("error") or "").strip(),
                        conversation_id=self._conversation_id,
                        num_turns=self._turns_completed,
                        duration_seconds=round(time.monotonic() - t0, 2),
                        usage=cum_usage,
                        turn_usage=turn_usage,
                        last_context_tokens=step_last_ctx,
                        tools_called=tools_called,
                        settled_batch=settled_batch,
                        requested_rotation=requested_rotation,
                        mcp_connection_error=mcp_conn_err,
                        had_send_error=had_send_error,
                        accepted_batch_ids=accepted_batch_ids,
                        llm_calls=llm_calls,
                        first_tool_elapsed_s=first_tool_elapsed_s,
                    )

    async def close(self, *, grace_seconds: float = 4.0) -> None:
        proc = self._proc
        job = self._job
        cid = self._conversation_id
        was_turn_active = self._turn_active
        self._proc = None
        self._job = None
        self._turn_active = False
        grace = max(0.2, float(grace_seconds))
        try:
            if proc is not None:
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except Exception as exc:
                        logger.debug("关闭 agy stdin 异常 (%s): %s", self.session_id, exc)
                if proc.returncode is None:
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=grace)
                    except asyncio.TimeoutError:
                        try:
                            proc.terminate()
                        except (ProcessLookupError, PermissionError, OSError) as exc:
                            logger.debug("terminate agy 异常 (%s): %s", self.session_id, exc)
                        try:
                            await asyncio.wait_for(proc.wait(), timeout=min(2.0, grace))
                        except asyncio.TimeoutError:
                            try:
                                proc.kill()
                            except (ProcessLookupError, PermissionError, OSError) as exc:
                                logger.debug("kill agy 异常 (%s): %s", self.session_id, exc)
                            try:
                                await asyncio.wait_for(proc.wait(), timeout=2.0)
                            except asyncio.TimeoutError:
                                logger.warning("等待 agy 进程退出超时 (session=%s, pid=%s)", self.session_id, proc.pid)
        finally:
            if job is not None:
                # Closing the Job Object with KILL_ON_JOB_CLOSE reaps any spawned child MCP node.exe servers.
                job.close()
        if self._stderr_task is not None:
            self._stderr_task.cancel()
            try:
                await self._stderr_task
            except asyncio.CancelledError:
                pass
            self._stderr_task = None
        if self._cleanup_interrupted and cid and was_turn_active:
            ok, detail = await clean_agy_conversation(self.agy_executable, cid, timeout_seconds=10.0)
            if ok:
                await asyncio.to_thread(clear_inflight_conversation, self.data_dir, cid)
                logger.info("已清理中途中断的无头 agy 会话 (session=%s, cid=%s)", self.session_id, cid)
            else:
                await asyncio.to_thread(
                    record_inflight_conversation,
                    self.data_dir,
                    cid,
                    session_id=self.session_id,
                    pid=0,
                )
                logger.warning(
                    "清理中断无头 agy 会话失败，已保留待下次启动补清 (session=%s, cid=%s): %s",
                    self.session_id,
                    cid,
                    detail,
                )
        self._turns_completed = 0
        self._last_context_tokens = 0
        self._prev_usage = {}
