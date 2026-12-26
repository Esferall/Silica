"""Inbound voice ASR transcription pre-ingest hook aligned to MaiBot [voice].enable_asr."""

from __future__ import annotations

from pathlib import Path
from typing import List, Optional, Tuple
from urllib.parse import urlparse
from uuid import uuid4

import aiohttp
import asyncio
import base64
import os
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import get_logger
from maibot_mcp.media.tts import session_voice_cache_slug
from maibot_mcp.onebot.client import OneBotClient, OneBotError
from maibot_mcp.onebot.models import InboundAudio, InboundEvent

logger = get_logger("media.voice")

_INBOUND_AUDIO_CACHE_MAX_FILES = 80
_INBOUND_AUDIO_CACHE_MAX_AGE_SECONDS = 3 * 24 * 3600


def _mime_for_suffix(path_or_name: str) -> tuple[str, str]:
    low = path_or_name.lower()
    if low.endswith(".wav") or low == "wav":
        return "voice.wav", "audio/wav"
    if low.endswith(".ogg") or low.endswith(".opus") or low in ("ogg", "opus"):
        return "voice.ogg", "audio/ogg"
    if low.endswith(".amr") or low == "amr":
        return "voice.amr", "audio/amr"
    if low.endswith(".m4a") or low == "m4a":
        return "voice.m4a", "audio/mp4"
    if low.endswith(".flac") or low == "flac":
        return "voice.flac", "audio/flac"
    return "voice.mp3", "audio/mpeg"


def _is_raw_qq_voice_format(path_or_name: str, head_bytes: bytes = b"") -> bool:
    low = path_or_name.lower()
    if low.endswith((".amr", ".silk", ".slk")):
        return True
    if head_bytes.startswith((b"#!AMR", b"\x02#!SILK_V3", b"#!SILK_V3")):
        return True
    return False


