"""事件循环卡顿看门狗（1:1 对齐 MaiBot src/common/event_loop_watchdog.py）。

按固定间隔测量「本应醒来的时间」与「实际醒来的时间」的差值并写入日志，
同时保留最近卡顿统计供 WebUI 状态接口展示。
"""

from __future__ import annotations

from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

import asyncio
import sys
import threading
import time
import traceback

from maibot_mcp.core.logging import get_logger

logger = get_logger("event_loop_watchdog")

DEFAULT_INTERVAL_SECONDS = 1.0
DEFAULT_WARN_THRESHOLD_SECONDS = 0.5


class EventLoopLagWatchdog:
    """周期性测量当前事件循环的延迟，超过阈值时记录警告并累计统计。"""

    def __init__(
        self,
        loop_name: str,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        warn_threshold_seconds: float = DEFAULT_WARN_THRESHOLD_SECONDS,
    ) -> None:
        self.loop_name = loop_name
        self.interval_seconds = max(0.1, float(interval_seconds))
        self.warn_threshold_seconds = max(0.01, float(warn_threshold_seconds))
        self._enabled = True
        self._lag_count: int = 0
        self._max_lag_seconds: float = 0.0
        self._last_lag_seconds: float = 0.0
        self._last_lag_at: Optional[float] = None
        self._last_lag_stack: str = ""
        self._recent_lags: Deque[Dict[str, Any]] = deque(maxlen=20)
        self._started_at: float = time.time()
        self._heartbeat_mono: float = time.monotonic()
        self._loop_thread_id: int = 0
        self._pending_stall_stack: str = ""
        self._stall_captured: bool = False
        self._stop_sampler = threading.Event()
        self._sampler_thread: Optional[threading.Thread] = None

    def update_config(self, *, enabled: bool, warn_threshold_seconds: float) -> None:
        self._enabled = bool(enabled)
        self.warn_threshold_seconds = max(0.01, float(warn_threshold_seconds))

    @staticmethod
    def _format_thread_stack(thread_id: int, max_frames: int = 10) -> str:
        frame = sys._current_frames().get(thread_id)
        if frame is None:
            return ""
        lines: List[str] = []
        for entry in traceback.extract_stack(frame, limit=max_frames):
            lines.append(f"{entry.filename}:{entry.lineno} in {entry.name}")
        return " -> ".join(lines[-8:])

    def _run_stack_sampler(self) -> None:
        poll_interval = min(0.25, max(0.05, self.warn_threshold_seconds / 2.0))
        while not self._stop_sampler.wait(poll_interval):
            if not self._enabled or not self._loop_thread_id or self._stall_captured:
                continue
            elapsed = time.monotonic() - self._heartbeat_mono
            if elapsed >= (self.interval_seconds + self.warn_threshold_seconds):
                sample = self._format_thread_stack(self._loop_thread_id)
                if sample:
                    self._pending_stall_stack = sample
                    self._stall_captured = True

    async def run(self) -> None:
        """持续测量循环延迟；循环被阻塞期间本协程不会运行，恢复后只告警一次并附带阻塞期堆栈样本。"""
        loop = asyncio.get_running_loop()
        self._loop_thread_id = threading.get_ident()
        self._heartbeat_mono = time.monotonic()
        self._stop_sampler.clear()
        sampler = threading.Thread(
            target=self._run_stack_sampler,
            name=f"watchdog_sampler:{self.loop_name}",
            daemon=True,
        )
        self._sampler_thread = sampler
        sampler.start()
        try:
            while True:
                self._heartbeat_mono = time.monotonic()
                self._stall_captured = False
                self._pending_stall_stack = ""
                expected_wakeup = loop.time() + self.interval_seconds
                await asyncio.sleep(self.interval_seconds)

                if not self._enabled:
                    continue

                lag_seconds = loop.time() - expected_wakeup
                if lag_seconds >= self.warn_threshold_seconds:
                    now = time.time()
                    stack_sample = self._pending_stall_stack
                    self._lag_count += 1
                    self._last_lag_seconds = lag_seconds
                    self._last_lag_at = now
                    if lag_seconds > self._max_lag_seconds:
                        self._max_lag_seconds = lag_seconds
                    if stack_sample:
                        self._last_lag_stack = stack_sample
                    entry: Dict[str, Any] = {
                        "timestamp": now,
                        "lag_seconds": round(lag_seconds, 3),
                        "threshold_seconds": round(self.warn_threshold_seconds, 3),
                    }
                    if stack_sample:
                        entry["stack_sample"] = stack_sample
                    self._recent_lags.append(entry)
                    if stack_sample:
                        logger.warning(
                            "事件循环卡顿: loop=%s 迟到=%.2fs (告警阈值 %.2fs) | stack=%s",
                            self.loop_name,
                            lag_seconds,
                            self.warn_threshold_seconds,
                            stack_sample,
                        )
                    else:
                        logger.warning(
                            "事件循环卡顿: loop=%s 迟到=%.2fs (告警阈值 %.2fs)",
                            self.loop_name,
                            lag_seconds,
                            self.warn_threshold_seconds,
                        )
        finally:
            self._stop_sampler.set()
            if self._sampler_thread is sampler:
                self._sampler_thread = None

    def status(self) -> Dict[str, Any]:
        return {
            "loop_name": self.loop_name,
            "enabled": self._enabled,
            "interval_seconds": self.interval_seconds,
            "warn_threshold_seconds": self.warn_threshold_seconds,
            "lag_count": self._lag_count,
            "max_lag_seconds": round(self._max_lag_seconds, 3),
            "last_lag_seconds": round(self._last_lag_seconds, 3),
            "last_lag_at": self._last_lag_at,
            "last_lag_stack": self._last_lag_stack,
            "started_at": self._started_at,
            "recent_lags": list(self._recent_lags),
        }


def start_watchdog(
    loop_name: str,
    *,
    enabled: bool = True,
    warn_threshold_seconds: float = DEFAULT_WARN_THRESHOLD_SECONDS,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
) -> Tuple[Optional[EventLoopLagWatchdog], Optional[asyncio.Task[None]]]:
    """在当前事件循环上启动看门狗，未启用时返回 ``(None, None)``。"""
    if not enabled:
        return None, None

    watchdog = EventLoopLagWatchdog(
        loop_name=loop_name,
        interval_seconds=interval_seconds,
        warn_threshold_seconds=warn_threshold_seconds,
    )
    task = asyncio.create_task(watchdog.run(), name=f"event_loop_watchdog:{loop_name}")
    logger.debug(
        "事件循环看门狗已启动: loop=%s 告警阈值=%.2fs",
        loop_name,
        watchdog.warn_threshold_seconds,
    )
    return watchdog, task
