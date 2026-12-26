"""Timeouts at the HTTP boundary of the local GPT-SoVITS client."""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import sys
import wave

import httpx
import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.media.tts import VoiceTtsError, VoiceTtsService


def _audio() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(3200))
    return buf.getvalue()


async def test_cold_load_then_hot_switch_and_idle_unload(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    svc = VoiceTtsService(config_manager=cm)
    loaded = None
    audio = _audio()
    budgets = []

    async def gsv(req: httpx.Request) -> httpx.Response:
        nonlocal loaded
        if req.method == "GET" and req.url.path == "/health":
            return httpx.Response(200, json={
                "ok": True, "default_voice": "sample_a", "loaded_voice": loaded, "voices": [
                    {"id": "sample_a", "aliases": ["音色甲"]}, {"id": "sample_b"},
                ],
            })
        assert req.method == "POST" and req.url.path == "/v1/audio/speech"
        body = json.loads(req.content)
        target = "sample_a" if body["voice"] == "音色甲" else body["voice"]
        read = req.extensions["timeout"]["read"]
        budgets.append((read, body["deadline_sec"]))
        if loaded != target:
            # The failing request spent 50.1 s before a stage estimated at 13 s.
            if body["deadline_sec"] - 50.1 < 13.0:
                return httpx.Response(504, text="TTS deadline insufficient for Stage-2 segment 0")
            if read < 63.1:
                raise httpx.ReadTimeout("cold model", request=req)
        loaded = target
        return httpx.Response(200, content=audio, headers={"Content-Type": "audio/wav"})

    svc._http_client = httpx.AsyncClient(transport=httpx.MockTransport(gsv))
    try:
        for voice in ("", "音色甲", "sample_b", "sample_b"):
            result = await svc.synthesize("早上好", voice=voice)
            assert result.audio_bytes == audio
            if not voice:
                assert result.voice == "sample_a"
        loaded = None
        assert (await svc.synthesize("晚上好", voice="sample_b")).audio_bytes == audio
        assert budgets == [(120, 118), (60, 58), (120, 118), (60, 58), (120, 118)]
        assert cm.config.voice.tts.timeout_seconds == 60
        assert cm.config.voice.tts.server_idle_unload_seconds == 600
    finally:
        await svc.close()


async def test_health_failure_and_custom_timeouts(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    svc = VoiceTtsService(config_manager=cm)
    calls = []
    health = "offline"

    async def gsv(req: httpx.Request) -> httpx.Response:
        if req.method == "GET":
            assert req.url.host == "127.0.0.1" and req.url.path == "/health"
            if health == "offline":
                raise httpx.ReadTimeout("probe", request=req)
            if health == "cancel":
                raise asyncio.CancelledError()
            if health == "missing":
                return httpx.Response(200, json={"ok": True, "voices": []})
            return httpx.Response(200, json={"ok": True, "voices": [], "loaded_voice": None})
        assert req.url.path == "/v1/audio/speech"
        calls.append((req.extensions["timeout"]["read"], json.loads(req.content)["deadline_sec"]))
        return httpx.Response(504, text="deadline")

    svc._http_client = httpx.AsyncClient(transport=httpx.MockTransport(gsv))
    try:
        for probe_state, timeout, host in [
            ("offline", 37, "127.0.0.1"), ("missing", 37, "127.0.0.1"),
            ("cold", 150, "127.0.0.1"), ("cold", 37, "example.invalid"),
        ]:
            health = probe_state
            await cm.update({"voice": {"tts": {"timeout_seconds": timeout, "base_url": f"http://{host}:9880/v1"}}})
            with pytest.raises(VoiceTtsError, match="HTTP 504"):
                await svc.synthesize("测试")
        await cm.update({"voice": {"tts": {"base_url": "http://127.0.0.1:9880/v1"}}})
        health = "cancel"
        with pytest.raises(asyncio.CancelledError):
            await svc.synthesize("取消")
        assert calls == [(37, 35), (37, 35), (150, 148), (37, 35)]
    finally:
        await svc.close()


async def test_read_timeout_reports_actual_budget_without_retry(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update({"voice": {"tts": {"timeout_seconds": 37}}})
    svc = VoiceTtsService(config_manager=cm)
    deadlines = []

    async def gsv(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={
                "ok": True, "voices": [], "loaded_voice": "sample_a" if deadlines else None,
            })
        assert req.url.path == "/v1/audio/speech"
        deadlines.append(json.loads(req.content)["deadline_sec"])
        raise httpx.ReadTimeout("speech", request=req)

    svc._http_client = httpx.AsyncClient(transport=httpx.MockTransport(gsv))
    try:
        for seconds in (120, 37):
            with pytest.raises(VoiceTtsError, match=f"{seconds}s") as error:
                await svc.synthesize("测试", voice="sample_a.ref_01")
            assert (error.value.status_code, error.value.error_type) == (504, "timeout")
        assert deadlines == [118, 35]
    finally:
        await svc.close()


async def test_recheck_after_connection_failure(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    script = tmp_path / "isolated.py"
    script.touch()
    manifest = tmp_path / "voices.json"
    manifest.write_text("{}", encoding="utf8")
    await cm.update({"voice": {"tts": {
        "auto_start_server": True, "server_python_path": sys.executable, "server_script_path": str(script),
        "server_gsv_root": str(tmp_path), "server_voices_config": str(manifest),
    }}})
    svc = VoiceTtsService(config_manager=cm)
    deadlines = []

    async def gsv(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={
                "ok": True, "voices": [], "default_voice": "sample_a", "loaded_voice": None if deadlines else "sample_a",
            })
        assert req.url.path == "/v1/audio/speech"
        deadlines.append(json.loads(req.content)["deadline_sec"])
        if len(deadlines) == 1:
            raise httpx.ConnectError("server restarted", request=req)
        return httpx.Response(200, content=_audio(), headers={"Content-Type": "audio/wav"})

    svc._http_client = httpx.AsyncClient(transport=httpx.MockTransport(gsv))
    try:
        assert (await svc.synthesize("重连")).duration_seconds == 0.1
        assert deadlines == [58, 118]
    finally:
        await svc.close()
