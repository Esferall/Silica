"""Comprehensive tests for local GPT-SoVITS outbound TTS synthesis, guardrails, MCP send_voice, bridge settlement, and WebUI TTS API."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from aiohttp import web
from fastapi.testclient import TestClient

import asyncio
import base64
import json
import pytest
import struct
import time

from maibot_mcp.bridge.agy_process import _inspect_tool_step, build_scoped_settings
from maibot_mcp.bridge.prompts import build_headless_channel_bootstrap
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.media.tts import (
    TtsSynthesisResult,
    VoiceTtsError,
    VoiceTtsService,
    _wav_duration_seconds,
)
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundAudio, InboundEvent
from maibot_mcp.webui.app import create_webui_app


def _make_pcm_wav(duration_seconds: float = 2.0, sample_rate: int = 48000) -> bytes:
    """Build a valid RIFF/WAVE 16-bit mono PCM byte buffer of exact duration."""
    num_samples = int(duration_seconds * sample_rate)
    data_size = num_samples * 2
    byte_rate = sample_rate * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        byte_rate,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00\x00" * num_samples)


def _make_inbound_event(
    *,
    session_id: str,
    chat_type: str,
    target_id: str,
    display_name: str,
    text: str,
    msg_id: str = "m_1",
) -> InboundEvent:
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name=display_name,
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id="1000000001",
        sender_name="小舟同学",
        sender_card="",
        is_self=False,
        is_at_bot=chat_type == "group",
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
    )


async def test_tts_config_defaults_and_legacy_field_tolerance(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    assert cm.config.voice.tts.base_url == "http://127.0.0.1:9880/v1"
    assert cm.config.voice.tts.model == "gpt-sovits-local"
    assert cm.config.voice.tts.voice == ""
    assert cm.config.voice.tts.allow_agent_voice_switch is False

    # Legacy cloud Gemini config auto-migrates off googleapis and disables until admin confirms
    await cm.update(
        {
            "voice": {
                "tts": {
                    "enabled": True,
                    "backend": "gemini",
                    "api_key": "legacy-ignored-key",
                    "base_url": "https://generativelanguage.googleapis.com",
                    "voice": "voice_2vbk57fwz38u",
                    "model": "gemini-3.8-flash-tts",
                }
            }
        }
    )
    assert cm.config.voice.tts.enabled is False
    assert cm.config.voice.tts.base_url == "http://127.0.0.1:9880/v1"
    assert cm.config.voice.tts.voice == ""
    assert cm.config.voice.tts.model == "gpt-sovits-local"

    # Reject malformed base_url with query params
    with pytest.raises(ValueError, match="不应包含查询参数或锚点"):
        await cm.update({"voice": {"tts": {"base_url": "http://127.0.0.1:9880/v1?x=1"}}})

    # Legacy Gemini fields paired with explicit local URL still update cleanly
    await cm.update(
        {
            "voice": {
                "enable_asr": True,
                "tts": {
                    "enabled": True,
                    "backend": "gemini",
                    "api_key": "legacy-ignored-key",
                    "base_url": "http://127.0.0.1:9880/v1",
                    "voice": "sample_b",
                    "model": "gpt-sovits-fast",
                },
            }
        }
    )
    assert cm.config.voice.tts.enabled is True
    assert cm.config.voice.tts.voice == "sample_b"
    assert cm.config.voice.tts.model == "gpt-sovits-fast"
    pub = cm.to_public_dict()["voice"]["tts"]
    assert "api_key" not in pub and "backend" not in pub


async def test_tts_permissions_quotas_and_ledger_persistence(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "voice": {
                "tts": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:9880/v1",
                    "allow_group": True,
                    "allow_private": False,
                    "chat_filter_mode": "whitelist",
                    "allowed_chats": ["2000000001"],
                    "cooldown_seconds": 60.0,
                    "max_per_session_per_hour": 2,
                    "max_per_day_global": 3,
                }
            }
        }
    )
    svc = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    wav = _make_pcm_wav(2.4, sample_rate=48000)
    assert _wav_duration_seconds(wav) == 2.4

    # Private disabled
    ok, _, meta = svc.check_send_allowed("qq:private:1000000001", now=1000.0)
    assert ok is False and meta["error_type"] == "permission_denied"

    # Non-whitelisted group denied
    ok, _, meta = svc.check_send_allowed("qq:group:999999", now=1000.0)
    assert ok is False and meta["error_type"] == "permission_denied"

    # Whitelisted group allowed (matches bare target_id)
    ok, _, _ = svc.check_send_allowed("qq:group:2000000001", now=1000.0)
    assert ok is True

    fake_res = TtsSynthesisResult(
        audio_bytes=wav,
        mime_type="audio/wav",
        model="gpt-sovits-local",
        voice="sample_a",
        ref_id="01_baseline_gentle",
        text="测试一句",
        style="日常温柔",
        duration_seconds=2.4,
        sample_rate=48000,
        latency_ms=420,
    )
    # WebUI test send counts toward global daily usage but NOT MCP session cooldown
    svc.record_sent_sync(
        session_id="qq:group:2000000001",
        display_name="测试群",
        result=fake_res,
        source="webui_test",
        now=1000.0,
    )
    ok, _, _ = svc.check_send_allowed("qq:group:2000000001", now=1005.0)
    assert ok is True

    # MCP send triggers cooldown
    svc.record_sent_sync(
        session_id="qq:group:2000000001",
        display_name="测试群",
        result=fake_res,
        source="mcp",
        now=1010.0,
    )
    ok, _, meta = svc.check_send_allowed("qq:group:2000000001", now=1030.0)
    assert ok is False and meta["error_type"] == "cooldown" and meta["retry_after_seconds"] == 40

    # After cooldown -> allowed; 2nd MCP send hits hourly cap (2) AND daily cap (3)
    ok, _, _ = svc.check_send_allowed("qq:group:2000000001", now=1080.0)
    assert ok is True
    svc.record_sent_sync(
        session_id="qq:group:2000000001",
        display_name="测试群",
        result=fake_res,
        source="mcp",
        now=1080.0,
    )
    ok, _, meta = svc.check_send_allowed("qq:group:2000000001", now=1200.0)
    assert ok is False and meta["error_type"] == "session_hourly_limit"

    # Reload from disk preserves ledger counts
    svc2 = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    st = svc2.status_sync()
    assert st["total"]["count"] == 3
    assert len(st["recent_events"]) == 3
    assert st["recent_events"][0]["ref_id"] == "01_baseline_gentle"


async def test_tts_http_local_gpt_sovits_health_synth_and_unload(tmp_path: Path) -> None:
    sample_wav = _make_pcm_wav(1.5, sample_rate=48000)
    received: List[Dict[str, Any]] = []
    state: Dict[str, Any] = {"loaded_voice": "sample_a", "vram_mb": 1920.5}

    async def handle_health(_request: web.Request) -> web.Response:
        return web.json_response(
            {
                "ok": True,
                "device": "cuda",
                "gpu": "RTX 3070 Ti",
                "default_voice": "sample_a",
                "loaded_voice": state["loaded_voice"],
                "idle_unload_seconds": 600.0,
                "vram_allocated_mb": state["vram_mb"],
                "vram_reserved_mb": state["vram_mb"] + 120.0,
                "voices": [
                    {
                        "id": "sample_a",
                        "display_name": "音色甲 (Demo A)",
                        "version": "v5dev",
                        "default_ref": "01_baseline_gentle",
                        "refs": [{"id": "06_cozy_intimate", "emotion": "近距离轻声说话"}],
                    },
                    {
                        "id": "sample_b",
                        "display_name": "音色乙 (Demo B)",
                        "version": "v2ProPlus",
                        "default_ref": "01_baseline_gentle",
                        "refs": [{"id": "09_shy_breathy", "emotion": "贴耳害羞轻喘软语"}],
                    },
                ],
            }
        )

    async def handle_speech(request: web.Request) -> web.Response:
        body = await request.json()
        received.append({"path": request.path, "body": body})
        if body["input"] == "TRIGGER_ERR":
            return web.Response(status=500, text="cuda oom")
        state["loaded_voice"] = body["voice"]
        state["vram_mb"] = 1920.5 if body["voice"] == "sample_a" else 1460.0
        return web.Response(
            body=sample_wav,
            content_type="audio/wav",
            headers={
                "X-GSV-Voice": body["voice"],
                "X-GSV-Ref": "06_cozy_intimate" if "轻语" in body.get("instructions", "") else "01_baseline_gentle",
                "X-GSV-Sample-Rate": "48000",
            },
        )

    async def handle_unload(_request: web.Request) -> web.Response:
        state["loaded_voice"] = None
        state["vram_mb"] = 0.0
        return web.json_response({"ok": True, "loaded_voice": None})

    app = web.Application()
    app.router.add_get("/health", handle_health)
    app.router.add_post("/v1/audio/speech", handle_speech)
    app.router.add_post("/v1/unload", handle_unload)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    base_url = f"http://127.0.0.1:{port}/v1"

    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "voice": {
                "tts": {
                    "enabled": True,
                    "base_url": base_url,
                    "model": "gpt-sovits-local",
                    "voice": "sample_a",
                }
            }
        }
    )
    svc = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    try:
        # 1. Health & voice catalog
        health = await svc.fetch_server_health()
        assert health["online"] is True
        assert health["loaded_voice"] == "sample_a"
        assert [v["id"] for v in health["voices"]] == ["sample_a", "sample_b"]

        # 2. Local synthesis with emotion style routing
        res = await svc.synthesize("先闭上眼睛吧", style="贴耳轻语")
        assert res.audio_bytes == sample_wav
        assert res.duration_seconds == 1.5
        assert res.sample_rate == 48000
        assert res.voice == "sample_a"
        assert res.ref_id == "06_cozy_intimate"
        assert received[-1]["path"] == "/v1/audio/speech"
        assert received[-1]["body"]["instructions"] == "贴耳轻语"

        # 3. Upstream error surfaces clearly
        with pytest.raises(VoiceTtsError) as exc_info:
            await svc.synthesize("TRIGGER_ERR")
        assert exc_info.value.status_code == 502

        # 4. Unload VRAM
        unloaded = await svc.unload_vram()
        assert unloaded["ok"] is True
        health2 = await svc.fetch_server_health()
        assert health2["loaded_voice"] is None and health2["vram_allocated_mb"] == 0.0
    finally:
        await svc.close()
        await runner.cleanup()


async def test_mcp_send_voice_guardrails_settlement_and_clear_abort(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    secret = "AQ.McpGuardrailSecret123456"
    await cm.update(
        {
            "onebot": {"http_token": secret},
            "voice": {
                "tts": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:9880/v1",
                    "voice": "sample_a",
                    "cooldown_seconds": 60.0,
                    "max_per_session_per_hour": 5,
                    "max_per_day_global": 20,
                    "allow_agent_voice_switch": False,
                }
            },
        }
    )
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    grants = GrantManager(db)
    img = ImagePipeline(cm, cache_dir=tmp_path / "data" / "media")
    tts = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")

    sent_voices: List[Dict[str, Any]] = []
    snow = OneBotClient(cm, on_event=lambda _e: asyncio.sleep(0))  # type: ignore[arg-type]

    async def _fake_send_voice(
        *,
        chat_type: str,
        target_id: str,
        audio_bytes: bytes | None = None,
        audio_url: str = "",
        transcript: str = "",
    ) -> Dict[str, Any]:
        sent_voices.append(
            {"chat_type": chat_type, "target_id": target_id, "bytes_len": len(audio_bytes or b""), "transcript": transcript}
        )
        return {
            "message_id": f"v_{len(sent_voices)}",
            "segments": [{"type": "record", "data": {"file": "base64://stub"}}],
            "display_text": f"[语音消息: {transcript}]",
        }

    snow.send_voice = _fake_send_voice  # type: ignore[method-assign]
    sample_wav = _make_pcm_wav(2.0, sample_rate=48000)
    synth_hook_clear = False

    async def _fake_synth(
        text: str,
        *,
        style: str = "",
        voice: str = "",
        model: str = "",
        ref_id: str = "",
        max_breath_level: int = 0,
        infer_overrides: Dict[str, Any] | None = None,
        allow_same_bucket_fallback: bool = False,
        enforce_length: bool = True,
        text_lang: str = "",
    ) -> TtsSynthesisResult:
        if synth_hook_clear:
            await fm.insert_clear_context_marker("qq:group:2000000001")
        return TtsSynthesisResult(
            audio_bytes=sample_wav,
            mime_type="audio/wav",
            model=model or "gpt-sovits-local",
            voice=voice or "sample_a",
            ref_id=ref_id or "02_playful_tease",
            text=text,
            style=style,
            duration_seconds=2.0,
            sample_rate=48000,
            latency_ms=120,
        )

    tts.synthesize = _fake_synth  # type: ignore[method-assign]

    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img,
        voice_tts=tts,
    )

    try:
        grant_send, _ = grants.create_grant_sync(name="full", allow_send=True)
        grant_ro, _ = grants.create_grant_sync(name="ro", allow_send=False)
        send_tools = {t.name: t for t in proto.tool_definitions(grant_send)}
        assert "send_voice" in send_tools
        assert "design_voice" not in send_tools
        assert "voice" not in send_tools["send_voice"].inputSchema["properties"]
        assert not any(t.name == "send_voice" for t in proto.tool_definitions(grant_ro))

        # Ingest group message & create batch
        await fm.ingest_event(
            _make_inbound_event(
                session_id="qq:group:2000000001",
                chat_type="group",
                target_id="2000000001",
                display_name="核心测试群",
                text="发条语音听听",
                msg_id="m_g1",
            ),
            background_hooks=False,
        )
        runtime = fm.get_runtime("default")
        assert runtime is not None
        runtime.flush_session("qq:group:2000000001")
        batch = await runtime.wait_for_batch(
            grant_id=grant_send.grant_id,
            deadline_monotonic=time.monotonic() + 1.0,
        )
        assert batch is not None

        cancel_ev = asyncio.Event()

        # 1. DLP blocks secret in text
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:group:2000000001", "text": f"密钥是 {secret}", "tone": "plain", "batch_id": batch.batch_id},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False and payload["error_type"] == "sensitive_leak"
        assert len(sent_voices) == 0

        # 2. Draft guard blocks unclosed <think>
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:group:2000000001", "text": "<think>我先想想怎么说", "tone": "plain", "batch_id": batch.batch_id},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False and payload["error_type"] == "draft_leak"

        # 3. Private cross-session isolation blocks unowned private send
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:private:1000000001", "text": "偷发私聊", "tone": "plain", "batch_id": batch.batch_id},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False and payload["error_type"] == "cross_session_denied"

        # 4. Agent voice override blocked when allow_agent_voice_switch=false
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:group:2000000001", "text": "切音色乙", "tone": "plain", "voice": "sample_b", "batch_id": batch.batch_id},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False and payload["error_type"] == "permission_denied"

        # 4b. Invalid tone enum fails loudly (no silent fallback)
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:group:2000000001", "text": "试试非法语气", "tone": "invalid_mood", "batch_id": batch.batch_id},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False and payload["error_type"] == "invalid_tone"

        # 5. Normal send_voice settles batch in 1 call, returns scene without echoing tone/bucket/ref_id
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={
                "session_id": "qq:group:2000000001",
                "text": "喂，听得到吗",
                "tone": "tease",
                "batch_id": batch.batch_id,
                "settle_batch": True,
            },
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is True
        assert payload["batch_settled"] is True
        assert payload["voice"] == "sample_a"
        assert payload["scene"] == "daily"
        assert "tone" not in payload and "bucket" not in payload and "ref_id" not in payload
        assert runtime.is_batch_settled(batch.batch_id) is True
        assert len(sent_voices) == 1
        outbound_audio = Path(payload["audio_path"])
        assert outbound_audio.is_file()
        assert outbound_audio.suffix == ".wav"
        assert outbound_audio.read_bytes() == sample_wav
        assert tts.status_sync()["recent_events"][0]["audio_path"] == payload["audio_path"]

        inspected = _inspect_tool_step(
            "call_mcp_tool",
            {
                "parameters": {"ToolName": "send_voice", "Arguments": {"batch_id": batch.batch_id}},
                "output": out[0].text,  # type: ignore[union-attr]
            },
            expected_batch_id=batch.batch_id,
        )
        assert inspected["settled"] is True

        # 6. Immediate second call hits cooldown & tells agent to fall back to text
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:group:2000000001", "text": "再来一句", "tone": "plain"},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False
        assert payload["fallback_to_text"] is True
        assert payload["error_type"] == "cooldown"

        # 7. /clear triggered mid-synthesis aborts before sending
        await cm.update({"voice": {"tts": {"cooldown_seconds": 0.0}}})
        synth_hook_clear = True
        out = await proto.call_tool(
            grant=grant_send,
            name="send_voice",
            arguments={"session_id": "qq:group:2000000001", "text": "半路清空", "tone": "plain"},
            cancel_event=cancel_ev,
        )
        payload = json.loads(out[0].text)  # type: ignore[union-attr]
        assert payload["ok"] is False and payload["clear_context_triggered"] is True
        assert len(sent_voices) == 1

        # 8. Optional allow_agent_voice_switch=true exposes voice/model on send_voice (still no design_voice)
        await cm.update({"voice": {"tts": {"allow_agent_voice_switch": True}}})
        tools_on = {t.name: t for t in proto.tool_definitions(grant_send)}
        assert "voice" in tools_on["send_voice"].inputSchema["properties"]
        assert "model" in tools_on["send_voice"].inputSchema["properties"]
        assert "design_voice" not in tools_on
    finally:
        await fm.stop_all()
        await tts.close()
        await img.close()
        db.close()


def test_webui_tts_routes_require_auth_and_work_end_to_end(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.voice.tts.enabled = True
    cfg.voice.tts.base_url = "http://127.0.0.1:9880/v1"
    cfg.voice.tts.voice = "sample_a"
    cfg.voice.tts.model = "gpt-sovits-local"
    cm.save_sync(cfg)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    with db.session() as s:
        s.add(
            ChatSessionRecord(
                session_id="qq:private:1000000001",
                platform="qq",
                chat_type="private",
                target_id="1000000001",
                display_name="小舟同学",
                focus_group_id="default",
                last_active_at=time.time(),
            )
        )
    fm = FocusManager(cm, db)
    grants = GrantManager(db)
    img = ImagePipeline(cm, cache_dir=tmp_path / "data" / "media")
    tts = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    snow = OneBotClient(cm, on_event=lambda _e: asyncio.sleep(0))  # type: ignore[arg-type]
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img,
        voice_tts=tts,
    )
    mcp_srv = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)

    wav = _make_pcm_wav(1.2, sample_rate=48000)
    sent_calls: List[Dict[str, Any]] = []
    synth_calls: List[Dict[str, Any]] = []
    server_state: Dict[str, Any] = {"loaded_voice": "sample_a", "vram_allocated_mb": 1918.0}

    async def _fake_synth(
        text: str,
        *,
        style: str = "",
        voice: str = "",
        model: str = "",
        ref_id: str = "",
        max_breath_level: int = 0,
        infer_overrides: Dict[str, Any] | None = None,
        allow_same_bucket_fallback: bool = False,
        enforce_length: bool = True,
        text_lang: str = "",
    ) -> TtsSynthesisResult:
        synth_calls.append({"text": text, "voice": voice, "model": model, "ref_id": ref_id, "max_breath_level": max_breath_level})
        return TtsSynthesisResult(
            audio_bytes=wav,
            mime_type="audio/wav",
            model=model or "gpt-sovits-local",
            voice=voice or "sample_a",
            ref_id=ref_id or "01_baseline_gentle",
            text=text,
            style=style,
            duration_seconds=1.2,
            sample_rate=48000,
            latency_ms=95,
            breath_level=2 if ref_id == "fake_intimate_L2" else 0,
        )

    async def _fake_health() -> Dict[str, Any]:
        return {
            "online": True,
            "gpu": "RTX 3070 Ti",
            "loaded_voice": server_state["loaded_voice"],
            "vram_allocated_mb": server_state["vram_allocated_mb"],
            "voices": [
                {"id": "sample_a", "display_name": "音色甲 (Demo A)", "version": "v5dev", "default_ref": "01_baseline_gentle", "refs": []},
                {"id": "sample_b", "display_name": "音色乙 (Demo B)", "version": "v2ProPlus", "default_ref": "01_baseline_gentle", "refs": []},
            ],
        }

    async def _fake_unload() -> Dict[str, Any]:
        server_state["loaded_voice"] = None
        server_state["vram_allocated_mb"] = 0.0
        return {"ok": True, "loaded_voice": None}

    async def _fake_start_server() -> Dict[str, Any]:
        return {
            "ok": True,
            "already_running": False,
            "process": {"managed": True, "pid": 43210, "state": "running", "last_error": "", "recent_logs": ["ready"]},
            "server": await _fake_health(),
        }

    async def _fake_stop_server(*, managed_only: bool = False) -> Dict[str, Any]:
        return {
            "ok": True,
            "stopped": True,
            "process": {"managed": False, "pid": None, "state": "stopped", "last_error": "", "recent_logs": []},
            "server": {"online": False, "voices": []},
        }

    async def _fake_send_voice(**kwargs: Any) -> Dict[str, Any]:
        sent_calls.append(kwargs)
        return {"message_id": "webui_v1", "segments": [], "display_text": f"[语音消息: {kwargs.get('transcript', '')}]"}

    tts.synthesize = _fake_synth  # type: ignore[method-assign]
    tts.fetch_server_health = _fake_health  # type: ignore[method-assign]
    tts.unload_vram = _fake_unload  # type: ignore[method-assign]
    tts.start_local_server = _fake_start_server  # type: ignore[method-assign]
    tts.stop_local_server = _fake_stop_server  # type: ignore[method-assign]
    snow.send_voice = _fake_send_voice  # type: ignore[method-assign]

    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_srv,
        voice_tts=tts,
    )
    token = app.state.webui_auth.token
    client = TestClient(app)

    # Unauthenticated blocked (401)
    assert client.get("/api/modules/tts/status").status_code == 401
    assert client.post("/api/modules/tts/preview", json={"text": "hello"}).status_code == 401
    assert client.post("/api/modules/tts/unload").status_code == 401
    assert client.post("/api/modules/tts/server/start").status_code == 401
    assert client.post("/api/modules/tts/server/stop").status_code == 401

    # Authenticate
    resp = client.post("/api/webui/auth/verify", json={"token": token})
    assert resp.status_code == 200

    # Status includes live local server health, voice list, and model modes
    st = client.get("/api/modules/tts/status")
    assert st.status_code == 200
    body = st.json()
    assert body["ok"] is True and body["enabled"] is True and body["voice"] == "sample_a"
    assert body["server"]["online"] is True
    assert [v["id"] for v in body["server"]["voices"]] == ["sample_a", "sample_b"]
    assert [m["id"] for m in body["model_modes"]] == ["gpt-sovits-local", "gpt-sovits-fast"]

    # Switch default voice & speed mode via PUT /api/config
    sw = client.put("/api/config", json={"voice": {"tts": {"voice": "sample_b", "model": "gpt-sovits-fast"}}})
    assert sw.status_code == 200
    assert cm.config.voice.tts.voice == "sample_b"
    assert cm.config.voice.tts.model == "gpt-sovits-fast"

    # Preview with explicit voice override
    prev = client.post("/api/modules/tts/preview", json={"text": "试听一下", "style": "轻松", "voice": "sample_a"})
    assert prev.status_code == 200
    p_body = prev.json()
    assert p_body["ok"] is True and p_body["voice"] == "sample_a" and p_body["sample_rate"] == 48000
    assert p_body["preview_id"].startswith("prev_")
    assert base64.b64decode(p_body["audio_base64"]) == wav
    assert len(synth_calls) == 1

    # Reusing matching preview_id sends immediately with ZERO additional synthesis
    reused = client.post(
        "/api/modules/tts/test-send",
        json={
            "session_id": "qq:private:1000000001",
            "text": "试听一下",
            "style": "轻松",
            "voice": "sample_a",
            "preview_id": p_body["preview_id"],
        },
    )
    assert reused.status_code == 200
    r_body = reused.json()
    assert r_body["ok"] is True and r_body["reused_preview"] is True and r_body["latency_ms"] == 0
    assert len(synth_calls) == 1
    assert len(sent_calls) == 1

    # Mismatched parameters with preview_id rejected (409) instead of silently sending wrong clip
    mismatch = client.post(
        "/api/modules/tts/test-send",
        json={
            "session_id": "qq:private:1000000001",
            "text": "改了台词",
            "style": "轻松",
            "voice": "sample_a",
            "preview_id": p_body["preview_id"],
        },
    )
    assert mismatch.status_code == 409

    # Intimate L2 preview cannot be reused to send into a group chat (403 breath gate)
    prev_l2 = client.post(
        "/api/modules/tts/preview",
        json={"text": "亲密试听", "voice": "sample_a", "ref_id": "fake_intimate_L2", "allow_intimate_preview": True},
    )
    assert prev_l2.status_code == 200
    assert prev_l2.json()["breath_level"] == 2
    grp_blocked = client.post(
        "/api/modules/tts/test-send",
        json={
            "session_id": "qq:group:2000000001",
            "text": "亲密试听",
            "voice": "sample_a",
            "ref_id": "fake_intimate_L2",
            "preview_id": prev_l2.json()["preview_id"],
        },
    )
    assert grp_blocked.status_code == 403

    # Test send without preview_id synthesizes fresh to real QQ session
    tsend = client.post(
        "/api/modules/tts/test-send",
        json={"session_id": "qq:private:1000000001", "text": "晚安测试"},
    )
    assert tsend.status_code == 200
    t_body = tsend.json()
    assert t_body["ok"] is True and t_body["reused_preview"] is False
    assert t_body["display_name"] == "小舟同学"
    assert len(sent_calls) == 2

    # Ledger updated with real chat name
    st2 = client.get("/api/modules/tts/status").json()
    assert st2["today"]["count"] == 2
    assert st2["recent_events"][0]["display_name"] == "小舟同学"
    assert st2["recent_events"][0]["source"] == "webui_test"

    # Unload VRAM route
    un = client.post("/api/modules/tts/unload")
    assert un.status_code == 200
    assert un.json()["server"]["loaded_voice"] is None
    assert "process" in un.json()

    # Local server start / stop routes
    assert "process" in body
    st_start = client.post("/api/modules/tts/server/start")
    assert st_start.status_code == 200
    assert st_start.json()["ok"] is True
    assert st_start.json()["process"]["pid"] == 43210

    st_stop = client.post("/api/modules/tts/server/stop")
    assert st_stop.status_code == 200
    assert st_stop.json()["stopped"] is True
    assert st_stop.json()["process"]["state"] == "stopped"

    # Removed Gemini voice CRUD routes return 404
    assert client.get("/api/modules/tts/voices").status_code == 404

    db.close()


async def test_wait_events_exposes_inbound_audio_refs_and_prompt_allows_listening(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    grants = GrantManager(db)
    img = ImagePipeline(cm, cache_dir=tmp_path / "data" / "media")
    snow = OneBotClient(cm, on_event=lambda _e: asyncio.sleep(0))  # type: ignore[arg-type]
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img,
    )
    try:
        grant, _ = grants.create_grant_sync(name="audio-test", allow_send=True)
        cached_mp3 = tmp_path / "data" / "media_cache" / "voice_inbound" / "in_demo.mp3"
        cached_mp3.parent.mkdir(parents=True, exist_ok=True)
        cached_mp3.write_bytes(b"ID3\x04\x00demo-audio")

        ev = _make_inbound_event(
            session_id="qq:group:2000000001",
            chat_type="group",
            target_id="2000000001",
            display_name="语音测试群",
            text="[语音消息: 听一下这句]",
            msg_id="m_audio_in_1",
        )
        ev.audios = [InboundAudio(index=0, file_id="a1.amr", local_path=str(cached_mp3), transcript="听一下这句")]
        await fm.ingest_event(ev, background_hooks=False)

        runtime = fm.get_runtime("default")
        assert runtime is not None
        runtime.flush_session("qq:group:2000000001")

        out = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"timeout_seconds": 1.0, "session_id": "qq:group:2000000001"},
            cancel_event=asyncio.Event(),
        )
        body = json.loads(out[0].text)  # type: ignore[union-attr]
        assert body["status"] == "events"
        events = body["sessions"][0]["events"]
        assert events[0]["audio_refs"] == [
            {
                "index": 0,
                "audio_path": str(cached_mp3),
                "transcript": "听一下这句",
            }
        ]

        bootstrap = build_headless_channel_bootstrap(session_id="qq:group:2000000001", chat_type="group")
        assert "audio_refs[].audio_path" in bootstrap
        assert "send_voice" in bootstrap and "audio_path" in bootstrap
        assert "design_voice" not in bootstrap
        assert "群聊中克制使用" in bootstrap

        priv_bootstrap = build_headless_channel_bootstrap(session_id="qq:private:1000000001", chat_type="private")
        assert "私聊中语音随便用、无需克制" in priv_bootstrap
        assert "不要高频刷屏" not in priv_bootstrap
    finally:
        await fm.stop_all()
        await img.close()
        db.close()


async def test_voice_cache_session_isolation_atomic_quota_and_idempotent_batch(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "voice": {
                "tts": {
                    "enabled": True,
                    "base_url": "http://127.0.0.1:9880/v1",
                    "cooldown_seconds": 7200.0,
                    "max_per_session_per_hour": 5,
                    "max_per_day_global": 1,
                }
            }
        }
    )
    data_dir = tmp_path / "data"
    svc = VoiceTtsService(config_manager=cm, data_dir=data_dir)
    wav = _make_pcm_wav(1.0, sample_rate=48000)

    # 1. Per-session voice_cache isolation in both storage paths and AGY scoped permissions
    priv_path = Path(svc.cache_audio_sync(wav, "audio/wav", session_id="qq:private:1000000001"))
    grp_path = Path(svc.cache_audio_sync(wav, "audio/wav", session_id="qq:group:2000000001"))
    assert priv_path.parent.name == "qq_private_1000000001"
    assert grp_path.parent.name == "qq_group_2000000001"
    assert priv_path.parent != grp_path.parent

    grp_rules = build_scoped_settings(data_dir, session_id="qq:group:2000000001")["permissions"]["allow"]
    assert any("qq_group_2000000001" in r for r in grp_rules)
    assert not any("qq_private_1000000001" in r for r in grp_rules)
    assert not any(r.endswith("voice_cache)") or r.endswith("voice_cache/**)") for r in grp_rules)

    # 2. Atomic global quota reservation blocks concurrent second session on last daily slot
    ok1, _, _ = svc.reserve_send_slot("qq:group:2000000001", now=10000.0)
    ok2, _, meta2 = svc.reserve_send_slot("qq:private:1000000001", now=10000.0)
    assert ok1 is True
    assert ok2 is False and meta2["error_type"] == "daily_global_limit"
    svc.release_send_slot("qq:group:2000000001")

    # 3. >1 hour cooldown (7200s) still blocks at +5400s even after 1h sliding window drops timestamp
    ok3, _, _ = svc.reserve_send_slot("qq:group:2000000001", now=10000.0)
    assert ok3 is True
    fake_res = TtsSynthesisResult(
        audio_bytes=wav,
        mime_type="audio/wav",
        model="gpt-sovits-local",
        voice="sample_a",
        ref_id="01_baseline_gentle",
        text="长冷却测试",
        style="",
        duration_seconds=1.0,
        sample_rate=48000,
        latency_ms=50,
    )
    svc.record_sent_sync(
        session_id="qq:group:2000000001",
        display_name="测试群",
        result=fake_res,
        source="mcp",
        now=10000.0,
        release_reservation=True,
    )
    await cm.update({"voice": {"tts": {"max_per_day_global": 10}}})
    ok4, _, meta4 = svc.check_send_allowed("qq:group:2000000001", now=15400.0)
    assert ok4 is False and meta4["error_type"] == "cooldown" and meta4["retry_after_seconds"] == 1800

    # 4. Legacy ledger keys stripped on reload
    raw_ledger = json.loads((data_dir / "tts_usage.json").read_text(encoding="utf-8"))
    raw_ledger["recent_events"][0]["audio_tokens"] = 999
    raw_ledger["recent_events"][0]["estimated_cost_usd"] = 0.5
    (data_dir / "tts_usage.json").write_text(json.dumps(raw_ledger), encoding="utf-8")
    svc_reloaded = VoiceTtsService(config_manager=cm, data_dir=data_dir)
    ev0 = svc_reloaded.status_sync()["recent_events"][0]
    assert "audio_tokens" not in ev0 and "estimated_cost_usd" not in ev0

    await svc.close()
    await svc_reloaded.close()


async def test_local_server_process_lifecycle_and_validation(tmp_path: Path) -> None:
    import socket
    import sys

    # Pick a free loopback port for a lightweight mock TTS server
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])

    gsv_dir = tmp_path / "gsv_root"
    gsv_dir.mkdir()
    voices_json = tmp_path / "voices.json"
    voices_json.write_text('{"default_voice": "sample_a", "voices": {}}', encoding="utf-8")
    mock_server = tmp_path / "mock_server.py"
    mock_server.write_text(
        """
