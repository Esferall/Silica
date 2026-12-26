"""Unit tests for OneBot voice inbound ASR (base64 MP3 priority) and outbound record sending."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import base64
import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.media.voice import VoiceTranscriber, _is_raw_qq_voice_format, _mime_for_suffix
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.codecs import encode_voice_segment, render_outbound_plain_text
from maibot_mcp.onebot.models import InboundAudio, InboundEvent


class _FakeLlm:
    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    def is_task_configured(self, task_name: str) -> bool:
        return task_name == "voice"

    async def transcribe_audio(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice.mp3",
        mime_type: str = "audio/mpeg",
        task_name: str = "voice",
    ) -> str:
        self.calls.append(
            {
                "bytes": audio_bytes,
                "filename": filename,
                "mime_type": mime_type,
                "task_name": task_name,
            }
        )
        return "测试语音内容"


class _FakeOneBot:
    def __init__(self, record_resp: Dict[str, Any]) -> None:
        self.record_resp = record_resp
        self.get_record_calls: List[Dict[str, Any]] = []

    async def get_record(self, *, file: str, out_format: str = "mp3") -> Dict[str, Any]:
        self.get_record_calls.append({"file": file, "out_format": out_format})
        return dict(self.record_resp)


async def test_voice_transcriber_prefers_onebot_get_record_base64_mp3(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.voice.enable_asr = True
    cm.save_sync(cfg)

    fake_mp3 = b"ID3\x04\x00\x00fake-mp3-payload"
    fake_snow = _FakeOneBot(
        {
            "file": "https://multimedia.nt.qq.com.cn/download?raw_silk",
            "url": "https://multimedia.nt.qq.com.cn/download?raw_silk",
            "file_name": "abc123.amr",
            "out_format": "mp3",
            "base64": base64.b64encode(fake_mp3).decode("ascii"),
        }
    )
    fake_llm = _FakeLlm()
    vt = VoiceTranscriber(
        config_manager=cm,
        llm_client=fake_llm,  # type: ignore[arg-type]
        onebot=fake_snow,  # type: ignore[arg-type]
    )

    try:
        ev = InboundEvent(
            event_kind="message",
            session_id="qq:group:2000000001",
            platform="qq",
            chat_type="group",
            target_id="2000000001",
            display_name="测试群",
            account_id="3000000001",
            platform_msg_id="m_voice_1",
            sender_id="1000000001",
            sender_name="小舟同学",
            sender_card="",
            is_self=False,
            is_at_bot=False,
            reply_to_msg_id="",
            plain_text="[语音消息]",
            pure_text="",
            audios=[
                InboundAudio(
                    index=0,
                    file_id="abc123.amr",
                    url="https://multimedia.nt.qq.com.cn/download?raw_amr",
                )
            ],
        )
        await vt.on_before_ingest(ev)

        assert fake_snow.get_record_calls == [{"file": "abc123.amr", "out_format": "mp3"}]
        assert len(fake_llm.calls) == 1
        assert fake_llm.calls[0]["bytes"] == fake_mp3
        assert fake_llm.calls[0]["filename"] == "voice.mp3"
        assert fake_llm.calls[0]["mime_type"] == "audio/mpeg"
        assert ev.plain_text == "[语音消息: 测试语音内容]"
        assert ev.pure_text == "测试语音内容"
        assert ev.audios[0].transcript == "测试语音内容"
        cached_path = Path(ev.audios[0].local_path)
        assert cached_path.is_file()
        assert cached_path.suffix == ".mp3"
        assert cached_path.read_bytes() == fake_mp3
    finally:
        await vt.close()


async def test_voice_transcriber_caches_playable_audio_even_without_asr_model(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.voice.enable_asr = True
    cm.save_sync(cfg)

    fake_mp3 = b"ID3\x04\x00\x00singing-clip-payload"
    fake_snow = _FakeOneBot(
        {
            "file_name": "song.amr",
            "out_format": "mp3",
            "base64": base64.b64encode(fake_mp3).decode("ascii"),
        }
    )

    class _NoAsrLlm(_FakeLlm):
        def is_task_configured(self, task_name: str) -> bool:
            return False

    vt = VoiceTranscriber(
        config_manager=cm,
        llm_client=_NoAsrLlm(),  # type: ignore[arg-type]
        onebot=fake_snow,  # type: ignore[arg-type]
    )
    try:
        ev = InboundEvent(
            event_kind="message",
            session_id="qq:private:1000000001",
            platform="qq",
            chat_type="private",
            target_id="1000000001",
            display_name="小舟同学",
            account_id="3000000001",
            platform_msg_id="m_voice_2",
            sender_id="1000000001",
            sender_name="小舟同学",
            sender_card="",
            is_self=False,
            is_at_bot=False,
            reply_to_msg_id="",
            plain_text="[语音消息]",
            pure_text="",
            audios=[InboundAudio(index=0, file_id="song.amr")],
        )
        await vt.on_before_ingest(ev)
        cached_path = Path(ev.audios[0].local_path)
        assert cached_path.is_file()
        assert cached_path.read_bytes() == fake_mp3
        assert ev.audios[0].transcript == ""
    finally:
        await vt.close()


def test_encode_and_render_voice_segments() -> None:
    wav_head = b"RIFF\x24\x00\x00\x00WAVE"
    segs = encode_voice_segment(audio_bytes=wav_head)
    assert len(segs) == 1
    assert segs[0]["type"] == "record"
    assert segs[0]["data"]["file"].startswith("base64://")
    assert render_outbound_plain_text(segs) == "[语音消息]"

    with pytest.raises(ValueError):
        encode_voice_segment()

    assert _is_raw_qq_voice_format("foo.amr") is True
    assert _is_raw_qq_voice_format("foo.mp3", b"\x02#!SILK_V3xxxx") is True
    assert _is_raw_qq_voice_format("foo.mp3", b"ID3\x04\x00") is False
    assert _mime_for_suffix("wav") == ("voice.wav", "audio/wav")


async def test_onebot_client_send_voice_dispatches_onebot_actions(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)

    async def _noop(_ev: object) -> None:
        return None

    client = OneBotClient(cm, on_event=_noop)  # type: ignore[arg-type]
    recorded: List[tuple[str, Dict[str, Any]]] = []

    async def _fake_call_action(action: str, params: Dict[str, Any]) -> Dict[str, Any]:
        recorded.append((action, params))
        return {"message_id": 98765}

    client.call_action = _fake_call_action  # type: ignore[method-assign]
    res = await client.send_voice(
        chat_type="private",
        target_id="1000000001",
        audio_bytes=b"RIFFtest",
        transcript="晚安",
    )
    assert res["message_id"] == "98765"
    assert res["display_text"] == "[语音消息: 晚安]"
    assert recorded[0][0] == "send_private_msg"
    assert recorded[0][1]["user_id"] == 1000000001
    assert recorded[0][1]["message"][0]["type"] == "record"

    res_g = await client.send_voice(
        chat_type="group",
        target_id="2000000001",
        audio_url="https://example.com/demo.mp3",
    )
    assert res_g["display_text"] == "[语音消息]"
    assert recorded[1][0] == "send_group_msg"
    assert recorded[1][1]["group_id"] == 2000000001
