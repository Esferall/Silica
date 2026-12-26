"""Logging configuration with secret redaction and in-memory ring buffer."""

from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Deque, Dict, List, Optional

import logging
import re
import sys
import threading
import time

_SECRET_PATTERN = re.compile(
    r"(Bearer\s+|access_token=|api_key['\"]?\s*[:=]\s*['\"]?|mbmcp_|\bsk-)([A-Za-z0-9._\-]{6,})",
    re.IGNORECASE,
)


class SecretRedactingFilter(logging.Filter):
    """Mask Bearer tokens and API keys before log formatting."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _SECRET_PATTERN.sub(r"\1***", record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    _SECRET_PATTERN.sub(r"\1***", arg) if isinstance(arg, str) else arg for arg in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: _SECRET_PATTERN.sub(r"\1***", v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


class RingBufferLogHandler(logging.Handler):
    """Thread-safe in-memory ring buffer for recent log inspection in WebUI."""

    def __init__(self, maxlen: int = 400) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._records: Deque[Dict[str, str]] = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "timestamp": self.formatter.formatTime(record, "%Y-%m-%d %H:%M:%S") if self.formatter else "",
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            }
            with self._lock:
                self._records.append(entry)
        except Exception:
            self.handleError(record)

    def recent(self, limit: int = 200) -> List[Dict[str, str]]:
        with self._lock:
            items = list(self._records)
        return items[-max(1, limit) :]


_ring_handler: Optional[RingBufferLogHandler] = None


def get_recent_logs(limit: int = 200) -> List[Dict[str, str]]:
    if _ring_handler is None:
        return []
    return _ring_handler.recent(limit=limit)


DEFAULT_SUPPRESS_LIBRARIES = (
    "httpx",
    "httpcore",
    "urllib3",
    "uvicorn.access",
    "aiohttp.access",
    "mcp.server.streamable_http",
    "mcp.client.streamable_http",
)


def cleanup_old_logs(log_dir: Path, cleanup_days: int) -> int:
    """Delete rotated log files older than cleanup_days."""
    if cleanup_days <= 0 or not log_dir.is_dir():
        return 0
    cutoff = time.time() - int(cleanup_days) * 86400.0
    removed = 0
    for path in log_dir.glob("maibot-mcp.log.*"):
        if not path.is_file():
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    return removed


def apply_log_suppression(suppress_libraries: Optional[List[str]] = None) -> None:
    """Apply WARNING floor to noisy third-party loggers."""
    targets = list(DEFAULT_SUPPRESS_LIBRARIES)
    if suppress_libraries:
        for lib in suppress_libraries:
            name = str(lib).strip()
            if name and name not in targets:
                targets.append(name)
    for noisy in targets:
        logging.getLogger(noisy).setLevel(logging.WARNING)


def setup_logging(
    log_dir: Path,
    level: str = "INFO",
    *,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 10,
    cleanup_days: int = 30,
    suppress_libraries: Optional[List[str]] = None,
) -> None:
    """Configure root console, rotating file, and in-memory ring logging."""
    global _ring_handler
    log_dir.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(log_dir, cleanup_days)
    log_level = getattr(logging, level.upper(), logging.INFO)
    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = SecretRedactingFilter()

    root = logging.getLogger()
    root.setLevel(log_level)
    root.handlers.clear()

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(log_level)
    console.setFormatter(fmt)
    console.addFilter(redactor)
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        log_dir / "maibot-mcp.log",
        maxBytes=max(65536, int(max_bytes)),
        backupCount=max(1, int(backup_count)),
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(fmt)
    file_handler.addFilter(redactor)
    root.addHandler(file_handler)

    ring = RingBufferLogHandler(maxlen=500)
    ring.setLevel(logging.INFO)
    ring.setFormatter(fmt)
    ring.addFilter(redactor)
    root.addHandler(ring)
    _ring_handler = ring

    apply_log_suppression(suppress_libraries)


def get_logger(name: str, *, prefix: Optional[str] = None) -> logging.Logger:
    """Return a named application logger."""
    full_name = f"maibot_mcp.{name}" if not name.startswith("maibot_mcp") else name
    if prefix:
        full_name = f"{full_name}.{prefix}"
    return logging.getLogger(full_name)
