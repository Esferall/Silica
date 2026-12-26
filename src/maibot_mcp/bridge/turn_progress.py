"""Per-attempt telemetry. Keep tool names and counters, never arguments or responses."""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import time
from typing import Any

from maibot_mcp.plugin_runtime.native import agent_features


_TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "output_tokens", "thinking_tokens")
_DELIVERY = frozenset(
    {
        "execute_reply",
        "send_and_wait",
        "send_message",
        "send_voice",
        "send_file",
        "call_plugin_tool",
        "plan_reply",
        "recall_message",
    }
)
# A cold speech model can spend two minutes without emitting a single stream event.
_LONG_TOOLS = _DELIVERY | {"call_mcp_tool"}
_STAGE = {
    "cancelled": "已取消",
    "cancelling": "正在取消",
    "timeout": "执行超时",
    "success": "已完成",
    "error": "执行失败",
}


@dataclass
class TurnProgress:
    batch_id: str
    attempt: int
    backend: str
    total_timeout_seconds: float
    idle_timeout_seconds: float
    status: str = "running"
    stage: str = "等待模型响应"
    tool: str = ""
    tools: tuple[str, ...] = ()
    started_at: float = field(default_factory=time.time)
    started_mono: float = field(default_factory=time.monotonic)
    elapsed_seconds: float | None = None
    last_progress_at: float = field(init=False)
    last_mono: float = field(init=False)
    cancel: asyncio.Event = field(default_factory=asyncio.Event)
    usage: dict[str, int] = field(default_factory=dict)
    settled: bool = False
    recovery_id: str = ""
    delivery_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self.last_progress_at = self.started_at
        self.last_mono = self.started_mono

    @property
    def pending_delivery(self) -> bool:
        return self.tool in _DELIVERY or self.tool in self.delivery_tools or self.tool == "call_mcp_tool"

    @property
    def idle_limit(self) -> float | None:
        if self.tool in _LONG_TOOLS or self.tool in self.delivery_tools or self.idle_timeout_seconds <= 0:
            return None
        if self.tool and any(self.tool in feature.long_tools for feature in agent_features()):
            return None
        return self.idle_timeout_seconds

    def remaining(self) -> float:
        deadline = self.started_mono + self.total_timeout_seconds
        if self.idle_limit is not None:
            deadline = min(deadline, self.last_mono + self.idle_limit)
        return deadline - time.monotonic()

    def advance(self, stage: str) -> None:
        if self.status != "running":
            return
        self.stage = stage
        self.last_progress_at = time.time()
        self.last_mono = time.monotonic()

    def begin_tool(self, name: str) -> None:
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.:-]{0,95}", name):
            name = "tool"
        if self.tool != name:
            self.tools = (*self.tools[-63:], name)
        self.tool = name
        self.advance("正在合成语音" if name == "send_voice" else "正在执行工具")

    def end_tool(self, step: dict[str, Any] | None = None) -> None:
        if step:
            name = str(step.get("mcp_tool") or step.get("tool_name") or "")
            if name and self.tool != name:
                self.begin_tool(name)
            self.settled |= bool(step.get("settled") or step.get("rotation"))
            self.recovery_id = str(step.get("stale_recovery_batch_id") or self.recovery_id)
        self.tool = ""
        self.advance("等待本轮结束" if self.settled else "等待模型响应")

    def tokens(self, usage: dict[str, Any], *, incremental: bool = False) -> None:
        for key in _TOKEN_KEYS:
            count = usage.get(key)
            if type(count) is int and count >= 0:
                self.usage[key] = count + (self.usage.get(key, 0) if incremental else 0)

    def agy_step(self, step: dict[str, Any]) -> None:
        kind = step.get("step_type")
        if kind == "tool":
            tool = str(step.get("tool_name") or "")
            info = step.get("tool_info")
            args = info.get("parameters") if isinstance(info, dict) else None
            if tool == "call_mcp_tool" and isinstance(args, dict):
                tool = str(args.get("ToolName") or args.get("tool_name") or tool)
            if tool and (step.get("state") != "DONE" or not self.tool):
                self.begin_tool(tool)
        elif kind == "agent_response":
            self.advance("模型正在生成")
            usage = step.get("usage")
            if step.get("state") == "DONE" and isinstance(usage, dict):
                self.tokens(usage, incremental=True)

    def finish(self, status: str) -> None:
        self.status = status
        self.elapsed_seconds = time.monotonic() - self.started_mono
        self.last_progress_at = time.time()

    def snapshot(self) -> dict[str, Any]:
        elapsed = self.elapsed_seconds if self.elapsed_seconds is not None else time.monotonic() - self.started_mono
        return {
            "batch_id": self.batch_id,
            "attempt": self.attempt,
            "backend": self.backend,
            "stage": _STAGE.get(self.status, self.stage),
            "status": self.status,
            "tool": self.tool,
            "tools": list(self.tools),
            "started_at": self.started_at,
            "elapsed_seconds": round(elapsed, 3),
            "last_progress_at": self.last_progress_at,
            "total_timeout_seconds": self.total_timeout_seconds,
            "idle_timeout_seconds": self.idle_limit,
            "usage": {key: self.usage.get(key) for key in _TOKEN_KEYS},
        }


# Only inside ChannelWorker's provider task. Standalone helper calls do not
# contribute usage to a concurrent chat just because they share an event loop.
current_turn: ContextVar[TurnProgress | None] = ContextVar("silica_turn", default=None)
