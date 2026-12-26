"""Zero-token Python wait_events bridge supervising per-channel agy ACP processes."""

from __future__ import annotations

from maibot_mcp.plugin_runtime.extensions import BridgeHints

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Tuple

import argparse
import asyncio
import json
import logging
import os
import re
import secrets
import signal
import sys
import time

from maibot_mcp.core.logging import get_logger, setup_logging
from maibot_mcp.core.win_process import BridgeInstanceLock
from maibot_mcp.onebot.models import parse_session_id

from .agy_acp import AgyAcpSession
from .agy_process import (
    AgyStreamSession,
    AgyTurnResult,
    default_agy_workspace_root,
    resolve_agy_executable,
    sweep_orphaned_inflight_conversations,
)
from .codex_process import CodexSession
from .mcp_client import McpBridgeClient, resolve_mcp_connection
from .prompts import format_turn_message
from .turn_progress import TurnProgress, current_turn

logger = get_logger("bridge.runner")

_MIME_EXT_MAP = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
}


def _format_exception(exc: BaseException) -> str:
    """Unwrap Python 3.11+ BaseExceptionGroup so logs always show the concrete leaf cause."""
    if isinstance(exc, BaseExceptionGroup):
        leaves: List[str] = []
        for sub in exc.exceptions:
            leaves.append(_format_exception(sub))
        return "; ".join(leaves) if leaves else str(exc)
    return f"{type(exc).__name__}: {exc}"


