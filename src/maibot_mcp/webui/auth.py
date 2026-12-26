"""Local WebUI authentication, session management, loopback Host/Origin checks, and SSRF guard."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any, Dict, Iterable, Tuple
from urllib.parse import urlparse

from fastapi import Request, Response

import hmac
import json
import os
import secrets
import threading
import time

from maibot_mcp.core.net_guard import resolve_outbound_endpoint_sync

_SESSION_TTL_SECONDS = 12 * 60 * 60
_ALLOWED_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver"})


def _extract_host_port(netloc: str, default_port: int | None = None) -> Tuple[str, int | None]:
    raw = netloc.strip().lower()
    if not raw:
        return "", None
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1:
            return "", None
        host = raw[1:end]
        rest = raw[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host, int(rest[1:])
        return host, default_port
    if ":" in raw:
        host, port_str = raw.rsplit(":", 1)
        if port_str.isdigit():
            return host, int(port_str)
    return raw, default_port


def _extract_hostname(netloc: str) -> str:
    host, _ = _extract_host_port(netloc)
    return host


def is_allowed_loopback_host(host_header: str) -> bool:
    """Allow only loopback Host headers (blocks DNS rebinding domains)."""
    if not host_header:
        return True
    return _extract_hostname(host_header) in _ALLOWED_LOOPBACK_HOSTS


def is_allowed_loopback_origin(
    origin_header: str,
    *,
    expected_host: str = "",
    expected_scheme: str = "",
) -> bool:
    """Allow only exact same-origin loopback HTTP(S) Origin headers (blocks cross-site & cross-port requests)."""
    cleaned = origin_header.strip()
    if not cleaned:
        return True
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return False
    if expected_scheme.strip() and scheme != expected_scheme.strip().lower():
        return False
    default_port = 443 if scheme == "https" else 80
    orig_host, orig_port = _extract_host_port(parsed.netloc, default_port)
    if orig_host not in _ALLOWED_LOOPBACK_HOSTS:
        return False
    if expected_host.strip():
        exp_host, exp_port = _extract_host_port(expected_host, default_port)
        if orig_host != exp_host or orig_port != exp_port:
            return False
    return True


def validate_public_url(
    url: str,
    *,
    allowed_schemes: Iterable[str] = ("http", "https"),
    require_public_network: bool = True,
) -> str:
    """Validate an outbound URL (aligned with MaiBot src/common/network_security.py)."""
    ep = resolve_outbound_endpoint_sync(
        url,
        allowed_schemes=allowed_schemes,
        require_public_network=require_public_network,
    )
    return ep.url


class LoginAttempts:
    """In-memory brute-force rate limiter per client address."""

    def __init__(self, *, max_failures: int = 5, block_seconds: float = 60.0) -> None:
        self._max_failures = max_failures
        self._block_seconds = block_seconds
        self._lock = threading.Lock()
        self._state: Dict[str, Tuple[int, float]] = {}

    def is_blocked(self, address: str) -> bool:
        now = time.monotonic()
        with self._lock:
            entry = self._state.get(address)
            if entry is None:
                return False
            count, unblock_at = entry
            if unblock_at > 0 and now < unblock_at:
                return True
            if unblock_at > 0 and now >= unblock_at:
                self._state.pop(address, None)
            return False

    def record(self, address: str, success: bool) -> None:
        now = time.monotonic()
        with self._lock:
            if success:
                self._state.pop(address, None)
                return
            count, _ = self._state.get(address, (0, 0.0))
            count += 1
            unblock_at = (now + self._block_seconds) if count >= self._max_failures else 0.0
            self._state[address] = (count, unblock_at)


class WebUiAuthManager:
    """Manages local WebUI admin token persistence and HMAC-bound session cookies."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.data_dir / "webui_auth.json"
        suffix = sha256(str(self.data_dir).encode("utf-8")).hexdigest()[:10]
        self.cookie_name = f"maibot_mcp_webui_{suffix}"
        self._lock = threading.RLock()
        self._sessions: Dict[str, float] = {}
        self.attempts = LoginAttempts()
        self.newly_created = False
        self._data = self._load_or_init()

    def _load_or_init(self) -> Dict[str, Any]:
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("access_token"), str) and len(raw["access_token"]) >= 10:
                    return raw
            except (OSError, ValueError):
                pass
        self.newly_created = True
        init_data = {
            "access_token": f"mbui_{secrets.token_urlsafe(32)}",
            "token_source": "generated",
            "updated_at": time.time(),
        }
        self._write_atomic(init_data)
        return init_data

    def _write_atomic(self, payload: Dict[str, Any]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.{secrets.token_hex(4)}.tmp")
        encoded = json.dumps(payload, ensure_ascii=False, indent=2)
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(encoded)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, self.path)

    @property
    def token(self) -> str:
        with self._lock:
            return str(self._data["access_token"])

    @property
    def token_source(self) -> str:
        with self._lock:
            return str(self._data.get("token_source") or "generated")

    def verify_token(self, candidate: str) -> bool:
        cleaned = candidate.strip()
        if not cleaned:
            return False
        return secrets.compare_digest(self.token.encode("utf-8"), cleaned.encode("utf-8"))

    def _session_digest(self, raw_session: str) -> str:
        return hmac.new(self.token.encode("utf-8"), raw_session.encode("utf-8"), sha256).hexdigest()

    def _prune_sessions(self) -> None:
        now = time.time()
        expired = [k for k, exp in self._sessions.items() if exp <= now]
        for k in expired:
            self._sessions.pop(k, None)

    def create_session(self) -> str:
        raw_session = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_sessions()
            if len(self._sessions) >= 64:
                oldest = next(iter(self._sessions))
                self._sessions.pop(oldest, None)
            self._sessions[self._session_digest(raw_session)] = time.time() + _SESSION_TTL_SECONDS
        return raw_session

    def set_session_cookie(self, response: Response, raw_session: str) -> None:
        response.set_cookie(
            key=self.cookie_name,
            value=raw_session,
            max_age=_SESSION_TTL_SECONDS,
            httponly=True,
            samesite="strict",
            path="/",
        )

    def clear_session_cookie(self, response: Response) -> None:
        response.delete_cookie(key=self.cookie_name, path="/")

    def revoke_session(self, raw_session: str | None) -> None:
        if not raw_session:
            return
        with self._lock:
            self._sessions.pop(self._session_digest(raw_session), None)

    def is_bearer_authenticated(self, request: Request) -> bool:
        auth_header = request.headers.get("authorization", "")
        return bool(auth_header.startswith("Bearer ") and self.verify_token(auth_header[7:]))

    def is_request_authenticated(self, request: Request) -> bool:
        if self.is_bearer_authenticated(request):
            return True
        raw_cookie = request.cookies.get(self.cookie_name)
        if not raw_cookie:
            return False
        with self._lock:
            self._prune_sessions()
            exp = self._sessions.get(self._session_digest(raw_cookie))
            return bool(exp is not None and exp > time.time())

    def update_token(self, new_token: str) -> str:
        cleaned = new_token.strip()
        if len(cleaned) < 10:
            raise ValueError("管理 Token 长度至少需要 10 位")
        with self._lock:
            self._data = {
                "access_token": cleaned,
                "token_source": "configured",
                "updated_at": time.time(),
            }
            self._write_atomic(self._data)
            self._sessions.clear()
            return self.create_session()

    def regenerate_token(self) -> Tuple[str, str]:
        fresh = f"mbui_{secrets.token_urlsafe(32)}"
        with self._lock:
            self._data = {
                "access_token": fresh,
                "token_source": "generated",
                "updated_at": time.time(),
            }
            self._write_atomic(self._data)
            self._sessions.clear()
            return fresh, self.create_session()