import json, os, threading
from http.server import BaseHTTPRequestHandler, HTTPServer

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        if self.path == "/health":
            payload = json.dumps({
                "ok": True,
                "gpu": "MockGPU",
                "loaded_voice": "sample_a",
                "vram_allocated_mb": 128.0,
                "voices": [],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()
    def do_POST(self):
        if self.path == "/v1/shutdown":
            payload = b'{"ok": true, "stopping": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self.send_response(404)
        self.end_headers()

host = os.environ.get("GSV_HOST", "127.0.0.1")
port = int(os.environ["GSV_PORT"])
print(f"MOCK_GSV_BOOT {host}:{port}", flush=True)
srv = HTTPServer((host, port), Handler)
srv.serve_forever()
""".strip(),
        encoding="utf-8",
    )

    cm = ConfigManager(tmp_path)
    svc = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    try:
        # 1. Non-loopback host rejected
        await cm.update({"voice": {"tts": {"base_url": "http://192.168.1.50:9880/v1"}}})
        with pytest.raises(VoiceTtsError) as exc_remote:
            await svc.start_local_server()
        assert exc_remote.value.status_code == 400
        assert exc_remote.value.error_type == "remote_host_not_managed"

        # 2. Empty or missing path rejected (including empty gsv_root not resolving to '.')
        await cm.update(
            {
                "voice": {
                    "tts": {
                        "base_url": f"http://127.0.0.1:{port}/v1",
                        "server_python_path": sys.executable,
                        "server_script_path": str(mock_server),
                        "server_gsv_root": "",
                        "server_voices_config": str(voices_json),
                    }
                }
            }
        )
        with pytest.raises(VoiceTtsError) as exc_empty:
            await svc.start_local_server()
        assert exc_empty.value.status_code == 400
        assert exc_empty.value.error_type == "invalid_server_path"

        # 3. Valid config starts subprocess, captures logs, reports running + PID, and stops cleanly
        await cm.update({"voice": {"tts": {"server_gsv_root": str(gsv_dir)}}})
        started = await svc.start_local_server()
        assert started["ok"] is True
        assert started["already_running"] is False
        assert started["server"]["online"] is True
        assert started["process"]["managed"] is True
        assert started["process"]["state"] == "running"
        assert isinstance(started["process"]["pid"], int)
        assert any("MOCK_GSV_BOOT" in line for line in started["process"]["recent_logs"])

        # Duplicate start returns already_running=True without spawning a second process
        again = await svc.start_local_server()
        assert again["ok"] is True
        assert again["already_running"] is True
        assert again["process"]["pid"] == started["process"]["pid"]

        # Graceful stop via /v1/shutdown terminates subprocess and goes offline
        stopped = await svc.stop_local_server()
        assert stopped["ok"] is True
        assert stopped["stopped"] is True
        assert stopped["server"]["online"] is False
        assert stopped["process"]["managed"] is False
        assert stopped["process"]["state"] == "stopped"
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_local_server_lazy_preload_and_on_demand_synthesize_autostart(tmp_path: Path) -> None:
    import socket
    import sys

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    gsv_dir = tmp_path / "gsv"
    gsv_dir.mkdir()
    voices_json = tmp_path / "voices.json"
    voices_json.write_text('{"default_voice":"sample_a","voices":{}}', encoding="utf-8")

    mock_server = tmp_path / "mock_lazy_server.py"
    mock_server.write_text(
        """
import io, json, os, threading, wave
from http.server import BaseHTTPRequestHandler, HTTPServer

LOADED_VOICE = "sample_a" if os.environ.get("GSV_PRELOAD_DEFAULT", "1") == "1" else None

def _wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\\x00\\x00" * 4800)
    return buf.getvalue()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        if self.path == "/health":
            payload = json.dumps({
                "ok": True,
                "gpu": "MockGPU",
                "loaded_voice": LOADED_VOICE,
                "vram_allocated_mb": 128.0 if LOADED_VOICE else 0.0,
                "voices": [],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()
    def do_POST(self):
        global LOADED_VOICE
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if self.path == "/v1/preload":
            body = json.loads(raw.decode("utf-8") or "{}")
            LOADED_VOICE = body.get("voice") or "sample_a"
            payload = json.dumps({"ok": True, "loaded_voice": LOADED_VOICE}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.path == "/v1/audio/speech":
            LOADED_VOICE = "sample_a"
            data = _wav_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-GSV-Voice", "sample_a")
            self.send_header("X-GSV-Sample-Rate", "48000")
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/v1/shutdown":
            payload = b'{"ok": true, "stopping": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self.send_response(404)
        self.end_headers()

host = os.environ.get("GSV_HOST", "127.0.0.1")
port = int(os.environ["GSV_PORT"])
srv = HTTPServer((host, port), Handler)
srv.serve_forever()
""".strip(),
        encoding="utf-8",
    )

    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "voice": {
                "tts": {
                    "enabled": True,
                    "base_url": f"http://127.0.0.1:{port}/v1",
                    "voice": "sample_a",
                    "auto_start_server": True,
                    "server_python_path": sys.executable,
                    "server_script_path": str(mock_server),
                    "server_gsv_root": str(gsv_dir),
                    "server_voices_config": str(voices_json),
                }
            }
        }
    )
    svc = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    try:
        # 1. Lazy boot starts server online with 0 MB VRAM (loaded_voice=None)
        started = await svc.start_local_server(preload=False)
        assert started["ok"] is True
        assert started["server"]["online"] is True
        assert started["server"]["loaded_voice"] is None
        assert started["server"]["vram_allocated_mb"] == 0.0

        # 2. Parallel preload warms voice into VRAM via /v1/preload
        warmed = await svc.preload_voice("sample_a")
        assert warmed is True
        health_after = await svc.fetch_server_health()
        assert health_after["loaded_voice"] == "sample_a"

        # 3. After server is stopped, synthesize() auto-starts it on demand without browser intervention
        await svc.stop_local_server()
        assert (await svc.fetch_server_health())["online"] is False
        res = await svc.synthesize("晚安，早点闭眼睡吧。", text_lang="zh")
        assert res.mime_type == "audio/wav"
        assert res.voice == "sample_a"
        assert (await svc.fetch_server_health())["online"] is True
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_local_server_uses_file_backed_stdio_not_pipe(tmp_path: Path) -> None:
    """Managed TTS subprocess must inherit a log file handle instead of a parent PIPE."""
    import socket
    import sys

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    gsv_dir = tmp_path / "gsv"
    gsv_dir.mkdir()
    voices_json = tmp_path / "voices.json"
    voices_json.write_text('{"default_voice":"sample_a","voices":{}}', encoding="utf-8")

    mock_server = tmp_path / "mock_file_stdio_server.py"
    mock_server.write_text(
        """
import io, json, os, threading, wave
from http.server import BaseHTTPRequestHandler, HTTPServer

print("FILE_STDIO_BOOT_OK", flush=True)

def _wav_bytes():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(b"\\x00\\x00" * 4800)
    return buf.getvalue()

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass
    def do_GET(self):
        if self.path == "/health":
            payload = json.dumps({"ok": True, "gpu": "MockGPU", "loaded_voice": None, "voices": []}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_response(404)
        self.end_headers()
    def do_POST(self):
        # Closing an HTTP/1.0 connection with unread request data can reset the response on Windows.
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path == "/v1/audio/speech":
            body = json.loads(raw)
            if body.get("input") != "测试文件句柄日志。" or body.get("response_format") != "wav":
                self.send_error(400, "Unexpected synthesis request")
                return
            print("FILE_STDIO_SYNTH_PRINT_OK", flush=True)
            data = _wav_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "audio/wav")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-GSV-Voice", "sample_a")
            self.send_header("X-GSV-Sample-Rate", "48000")
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path == "/v1/shutdown":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self.send_response(404)
        self.end_headers()

srv = HTTPServer((os.environ.get("GSV_HOST", "127.0.0.1"), int(os.environ["GSV_PORT"])), Handler)
srv.serve_forever()
""".strip(),
        encoding="utf-8",
    )

    cm = ConfigManager(tmp_path)
    await cm.update(
        {
            "voice": {
                "tts": {
                    "enabled": True,
                    "base_url": f"http://127.0.0.1:{port}/v1",
                    "voice": "sample_a",
                    "auto_start_server": True,
                    "server_python_path": sys.executable,
                    "server_script_path": str(mock_server),
                    "server_gsv_root": str(gsv_dir),
                    "server_voices_config": str(voices_json),
                }
            }
        }
    )
    svc = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    try:
        started = await svc.start_local_server(preload=False)
        assert started["ok"] is True
        assert svc._proc is not None
        assert svc._proc.stdout is None
        assert any("FILE_STDIO_BOOT_OK" in line for line in started["process"]["recent_logs"])

        res = await svc.synthesize("测试文件句柄日志。", text_lang="zh")
        assert res.mime_type == "audio/wav"

        status = svc.server_process_status_sync(online=True)
        assert any("FILE_STDIO_SYNTH_PRINT_OK" in line for line in status["recent_logs"])
        log_text = (cm.logs_dir / "tts-server.log").read_text(encoding="utf-8")
        assert "FILE_STDIO_SYNTH_PRINT_OK" in log_text
    finally:
        await svc.close()
