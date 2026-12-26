"""Outbound local GPT-SoVITS Text-to-Speech synthesis, permission/rate-limit guardrails, and server management."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from uuid import uuid4

import asyncio
import httpx
import json
import os
import re
import struct
import subprocess
import threading
import time

from maibot_mcp.core.config import ConfigManager, TtsConfig
from maibot_mcp.core.logging import get_logger
from maibot_mcp.media.tts_router import RoutingDecision, SessionRoutingRuntime, TtsRouter
from maibot_mcp.onebot.models import parse_session_id

logger = get_logger("media.tts")

GPT_SOVITS_MODEL_MODES: Tuple[Dict[str, str], ...] = (
    {"id": "gpt-sovits-local", "label": "标准质量（默认步数 · 推荐）"},
    {"id": "gpt-sovits-fast", "label": "提速模式（16 步）"},
)
GPT_SOVITS_MODEL_IDS: Tuple[str, ...] = tuple(item["id"] for item in GPT_SOVITS_MODEL_MODES)
TTS_TEXT_LANGS: Tuple[str, ...] = ("zh", "ja", "en")

_VOICE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_SESSION_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_RECENT_EVENTS = 50
_AUDIO_CACHE_MAX_FILES = 80
_AUDIO_CACHE_MAX_AGE_SECONDS = 3 * 24 * 3600
_MAX_AUDIO_RESPONSE_BYTES = 32 * 1024 * 1024
_COLD_SYNTHESIS_TIMEOUT_SECONDS = 120.0
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
_PREVIEW_CACHE_MAX_ITEMS = 16
_SERVER_LOG_MAX_BYTES = 5 * 1024 * 1024
_SERVER_LOG_BACKUP_COUNT = 3
_SERVER_LOG_TAIL_READ_BYTES = 32 * 1024
_PREVIEW_CACHE_TTL_SECONDS = 600.0
_EVENT_ALLOWED_KEYS = (
    "timestamp",
    "session_id",
    "display_name",
    "source",
    "model",
    "voice",
    "ref_id",
    "requested_ref_id",
    "actual_refs",
    "text",
    "style",
    "duration_seconds",
    "sample_rate",
    "latency_ms",
    "chunks",
    "split_reason",
    "retried",
    "attempts",
    "ar_model",
    "ar_prompt_lang",
    "acoustic_mode",
    "stage_ms",
    "message_id",
    "audio_path",
)


def session_voice_cache_slug(session_id: str) -> str:
    """Convert session_id into a safe single-segment directory name for per-session voice cache isolation."""
    cleaned = _SESSION_SLUG_RE.sub("_", (session_id or "").strip()).strip("_.")
    return cleaned[:96] or "shared"


def _ext_for_mime(mime_type: str) -> str:
    low = mime_type.split(";", 1)[0].strip().lower()
    if low == "audio/mpeg":
        return ".mp3"
    if low == "audio/ogg":
        return ".ogg"
    if low == "audio/flac":
        return ".flac"
    if low == "audio/mp4":
        return ".m4a"
    return ".wav"


def _prune_audio_cache_dir(cache_dir: Path, *, max_files: int, max_age_seconds: int) -> None:
    if not cache_dir.is_dir():
        return
    now = time.time()
    entries: List[Tuple[float, Path]] = []
    for p in cache_dir.iterdir():
        if not p.is_file() or p.name.endswith(".tmp"):
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if (now - mtime) > max_age_seconds:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        else:
            entries.append((mtime, p))
    if len(entries) > max_files:
        entries.sort(key=lambda item: item[0])
        for _, old_path in entries[: len(entries) - max_files]:
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass


class VoiceTtsError(RuntimeError):
    """Domain error for local GPT-SoVITS configuration, synthesis, or connection failures."""

    def __init__(self, message: str, *, status_code: int = 500, error_type: str = "tts_error") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


@dataclass
class TtsSynthesisResult:
    audio_bytes: bytes
    mime_type: str
    model: str
    voice: str
    ref_id: str
    text: str
    style: str
    duration_seconds: float
    sample_rate: int
    latency_ms: int
    bucket: str = ""
    scene: str = ""
    breath_level: int = 0
    requested_ref_id: str = ""
    actual_refs: str = ""
    chunks: int = 1
    split_reason: str = ""
    retried: bool = False
    attempts: int = 1
    ar_model: str = ""
    ar_prompt_lang: str = ""
    acoustic_mode: str = ""
    stage_ms: str = ""


@dataclass
class CachedTtsPreview:
    preview_id: str
    created_at: float
    text: str
    voice: str
    model: str
    style: str
    bucket: str
    ref_id: str
    result: TtsSynthesisResult


def _today_key(now: Optional[float] = None) -> str:
    dt = datetime.now() if now is None else datetime.fromtimestamp(now)
    return dt.strftime("%Y-%m-%d")


def _is_valid_wav(data: bytes) -> bool:
    return len(data) >= 44 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"


def _wav_duration_seconds(data: bytes) -> float:
    """Parse RIFF/WAVE PCM header to compute exact clip duration in seconds."""
    if not _is_valid_wav(data):
        return 0.0
    offset = 12
    byte_rate = 0
    data_size = 0
    total = len(data)
    while offset + 8 <= total:
        chunk_id = data[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        payload_start = offset + 8
        if chunk_id == b"fmt " and chunk_size >= 16 and payload_start + 16 <= total:
            byte_rate = struct.unpack_from("<I", data, payload_start + 8)[0]
        elif chunk_id == b"data":
            data_size = min(chunk_size, max(0, total - payload_start))
            break
        offset = payload_start + chunk_size + (chunk_size & 1)
    if byte_rate > 0 and data_size > 0:
        return round(data_size / float(byte_rate), 2)
    return 0.0


def _wav_sample_rate(data: bytes) -> int:
    if not _is_valid_wav(data):
        return 0
    offset = 12
    total = len(data)
    while offset + 8 <= total:
        chunk_id = data[offset : offset + 4]
        chunk_size = struct.unpack_from("<I", data, offset + 4)[0]
        payload_start = offset + 8
        if chunk_id == b"fmt " and chunk_size >= 16 and payload_start + 16 <= total:
            return int(struct.unpack_from("<I", data, payload_start + 4)[0])
        offset = payload_start + chunk_size + (chunk_size & 1)
    return 0


def _detect_audio_mime(data: bytes, header_mime: str = "") -> str:
    if _is_valid_wav(data):
        return "audio/wav"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:4] == b"fLaC":
        return "audio/flac"
    if data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0):
        return "audio/mpeg"
    cleaned = header_mime.split(";", 1)[0].strip().lower()
    if cleaned.startswith("audio/"):
        return cleaned
    return ""


def _parse_validated_base_url(raw_base: str) -> Tuple[str, str]:
    """Return normalized (v1_base_url, server_root_url) and reject malformed URLs."""
    cleaned = raw_base.strip()
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise VoiceTtsError("本地 GPT-SoVITS 服务地址格式无效（需以 http:// 或 https:// 开头）。", status_code=400, error_type="invalid_config")
    if parsed.query or parsed.fragment:
        raise VoiceTtsError("本地 GPT-SoVITS 服务地址不应包含查询参数或锚点。", status_code=400, error_type="invalid_config")

    path = parsed.path.rstrip("/")
    low_path = path.lower()
    if low_path.endswith("/audio/speech"):
        path = path[: -len("/audio/speech")]
        low_path = path.lower()
    if low_path.endswith("/v1"):
        root_path = path[: -len("/v1")]
        v1_path = f"{root_path}/v1"
    else:
        root_path = path
        v1_path = f"{root_path}/v1"

    origin = f"{parsed.scheme}://{parsed.netloc}"
    return f"{origin}{v1_path}", f"{origin}{root_path}"


def _chat_rule_matches(rule: str, session_id: str, chat_type: str, target_id: str) -> bool:
    cleaned = rule.strip()
    if not cleaned:
        return False
    if cleaned == session_id or cleaned == target_id:
        return True
    if cleaned == f"{chat_type}:{target_id}":
        return True
    return False


def validate_voice_id(voice_id: str) -> str:
    cleaned = voice_id.strip()
    if not cleaned or not _VOICE_ID_RE.match(cleaned):
        raise VoiceTtsError("无效的音色 ID。", status_code=400, error_type="invalid_voice_id")
    return cleaned


def _sanitize_event_record(raw: Dict[str, Any]) -> Dict[str, Any]:
    return {k: raw[k] for k in _EVENT_ALLOWED_KEYS if k in raw}


class VoiceTtsService:
    """Manages local GPT-SoVITS outbound TTS synthesis, atomic per-chat guardrails, usage ledger, and VRAM control."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        data_dir: Optional[Path] = None,
    ) -> None:
        self._config_manager = config_manager
        base_dir = data_dir if data_dir is not None else config_manager.data_dir
        self._ledger_path = base_dir / "tts_usage.json"
        self._cache_dir = base_dir / "voice_cache"
        self._server_log_path = config_manager.logs_dir / "tts-server.log"
        self._state_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._proc_lock = threading.Lock()
        self._lifecycle_lock: Optional[asyncio.Lock] = None
        self._session_locks: Dict[str, asyncio.Lock] = {}
        self._in_flight_global: int = 0
        self._in_flight_sessions: Dict[str, int] = {}
        self._http_client: Optional[httpx.AsyncClient] = None
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._proc_log_offset: int = 0
        self._proc_started_at: Optional[float] = None
        self._proc_last_error: str = ""
        self._preview_cache: OrderedDict[str, CachedTtsPreview] = OrderedDict()
        self._state: Dict[str, Any] = self._load_ledger_sync()
        self._rate_limit_exempt_checker: Optional[Callable[[str], bool]] = None
        raw_voices_cfg = self.cfg.server_voices_config.strip()
        self.router = TtsRouter(
            data_dir=base_dir,
            voices_config_path=Path(raw_voices_cfg) if raw_voices_cfg else None,
        )

    @property
    def cfg(self) -> TtsConfig:
        return self._config_manager.config.voice.tts

    def set_session_rate_limit_exempt_checker(self, checker: Optional[Callable[[str], bool]]) -> None:
        """Register predicate returning True for sessions exempt from per-session cooldown & hourly caps."""
        self._rate_limit_exempt_checker = checker

    def is_session_rate_limit_exempt(self, session_id: str) -> bool:
        checker = self._rate_limit_exempt_checker
        if checker is None:
            return False
        try:
            return bool(checker(session_id))
        except Exception as exc:
            logger.warning("检查语音限流豁免状态异常 (session=%s): %s", session_id, exc)
            return False

    def session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        if self._lifecycle_lock is None:
            self._lifecycle_lock = asyncio.Lock()
        return self._lifecycle_lock

    async def close(self) -> None:
        try:
            await self.stop_local_server(managed_only=True)
        except Exception as exc:
            logger.warning("关闭托管的本地 GPT-SoVITS 进程时发生异常: %s", exc)
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    def _empty_state(self, today: str) -> Dict[str, Any]:
        return {
            "today_date": today,
            "today_count": 0,
            "today_duration_seconds": 0.0,
            "total_count": 0,
            "total_duration_seconds": 0.0,
            "session_timestamps": {},
            "session_last_sent": {},
            "recent_events": [],
        }

    def _load_ledger_sync(self) -> Dict[str, Any]:
        today = _today_key()
        state = self._empty_state(today)
        if not self._ledger_path.is_file():
            return state
        try:
            raw = json.loads(self._ledger_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("读取 TTS 用量账本失败，将使用空状态: %s", exc)
            return state
        if not isinstance(raw, dict):
            return state
        for key in (
            "today_date",
            "today_count",
            "today_duration_seconds",
            "total_count",
            "total_duration_seconds",
        ):
            if key in raw:
                state[key] = raw[key]
        if isinstance(raw.get("session_timestamps"), dict):
            cleaned_ts: Dict[str, List[float]] = {}
            for sid, items in raw["session_timestamps"].items():
                if isinstance(items, list):
                    cleaned_ts[str(sid)] = [float(x) for x in items if isinstance(x, (int, float))]
            state["session_timestamps"] = cleaned_ts
        if isinstance(raw.get("session_last_sent"), dict):
            cleaned_last: Dict[str, float] = {}
            for sid, val in raw["session_last_sent"].items():
                if isinstance(val, (int, float)):
                    cleaned_last[str(sid)] = float(val)
            state["session_last_sent"] = cleaned_last
        else:
            for sid, items in state["session_timestamps"].items():
                if items:
                    state["session_last_sent"][sid] = max(items)
        if isinstance(raw.get("recent_events"), list):
            state["recent_events"] = [
                _sanitize_event_record(x)
                for x in raw["recent_events"][-_MAX_RECENT_EVENTS:]
                if isinstance(x, dict)
            ]
        self._rollover_today_locked(state, today)
        return state

    def _rollover_today_locked(self, state: Dict[str, Any], today: str) -> None:
        if state.get("today_date") != today:
            state["today_date"] = today
            state["today_count"] = 0
            state["today_duration_seconds"] = 0.0

    def _flush_latest_ledger_sync(self) -> None:
        """Serialize disk writes and always flush the latest locked state snapshot to a unique temp file."""
        with self._io_lock:
            with self._state_lock:
                snapshot = json.loads(json.dumps(self._state, ensure_ascii=False))
            self._ledger_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._ledger_path.with_name(f"{self._ledger_path.name}.{uuid4().hex[:8]}.tmp")
            try:
                tmp_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp_path, self._ledger_path)
            finally:
                if tmp_path.exists():
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _ensure_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(trust_env=False, follow_redirects=False)
        return self._http_client

    def _evaluate_quota_locked(
        self,
        session_id: str,
        *,
        ts_now: float,
        reserve: bool = False,
        bypass_session_rate_limits: bool = False,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        tts = self.cfg
        today = _today_key(ts_now)
        self._rollover_today_locked(self._state, today)

        session_map: Dict[str, List[float]] = self._state["session_timestamps"]
        recent_hour = [t for t in session_map.get(session_id, []) if (ts_now - t) < 3600.0]
        session_map[session_id] = recent_hour

        last_sent_map: Dict[str, float] = self._state["session_last_sent"]
        last_sent = last_sent_map.get(session_id)
        if last_sent is None and recent_hour:
            last_sent = recent_hour[-1]

        if not bypass_session_rate_limits and tts.cooldown_seconds > 0 and last_sent is not None:
            elapsed = ts_now - last_sent
            if elapsed < tts.cooldown_seconds:
                retry_after = max(1, int(round(tts.cooldown_seconds - elapsed)))
                return (
                    False,
                    f"该聊天语音发送冷却中，请 {retry_after} 秒后再试（可改发普通文字）。",
                    {"error_type": "cooldown", "retry_after_seconds": retry_after},
                )

        in_flight_sess = self._in_flight_sessions.get(session_id, 0)
        if (
            not bypass_session_rate_limits
            and tts.max_per_session_per_hour > 0
            and (len(recent_hour) + in_flight_sess) >= tts.max_per_session_per_hour
        ):
            oldest = recent_hour[0] if recent_hour else ts_now
            retry_after = max(1, int(round(3600.0 - (ts_now - oldest))))
            return (
                False,
                f"该聊天近 1 小时已达到语音上限（{tts.max_per_session_per_hour} 条），请改发文字或稍后再试。",
                {"error_type": "session_hourly_limit", "retry_after_seconds": retry_after},
            )

        today_count = int(self._state.get("today_count", 0))
        if tts.max_per_day_global > 0 and (today_count + self._in_flight_global) >= tts.max_per_day_global:
            return (
                False,
                f"今日全局语音发送已达上限（{tts.max_per_day_global} 条），今日请改发文字。",
                {"error_type": "daily_global_limit", "today_count": today_count},
            )

        if reserve:
            self._in_flight_global += 1
            self._in_flight_sessions[session_id] = in_flight_sess + 1

        quota = {
            "session_hour_used": len(recent_hour),
            "session_hour_limit": tts.max_per_session_per_hour,
            "today_count": today_count,
            "daily_global_limit": tts.max_per_day_global,
        }
        return True, "", quota

    def _check_static_permissions(self, session_id: str) -> Tuple[bool, str, Dict[str, Any]]:
        tts = self.cfg
        if not tts.enabled:
            return False, "语音合成 (voice.tts.enabled) 当前未开启。", {"error_type": "tts_disabled"}
        try:
            _, chat_type, target_id = parse_session_id(session_id)
        except ValueError as exc:
            return False, str(exc), {"error_type": "invalid_session"}

        if chat_type == "group" and not tts.allow_group:
            return False, "当前配置禁止在群聊中发送语音消息。", {"error_type": "permission_denied"}
        if chat_type == "private" and not tts.allow_private:
            return False, "当前配置禁止在私聊中发送语音消息。", {"error_type": "permission_denied"}

        if tts.chat_filter_mode == "whitelist":
            if not any(_chat_rule_matches(r, session_id, chat_type, target_id) for r in tts.allowed_chats):
                return False, "当前聊天不在语音发送白名单中。", {"error_type": "permission_denied"}
        elif tts.chat_filter_mode == "blacklist":
            if any(_chat_rule_matches(r, session_id, chat_type, target_id) for r in tts.blocked_chats):
                return False, "当前聊天已被列入语音发送黑名单。", {"error_type": "permission_denied"}

        if not tts.base_url.strip():
            return False, "本地 GPT-SoVITS 服务地址 (base_url) 尚未配置。", {"error_type": "not_configured"}
        return True, "", {}

    def check_static_permissions(self, session_id: str) -> Tuple[bool, str, Dict[str, Any]]:
        """Public check of TTS enabled flag, chat type / whitelist / blacklist rules, and base_url."""
        return self._check_static_permissions(session_id)

    def check_send_allowed(
        self,
        session_id: str,
        *,
        now: Optional[float] = None,
        bypass_session_rate_limits: Optional[bool] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Non-mutating check of TTS switch, chat permission matrix, cooldown, hourly and daily caps."""
        ok, reason, meta = self._check_static_permissions(session_id)
        if not ok:
            return ok, reason, meta
        ts_now = time.time() if now is None else float(now)
        exempt = (
            self.is_session_rate_limit_exempt(session_id)
            if bypass_session_rate_limits is None
            else bool(bypass_session_rate_limits)
        )
        with self._state_lock:
            return self._evaluate_quota_locked(
                session_id,
                ts_now=ts_now,
                reserve=False,
                bypass_session_rate_limits=exempt,
            )

    def reserve_send_slot(
        self,
        session_id: str,
        *,
        now: Optional[float] = None,
        bypass_session_rate_limits: Optional[bool] = None,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        """Atomically check permissions/quotas and reserve one in-flight send slot."""
        ok, reason, meta = self._check_static_permissions(session_id)
        if not ok:
            return ok, reason, meta
        ts_now = time.time() if now is None else float(now)
        exempt = (
            self.is_session_rate_limit_exempt(session_id)
            if bypass_session_rate_limits is None
            else bool(bypass_session_rate_limits)
        )
        with self._state_lock:
            return self._evaluate_quota_locked(
                session_id,
                ts_now=ts_now,
                reserve=True,
                bypass_session_rate_limits=exempt,
            )

    def release_send_slot(self, session_id: str) -> None:
        """Release a previously reserved in-flight send slot when synthesis/send is aborted or fails."""
        with self._state_lock:
            if self._in_flight_global > 0:
                self._in_flight_global -= 1
            cur = self._in_flight_sessions.get(session_id, 0)
            if cur <= 1:
                self._in_flight_sessions.pop(session_id, None)
            else:
                self._in_flight_sessions[session_id] = cur - 1

    async def _synthesis_options(self, root_url: str, voice: str, configured: float) -> tuple[str, float]:
        """Use one health request for both the service default and the local cold-start budget."""
        local = urlsplit(root_url).hostname in _LOOPBACK_HOSTS
        check_load = local and configured < _COLD_SYNTHESIS_TIMEOUT_SECONDS
        if not local or (voice and not check_load):
            return voice, configured
        try:
            health = await self._read_server_health(root_url, timeout=1.0)
        except (httpx.HTTPError, ValueError) as exc:
            logger.debug("无法核实语音载入状态，沿用配置超时: %s", exc)
            return voice, configured
        if not voice:
            default = health.get("default_voice")
            if isinstance(default, str):
                voice = default.strip()
        if not check_load:
            return voice, configured
        loaded = health.get("loaded_voice")
        if "loaded_voice" not in health or (loaded is not None and not isinstance(loaded, str)):
            return voice, configured
        # GPT-SoVITS keeps one voice resident. Aliases and voice:ref / voice.ref
        # select the same weights, so a reference change alone is a warm request.
        if loaded:
            target = re.split(r"[:.]", voice, maxsplit=1)[0].strip().casefold()
            if target == loaded.casefold():
                return voice, configured
            for profile in health["voices"]:
                if isinstance(profile, dict) and profile.get("id") == loaded:
                    aliases = profile.get("aliases")
                    if isinstance(aliases, list) and any(target == str(a).casefold() for a in aliases):
                        return voice, configured
        return voice, _COLD_SYNTHESIS_TIMEOUT_SECONDS

    async def synthesize(
        self,
        text: str,
        *,
        style: str = "",
        voice: str = "",
        model: str = "",
        ref_id: str = "",
        max_breath_level: int = 0,
        infer_overrides: Optional[Dict[str, Any]] = None,
        allow_same_bucket_fallback: bool = False,
        enforce_length: bool = True,
        text_lang: str = "",
    ) -> TtsSynthesisResult:
        """Synthesize text via local GPT-SoVITS OpenAI-compatible POST /v1/audio/speech."""
        tts = self.cfg
        cleaned_text = text.strip()
        if not cleaned_text:
            raise VoiceTtsError("合成文本不能为空。", status_code=400, error_type="empty_text")
        max_chars = int(tts.max_text_chars) if enforce_length else max(int(tts.max_text_chars), 300)
        if len(cleaned_text) > max_chars:
            raise VoiceTtsError(
                f"语音文本长度（{len(cleaned_text)} 字）超出上限 {max_chars} 字，请精简台词或改发文字。",
                status_code=400,
                error_type="text_too_long",
            )

        raw_base = tts.base_url.strip()
        if not raw_base:
            raise VoiceTtsError("本地 GPT-SoVITS 服务地址 (base_url) 尚未配置。", status_code=400, error_type="not_configured")
        v1_base, root_url = _parse_validated_base_url(raw_base)

        eff_ref_id = ref_id.strip()
        eff_style = style.strip() if eff_ref_id else (style.strip() or tts.default_style.strip())
        eff_voice = voice.strip() or tts.voice.strip()
        eff_model = model.strip() or tts.model.strip() or "gpt-sovits-local"
        url = f"{v1_base}/audio/speech"

        body: Dict[str, Any] = {
            "model": eff_model,
            "input": cleaned_text,
            "response_format": "wav",
        }
        if eff_style:
            body["instructions"] = eff_style
        if eff_ref_id:
            body["ref_id"] = eff_ref_id
            body["max_breath_level"] = max(0, min(4, int(max_breath_level)))
        if allow_same_bucket_fallback:
            body["allow_same_bucket_fallback"] = True
        eff_lang = text_lang.strip().lower()
        if eff_lang and eff_lang != "auto":
            if eff_lang not in TTS_TEXT_LANGS:
                raise VoiceTtsError(
                    f"不支持的语音语种 {text_lang!r}，可选：{', '.join(TTS_TEXT_LANGS)}。",
                    status_code=400,
                    error_type="invalid_lang",
                )
            body["text_lang"] = eff_lang
        if infer_overrides:
            body["infer_overrides"] = dict(infer_overrides)

        t0 = time.perf_counter()
        client = self._ensure_http_client()

        async def post_speech() -> httpx.Response:
            selected, timeout_seconds = await self._synthesis_options(root_url, eff_voice, float(tts.timeout_seconds))
            if selected:
                body["voice"] = selected
            else:
                body.pop("voice", None)
            body["deadline_sec"] = max(5.0, min(300.0, timeout_seconds - 2.0))
            try:
                return await client.post(url, json=body, timeout=timeout_seconds)
            except httpx.TimeoutException as exc:
                raise VoiceTtsError(
                    f"本地 GPT-SoVITS 请求超时 ({timeout_seconds:.0f}s)。", status_code=504, error_type="timeout"
                ) from exc

        try:
            try:
                resp = await post_speech()
            except httpx.ConnectError:
                if not self._can_auto_manage_local_server():
                    raise
                logger.info("本地 GPT-SoVITS 未就绪，按需自动拉起后重试语音合成...")
                await self.ensure_local_server_running(preload=False)
                resp = await post_speech()
            raw_bytes = resp.content
            if resp.status_code >= 400:
                err_text = raw_bytes.decode("utf-8", errors="replace")[:400]
                raise VoiceTtsError(
                    f"本地 GPT-SoVITS 合成失败 (HTTP {resp.status_code}): {err_text}",
                    status_code=502 if resp.status_code >= 500 else resp.status_code,
                    error_type="upstream_error",
                )
            if not raw_bytes:
                raise VoiceTtsError("本地 GPT-SoVITS 返回空音频流。", status_code=502, error_type="empty_audio")
            if len(raw_bytes) > _MAX_AUDIO_RESPONSE_BYTES:
                raise VoiceTtsError("本地 GPT-SoVITS 返回音频体积超出安全上限。", status_code=502, error_type="oversized_audio")
            mime_type = _detect_audio_mime(raw_bytes, resp.headers.get("Content-Type", ""))
            if not mime_type or (mime_type == "audio/wav" and not _is_valid_wav(raw_bytes)):
                raise VoiceTtsError("本地 GPT-SoVITS 返回非有效 WAV 音频内容。", status_code=502, error_type="invalid_audio")
            resolved_voice = str(resp.headers.get("X-GSV-Voice") or body.get("voice") or eff_voice).strip() or eff_voice
            resolved_ref_id = str(resp.headers.get("X-GSV-Ref") or eff_ref_id).strip()
            requested_ref_id = str(resp.headers.get("X-GSV-Requested-Ref") or eff_ref_id).strip()
            actual_refs = str(resp.headers.get("X-GSV-Actual-Refs") or resolved_ref_id).strip()
            resolved_bucket = str(resp.headers.get("X-GSV-Bucket") or "").strip()
            raw_breath = str(resp.headers.get("X-GSV-Breath-Level") or "").strip()
            resolved_breath = int(raw_breath) if raw_breath.isdigit() else 0
            if not raw_breath and resolved_ref_id:
                cat = self.router.get_catalog(resolved_voice)
                r_meta = cat.refs.get(resolved_ref_id) if cat is not None else None
                if r_meta is not None:
                    resolved_breath = int(r_meta.breath_level)
            raw_sr = str(resp.headers.get("X-GSV-Sample-Rate") or "").strip()
            header_sr = int(raw_sr) if raw_sr.isdigit() else 0
            raw_chunks = str(resp.headers.get("X-GSV-Chunks") or "").strip()
            header_chunks = int(raw_chunks) if raw_chunks.isdigit() else 1
            split_reason = str(resp.headers.get("X-GSV-Split-Reason") or "").strip()
            header_retried = str(resp.headers.get("X-GSV-Retried") or "").strip() == "1"
            raw_attempts = str(resp.headers.get("X-GSV-Attempts") or "").strip()
            header_attempts = int(raw_attempts) if raw_attempts.isdigit() else 1
            header_ar_model = str(resp.headers.get("X-GSV-AR-Model") or "").strip()
            header_ar_prompt_lang = str(resp.headers.get("X-GSV-AR-Prompt-Lang") or "").strip()
            header_acoustic_mode = str(resp.headers.get("X-GSV-Acoustic-Mode") or "").strip()
            header_stage_ms = str(resp.headers.get("X-GSV-Stage-Ms") or "").strip()[:512]
        except VoiceTtsError:
            raise
        except httpx.HTTPError as exc:
            raise VoiceTtsError(f"无法连接本地 GPT-SoVITS 服务 ({url}): {exc}", status_code=502, error_type="network_error") from exc

        duration = _wav_duration_seconds(raw_bytes)
        sample_rate = header_sr or _wav_sample_rate(raw_bytes)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return TtsSynthesisResult(
            audio_bytes=raw_bytes,
            mime_type=mime_type,
            model=eff_model,
            voice=resolved_voice,
            ref_id=resolved_ref_id,
            text=cleaned_text,
            style=eff_style,
            duration_seconds=duration,
            sample_rate=sample_rate,
            latency_ms=latency_ms,
            bucket=resolved_bucket,
            breath_level=resolved_breath,
            requested_ref_id=requested_ref_id,
            actual_refs=actual_refs,
            chunks=header_chunks,
            split_reason=split_reason,
            retried=header_retried,
            attempts=header_attempts,
            ar_model=header_ar_model,
            ar_prompt_lang=header_ar_prompt_lang,
            acoustic_mode=header_acoustic_mode,
            stage_ms=header_stage_ms,
        )

    def _prune_preview_cache_locked(self, now: float) -> None:
        expired = [
            pid
            for pid, item in self._preview_cache.items()
            if (now - item.created_at) > _PREVIEW_CACHE_TTL_SECONDS
        ]
        for pid in expired:
            self._preview_cache.pop(pid, None)
        while len(self._preview_cache) > _PREVIEW_CACHE_MAX_ITEMS:
            self._preview_cache.popitem(last=False)

    def store_preview_sync(
        self,
        result: TtsSynthesisResult,
        *,
        text: str,
        voice: str,
        model: str,
        style: str = "",
        bucket: str = "",
        ref_id: str = "",
    ) -> str:
        """Cache a WebUI browser-preview synthesis result in memory so test-send can reuse it directly."""
        now = time.time()
        pid = f"prev_{uuid4().hex[:12]}"
        item = CachedTtsPreview(
            preview_id=pid,
            created_at=now,
            text=text.strip(),
            voice=voice.strip(),
            model=model.strip(),
            style=style.strip(),
            bucket=bucket.strip(),
            ref_id=ref_id.strip(),
            result=result,
        )
        with self._state_lock:
            self._preview_cache[pid] = item
            self._prune_preview_cache_locked(now)
        return pid

    def get_preview_sync(self, preview_id: str) -> Optional[CachedTtsPreview]:
        cleaned = preview_id.strip()
        if not cleaned:
            return None
        now = time.time()
        with self._state_lock:
            self._prune_preview_cache_locked(now)
            item = self._preview_cache.get(cleaned)
            if item is not None:
                self._preview_cache.move_to_end(cleaned)
            return item

    def plan_route(
        self,
        *,
        session_id: str,
        text: str,
        tone: str,
        intensity: str = "normal",
        scene: str = "",
        heat: str = "",
        voice: str = "",
        now: Optional[float] = None,
        runtime_override: Optional[SessionRoutingRuntime] = None,
    ) -> RoutingDecision:
        eff_voice = voice.strip() or self.cfg.voice.strip()
        return self.router.plan_route(
            session_id=session_id,
            voice_id=eff_voice,
            text=text,
            tone=tone,
            intensity=intensity,
            scene=scene,
            heat=heat,
            now=now,
            runtime_override=runtime_override,
        )

    async def fetch_ref_audio(self, voice_id: str, ref_id: str) -> Tuple[bytes, str]:
        """Proxy raw reference WAV from local GPT-SoVITS server for WebUI audition."""
        raw_base = self.cfg.base_url.strip()
        if not raw_base:
            raise VoiceTtsError("本地 GPT-SoVITS 服务地址 (base_url) 尚未配置。", status_code=400, error_type="not_configured")
        v1_base, _ = _parse_validated_base_url(raw_base)
        clean_voice = validate_voice_id(voice_id)
        clean_ref = validate_voice_id(ref_id)
        url = f"{v1_base}/refs/{clean_voice}/{clean_ref}/audio"
        client = self._ensure_http_client()
        try:
            resp = await client.get(url, timeout=10.0)
            if resp.status_code >= 400:
                raise VoiceTtsError(
                    f"获取参考音频失败 (HTTP {resp.status_code})",
                    status_code=resp.status_code,
                    error_type="ref_not_found",
                )
            return resp.content, resp.headers.get("Content-Type", "audio/wav")
        except VoiceTtsError:
            raise
        except httpx.HTTPError as exc:
            raise VoiceTtsError(f"无法连接本地 GPT-SoVITS 服务: {exc}", status_code=502, error_type="network_error") from exc

    async def _read_server_health(self, root_url: str, *, timeout: float) -> Dict[str, Any]:
        """Read live status without rebuilding the routing catalogs on every utterance."""
        resp = await self._ensure_http_client().get(f"{root_url}/health", timeout=timeout)
        if resp.status_code >= 400:
            raise ValueError(f"HTTP {resp.status_code}")
        data = resp.json() if resp.content else {}
        if not isinstance(data, dict) or data.get("ok") is not True or not isinstance(data.get("voices"), list):
            raise ValueError("健康检查响应格式不合法")
        return data

    async def fetch_server_health(self) -> Dict[str, Any]:
        """Fetch live health, GPU/VRAM usage, active voice, and voice catalog from the local GPT-SoVITS server."""
        raw_base = self.cfg.base_url.strip()
        if not raw_base:
            return {"online": False, "error": "未配置本地服务地址", "voices": []}
        try:
            _, root_url = _parse_validated_base_url(raw_base)
        except VoiceTtsError as exc:
            return {"online": False, "error": str(exc), "voices": []}
        try:
            data = await self._read_server_health(root_url, timeout=3.0)
            self.router.sync_catalogs_from_server_voices(data["voices"])
            return {
                "online": True,
                "gpu": str(data.get("gpu") or ""),
                "device": str(data.get("device") or ""),
                "default_voice": str(data.get("default_voice") or ""),
                "loaded_voice": data.get("loaded_voice"),
                "loading_voice": data.get("loading_voice"),
                "idle_unload_seconds": float(data.get("idle_unload_seconds") or 0.0),
                "vram_allocated_mb": float(data.get("vram_allocated_mb") or 0.0),
                "vram_reserved_mb": float(data.get("vram_reserved_mb") or 0.0),
                "voices": data["voices"],
            }
        except Exception as exc:
            return {"online": False, "error": str(exc), "voices": []}

    def _loopback_host_port(self) -> Tuple[str, int, str]:
        raw_base = self.cfg.base_url.strip()
        if not raw_base:
            raise VoiceTtsError("本地 GPT-SoVITS 服务地址 (base_url) 尚未配置。", status_code=400, error_type="not_configured")
        v1_base, _ = _parse_validated_base_url(raw_base)
        parsed = urlsplit(v1_base)
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            raise VoiceTtsError(
                f"仅支持启停本机回环地址服务（当前主机 {host!r} 非本机）。",
                status_code=400,
                error_type="remote_host_not_managed",
            )
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return ("127.0.0.1" if host == "localhost" else host), int(port), v1_base

    def _rotate_server_log_if_needed_locked(self) -> None:
        """Rotate tts-server.log before spawning a new managed process if it exceeds size limit."""
        try:
            if not self._server_log_path.is_file():
                return
            if self._server_log_path.stat().st_size < _SERVER_LOG_MAX_BYTES:
                return
            for idx in range(_SERVER_LOG_BACKUP_COUNT, 0, -1):
                src = (
                    self._server_log_path
                    if idx == 1
                    else self._server_log_path.with_name(f"{self._server_log_path.name}.{idx - 1}")
                )
                dst = self._server_log_path.with_name(f"{self._server_log_path.name}.{idx}")
                if src.exists():
                    os.replace(src, dst)
        except OSError as exc:
            logger.debug("轮转 TTS 服务端日志文件跳过 (%s): %s", self._server_log_path, exc)

    def _open_server_log_file_locked(self) -> Tuple[Optional[BinaryIO], int]:
        """Open tts-server.log for direct child stdout/stderr inheritance so parent exit never breaks a pipe."""
        try:
            self._server_log_path.parent.mkdir(parents=True, exist_ok=True)
            self._rotate_server_log_if_needed_locked()
            fp = open(self._server_log_path, "ab")
            fp.seek(0, os.SEEK_END)
            return fp, int(fp.tell())
        except OSError as exc:
            logger.warning("打开 TTS 服务端日志文件失败 (%s): %s", self._server_log_path, exc)
            return None, 0

    def _read_recent_server_logs_locked(
        self,
        *,
        limit: int = 30,
        since_offset: Optional[int] = None,
    ) -> List[str]:
        """Read recent non-empty lines from tts-server.log without holding a parent pipe."""
        if limit <= 0 or not self._server_log_path.is_file():
            return []
        try:
            with open(self._server_log_path, "rb") as fp:
                fp.seek(0, os.SEEK_END)
                size = int(fp.tell())
                if size <= 0:
                    return []
                start = max(0, size - _SERVER_LOG_TAIL_READ_BYTES)
                if since_offset is not None:
                    start = max(start, min(size, max(0, since_offset)))
                fp.seek(start)
                raw = fp.read()
        except OSError:
            return []
        text = raw.decode("utf-8", errors="replace")
        lines = [line.rstrip("\r\n") for line in text.splitlines() if line.strip()]
        return lines[-limit:]

    def server_process_status_sync(self, *, online: Optional[bool] = None) -> Dict[str, Any]:
        """Return managed subprocess status, PID, recent logs, and last error."""
        with self._proc_lock:
            proc = self._proc
            pid: Optional[int] = None
            managed = False
            exit_code: Optional[int] = None
            if proc is not None:
                rc = proc.poll()
                if rc is None:
                    managed = True
                    pid = proc.pid
                else:
                    exit_code = rc
                    if rc != 0 and not self._proc_last_error:
                        self._proc_last_error = f"进程异常退出 (exit={rc})"
            since_offset = self._proc_log_offset if (managed or exit_code is not None) else None
            logs = self._read_recent_server_logs_locked(limit=30, since_offset=since_offset)
            last_error = self._proc_last_error
            started_at = self._proc_started_at

        if managed:
            state = "running" if online else "starting"
        elif online:
            state = "external"
        elif last_error and exit_code not in (None, 0):
            state = "error"
        else:
            state = "stopped"

        return {
            "managed": managed,
            "pid": pid,
            "state": state,
            "started_at": started_at,
            "last_error": last_error,
            "recent_logs": logs,
        }

    def _can_auto_manage_local_server(self) -> bool:
        """Return True when auto_start_server is enabled and loopback local server paths are configured."""
        tts = self.cfg
        if not tts.auto_start_server:
            return False
        try:
            self._loopback_host_port()
        except VoiceTtsError:
            return False
        py_raw = tts.server_python_path.strip()
        script_raw = tts.server_script_path.strip()
        root_raw = tts.server_gsv_root.strip()
        voices_raw = tts.server_voices_config.strip()
        return bool(
            py_raw
            and script_raw
            and root_raw
            and voices_raw
            and Path(py_raw).is_file()
            and Path(script_raw).is_file()
            and Path(root_raw).is_dir()
            and Path(voices_raw).is_file()
        )

    async def start_local_server(self, *, preload: bool = True) -> Dict[str, Any]:
        """Start the local GPT-SoVITS TTS server subprocess on the configured loopback host/port."""
        async with self._get_lifecycle_lock():
            host, port, _ = self._loopback_host_port()
            health = await self.fetch_server_health()
            if health.get("online"):
                return {
                    "ok": True,
                    "already_running": True,
                    "process": self.server_process_status_sync(online=True),
                    "server": health,
                }

            already_starting = False
            with self._proc_lock:
                if self._proc is not None and self._proc.poll() is None:
                    already_starting = True
            if already_starting:
                return {
                    "ok": True,
                    "already_running": True,
                    "process": self.server_process_status_sync(online=False),
                    "server": health,
                }

            tts = self.cfg
            path_specs = (
                ("Python 路径", tts.server_python_path.strip(), False),
                ("服务脚本", tts.server_script_path.strip(), False),
                ("GPT-SoVITS 目录", tts.server_gsv_root.strip(), True),
                ("音色配置 voices.json", tts.server_voices_config.strip(), False),
            )
            resolved_paths: List[Path] = []
            for label, raw_val, expect_dir in path_specs:
                if not raw_val:
                    raise VoiceTtsError(
                        f"无法启动本地 GPT-SoVITS：{label}未配置。",
                        status_code=400,
                        error_type="invalid_server_path",
                    )
                target = Path(raw_val)
                ok = target.is_dir() if expect_dir else target.is_file()
                if not ok:
                    raise VoiceTtsError(
                        f"无法启动本地 GPT-SoVITS：{label}不存在 ({target})。",
                        status_code=400,
                        error_type="invalid_server_path",
                    )
                resolved_paths.append(target.resolve())
            py_path, script_path, gsv_root, voices_cfg = resolved_paths

            env = os.environ.copy()
            env.update(
                {
                    "GSV_ROOT": str(gsv_root.resolve()),
                    "GSV_VOICES_CONFIG": str(voices_cfg.resolve()),
                    "GSV_HOST": host,
                    "GSV_PORT": str(port),
                    "GSV_IDLE_UNLOAD_SECONDS": str(int(tts.server_idle_unload_seconds)),
                    "GSV_PRELOAD_DEFAULT": "1" if preload else "0",
                    "GSV_DETACHED_LOG_FILE": str(self._server_log_path.resolve()),
                    "MPLBACKEND": "Agg",
                    "NLTK_DATA": str((py_path.resolve().parent.parent / "nltk_data")),
                    "PYTHONIOENCODING": "utf-8",
                }
            )
            creationflags = (
                (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
                if os.name == "nt"
                else 0
            )
            with self._proc_lock:
                log_fp, log_offset = self._open_server_log_file_locked()
            try:
                proc = subprocess.Popen(
                    [str(py_path.resolve()), "-u", str(script_path.resolve())],
                    cwd=str(gsv_root.resolve()),
                    env=env,
                    stdout=log_fp if log_fp is not None else subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                    creationflags=creationflags,
                )
            except OSError as exc:
                raise VoiceTtsError(
                    f"拉起本地 GPT-SoVITS 进程失败: {exc}",
                    status_code=500,
                    error_type="spawn_failed",
                ) from exc
            finally:
                if log_fp is not None:
                    try:
                        log_fp.close()
                    except OSError:
                        pass

            with self._proc_lock:
                self._proc = proc
                self._proc_log_offset = log_offset
                self._proc_started_at = time.time()
                self._proc_last_error = ""
            logger.info(
                "已启动本地 GPT-SoVITS 进程 (pid=%d, http://%s:%d, preload=%s)",
                proc.pid,
                host,
                port,
                preload,
            )

            # Briefly check for immediate startup crash (bad imports/port conflict)
            await asyncio.sleep(1.5)
            rc = proc.poll()
            if rc is not None:
                with self._proc_lock:
                    tail = " | ".join(
                        self._read_recent_server_logs_locked(limit=5, since_offset=self._proc_log_offset)
                    )
                    self._proc_last_error = f"启动即退出 (exit={rc}): {tail}" if tail else f"启动即退出 (exit={rc})"
                    err_msg = self._proc_last_error
                raise VoiceTtsError(f"本地 GPT-SoVITS 启动失败：{err_msg}", status_code=500, error_type="start_failed")

            health_after = await self.fetch_server_health()
            return {
                "ok": True,
                "already_running": False,
                "process": self.server_process_status_sync(online=bool(health_after.get("online"))),
                "server": health_after,
            }

    async def ensure_local_server_running(
        self,
        *,
        wait_ready_seconds: float = 25.0,
        preload: bool = False,
    ) -> bool:
        """Ensure the loopback local GPT-SoVITS HTTP server is up and answering /health."""
        health = await self.fetch_server_health()
        if health.get("online"):
            return True
        res = await self.start_local_server(preload=preload)
        if res.get("server", {}).get("online"):
            return True
        deadline = time.monotonic() + max(2.0, float(wait_ready_seconds))
        while time.monotonic() < deadline:
            await asyncio.sleep(0.4)
            with self._proc_lock:
                proc = self._proc
                rc = proc.poll() if proc is not None else None
                tail = (
                    " | ".join(self._read_recent_server_logs_locked(limit=5, since_offset=self._proc_log_offset))
                    if rc is not None
                    else ""
                )
            if rc is not None:
                detail = f"进程提前退出 (exit={rc}): {tail}" if tail else f"进程提前退出 (exit={rc})"
                raise VoiceTtsError(f"本地 GPT-SoVITS 启动失败：{detail}", status_code=500, error_type="start_failed")
            health = await self.fetch_server_health()
            if health.get("online"):
                return True
        raise VoiceTtsError(
            f"等待本地 GPT-SoVITS 服务就绪超时 ({wait_ready_seconds:.0f}s)。",
            status_code=504,
            error_type="start_timeout",
        )

    async def preload_voice(self, voice: str = "") -> bool:
        """Bring up the local TTS server (if auto-managed) and warm up the target voice weights into GPU VRAM."""
        raw_base = self.cfg.base_url.strip()
        if not raw_base:
            return False
        v1_base, _ = _parse_validated_base_url(raw_base)
        if self._can_auto_manage_local_server():
            await self.ensure_local_server_running(preload=False)
        eff_voice = voice.strip() or self.cfg.voice.strip()
        client = self._ensure_http_client()
        try:
            resp = await client.post(
                f"{v1_base}/preload",
                headers={"Content-Type": "application/json"},
                json={"voice": eff_voice},
                timeout=max(60.0, float(self.cfg.timeout_seconds)),
            )
            return resp.status_code < 400
        except httpx.HTTPError as exc:
            logger.debug("本地 GPT-SoVITS 预热请求未完成 (%s): %s", eff_voice, exc)
            return False

    async def stop_local_server(self, *, managed_only: bool = False) -> Dict[str, Any]:
        """Gracefully stop the managed (or loopback external) GPT-SoVITS server and release VRAM."""
        async with self._get_lifecycle_lock():
            with self._proc_lock:
                proc = self._proc
            has_managed = proc is not None and proc.poll() is None

            if managed_only and not has_managed:
                return {"ok": True, "stopped": False, "process": self.server_process_status_sync(online=False)}

            v1_base = ""
            try:
                _, _, v1_base = self._loopback_host_port()
            except VoiceTtsError:
                if not has_managed:
                    raise

            # 1. Try graceful HTTP /v1/shutdown so CUDA VRAM unloads cleanly
            if v1_base:
                client = self._ensure_http_client()
                try:
                    await client.post(f"{v1_base}/shutdown", timeout=3.0)
                except Exception:
                    pass

            # 2. Wait for managed subprocess to exit, then terminate/kill if still alive
            if has_managed and proc is not None:
                def _wait_and_terminate() -> None:
                    try:
                        proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=3.0)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=2.0)

                await asyncio.to_thread(_wait_and_terminate)
                with self._proc_lock:
                    self._proc = None
                    self._proc_started_at = None
                    self._proc_last_error = ""
                logger.info("已停止托管的本地 GPT-SoVITS 进程。")

            if managed_only:
                return {"ok": True, "stopped": True, "process": self.server_process_status_sync(online=False)}

            # 3. Verify server actually went offline (handles external processes gracefully)
            health = await self.fetch_server_health()
            deadline = time.monotonic() + 6.0
            while health.get("online") and time.monotonic() < deadline:
                await asyncio.sleep(0.4)
                health = await self.fetch_server_health()

            if health.get("online"):
                raise VoiceTtsError(
                    "检测到外部运行的 GPT-SoVITS 进程未响应平滑关闭，请关闭对应的终端窗口或旧版服务进程后重试。",
                    status_code=409,
                    error_type="external_stop_failed",
                )

            return {
                "ok": True,
                "stopped": True,
                "process": self.server_process_status_sync(online=False),
                "server": health,
            }

    async def unload_vram(self) -> Dict[str, Any]:
        """Request the local GPT-SoVITS server to release GPU VRAM immediately via POST /v1/unload."""
        raw_base = self.cfg.base_url.strip()
        if not raw_base:
            raise VoiceTtsError("本地 GPT-SoVITS 服务地址 (base_url) 尚未配置。", status_code=400, error_type="not_configured")
        v1_base, _ = _parse_validated_base_url(raw_base)
        url = f"{v1_base}/unload"
        client = self._ensure_http_client()
        try:
            resp = await client.post(url, timeout=30.0)
            if resp.status_code >= 400:
                raise VoiceTtsError(
                    f"释放显存失败 (HTTP {resp.status_code}): {resp.text[:200]}",
                    status_code=502,
                    error_type="upstream_error",
                )
            try:
                data = resp.json() if resp.text.strip() else {"ok": True}
            except json.JSONDecodeError as exc:
                raise VoiceTtsError(f"释放显存返回非法 JSON: {exc}", status_code=502, error_type="invalid_json") from exc
            if not isinstance(data, dict) or data.get("ok") is False:
                raise VoiceTtsError("本地服务拒绝了显存释放请求。", status_code=502, error_type="upstream_error")
            return data
        except VoiceTtsError:
            raise
        except httpx.TimeoutException as exc:
            raise VoiceTtsError("等待本地合成结束并释放显存超时，请稍后刷新状态确认。", status_code=504, error_type="timeout") from exc
        except httpx.HTTPError as exc:
            raise VoiceTtsError(f"无法连接本地 GPT-SoVITS 服务 ({url}): {exc}", status_code=502, error_type="network_error") from exc

    def cache_audio_sync(self, audio_bytes: bytes, mime_type: str, *, session_id: str = "") -> str:
        """Persist outbound TTS audio inside a per-session isolated directory and prune stale entries."""
        if not audio_bytes:
            return ""
        session_dir = self._cache_dir / session_voice_cache_slug(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        ext = _ext_for_mime(mime_type)
        fname = f"tts_{int(time.time() * 1000)}_{uuid4().hex[:8]}{ext}"
        target = session_dir / fname
        tmp = target.with_suffix(ext + ".tmp")
        tmp.write_bytes(audio_bytes)
        os.replace(tmp, target)
        _prune_audio_cache_dir(
            session_dir,
            max_files=_AUDIO_CACHE_MAX_FILES,
            max_age_seconds=_AUDIO_CACHE_MAX_AGE_SECONDS,
        )
        return str(target.resolve())

    async def cache_audio(self, audio_bytes: bytes, mime_type: str, *, session_id: str = "") -> str:
        return await asyncio.to_thread(self.cache_audio_sync, audio_bytes, mime_type, session_id=session_id)

    def record_sent_sync(
        self,
        *,
        session_id: str,
        display_name: str,
        result: TtsSynthesisResult,
        source: str = "mcp",
        message_id: str = "",
        audio_path: str = "",
        now: Optional[float] = None,
        release_reservation: bool = False,
    ) -> None:
        """Record a sent TTS clip in memory atomically and flush the latest ledger snapshot serially."""
        ts_now = time.time() if now is None else float(now)
        today = _today_key(ts_now)
        with self._state_lock:
            self._rollover_today_locked(self._state, today)
            self._state["today_count"] = int(self._state.get("today_count", 0)) + 1
            self._state["today_duration_seconds"] = round(
                float(self._state.get("today_duration_seconds", 0.0)) + float(result.duration_seconds),
                2,
            )
            self._state["total_count"] = int(self._state.get("total_count", 0)) + 1
            self._state["total_duration_seconds"] = round(
                float(self._state.get("total_duration_seconds", 0.0)) + float(result.duration_seconds),
                2,
            )

            if release_reservation:
                if self._in_flight_global > 0:
                    self._in_flight_global -= 1
                cur = self._in_flight_sessions.get(session_id, 0)
                if cur <= 1:
                    self._in_flight_sessions.pop(session_id, None)
                else:
                    self._in_flight_sessions[session_id] = cur - 1

            # Only MCP-triggered sends count toward per-session cooldown & hourly rate limit.
            session_map: Dict[str, List[float]] = self._state["session_timestamps"]
            last_sent_map: Dict[str, float] = self._state["session_last_sent"]
            if source == "mcp" and session_id:
                recent = [t for t in session_map.get(session_id, []) if (ts_now - t) < 3600.0]
                recent.append(ts_now)
                session_map[session_id] = recent
                last_sent_map[session_id] = ts_now
            for sid in list(session_map.keys()):
                kept = [t for t in session_map[sid] if (ts_now - t) < 7200.0]
                if kept:
                    session_map[sid] = kept
                else:
                    del session_map[sid]
            for sid in list(last_sent_map.keys()):
                if (ts_now - last_sent_map[sid]) > 86400.0 * 2:
                    del last_sent_map[sid]

            events: List[Dict[str, Any]] = self._state["recent_events"]
            events.append(
                {
                    "timestamp": ts_now,
                    "session_id": session_id,
                    "display_name": display_name or session_id,
                    "source": source,
                    "model": result.model,
                    "voice": result.voice,
                    "ref_id": result.ref_id,
                    "requested_ref_id": result.requested_ref_id or result.ref_id,
                    "actual_refs": result.actual_refs or result.ref_id,
                    "text": result.text[:120],
                    "style": result.style[:80],
                    "duration_seconds": result.duration_seconds,
                    "sample_rate": result.sample_rate,
                    "latency_ms": result.latency_ms,
                    "chunks": result.chunks,
                    "split_reason": result.split_reason,
                    "retried": result.retried,
                    "attempts": result.attempts,
                    "ar_model": result.ar_model,
                    "ar_prompt_lang": result.ar_prompt_lang,
                    "acoustic_mode": result.acoustic_mode,
                    "stage_ms": result.stage_ms,
                    "message_id": message_id,
                    "audio_path": audio_path,
                }
            )
            if len(events) > _MAX_RECENT_EVENTS:
                del events[:-_MAX_RECENT_EVENTS]

        try:
            self._flush_latest_ledger_sync()
        except OSError as exc:
            logger.warning("写入 TTS 用量账本失败（内存状态已提交）: %s", exc)

    async def record_sent(
        self,
        *,
        session_id: str,
        display_name: str,
        result: TtsSynthesisResult,
        source: str = "mcp",
        message_id: str = "",
        audio_path: str = "",
        now: Optional[float] = None,
        release_reservation: bool = False,
    ) -> None:
        await asyncio.to_thread(
            self.record_sent_sync,
            session_id=session_id,
            display_name=display_name,
            result=result,
            source=source,
            message_id=message_id,
            audio_path=audio_path,
            now=now,
            release_reservation=release_reservation,
        )

    def last_session_voice_timing(self, session_id: str) -> Tuple[float, float]:
        """Return (timestamp, duration_seconds) of the latest outbound voice recorded for session_id."""
        sid = session_id.strip()
        if not sid:
            return 0.0, 0.0
        with self._state_lock:
            for item in reversed(self._state["recent_events"]):
                if str(item.get("session_id") or "") == sid:
                    return (
                        float(item.get("timestamp") or 0.0),
                        float(item.get("duration_seconds") or 0.0),
                    )
        return 0.0, 0.0

    def status_sync(self) -> Dict[str, Any]:
        """Return TTS configuration summary, quota usage metrics, and recent outbound history."""
        tts = self.cfg
        today = _today_key()
        with self._state_lock:
            self._rollover_today_locked(self._state, today)
            today_stats = {
                "date": self._state["today_date"],
                "count": int(self._state["today_count"]),
                "duration_seconds": round(float(self._state["today_duration_seconds"]), 2),
            }
            total_stats = {
                "count": int(self._state["total_count"]),
                "duration_seconds": round(float(self._state["total_duration_seconds"]), 2),
            }
            recent = [_sanitize_event_record(x) for x in reversed(self._state["recent_events"])]
        return {
            "enabled": bool(tts.enabled),
            "base_url": tts.base_url,
            "model": tts.model,
            "voice": tts.voice,
            "allow_agent_voice_switch": bool(tts.allow_agent_voice_switch),
            "max_text_chars": int(tts.max_text_chars),
            "cooldown_seconds": float(tts.cooldown_seconds),
            "max_per_session_per_hour": int(tts.max_per_session_per_hour),
            "max_per_day_global": int(tts.max_per_day_global),
            "today": today_stats,
            "total": total_stats,
            "recent_events": recent,
            "model_modes": list(GPT_SOVITS_MODEL_MODES),
        }