def safe_session_slug(session_id: str) -> str:
    """Convert a session_id like 'qq:group:2000000001' into a filesystem-safe directory slug."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", session_id.strip())
    return cleaned.strip("_") or "default"


def infer_chat_type(session_id: str) -> str:
    try:
        _plat, chat_type, _tid = parse_session_id(session_id)
        if chat_type in ("private", "group"):
            return chat_type
    except ValueError:
        pass
    return "private" if ":private:" in session_id else "group"


def merge_chat_prompt(base: Optional[Dict[str, Any]], incoming: Dict[str, Any]) -> Dict[str, Any]:
    """Merge a full or delta (`updated_fields_only=True`) chat_prompt onto a cached full prompt."""
    is_delta = incoming.get("updated_fields_only") is True
    if is_delta and isinstance(base, dict):
        merged: Dict[str, Any] = dict(base)
        if isinstance(merged.get("chat_prompts"), dict):
            merged["chat_prompts"] = dict(merged["chat_prompts"])
        removed = incoming.get("removed_fields")
        if isinstance(removed, list):
            for rk in removed:
                if isinstance(rk, str):
                    merged.pop(rk, None)
        for k, v in incoming.items():
            if k in ("updated_fields_only", "removed_fields"):
                continue
            if k == "chat_prompts" and isinstance(v, dict) and isinstance(merged.get("chat_prompts"), dict):
                cp_next = dict(merged["chat_prompts"])
                for sk, sv in v.items():
                    if sv is None or sv == "":
                        cp_next.pop(sk, None)
                    else:
                        cp_next[sk] = sv
                merged["chat_prompts"] = cp_next
            else:
                merged[k] = dict(v) if isinstance(v, dict) else (list(v) if isinstance(v, list) else v)
        merged.pop("updated_fields_only", None)
        merged.pop("removed_fields", None)
        return merged

    out = {k: v for k, v in incoming.items() if k not in ("updated_fields_only", "removed_fields")}
    if isinstance(out.get("chat_prompts"), dict):
        out["chat_prompts"] = dict(out["chat_prompts"])
    return out


@dataclass
class BridgeConfig:
    mcp_url: str
    mcp_token: str
    agy_executable: str = ""
    model: str = "gemini-4-carbon-medium"
    effort: str = ""
    data_dir: Path = field(default_factory=lambda: Path.cwd() / "data")
    workspace_root: Optional[Path] = None
    sessions: List[str] = field(default_factory=list)
    auto_discover: bool = True
    wait_timeout_seconds: float = 180.0
    turn_timeout_seconds: float = 150.0
    turn_idle_timeout_seconds: float = 0.0
    max_turns_per_session: int = 0
    soft_rotate_context_tokens: int = 220_000
    soft_rotate_idle_seconds: float = 1200.0
    ttl_soft_rotate_context_tokens: int = 100_000
    ttl_soft_rotate_idle_seconds: float = 600.0
    high_soft_rotate_context_tokens: int = 180_000
    high_soft_rotate_idle_seconds: float = 180.0
    max_context_tokens: int = 350_000
    max_idle_rotate_seconds: float = 21600.0
    discover_interval_seconds: float = 60.0
    reconnect_initial_seconds: float = 2.0
    reconnect_max_seconds: float = 30.0
    max_inbound_images_kept: int = 30
    dangerously_skip_permissions: bool = False
    enable_hook_turn_termination: bool = True
    enable_instance_lock: bool = True
    backend: str = "agy"
    bridge_hints: BridgeHints = BridgeHints()
    session_extra_read_dirs: Dict[str, List[str]] = field(default_factory=dict)
    session_local_dir_summaries: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)

    @property
    def bridge_dir(self) -> Path:
        return self.data_dir / "agy_bridge"

    @property
    def status_path(self) -> Path:
        return self.bridge_dir / "status.json"

    @property
    def lock_path(self) -> Path:
        return self.bridge_dir / "bridge.lock"


@dataclass(frozen=True)
class _RecallAnchor:
    conversation_id: str
    batch_id: str
    digest: bytes
    reuses: int = 0


class ChannelWorker:
    """Owns one QQ channel's zero-token wait_events loop and persistent agy ACP session."""

    def __init__(
        self,
        *,
        session_id: str,
        config: BridgeConfig,
        agy_factory: Optional[Callable[[], AgyStreamSession]] = None,
        client_factory: Optional[Callable[[], Any]] = None,
        on_status_change: Optional[Callable[[], None]] = None,
        is_rotation_deferred: Optional[Callable[[str], bool]] = None,
        on_session_rotated: Optional[Callable[[str, str], None]] = None,
        on_cancel_batch: Optional[Callable[[str, str], Awaitable[bool]]] = None,
    ) -> None:
        self.session_id = session_id
        self.chat_type = infer_chat_type(session_id)
        self.config = config
        self._slug = safe_session_slug(session_id)
        ws_base = config.workspace_root if config.workspace_root is not None else default_agy_workspace_root()
        self.workspace_dir = (ws_base / self._slug).resolve()
        self.inbound_dir = self.workspace_dir / "inbound"
        self.prompt_cache_path = config.bridge_dir / "prompt_cache" / f"{self._slug}.json"
        self._on_status_change = on_status_change
        self._is_rotation_deferred = is_rotation_deferred
        self._on_session_rotated = on_session_rotated
        self._on_cancel_batch = on_cancel_batch

        self._agy: AgyStreamSession | CodexSession
        if agy_factory is not None:
            self._agy = agy_factory()
        elif config.backend == "codex":
            self._agy = CodexSession(
                session_id, config.model, data_dir=config.data_dir,
                settlement_tools=config.bridge_hints.settlement_tools,
                local_dirs=tuple(Path(d) for d in config.session_extra_read_dirs.get(session_id, [])),
            )
        else:
            self._agy = AgyAcpSession(
                settlement_tools=config.bridge_hints.settlement_tools,
                session_id=session_id,
                workspace_dir=self.workspace_dir,
                data_dir=config.data_dir,
                model=config.model,
                effort=config.effort,
                agy_executable=config.agy_executable,
                dangerously_skip_permissions=config.dangerously_skip_permissions,
                enable_hook_turn_termination=config.enable_hook_turn_termination,
                extra_read_dirs=[Path(p) for p in config.session_extra_read_dirs.get(session_id, [])],
            )
        self._client_factory = client_factory or (
            lambda: McpBridgeClient(
                url=config.mcp_url,
                token=config.mcp_token,
                request_timeout_seconds=max(340.0, config.wait_timeout_seconds + 60.0),
                sse_read_timeout_seconds=max(400.0, config.wait_timeout_seconds + 120.0),
            )
        )

        self.known_prompt_version: str = ""
        # New workers must never reuse the previous worker’s delta/handoff cursor.
        self.session_epoch: int = secrets.randbits(50) + 1
        self._has_live_context: bool = False
        self._cached_chat_prompt: Optional[Dict[str, Any]] = None
        self._cached_prompt_version: str = ""
        self._pending_chat_prompt: Optional[Dict[str, Any]] = None
        self._pending_rotate_reason: str = ""
        self._last_cold_profiles: List[Dict[str, Any]] = []
        self._last_cold_timeline: List[str] = []
        self._recall_anchor: Optional[_RecallAnchor] = None
        self._load_prompt_cache()

        self._stopping = False
        self.idle_polls: int = 0
        self.batches_handled: int = 0
        self.turns_total: int = 0
        self.rotations: int = 0
        self.retries: int = 0
        self.errors: int = 0
        self.cum_input_tokens: int = 0
        self.cum_cache_read_tokens: int = 0
        self.cum_output_tokens: int = 0
        self.cum_thinking_tokens: int = 0
        self.last_turn_at: float = 0.0
        self.last_error: str = ""
        self.state: str = "init"
        self._provider_task: asyncio.Task[AgyTurnResult] | None = None
        self._active_turn: TurnProgress | None = None
        self._recent_turns: tuple[TurnProgress, ...] = ()

    def _load_prompt_cache(self) -> None:
        if not self.prompt_cache_path.is_file():
            return
        try:
            raw = json.loads(self.prompt_cache_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("chat_prompt"), dict):
                self._cached_chat_prompt = raw["chat_prompt"]
                ver = str(raw.get("prompt_version") or "").strip()
                if ver:
                    self._cached_prompt_version = ver
        except (OSError, ValueError) as exc:
            logger.debug("读取本地 chat_prompt 缓存失败 (%s): %s", self.session_id, exc)

    def _save_prompt_cache_sync(self, version: str, chat_prompt: Dict[str, Any]) -> None:
        try:
            self.prompt_cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.prompt_cache_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"prompt_version": version, "chat_prompt": chat_prompt}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.prompt_cache_path)
        except OSError as exc:
            logger.debug("写入本地 chat_prompt 缓存失败 (%s): %s", self.session_id, exc)

    async def _absorb_incoming_prompt(self, new_ver: str, new_prompt: Optional[Dict[str, Any]]) -> None:
        if new_ver:
            self.known_prompt_version = new_ver
        if new_prompt is None:
            return
        is_delta = new_prompt.get("updated_fields_only") is True
        merged_full = merge_chat_prompt(self._cached_chat_prompt, new_prompt)
        if not is_delta or self._cached_chat_prompt is not None:
            self._cached_chat_prompt = merged_full
            if new_ver:
                self._cached_prompt_version = new_ver
                await asyncio.to_thread(self._save_prompt_cache_sync, new_ver, merged_full)

        if self._pending_chat_prompt is not None:
            if self._pending_chat_prompt.get("updated_fields_only") is True and is_delta:
                self._pending_chat_prompt = {**self._pending_chat_prompt, **new_prompt}
            else:
                self._pending_chat_prompt = merge_chat_prompt(self._pending_chat_prompt, new_prompt)
        else:
            self._pending_chat_prompt = dict(new_prompt) if is_delta else merged_full

    def _save_inbound_images_sync(
        self,
        batch_id: str,
        images: Sequence[Tuple[bytes, str]],
    ) -> List[Dict[str, Any]]:
        if not images:
            return []
        self.inbound_dir.mkdir(parents=True, exist_ok=True)
        safe_bid = safe_session_slug(batch_id or f"b_{int(time.time())}")
        saved: List[Dict[str, Any]] = []
        for idx, (img_bytes, mime_type) in enumerate(images):
            ext = _MIME_EXT_MAP.get(mime_type.lower(), ".jpg")
            dest = self.inbound_dir / f"{safe_bid}_{idx}{ext}"
            dest.write_bytes(img_bytes)
            saved.append(
                {
                    "index": idx,
                    "path": dest.resolve().as_posix(),
                    "mime_type": mime_type,
                }
            )
        self._prune_inbound_images()
        return saved

    def _prune_inbound_images(self) -> None:
        keep = max(4, int(self.config.max_inbound_images_kept))
        try:
            files = sorted(
                (p for p in self.inbound_dir.iterdir() if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for stale in files[keep:]:
                stale.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("清理频道入站临时图异常 (%s): %s", self.session_id, exc)

    def _resolve_soft_rotate_policy(self) -> Optional[Tuple[str, float]]:
        """Return (reason, required_idle_seconds) for the most urgent applicable soft rotation tier."""
        if not self._agy.is_running or self._agy.turns_completed <= 0:
            return None
        ctx = self._agy.last_context_tokens
        hard_cap = self.config.max_context_tokens
        candidates: List[Tuple[float, str]] = []
        if self.config.soft_rotate_context_tokens > 0 and ctx >= self.config.soft_rotate_context_tokens:
            candidates.append((float(self.config.soft_rotate_idle_seconds), f"soft_idle_ctx_{ctx}"))
        if self.config.max_turns_per_session > 0 and self._agy.turns_completed >= self.config.max_turns_per_session:
            candidates.append((float(self.config.soft_rotate_idle_seconds), f"soft_idle_turns_{self._agy.turns_completed}"))
        if (
            self.config.high_soft_rotate_context_tokens > 0
            and (hard_cap <= 0 or self.config.high_soft_rotate_context_tokens < hard_cap)
            and ctx >= self.config.high_soft_rotate_context_tokens
        ):
            candidates.append((float(self.config.high_soft_rotate_idle_seconds), f"soft_high_ctx_{ctx}"))
        if (
            self.config.ttl_soft_rotate_context_tokens > 0
            and (hard_cap <= 0 or self.config.ttl_soft_rotate_context_tokens < hard_cap)
            and ctx >= self.config.ttl_soft_rotate_context_tokens
        ):
            candidates.append((float(self.config.ttl_soft_rotate_idle_seconds), f"soft_ttl_ctx_{ctx}"))
        if not candidates:
            return None
        idle_req, reason = min(candidates, key=lambda item: item[0])
        return reason, idle_req

    def _soft_rotate_due_reason(self) -> str:
        policy = self._resolve_soft_rotate_policy()
        return policy[0] if policy is not None else ""

    @staticmethod
    def _is_upstream_content_block(error: str) -> bool:
        low = str(error or "").lower()
        return any(
            marker in low
            for marker in (
                "response attempt was blocked",
                "content_filter",
                "blocked by safety",
                "safety block",
            )
        )

    def snapshot(self) -> Dict[str, Any]:
        active = self._active_turn
        total_in = self.cum_input_tokens + self.cum_cache_read_tokens
        cache_rate = round(self.cum_cache_read_tokens / total_in, 4) if total_in > 0 else 0.0
        return {
            "session_id": self.session_id,
            "chat_type": self.chat_type,
            "state": self.state,
            "active_turn": active.snapshot() if active is not None else None,
            "recent_turns": [turn.snapshot() for turn in self._recent_turns],
            "agy_running": self._agy.is_running,
            "conversation_id": self._agy.conversation_id,
            "turns_in_session": self._agy.turns_completed,
            "last_context_tokens": self._agy.last_context_tokens,
            "soft_rotate_pending": bool(self._soft_rotate_due_reason()),
            "known_prompt_version": self.known_prompt_version,
            "idle_polls": self.idle_polls,
            "batches_handled": self.batches_handled,
            "turns_total": self.turns_total,
            "rotations": self.rotations,
            "retries": self.retries,
            "errors": self.errors,
            "cum_input_tokens": self.cum_input_tokens,
            "cum_cache_read_tokens": self.cum_cache_read_tokens,
            "cum_output_tokens": self.cum_output_tokens,
            "cum_thinking_tokens": self.cum_thinking_tokens,
            "cache_hit_rate": cache_rate,
            "last_turn_at": self.last_turn_at,
            "last_error": self.last_error,
        }

    def _emit_status(self) -> None:
        if self._on_status_change is not None:
            self._on_status_change()

    async def _close_agy(self, *, grace_seconds: float = 4.0) -> None:
        try:
            await self._agy.close(grace_seconds=grace_seconds)
        except TypeError:
            await self._agy.close()

    def _notify_context_reset(self, reason: str, *, count_rotation: bool = True) -> None:
        had_context = self._has_live_context or self._agy.is_running or self._agy.turns_completed > 0
        self._has_live_context = False
        self._recall_anchor = None
        self.known_prompt_version = ""
        self._pending_chat_prompt = None
        if had_context:
            self.session_epoch += 1
            if count_rotation:
                self.rotations += 1
            logger.info("频道 %s 已重置上下文状态 (reason=%s, rotations=%d)", self.session_id, reason, self.rotations)
            if self._on_session_rotated is not None:
                try:
                    self._on_session_rotated(self.session_id, reason)
                except Exception as exc:
                    logger.warning("执行 on_session_rotated 回调失败 (%s): %s", self.session_id, exc)

    async def rotate_session(self, reason: str) -> None:
        had_process = self._has_live_context or self._agy.is_running or self._agy.turns_completed > 0
        await self._close_agy(grace_seconds=3.0)
        self._pending_rotate_reason = ""
        if "clear" in reason or reason == "tool_requested_rotation":
            self._last_cold_profiles.clear()
            self._last_cold_timeline.clear()
        self._has_live_context = had_process
        self._notify_context_reset(reason, count_rotation=True)
        self._emit_status()

    async def request_rotate(self, reason: str) -> str:
        """Rotate immediately when idle, or defer until after the current reply turn settles."""
        if self.state == "thinking":
            self._pending_rotate_reason = reason
            logger.info("频道 %s 正在处理回复，换新请求已延后至本轮结束 (reason=%s)", self.session_id, reason)
            return "deferred"
        await self.rotate_session(reason)
        return "rotated"

    def _is_soft_rotation_deferred(self) -> bool:
        if self._is_rotation_deferred is None:
            return False
        try:
            return bool(self._is_rotation_deferred(self.session_id))
        except Exception as exc:
            logger.warning("检查 is_rotation_deferred 回调失败 (%s)，暂缓本次空闲换新: %s", self.session_id, exc)
            return True

    def _effective_wait_timeout_seconds(self) -> float:
        base_timeout = float(self.config.wait_timeout_seconds)
        if not self._agy.is_running or self._agy.turns_completed <= 0:
            return base_timeout
        idle_sec = max(0.0, time.monotonic() - self._agy.last_turn_mono)
        if self.config.max_idle_rotate_seconds > 0:
            hard_idle_rem = max(5.0, float(self.config.max_idle_rotate_seconds) - idle_sec)
            base_timeout = min(base_timeout, hard_idle_rem)
        if self._is_soft_rotation_deferred():
            return base_timeout
        policy = self._resolve_soft_rotate_policy()
        if policy is not None:
            _reason, idle_req = policy
            remaining = max(5.0, idle_req - idle_sec)
            return min(base_timeout, remaining)
        return base_timeout

    async def _maybe_rotate_idle_session(self) -> None:
        if not self._agy.is_running:
            if self._has_live_context:
                self._notify_context_reset("agy_exited_unexpectedly", count_rotation=True)
                self._emit_status()
            return
        if self._agy.turns_completed <= 0:
            return
        idle_sec = time.monotonic() - self._agy.last_turn_mono
        if self.config.max_idle_rotate_seconds > 0 and idle_sec >= self.config.max_idle_rotate_seconds:
            await self.rotate_session(f"idle_age_{int(idle_sec)}s")
            return
        if self._is_soft_rotation_deferred():
            return
        policy = self._resolve_soft_rotate_policy()
        if policy is not None:
            soft_reason, idle_req = policy
            if idle_sec >= idle_req:
                await self.rotate_session(soft_reason)
                return

    def _record_turn_usage(self, res: AgyTurnResult) -> None:
        tu = res.turn_usage
        self.cum_input_tokens += int(tu.get("input_tokens") or 0)
        self.cum_cache_read_tokens += int(tu.get("cache_read_tokens") or 0)
        self.cum_output_tokens += int(tu.get("output_tokens") or 0)
        self.cum_thinking_tokens += int(tu.get("thinking_tokens") or 0)
        self.turns_total += 1
        self.last_turn_at = time.time()

    def _recall_digest(self, payload: Dict[str, Any]) -> Optional[bytes]:
        """Only reference a complete, identical list from this worker's own private channel."""
        sessions = payload.get("sessions")
        if (
            self.chat_type != "private" or not isinstance(sessions, list) or len(sessions) != 1
            or not isinstance(sessions[0], dict) or sessions[0].get("session_id") != self.session_id
        ):
            return None
        pre = payload.get("pre_injections")
        if not isinstance(pre, dict) or "memories_from_batch" in pre:
            return None
        memories = pre.get("memories")
        if not isinstance(memories, list) or not memories or not all(
            isinstance(m, dict) and m.get("session_id") == self.session_id for m in memories
        ):
            return None
        return sha256(json.dumps(memories, ensure_ascii=False, separators=(",", ":")).encode()).digest()

    def request_cancel(self, batch_id: str, attempt: int) -> bool:
        """Match the displayed attempt exactly, even between retry and next-batch transitions."""
        turn = self._active_turn
        if (
            turn is None or not batch_id or turn.batch_id != batch_id or turn.attempt != attempt
            or turn.status != "running" or self._provider_task is None or self._provider_task.done()
        ):
            return False
        turn.status = "cancelling"
        turn.cancel.set()
        self._provider_task.cancel()
        self._emit_status()
        return True

    async def _settle_interrupted(self, client: Any, turn: TurnProgress) -> None:
        # A tool can run on the MCP server after its provider disconnects. Fence that
        # batch before the worker listens again. Never cancel the whole channel.
        for bid in dict.fromkeys((turn.batch_id, turn.recovery_id)):
            if not bid:
                continue
            try:
                if self._on_cancel_batch is not None:
                    # A rejected pair is not a grant to settle a different session.
                    if not await self._on_cancel_batch(self.session_id, bid):
                        logger.info("频道 %s 的取消目标已失效或不属于当前会话", self.session_id)
                    continue
                if not turn.settled:
                    await client.call_tool("plan_reply", {
                        "session_id": self.session_id, "batch_id": bid,
                        "action": "silence", "wait_after_action": False, "intent": "bridge_interrupted",
                    })
            except Exception as exc:
                self.last_error = "本轮已中断，未能确认远端结算"
                logger.warning("频道 %s 无法确认取消结算 (%s)", self.session_id, type(exc).__name__)

    async def _run_attempt(
        self, client: Any, batch_id: str, attempt: int, prompt: str, images: Sequence[Tuple[bytes, str]],
    ) -> AgyTurnResult:
        cfg = self.config
        turn = TurnProgress(
            batch_id, attempt, cfg.backend, cfg.turn_timeout_seconds, cfg.turn_idle_timeout_seconds,
            delivery_tools=cfg.bridge_hints.settlement_tools if self.chat_type == "private" else (),
        )
        if isinstance(self._agy, CodexSession):
            call = self._agy.send_turn(
                prompt, client=client, images=list(images), expected_batch_id=batch_id,
                effort=cfg.effort, auto_finish=cfg.enable_hook_turn_termination,
                timeout_seconds=turn.total_timeout_seconds,
            )
        elif isinstance(self._agy, AgyAcpSession) and images:
            call = self._agy.send_turn(
                prompt, images=images, expected_batch_id=batch_id, timeout_seconds=turn.total_timeout_seconds,
            )
        else:
            call = self._agy.send_turn(
                prompt, expected_batch_id=batch_id, timeout_seconds=turn.total_timeout_seconds,
            )
        token = current_turn.set(turn)
        try:
            task = asyncio.create_task(call, name="bridge.provider_turn")
        finally:
            current_turn.reset(token)
        cancelled = asyncio.create_task(turn.cancel.wait(), name="bridge.cancel_wait")
        self._provider_task = task
        self._active_turn = turn
        status = "error"
        try:
            self._emit_status()
            while not task.done() and not turn.cancel.is_set():
                remaining = turn.remaining()
                if remaining <= 0:
                    break
                # Re-arm the idle timer promptly after a long tool finishes even
                # when the provider then stalls before returning another event.
                if turn.idle_timeout_seconds > 0:
                    remaining = min(remaining, turn.idle_timeout_seconds)
                await asyncio.wait({task, cancelled}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if turn.cancel.is_set() or not task.done():
                manual = turn.cancel.is_set()
                status = "cancelled" if manual else "timeout"
                if not manual:
                    turn.status = status
                if not task.cancelling():
                    task.cancel()
                # A timeout before any delivery is still eligible for the normal retry.
                # An in-flight send has unknown delivery status and must not be repeated.
                if manual or turn.pending_delivery:
                    await self._settle_interrupted(client, turn)
                return AgyTurnResult(
                    status="CANCELLED" if manual else "TIMEOUT",
                    error="用户取消" if manual else "本轮超过总时限或无进展时限",
                    duration_seconds=time.monotonic() - turn.started_mono,
                    settled_batch=manual or turn.settled or turn.pending_delivery,
                    turn_usage=dict(turn.usage),
                )
            result = task.result()
            turn.tokens(result.turn_usage)
            if not turn.tools:
                for step in result.tools_called:
                    turn.end_tool(step)
            if result.status != "SUCCESS" and turn.pending_delivery:
                await self._settle_interrupted(client, turn)
                result.settled_batch = True
            if result.status == "TIMEOUT":
                status = "timeout"
            elif (result.status == "SUCCESS" and not result.had_send_error
                  and (result.settled_batch or not batch_id or result.requested_rotation)):
                status = "success"
            return result
        except asyncio.CancelledError:
            # Supervisor shutdown is distinct from a WebUI request to cancel one attempt.
            status = "cancelled"
            raise
        finally:
            if not task.cancelling():
                task.cancel()
            cancelled.cancel()
            await asyncio.gather(task, cancelled, return_exceptions=True)
            turn.finish(status)
            self._recent_turns = (turn, *self._recent_turns[:19])
            self._provider_task = None
            self._active_turn = None
            self._emit_status()


    async def handle_wait_result(
        self,
        client: Any,
        payload: Dict[str, Any],
        images: Sequence[Tuple[bytes, str]],
    ) -> None:
        """Process one merged wait_events result (idle or events)."""
        status = str(payload.get("status") or "idle").strip().lower()
        new_ver = str(payload.get("prompt_version") or "").strip()
        new_prompt = payload.get("chat_prompt") if isinstance(payload.get("chat_prompt"), dict) else None

        if status == "idle":
            self.idle_polls += 1
            if payload.get("clear_context_triggered") is True:
                await self.rotate_session("clear_context")
                return
            await self._absorb_incoming_prompt(new_ver, new_prompt)
            await self._maybe_rotate_idle_session()
            self._emit_status()
            return

        if status != "events":
            logger.warning("频道 %s 收到非常规 wait_events 状态: %s", self.session_id, status)
            return

        if payload.get("clear_context_triggered") is True:
            await self.rotate_session("clear_context_on_event")
            return

        await self._absorb_incoming_prompt(new_ver, new_prompt)

        pre_inj = payload.get("pre_injections")
        if isinstance(pre_inj, dict) and isinstance(pre_inj.get("person_profiles"), list) and pre_inj["person_profiles"]:
            self._last_cold_profiles = [dict(p) for p in pre_inj["person_profiles"] if isinstance(p, dict)]
        payload_sessions = payload.get("sessions")
        if isinstance(payload_sessions, list):
            for s_item in payload_sessions:
                if isinstance(s_item, dict) and isinstance(s_item.get("recent_timeline"), list) and s_item["recent_timeline"]:
                    self._last_cold_timeline = [str(x) for x in s_item["recent_timeline"] if str(x).strip()]
                    break

        batch_id = str(payload.get("batch_id") or "").strip()
        followup = isinstance(payload.get("continue_chat"), dict)
        if followup and (not self._agy.is_running or not self._has_live_context):
            # The continuation references a live conversation. Never start an
            # empty provider context just to answer our own earlier message.
            await client.call_tool("plan_reply", {
                "batch_id": batch_id, "action": "silence", "session_id": self.session_id, "wait_after_action": False,
            })
            return
        if isinstance(self._agy, (CodexSession, AgyAcpSession)):
            attached_files = [{"index": i, "mime_type": mime} for i, (_, mime) in enumerate(images)]
        else:
            attached_files = await asyncio.to_thread(self._save_inbound_images_sync, batch_id, images)
        self.state = "thinking"
        self._emit_status()

        settled = False
        requested_rotation = False
        last_res: Optional[AgyTurnResult] = None
        prompt_deferred = bool(payload.get("prompt_deferred"))
        digest = self._recall_digest(payload)
        # Consume once. Never trust an interrupted, failed or unconfirmed turn as a reference.
        anchor, self._recall_anchor = self._recall_anchor, None

        for attempt in range(2):
            is_first_turn = not self._agy.is_running
            if is_first_turn and self._has_live_context:
                self._notify_context_reset("agy_restarted", count_rotation=True)
            turn_payload = dict(payload)
            used_cached_prompt_on_deferred = False
            if is_first_turn:
                # Turn 1 must always receive the full merged persona, never a partial updated_fields_only delta.
                turn_payload.pop("chat_prompt", None)
                effective_pending = self._cached_chat_prompt or self._pending_chat_prompt
                if prompt_deferred and self._cached_chat_prompt is not None and not self.known_prompt_version:
                    used_cached_prompt_on_deferred = True
                # If attempt=1 restarted a blank agy process using a hot payload, restore cached continuity context.
                if attempt > 0:
                    if self._last_cold_profiles:
                        pre_copy = dict(turn_payload.get("pre_injections") or {}) if isinstance(turn_payload.get("pre_injections"), dict) else {}
                        if not pre_copy.get("person_profiles"):
                            pre_copy["person_profiles"] = [dict(p) for p in self._last_cold_profiles]
                            turn_payload["pre_injections"] = pre_copy
                    if self._last_cold_timeline and isinstance(turn_payload.get("sessions"), list):
                        sess_copy = [dict(s) if isinstance(s, dict) else s for s in turn_payload["sessions"]]
                        for s_item in sess_copy:
                            if isinstance(s_item, dict) and s_item.get("session_id") == self.session_id:
                                if not s_item.get("recent_timeline"):
                                    s_item["recent_timeline"] = list(self._last_cold_timeline)
                                break
                        turn_payload["sessions"] = sess_copy
            else:
                effective_pending = self._pending_chat_prompt
            # Bound the distance to the last full copy; never chain pointers across turns.
            if not followup and anchor is not None and (
                is_first_turn or attempt > 0 or effective_pending is not None
                or anchor.reuses >= 3 or digest != anchor.digest
                or self._agy.conversation_id != anchor.conversation_id
            ):
                anchor = None
            if anchor is not None and not followup:
                pre_copy = dict(turn_payload["pre_injections"])
                pre_copy.pop("memories")
                pre_copy["memories_from_batch"] = anchor.batch_id
                turn_payload["pre_injections"] = pre_copy
            if isinstance(self._agy, CodexSession):
                turn_payload = self._agy.bind_voice_refs(turn_payload)
            turn_msg = format_turn_message(
                bridge_hints=self.config.bridge_hints,
                session_id=self.session_id,
                chat_type=self.chat_type,
                batch_payload=turn_payload,
                attached_image_files=attached_files,
                pending_chat_prompt=effective_pending,
                is_first_turn=is_first_turn,
                local_dirs_summary=self.config.session_local_dir_summaries.get(self.session_id) or None,
                hook_turn_termination=self.config.enable_hook_turn_termination,
                codex=isinstance(self._agy, CodexSession),
                acp=isinstance(self._agy, AgyAcpSession),
            )
            if attempt > 0 and batch_id:
                turn_msg += (
                    f"\n\n【重试提醒】上一轮尚未完成 batch_id={batch_id} 的结算，"
                    "请务必调用 execute_reply(wait_after_send=false) 或 "
                    "plan_reply(action='silence', wait_after_action=false) 完成结算后再结束本轮。"
                )
            res = await self._run_attempt(client, batch_id, attempt + 1, turn_msg, images)
            self._has_live_context = True
            last_res = res
            self._record_turn_usage(res)
            if res.requested_rotation:
                requested_rotation = True

            tu = res.turn_usage
            in_uncached = int(tu.get("input_tokens") or 0)
            in_cached = int(tu.get("cache_read_tokens") or 0)
            hit_pct = (100.0 * in_cached / (in_uncached + in_cached)) if (in_uncached + in_cached) > 0 else 0.0
            first_tool_str = f"{res.first_tool_elapsed_s:.1f}s" if res.first_tool_elapsed_s is not None else "-"
            logger.info(
                "频道 %s 轮次完成 (batch=%s, status=%s, settled=%s, dur=%.1fs, k=%d, first_tool=%s, uncached=%d, cached=%d [%.0f%%], out=%d, ctx=%d)",
                self.session_id,
                batch_id,
                res.status,
                res.settled_batch,
                res.duration_seconds,
                res.llm_calls,
                first_tool_str,
                in_uncached,
                in_cached,
                hit_pct,
                int(tu.get("output_tokens") or 0),
                res.last_context_tokens,
            )

            if res.status == "CANCELLED":
                await self._close_agy(grace_seconds=1.5)
                self._notify_context_reset("turn_cancelled", count_rotation=False)
                settled = True
                break

            if res.requested_rotation:
                # Session was cleared or server requested context rotation; batch is already invalidated.
                self._pending_chat_prompt = None
                settled = True
                break

            if res.had_send_error:
                # Server settled the batch and reported a concrete OneBot transport send failure.
                self._pending_chat_prompt = None
                self.errors += 1
                self.last_error = "execute_reply 发送通道异常，批次已结算"
                settled = True
                break

            if res.status == "SUCCESS":
                self._pending_chat_prompt = None
                if used_cached_prompt_on_deferred and self._cached_prompt_version and not self.known_prompt_version:
                    self.known_prompt_version = self._cached_prompt_version
                self.last_error = ""
                if res.settled_batch or not batch_id:
                    cid = self._agy.conversation_id
                    if followup and anchor and cid == anchor.conversation_id and not res.mcp_connection_error:
                        self._recall_anchor = anchor
                    elif digest and cid and batch_id and not res.mcp_connection_error:
                        if anchor is None:
                            self._recall_anchor = _RecallAnchor(cid, batch_id, digest)
                        elif cid == anchor.conversation_id:
                            self._recall_anchor = _RecallAnchor(cid, anchor.batch_id, digest, anchor.reuses + 1)
                    settled = True
                    break
                logger.warning("频道 %s 未结算 batch=%s (attempt=%d)，准备重试一次", self.session_id, batch_id, attempt + 1)
            else:
                self.errors += 1
                self.last_error = res.error or f"status={res.status}"
                logger.warning(
                    "频道 %s %s 执行异常 (batch=%s, attempt=%d, status=%s): %s",
                    self.session_id,
                    self.config.backend,
                    batch_id,
                    attempt + 1,
                    res.status,
                    self.last_error,
                )
                if res.status == "MODEL_UNAVAILABLE":
                    await self._close_agy(grace_seconds=1.5)
                    self._notify_context_reset("model_unavailable", count_rotation=False)
                    settled = res.settled_batch
                    break
                if res.status == "TURN_BLOCKED":
                    # Only settle the current batch. Never replay blocked requests.
                    settled = res.settled_batch
                    break
                # Retrying a signed-out provider cannot restore OAuth. Keep the
                # channel and its selected backend; check fresh credentials on the next batch.
                if res.status == "LOGIN_REQUIRED" or any(marker in self.last_error.lower() for marker in (
                    "not signed in", "not logged into antigravity",
                    "invalid_grant", "refresh_token_reused", "refresh_token_expired", "refresh_token_revoked",
                )):
                    self.last_error = f"{self.config.backend} 登录失效，请在无头值守页核对 Bot 账号并重新登录"
                    await self._close_agy(grace_seconds=1.5)
                    self._notify_context_reset("login_required", count_rotation=False)
                    settled = res.settled_batch
                    break
                if (
                    self._is_upstream_content_block(self.last_error)
                    and not res.mcp_connection_error
                    and self._agy.is_running
                ):
                    logger.info(
                        "频道 %s 触发上游安全拦截，保留当前热 agy 进程与上下文缓存避免冷启动浪费 (batch=%s)",
                        self.session_id,
                        batch_id,
                    )
                else:
                    await self._close_agy(grace_seconds=2.0)
                    self._notify_context_reset(f"agy_error_{res.status.lower()}", count_rotation=False)

            if res.mcp_connection_error:
                await self._close_agy(grace_seconds=2.0)
                self._notify_context_reset("agy_mcp_error", count_rotation=False)

            if res.settled_batch:
                settled = True
                break
            if followup:
                # A failed optional turn must not spawn fresh model calls.
                break
            if attempt == 0 and not self._stopping:
                self.retries += 1
                await asyncio.sleep(3.0)

        if not settled and batch_id:
            # Circuit breaker: prevent infinite billing loops by settling once via non-blocking silence
            self.errors += 1
            logger.error("频道 %s batch=%s 未结算，执行安全 silence 兜底结算", self.session_id, batch_id)
            try:
                await client.call_tool(
                    "plan_reply",
                    {
                        "batch_id": batch_id,
                        "action": "silence",
                        "session_id": self.session_id,
                        "wait_after_action": False,
                        "intent": "agy_bridge_circuit_breaker",
                    },
                )
            except Exception as exc:
                logger.warning("频道 %s 安全结算 batch=%s 失败: %s", self.session_id, batch_id, exc)

        self.batches_handled += 1
        self.state = "waiting"

        # Check deferred manual rotation, /clear tool rotation, or hard context cap after turn completes.
        # Soft token/turn thresholds wait for an idle gap so active chats and active plugin sessions are never cut mid-flow.
        if self._pending_rotate_reason:
            await self.rotate_session(self._pending_rotate_reason)
        elif requested_rotation:
            await self.rotate_session("tool_requested_rotation")
        elif (
            last_res is not None
            and last_res.last_context_tokens >= self.config.max_context_tokens
        ):
            await self.rotate_session(f"hard_context_{last_res.last_context_tokens}")
        else:
            self._emit_status()

    async def run_forever(self) -> None:
        """Main zero-token wait_events loop with automatic MCP reconnect and agy lifecycle management."""
        backoff = self.config.reconnect_initial_seconds
        had_prior_disconnect = False
        try:
            while not self._stopping:
                self.state = "connecting"
                self._emit_status()
                try:
                    async with self._client_factory() as client:
                        if had_prior_disconnect and self._agy.is_running:
                            await self.rotate_session("mcp_reconnected")
                        had_prior_disconnect = False
                        backoff = self.config.reconnect_initial_seconds
                        logger.info("频道 %s 已连接 Silica MCP，开始零 Token 监听", self.session_id)
                        while not self._stopping:
                            await self._maybe_rotate_idle_session()
                            self.state = "waiting"
                            self._emit_status()
                            payload, images = await client.wait_events_merged(
                                session_id=self.session_id,
                                timeout_seconds=self._effective_wait_timeout_seconds(),
                                known_prompt_version=self.known_prompt_version,
                                compact_wait_result=True,
                                session_epoch=self.session_epoch,
                            )
                            if self._stopping:
                                break
                            await self.handle_wait_result(client, payload, images)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    had_prior_disconnect = True
                    self.errors += 1
                    err_detail = _format_exception(exc)
                    self.last_error = err_detail
                    self.state = "reconnecting"
                    self._emit_status()
                    logger.warning("频道 %s MCP 连接中断，%.1fs 后重连: %s", self.session_id, backoff, err_detail)
                    await asyncio.sleep(backoff)
                    backoff = min(self.config.reconnect_max_seconds, backoff * 2.0)
        finally:
            self.state = "stopped"
            await self._close_agy(grace_seconds=1.5)
            self._emit_status()

    async def stop(self, *, grace_seconds: float = 1.5) -> None:
        self._stopping = True
        await self._close_agy(grace_seconds=grace_seconds)


class AgyBridgeSupervisor:
    """Discovers active Focus channels and supervises one ChannelWorker per session."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        worker_factory: Optional[Callable[[str], ChannelWorker]] = None,
        discover_client_factory: Optional[Callable[[], Any]] = None,
        is_rotation_deferred: Optional[Callable[[str], bool]] = None,
        on_session_rotated: Optional[Callable[[str, str], None]] = None,
        on_cancel_batch: Optional[Callable[[str, str], Awaitable[bool]]] = None,
    ) -> None:
        self.config = config
        self._worker_factory = worker_factory
        self._is_rotation_deferred = is_rotation_deferred
        self._on_session_rotated = on_session_rotated
        self._on_cancel_batch = on_cancel_batch
        self._discover_client_factory = discover_client_factory or (
            lambda: McpBridgeClient(
                url=config.mcp_url,
                token=config.mcp_token,
                request_timeout_seconds=30.0,
                sse_read_timeout_seconds=60.0,
            )
        )
        self.workers: Dict[str, ChannelWorker] = {}
        self._tasks: Dict[str, asyncio.Task[None]] = {}
        self._stopping = False
        self._started_at = time.time()
        self.last_discovery_error: str = ""
        self._instance_lock: Optional[BridgeInstanceLock] = (
            BridgeInstanceLock(config.lock_path) if config.enable_instance_lock else None
        )
        self._status_write_task: Optional[asyncio.Task[None]] = None
        self._status_write_dirty = False

    def acquire_instance_lock(self) -> Tuple[bool, str]:
        """Acquire the exclusive bridge lock so embedded & standalone CLI bridges never collide."""
        if self._instance_lock is None:
            return True, ""
        if self._instance_lock.is_locked:
            return True, ""
        if self._instance_lock.acquire():
            return True, ""
        holder = self._instance_lock.holder_info()
        return False, f"检测到已有另一个 agy 无头桥接器实例正在运行（{holder}，锁文件: {self.config.lock_path}）"

    def release_instance_lock(self) -> None:
        if self._instance_lock is not None:
            self._instance_lock.release()

    def _build_status_payload(self) -> Dict[str, Any]:
        return {
            "started_at": self._started_at,
            "updated_at": time.time(),
            "backend": self.config.backend,
            "model": self.config.model,
            "effort": self.config.effort,
            "mcp_url": self.config.mcp_url,
            "last_discovery_error": self.last_discovery_error,
            "channels": {sid: w.snapshot() for sid, w in sorted(list(self.workers.items()))},
        }

    def write_status_file(self) -> None:
        status_path = self.config.status_path
        payload = self._build_status_payload()
        try:
            status_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = status_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, status_path)
        except OSError as exc:
            logger.debug("写入桥接状态文件失败 (%s): %s", status_path, exc)

    def schedule_status_write(self) -> None:
        """Coalesced non-blocking status.json flush so worker transitions never stall the event loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self.write_status_file()
            return
        self._status_write_dirty = True
        if self._status_write_task is not None and not self._status_write_task.done():
            return

        async def _flush() -> None:
            while self._status_write_dirty:
                self._status_write_dirty = False
                await asyncio.to_thread(self.write_status_file)

        self._status_write_task = loop.create_task(_flush(), name="bridge.status_write")

    def ensure_channel(self, session_id: str) -> None:
        sid = session_id.strip()
        if not sid or sid in self.workers:
            return
        worker = (
            self._worker_factory(sid)
            if self._worker_factory is not None
            else ChannelWorker(
                session_id=sid,
                config=self.config,
                on_status_change=self.schedule_status_write,
                is_rotation_deferred=self._is_rotation_deferred,
                on_session_rotated=self._on_session_rotated,
                on_cancel_batch=self._on_cancel_batch,
            )
        )
        self.workers[sid] = worker
        self._tasks[sid] = asyncio.create_task(worker.run_forever(), name=f"bridge.channel.{sid}")
        logger.info("已注册无头值守频道: %s (chat_type=%s)", sid, worker.chat_type)
        self.schedule_status_write()

    async def discover_channels_once(self) -> List[str]:
        discovered: List[str] = []
        async with self._discover_client_factory() as client:
            res = await client.list_focus_chats()
        self.last_discovery_error = ""
        for item in res.get("sessions") or []:
            if isinstance(item, dict):
                sid = str(item.get("session_id") or "").strip()
                if sid:
                    discovered.append(sid)
                    self.ensure_channel(sid)
        if self._status_write_task is not None and not self._status_write_task.done():
            await self._status_write_task
        return discovered

    async def run_forever(self) -> None:
        ok, lock_err = await asyncio.to_thread(self.acquire_instance_lock)
        if not ok:
            self.last_discovery_error = lock_err
            raise RuntimeError(lock_err)

        self._stopping = False
        if self._worker_factory is None and self.config.backend == "agy":
            try:
                await sweep_orphaned_inflight_conversations(
                    self.config.data_dir,
                    resolve_agy_executable(self.config.agy_executable),
                )
            except Exception as exc:
                logger.warning("启动巡检无头 agy 残留会话异常: %s", exc)
        try:
            for sid in self.config.sessions:
                self.ensure_channel(sid)

            if self.config.auto_discover or not self.workers:
                while not self._stopping:
                    try:
                        found = await self.discover_channels_once()
                        if found or self.workers:
                            break
                        logger.info("尚未发现任何 Focus 活跃会话，10s 后重试发现...")
                    except Exception as exc:
                        self.last_discovery_error = _format_exception(exc)
                        logger.warning("连接 Silica MCP 发现会话失败，5s 后重试: %s", self.last_discovery_error)
                    await asyncio.sleep(5.0)

            while not self._stopping:
                await asyncio.sleep(max(10.0, float(self.config.discover_interval_seconds)))
                if self._stopping:
                    break
                if self.config.auto_discover:
                    try:
                        await self.discover_channels_once()
                    except Exception as exc:
                        self.last_discovery_error = _format_exception(exc)
                        logger.debug("周期发现会话失败: %s", self.last_discovery_error)
                self.schedule_status_write()
        except asyncio.CancelledError:
            raise
        finally:
            await self.stop()

    async def stop(self, *, grace_seconds: float = 1.5) -> None:
        self._stopping = True
        workers = list(self.workers.values())

        async def _stop_one(worker: ChannelWorker) -> None:
            try:
                await worker.stop(grace_seconds=grace_seconds)
            except TypeError:
                await worker.stop()

        if workers:
            await asyncio.gather(*(_stop_one(w) for w in workers), return_exceptions=True)
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        if self._status_write_task is not None and not self._status_write_task.done():
            try:
                await asyncio.wait_for(self._status_write_task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                self._status_write_task.cancel()
        self._status_write_task = None
        await asyncio.to_thread(self.write_status_file)
        self.release_instance_lock()


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="maibot-mcp-bridge",
        description="Zero-token Python wait_events bridge driving persistent headless agy ACP channel workers.",
    )
    parser.add_argument("--root", default="", help="Project root holding config/config.toml and data/ (default: cwd)")
    parser.add_argument("--model", default=None, help="agy model slug (default: config.toml [bridge].model or gemini-4-carbon-medium)")
    parser.add_argument("--effort", default=None, help="Optional reasoning effort supported by the selected model")
    parser.add_argument("--sessions", nargs="*", default=None, help="Explicit session_ids to watch")
    parser.add_argument("--no-auto-discover", action="store_true", help="Disable periodic list_focus_chats auto-discovery")
    parser.add_argument("--wait-timeout", type=float, default=None, help="wait_events long-poll timeout seconds")
    parser.add_argument("--turn-idle-timeout", type=float, default=None, help="Idle progress timeout (0 disables)")
    parser.add_argument("--turn-timeout", type=float, default=None, help="Max seconds for one agy turn")
    parser.add_argument("--max-turns", type=int, default=None, help="Soft-rotate channel agy session after N turns once idle (0 disables)")
    parser.add_argument("--soft-context-tokens", type=int, default=None, help="Soft-rotate channel agy session when context exceeds N tokens and chat becomes idle (0 disables)")
    parser.add_argument("--soft-idle-seconds", type=float, default=None, help="Idle seconds required before executing a pending soft rotation")
    parser.add_argument("--max-context-tokens", type=int, default=None, help="Hard-rotate channel agy session when step context exceeds N tokens")
    parser.add_argument("--max-idle-rotate", type=float, default=None, help="Rotate active channel session after N idle seconds")
    parser.add_argument("--mcp-url", default="", help="Silica MCP URL (default: config.toml server.mcp_port or mcp_config.json)")
    parser.add_argument("--mcp-token", default="", help="Silica MCP bearer token (default: MAIBOT_MCP_TOKEN or mcp_config.json)")
    parser.add_argument("--agy-path", default=None, help="Explicit path to agy executable")
    parser.add_argument("--data-dir", default="", help="Silica data directory (default: <root>/data)")
    parser.add_argument("--dangerously-skip-permissions", action="store_true", help="Legacy flag; Antigravity ACP always enforces channel tool permissions")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG|INFO|WARNING)")
    return parser


async def _run_cli_async(cfg: BridgeConfig) -> int:
    sup = AgyBridgeSupervisor(cfg)
    loop = asyncio.get_running_loop()
    stop_ev = asyncio.Event()
    sig_count = 0

    def _request_stop() -> None:
        if not stop_ev.is_set():
            logger.info("收到退出信号，正在优雅关闭所有无头频道进程...")
            stop_ev.set()

    def _handle_sig(_signum: int, _frame: object = None) -> None:
        nonlocal sig_count
        sig_count += 1
        if sig_count == 1:
            loop.call_soon_threadsafe(_request_stop)
        else:
            raise KeyboardInterrupt

    prev_handlers: Dict[Any, Any] = {}
    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                prev_handlers[sig] = signal.signal(sig, _handle_sig)
            except (ValueError, OSError):
                pass

    runner_task = asyncio.create_task(sup.run_forever(), name="bridge.supervisor")
    stop_task = asyncio.create_task(stop_ev.wait(), name="bridge.stop_wait")
    try:
        done, _pending = await asyncio.wait({runner_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if stop_task in done:
            runner_task.cancel()
            try:
                await runner_task
            except asyncio.CancelledError:
                pass
        else:
            runner_task.result()
    except KeyboardInterrupt:
        runner_task.cancel()
        try:
            await runner_task
        except asyncio.CancelledError:
            pass
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError):
                pass
        stop_task.cancel()
        await sup.stop()
    return 0


def _load_cli_defaults_from_config(root_dir: Path) -> Tuple[str, Optional[Any], Optional[Any]]:
    cfg_path = root_dir / "config" / "config.toml"
    if not cfg_path.is_file():
        return "", None, None
    try:
        from maibot_mcp.core.config import AppConfig
        import tomlkit

        raw = tomlkit.loads(cfg_path.read_text(encoding="utf-8"))
        app_cfg = AppConfig.model_validate(raw.unwrap())
        host = app_cfg.server.host.strip() or "127.0.0.1"
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{app_cfg.server.mcp_port}/mcp", app_cfg.bridge, app_cfg.files.local_dirs
    except Exception as exc:
        logger.debug("加载 config.toml 桥接默认参数跳过: %s", exc)
        return "", None, None


def cli_main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_arg_parser().parse_args(list(argv) if argv is not None else None)
    root_dir = Path(args.root).resolve() if str(args.root or "").strip() else Path.cwd().resolve()
    data_dir = Path(args.data_dir).resolve() if args.data_dir.strip() else (root_dir / "data").resolve()
    setup_logging(data_dir / "agy_bridge" / "logs", level=args.log_level)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("mcp").setLevel(logging.WARNING)

    cfg_url, cfg_bridge, cfg_local_dirs = _load_cli_defaults_from_config(root_dir)
    session_read_dirs: Dict[str, List[str]] = {}
    session_summaries: Dict[str, List[Dict[str, Any]]] = {}
    if cfg_local_dirs is not None:
        from maibot_mcp.media.local_dirs import collect_session_local_dir_grants

        session_read_dirs, session_summaries = collect_session_local_dir_grants(
            cfg_local_dirs,
            app_root_dir=root_dir,
        )
    try:
        mcp_url, mcp_token = resolve_mcp_connection(
            mcp_url=args.mcp_url or cfg_url,
            mcp_token=args.mcp_token,
        )
    except ValueError as exc:
        logger.error("%s", exc)
        return 2

    def _pick(val: Any, cfg_attr: str, fallback: Any) -> Any:
        if val is not None:
            return val
        if cfg_bridge is not None:
            return getattr(cfg_bridge, cfg_attr, fallback)
        return fallback

    sessions_list = list(args.sessions) if args.sessions is not None else list(cfg_bridge.sessions if cfg_bridge else [])
    auto_disc_default = bool(cfg_bridge.auto_discover) if cfg_bridge is not None else True
    agy_exe = resolve_agy_executable(str(_pick(args.agy_path, "agy_executable", "")))
    soft_ctx = max(0, int(_pick(args.soft_context_tokens, "soft_rotate_context_tokens", 220_000)))
    hard_ctx = max(20_000, int(_pick(args.max_context_tokens, "max_context_tokens", 350_000)))
    if soft_ctx > hard_ctx:
        logger.error("非法参数: soft_rotate_context_tokens (%d) 不能大于 max_context_tokens (%d)", soft_ctx, hard_ctx)
        return 2
    backend = str(_pick(None, "backend", "agy"))
    cfg = BridgeConfig(
        mcp_url=mcp_url,
        mcp_token=mcp_token,
        agy_executable=agy_exe,
        backend=backend,
        model=str(_pick(args.model, "codex_model" if backend == "codex" else "model", "gemini-4-carbon-medium")),
        effort=str(_pick(args.effort, "codex_effort" if backend == "codex" else "effort", "")),
        data_dir=data_dir,
        sessions=sessions_list,
        auto_discover=(False if args.no_auto_discover else auto_disc_default) or (not sessions_list),
        wait_timeout_seconds=max(10.0, min(float(_pick(args.wait_timeout, "wait_timeout_seconds", 180.0)), 280.0)),
        turn_idle_timeout_seconds=max(0.0, float(_pick(args.turn_idle_timeout, "turn_idle_timeout_seconds", 0.0))),
        turn_timeout_seconds=max(30.0, float(_pick(args.turn_timeout, "turn_timeout_seconds", 150.0))),
        max_turns_per_session=max(0, int(_pick(args.max_turns, "max_turns_per_session", 0))),
        soft_rotate_context_tokens=soft_ctx,
        soft_rotate_idle_seconds=max(60.0, float(_pick(args.soft_idle_seconds, "soft_rotate_idle_seconds", 1200.0))),
        max_context_tokens=hard_ctx,
        max_idle_rotate_seconds=max(300.0, float(_pick(args.max_idle_rotate, "max_idle_rotate_seconds", 21600.0))),
        dangerously_skip_permissions=bool(
            args.dangerously_skip_permissions
            or (cfg_bridge.dangerously_skip_permissions if cfg_bridge is not None else False)
        ),
        enable_hook_turn_termination=bool(_pick(None, "enable_hook_turn_termination", True)),
        session_extra_read_dirs=session_read_dirs,
        session_local_dir_summaries=session_summaries,
    )
    logger.info(
        "启动 Silica 无头 agy 桥接器 (model=%s, mcp_url=%s, agy=%s, max_turns=%d, max_ctx=%d)",
        cfg.model,
        cfg.mcp_url,
        cfg.agy_executable,
        cfg.max_turns_per_session,
        cfg.max_context_tokens,
    )
    try:
        return asyncio.run(_run_cli_async(cfg))
    except KeyboardInterrupt:
        return 0
    except RuntimeError as exc:
        logger.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(cli_main())