class VoiceTranscriber:
    """Transcribes inbound OneBot record (voice) segments when voice.enable_asr is enabled."""

    def __init__(
        self,
        *,
        config_manager: ConfigManager,
        llm_client: OpenAICompatClient,
        onebot: OneBotClient,
        cache_dir: Optional[Path] = None,
    ) -> None:
        self._config_manager = config_manager
        self._llm = llm_client
        self._onebot = onebot
        self._cache_dir = (
            cache_dir if cache_dir is not None else config_manager.data_dir / "voice_cache"
        )
        self._http_session: Optional[aiohttp.ClientSession] = None

    def _cache_inbound_audio_sync(self, raw: bytes, filename_hint: str, *, session_id: str = "") -> str:
        """Persist decoded playable inbound voice audio inside a per-session isolated directory."""
        session_dir = self._cache_dir / session_voice_cache_slug(session_id)
        session_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename_hint).suffix.lower() or ".mp3"
        if suffix not in (".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac"):
            suffix = ".mp3"
        fname = f"in_{int(time.time() * 1000)}_{uuid4().hex[:8]}{suffix}"
        target = session_dir / fname
        tmp = target.with_suffix(suffix + ".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, target)

        now = time.time()
        entries: List[Tuple[float, Path]] = []
        for p in session_dir.iterdir():
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if (now - mtime) > _INBOUND_AUDIO_CACHE_MAX_AGE_SECONDS:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                entries.append((mtime, p))
        if len(entries) > _INBOUND_AUDIO_CACHE_MAX_FILES:
            entries.sort(key=lambda item: item[0])
            for _, old_path in entries[: len(entries) - _INBOUND_AUDIO_CACHE_MAX_FILES]:
                try:
                    old_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return str(target.resolve())

    async def close(self) -> None:
        if self._http_session is not None and not self._http_session.closed:
            await self._http_session.close()
            self._http_session = None

    async def _download_url(self, url: str, max_bytes: int) -> Optional[bytes]:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None
        if self._http_session is None or self._http_session.closed:
            self._http_session = aiohttp.ClientSession()
        timeout = aiohttp.ClientTimeout(total=20.0)
        async with self._http_session.get(url, timeout=timeout) as resp:
            if resp.status >= 400:
                return None
            chunks = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                chunks.extend(chunk)
                if len(chunks) > max_bytes:
                    logger.warning("语音文件超过上限 %d 字节，跳过转写", max_bytes)
                    return None
            return bytes(chunks)

    async def _resolve_audio_bytes(self, audio: InboundAudio, max_bytes: int) -> tuple[Optional[bytes], str]:
        if audio.local_path and not _is_raw_qq_voice_format(audio.local_path):
            path = Path(audio.local_path)
            if path.is_file() and path.stat().st_size <= max_bytes:
                return await asyncio.to_thread(path.read_bytes), path.name

        # Prefer OneBot get_record(out_format="mp3") first so OneBot decodes QQ .silk/.amr into playable MP3.
        if audio.file_id:
            try:
                info = await self._onebot.get_record(file=audio.file_id, out_format="mp3")
            except OneBotError as exc:
                logger.warning("OneBot get_record 失败 (%s): %s", audio.file_id, exc)
                info = {}
            out_fmt = str(info.get("out_format") or "mp3").strip().lower() or "mp3"
            raw_b64 = str(info.get("base64") or "").strip()
            if raw_b64:
                if len(raw_b64) > (max_bytes * 4 // 3) + 128:
                    logger.warning("get_record 返回语音 base64 超过上限 %d 字节，跳过转写", max_bytes)
                    return None, ""
                try:
                    decoded = base64.b64decode(raw_b64, validate=False)
                except Exception as exc:
                    logger.warning("get_record base64 解码失败 (%s): %s", audio.file_id, exc)
                    decoded = b""
                if decoded and len(decoded) <= max_bytes:
                    return decoded, f"voice.{out_fmt}"
            resolved_file = str(info.get("file") or info.get("path") or "").strip()
            if resolved_file and not resolved_file.startswith(("http://", "https://")):
                path = Path(resolved_file)
                if path.is_file() and path.stat().st_size <= max_bytes:
                    audio.local_path = str(path)
                    return await asyncio.to_thread(path.read_bytes), path.name
            resolved_url = str(info.get("url") or "").strip()
            if resolved_url and not _is_raw_qq_voice_format(resolved_url):
                raw = await self._download_url(resolved_url, max_bytes)
                if raw and not _is_raw_qq_voice_format("", raw[:16]):
                    audio.url = resolved_url
                    return raw, f"voice.{out_fmt}"

        if audio.local_path:
            path = Path(audio.local_path)
            if path.is_file() and path.stat().st_size <= max_bytes:
                return await asyncio.to_thread(path.read_bytes), path.name
        if audio.url:
            raw = await self._download_url(audio.url, max_bytes)
            if raw:
                return raw, audio.url
        return None, ""

    async def on_before_ingest(self, event: InboundEvent) -> None:
        """Decode/cache playable inbound voice audio and transcribe in-place prior to persistence and Planner dispatch."""
        voice_cfg = self._config_manager.config.voice
        if not voice_cfg.enable_asr or event.is_self or not event.audios:
            return
        asr_configured = self._llm.is_task_configured("voice")
        if not asr_configured:
            logger.debug("voice.enable_asr 已开启但尚未配置 models.voice 任务，仅缓存原声跳过转写")
        max_bytes = int(max(0.5, voice_cfg.max_audio_mb) * 1024 * 1024)
        transcripts: List[str] = []
        for audio in event.audios:
            try:
                raw, name_hint = await self._resolve_audio_bytes(audio, max_bytes)
                if not raw:
                    continue
                fname, mime = _mime_for_suffix(name_hint or audio.file_id)
                if not _is_raw_qq_voice_format(fname, raw[:16]):
                    existing = Path(audio.local_path) if audio.local_path else None
                    session_cache_dir = (self._cache_dir / session_voice_cache_slug(event.session_id)).resolve()
                    in_session_cache = False
                    if existing is not None and existing.is_file() and not _is_raw_qq_voice_format(existing.name):
                        try:
                            in_session_cache = existing.resolve().is_relative_to(session_cache_dir)
                        except OSError:
                            in_session_cache = False
                    if not in_session_cache:
                        audio.local_path = await asyncio.to_thread(
                            self._cache_inbound_audio_sync,
                            raw,
                            fname,
                            session_id=event.session_id,
                        )
                if asr_configured:
                    text = await self._llm.transcribe_audio(raw, filename=fname, mime_type=mime, task_name="voice")
                    if text:
                        audio.transcript = text
                        transcripts.append(text)
            except Exception as exc:
                logger.warning("语音处理/转文字失败 (session=%s): %s", event.session_id, exc)

        if transcripts:
            joined = " ".join(transcripts)
            if "[语音消息]" in event.plain_text:
                updated = event.plain_text
                for tr in transcripts:
                    updated = updated.replace("[语音消息]", f"[语音消息: {tr}]", 1)
                event.plain_text = updated
            else:
                event.plain_text = f"{event.plain_text} [语音消息: {joined}]".strip()
            event.pure_text = f"{event.pure_text} {joined}".strip()
