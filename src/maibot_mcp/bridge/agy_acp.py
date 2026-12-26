"""Antigravity ACP v1 over stdio. A channel owns a process and a single ACP session."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Sequence

from . import acp_policy
from .agy_process import (
    AgyStreamSession,
    AgyTurnResult,
    _inspect_tool_step,
    build_scoped_settings,
    clear_inflight_conversation,
    record_inflight_conversation,
)
from .turn_hook import install_turn_settle_hook, reset_turn_settle_state
from .turn_progress import current_turn

_LOGIN = re.compile(
    r"not (?:signed|logged) in|unauthenticated|invalid_grant|login required|authentication required|sign in to|please (?:log|sign) in|refresh_token_(?:expired|revoked|reused)",
    re.I,
)


class AcpError(RuntimeError):
    """A short, display-safe description. Do not expose raw JSON-RPC errors."""

    def __init__(self, message: str, status: str = "ERROR"):
        super().__init__(message)
        self.status = status


def _write_json(path: Path, obj: Any) -> None:
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    os.replace(temp, path)


def _install_policy(workspace: Path, settings: dict[str, Any]) -> None:
    # Some read_file calls never trigger session/request_permission. Guard the
    # actual invocation too, independently of optional early turn termination.
    folder = workspace / ".agents"
    folder.mkdir(exist_ok=True, parents=True)
    policy = folder / "silica-permissions.json"
    _write_json(policy, settings)
    hooks = folder / "hooks.json"
    entries = json.loads(hooks.read_text(encoding="utf-8")) if hooks.exists() else {}
    script = Path(acp_policy.__file__).resolve().as_posix()
    cmd = f'"{Path(sys.executable).as_posix()}" -I -S "{script}" "{policy.as_posix()}"'
    entries["silica-acp-permissions"] = {
        "PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": cmd, "timeout": 10}]}]
    }
    _write_json(hooks, entries)


def _blocks(prompt: str, images: Sequence[tuple[bytes, str]]) -> list[dict[str, str]]:
    blocks = [{"type": "text", "text": prompt}]
    for data, mime in images:
        if not data or not mime.startswith("image/"):
            raise AcpError("ACP 收到无效的图片附件")
        blocks.append({"type": "image", "mimeType": mime, "data": base64.b64encode(data).decode("ascii")})
    return blocks


def _tool_output(event: dict[str, Any]) -> Any:
    raw = event.get("rawOutput")
    if raw is not None:
        return raw
    for block in event.get("content") or []:
        content = block.get("content") or {}
        if content.get("type") == "text":
            return content.get("text")
    return None


def _rpc_error(method: str, error: dict[str, Any]) -> AcpError:
    code = error.get("code")
    message = str(error.get("message", ""))
    if code in (-32000, 401) or _LOGIN.search(message):
        return AcpError("Antigravity 需要重新登录 Bot 账号", "LOGIN_REQUIRED")
    if "blocked" in message.lower() or "safety" in message.lower():
        return AcpError("Antigravity 拦截了本轮请求", "TURN_BLOCKED")
    if code == 429 or "quota" in message.lower() or "resource_exhausted" in message.lower():
        return AcpError("Antigravity 配额不足或限流")
    return AcpError(f"Antigravity ACP {method} 调用失败 ({code if isinstance(code, int) else 'unknown'})")


class _Turn:
    def __init__(self, batch_id: str, settlement_tools: tuple[str, ...] = ()):
        self.settlement_tools = settlement_tools
        self.started = time.monotonic()
        self.batch_id = batch_id
        self.result = AgyTurnResult(status="ERROR", accepted_batch_ids=[batch_id] if batch_id else [])
        self.text: list[str] = []
        self.calls: dict[str, dict[str, Any]] = {}
        self.done: set[str] = set()
        self.progress = current_turn.get()

    def update(self, event: dict[str, Any]) -> None:
        kind = event.get("sessionUpdate")
        progress = self.progress
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            if progress:
                progress.advance("模型正在生成")
            content = event.get("content", {})
            if kind == "agent_message_chunk" and content.get("type") == "text":
                self.text.append(content["text"])
        elif kind == "usage_update":
            used = event.get("used")
            if isinstance(used, int) and used > 0:
                self.result.last_context_tokens = used
                if event.get("_meta") is not None:
                    self.result.llm_calls += 1
        elif kind in ("tool_call", "tool_call_update"):
            self._tool(event)

    def _tool(self, event: dict[str, Any]) -> None:
        tid = event["toolCallId"]
        if tid in self.done:
            return
        result = self.result
        if result.first_tool_elapsed_s is None:
            result.first_tool_elapsed_s = round(time.monotonic() - self.started, 3)
        tool = self.calls.setdefault(tid, {})
        tool.update({k: v for k, v in event.items() if k in ("name", "rawInput", "args", "status") and v is not None})
        name = tool.get("name", "tool")
        params = tool.get("rawInput") or tool.get("args") or {}
        if not isinstance(params, dict):
            params = {}
        effective = params.get("ToolName", name) if name == "call_mcp_tool" else name
        if self.progress:
            self.progress.begin_tool(str(effective))
        if tool.get("status") not in ("completed", "failed", "cancelled"):
            return
        self.done.add(tid)
        self.calls.pop(tid, None)
        params = dict(params)
        if isinstance(params.get("Arguments"), str):
            try:
                params["Arguments"] = json.loads(params["Arguments"])
            except ValueError:
                params["Arguments"] = {}
        # File contents (including JSON documents) are never Silica receipts.
        is_mcp = name == "call_mcp_tool" and params.get("ServerName") == "maibot-mcp"
        output = _tool_output(event) if is_mcp else None
        failed = tool["status"] != "completed"
        # Failed calls, model prose and a successful stopReason are never receipts.
        info = {"parameters": params, "output": None if failed else output, "error": str(output) if failed else ""}
        step = _inspect_tool_step(
            name, info, settlement_tools=self.settlement_tools, expected_batch_id=self.batch_id, accepted_batch_ids=result.accepted_batch_ids
        )
        if failed:
            step["error"] = "工具执行失败"
        result.tools_called.append(step)
        if self.progress:
            self.progress.end_tool(step)
        recovered = step["stale_recovery_batch_id"]
        if recovered and recovered not in result.accepted_batch_ids:
            result.accepted_batch_ids.append(recovered)
        result.settled_batch |= step["settled"]
        result.requested_rotation |= step["rotation"]
        result.mcp_connection_error |= step["mcp_connection_error"]
        result.had_send_error |= step["send_error"]


class AgyAcpSession(AgyStreamSession):
    """Reuse the isolated CLI login, process/job lifecycle and interruption ledger."""

    _sequence = 0

    def _build_command(self) -> list[str]:
        self.workspace_dir.mkdir(exist_ok=True, parents=True)
        self.policy = (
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
        install_turn_settle_hook(self.workspace_dir, enabled=self.enable_hook_turn_termination,
                                 settlement_tools=self._settlement_tools)
        _install_policy(self.workspace_dir, self.policy)
        if self._command_override is not None:
            return list(self._command_override)
        return [self.agy_executable, "acp", "--disable-telemetry"]

    async def _write(self, packet: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None:
            raise AcpError("ACP 输入管道已关闭")
        data = json.dumps({"jsonrpc": "2.0", **packet}, ensure_ascii=False, separators=(",", ":"))
        proc.stdin.write((data + "\n").encode("utf-8"))
        await proc.stdin.drain()

    def _permission(self, params: dict[str, Any], turn: _Turn | None) -> dict[str, Any]:
        tool = params.get("toolCall") or {}
        seen = turn.calls.get(str(tool.get("toolCallId") or ""), {}) if turn else {}
        name = tool.get("name") or seen.get("name")
        args = tool.get("rawInput") or seen.get("rawInput") or tool.get("args") or {}
        permitted = (
            turn is not None
            and bool(self._conversation_id)
            and params.get("sessionId") == self._conversation_id
            and name in ("call_mcp_tool", "read_file", "search_web")
            and acp_policy.permitted(self.policy, name, args)
        )
        choice = "allow_once" if permitted else "reject_once"
        for opt in params.get("options", []):
            if opt.get("kind") == choice:
                return {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}}
        return {"outcome": {"outcome": "cancelled"}}

    async def _request(self, method: str, params: dict[str, Any], turn: _Turn | None = None) -> dict[str, Any]:
        self._sequence += 1
        request_id = self._sequence
        await self._write({"id": request_id, "method": method, "params": params})
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise AcpError("ACP 输出管道已关闭")
        while True:
            line = await proc.stdout.readline()
            if not line:
                if _LOGIN.search("\n".join(self._stderr_tail)):
                    raise AcpError("Antigravity 需要登录", "LOGIN_REQUIRED")
                raise AcpError("Antigravity ACP 进程意外退出，请检查 agy 版本与登录状态")
            obj = json.loads(line)
            if "method" not in obj:
                if obj.get("id") != request_id:
                    raise AcpError("ACP 请求编号不匹配")
                if obj.get("error"):
                    raise _rpc_error(method, obj["error"])
                if not isinstance(obj.get("result"), dict):
                    raise AcpError("ACP 未返回有效结果")
                return obj["result"]
            par = obj.get("params", {})
            if obj["method"] == "session/update":
                if turn is not None:
                    if par.get("sessionId") != self._conversation_id:
                        raise AcpError("ACP 会话编号不匹配")
                    turn.update(par["update"])
            elif "id" in obj:
                if obj["method"] == "session/request_permission":
                    outcome = self._permission(par, turn)
                    await self._write({"id": obj["id"], "result": outcome})
                else:
                    await self._write(
                        {"id": obj["id"], "error": {"code": -32601, "message": "Unsupported client request"}}
                    )

    async def _configure(self, session: dict[str, Any]) -> None:
        def options(data: dict[str, Any]) -> dict[str, Any]:
            return {o["id"]: o for o in data.get("configOptions", [])}

        opts = options(session)
        families = {o["value"] for o in opts["model"]["options"]}
        family = self.model
        level = ""
        if family not in families:
            family, _, level = self.model.rpartition("-")
            if family not in families or not level:
                raise AcpError("当前 Antigravity 账号不支持所选模型", "MODEL_UNAVAILABLE")
        level = self.effort or level
        for key, value in (("model", family), ("thought_level", level)):
            if not value:
                continue
            prop = opts.get(key, {})
            if value not in {o["value"] for o in prop.get("options", [])}:
                raise AcpError("当前 Antigravity 模型不支持所选思考档位", "MODEL_UNAVAILABLE")
            if prop["currentValue"] != value:
                opts = options(
                    await self._request(
                        "session/set_config_option",
                        {"sessionId": self._conversation_id, "configId": key, "value": value},
                    )
                )
        if opts["model"]["currentValue"] != family or (level and opts["thought_level"]["currentValue"] != level):
            raise AcpError("Antigravity 未切换到指定模型或档位", "MODEL_UNAVAILABLE")

    async def start(self) -> None:
        if self.is_running:
            return
        if self._proc is not None:
            await self.close(grace_seconds=0.5)
        await super().start()
        hello = await self._request(
            "initialize",
            {
                "protocolVersion": 1,
                "clientInfo": {"name": "silica", "version": "0.1"},
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                    "session": {"tokenUsage": {}},
                },
            },
        )
        if hello.get("protocolVersion") != 1:
            raise AcpError("本机 agy 不支持 ACP v1")
        self._image_capable = bool(hello.get("agentCapabilities", {}).get("promptCapabilities", {}).get("image"))
        session = await self._request("session/new", {"cwd": str(self.workspace_dir), "mcpServers": []})
        self._conversation_id = session["sessionId"]
        if not isinstance(self._conversation_id, str) or not self._conversation_id:
            raise AcpError("ACP 无法新建会话")
        await self._configure(session)

    async def _complete_prompt(self, cid: str) -> None:
        self._turn_active = False
        if self._cleanup_interrupted:
            await asyncio.to_thread(clear_inflight_conversation, self.data_dir, cid)

    async def _prompt(self, turn: _Turn, prompt: str, images: Sequence[tuple[bytes, str]]) -> None:
        if not self.is_running:
            await self.start()
        if images and not self._image_capable:
            raise AcpError("本机 Antigravity ACP 不支持随消息看图", "MODEL_UNAVAILABLE")
        if self.enable_hook_turn_termination:
            await asyncio.to_thread(reset_turn_settle_state, self.workspace_dir, expected_batch_id=turn.batch_id)
        self._turn_active = True
        cid = self._conversation_id
        if self._cleanup_interrupted and self._proc:
            await asyncio.to_thread(
                record_inflight_conversation, self.data_dir, cid, session_id=self.session_id, pid=self._proc.pid
            )
        blocks = await asyncio.to_thread(_blocks, prompt, images) if images else _blocks(prompt, images)
        try:
            reply = await self._request("session/prompt", {"sessionId": cid, "prompt": blocks}, turn)
        except AcpError as exc:
            if exc.status == "TURN_BLOCKED":
                await self._complete_prompt(cid)
            raise
        await self._complete_prompt(cid)
        result = turn.result
        result.response = "".join(turn.text).strip()
        usage = reply.get("usage") or {}
        # ACP reports per-prompt usage; cached reads are separate from inputTokens.
        for wire, key in (
            ("inputTokens", "input_tokens"),
            ("cachedReadTokens", "cache_read_tokens"),
            ("outputTokens", "output_tokens"),
            ("thoughtTokens", "thinking_tokens"),
            ("totalTokens", "total_tokens"),
        ):
            val = usage.get(wire)
            if type(val) is int and val >= 0:
                result.turn_usage[key] = val
                self._prev_usage[key] = self._prev_usage.get(key, 0) + val
        result.usage = dict(self._prev_usage)
        self._last_context_tokens = result.last_context_tokens or result.turn_usage.get("total_tokens", 0)
        result.last_context_tokens = self._last_context_tokens
        stop = reply.get("stopReason")
        if stop == "end_turn":
            result.status = "SUCCESS"
            self._turns_completed += 1
        elif stop in ("refusal", "blocked"):
            result.status = "TURN_BLOCKED"
            result.error = "Antigravity 拦截了本轮请求"
        else:
            result.error = "Antigravity 提前结束了本轮请求"

    async def send_turn(
        self,
        prompt: str,
        *,
        expected_batch_id: str = "",
        timeout_seconds: float = 300.0,
        images: Sequence[tuple[bytes, str]] = (),
    ) -> AgyTurnResult:
        async with self._lock:
            turn = _Turn(expected_batch_id, self._settlement_tools)
            result = turn.result
            try:
                async with asyncio.timeout(timeout_seconds):
                    await self._prompt(turn, prompt, images)
            except asyncio.CancelledError:
                await self._interrupt()
                raise
            except TimeoutError:
                result.status = "TIMEOUT"
                result.error = "Antigravity ACP 本轮超时"
            except AcpError as exc:
                result.status = exc.status
                result.error = str(exc)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError) as exc:
                result.error = f"Antigravity ACP 启动或通信失败 ({type(exc).__name__})"
            result.conversation_id = self._conversation_id
            result.num_turns = self._turns_completed
            self._last_turn_mono = time.monotonic()
            result.duration_seconds = round(self._last_turn_mono - turn.started, 3)
            if result.status not in ("SUCCESS", "TURN_BLOCKED"):
                await self._interrupt()
            return result

    async def _interrupt(self) -> None:
        if self.is_running and self._turn_active and self._conversation_id:
            try:
                async with asyncio.timeout(0.5):
                    await self._write({"method": "session/cancel", "params": {"sessionId": self._conversation_id}})
            except (OSError, RuntimeError, TimeoutError):
                pass  # Reap the process even if the channel already closed.
        await self.close(grace_seconds=0.5)

    async def close(self, *, grace_seconds: float = 4.0) -> None:
        try:
            if self.is_running and self._conversation_id and not self._lock.locked():
                try:
                    async with asyncio.timeout(min(1.5, grace_seconds)):
                        await self._request("session/close", {"sessionId": self._conversation_id})
                except (RuntimeError, OSError, ValueError, TypeError, AttributeError, TimeoutError):
                    pass  # Older servers may omit session/close. stdin EOF also shuts down agy.
        finally:
            await super().close(grace_seconds=grace_seconds)
            self._conversation_id = ""
