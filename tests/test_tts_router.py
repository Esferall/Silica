"""Tests for deterministic TTS routing matrix, sticky scene/heat progression, safety gates, clip selection, and WebUI routing API."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

import asyncio
import json
import os
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import ChatSessionRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.media.tts import VoiceTtsService
from maibot_mcp.media.tts_router import (
    BEDTIME_IDLE_SECONDS,
    BUCKET_BREATH_LEVEL,
    INTIMATE_IDLE_SECONDS,
    TTS_INTENSITIES,
    TTS_SCENES,
    TTS_TONES,
    RefEntry,
    TtsRouter,
    advance_routing_runtime,
    resolve_tone_bucket,
    select_ref_in_bucket,
)
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.webui.app import create_webui_app


def _make_sample_primary_voices(tmp_path: Path) -> Path:
    """Create a synthetic voices.json + manifest covering key multi-ref buckets, question contours, overrides, and L0-L4."""
    manifest = [
        {"id": "sio-C002-0101", "bucket": "daily_gentle", "macro_group": "日常对话", "emotion": "日常清冷温柔", "breath_level": 0, "contour": "statement", "duration": 6.28, "priority": 1, "file": "w1.wav", "ja_text": "a"},
        {"id": "sio-C002-0055", "bucket": "daily_gentle", "macro_group": "日常对话", "emotion": "日常清冷温柔", "breath_level": 0, "contour": "statement", "duration": 5.55, "priority": 2, "file": "w2.wav", "ja_text": "b"},
        {"id": "sio-C002-0088", "bucket": "daily_warm_care", "macro_group": "日常对话", "emotion": "日常轻暖关心", "breath_level": 0, "contour": "statement", "duration": 4.95, "priority": 1, "file": "w2b.wav", "ja_text": "b2"},
        {"id": "sio-H001-0199", "bucket": "daily_curious_ask", "macro_group": "日常对话", "emotion": "好奇轻声追问", "breath_level": 0, "contour": "question", "duration": 4.12, "priority": 1, "file": "w3.wav", "ja_text": "c?"},
        {"id": "sio-H001-0293", "bucket": "warm_chuckle", "macro_group": "轻快玩闹", "emotion": "自然含笑轻笑", "breath_level": 0, "contour": "statement", "duration": 5.97, "priority": 1, "file": "w4.wav", "ja_text": "d"},
        {"id": "cd_ending_008", "bucket": "warm_chuckle", "macro_group": "轻快玩闹", "emotion": "自然含笑轻笑", "breath_level": 0, "contour": "statement", "duration": 6.92, "priority": 2, "file": "w5.wav", "ja_text": "e", "infer_overrides": {"text_split_method": "cut5", "speed_factor": 0.96}},
        {"id": "sio-C006-0051", "bucket": "happy_bright", "macro_group": "轻快玩闹", "emotion": "亮眼开心夸赞", "breath_level": 0, "contour": "statement", "duration": 5.25, "priority": 1, "file": "w6.wav", "ja_text": "f"},
        {"id": "sio-H001-0185", "bucket": "happy_bright", "macro_group": "轻快玩闹", "emotion": "亮眼开心夸赞", "breath_level": 0, "contour": "statement", "duration": 3.57, "priority": 2, "file": "w7.wav", "ja_text": "g"},
        {"id": "sio-C011-0161", "bucket": "stern_upset", "macro_group": "锋芒冲突", "emotion": "严肃克制微怒", "breath_level": 0, "contour": "statement", "duration": 4.06, "priority": 1, "file": "w8.wav", "ja_text": "h"},
        {"id": "sio-C005-0039", "bucket": "stern_upset", "macro_group": "锋芒冲突", "emotion": "严肃克制微怒", "breath_level": 0, "contour": "question", "duration": 4.86, "priority": 2, "file": "w9.wav", "ja_text": "i?"},
        {"id": "sio-C002-0097", "bucket": "bedtime_soft_chat", "macro_group": "深夜睡前", "emotion": "睡前低声闲聊", "breath_level": 0, "contour": "statement", "duration": 4.39, "priority": 1, "file": "w10.wav", "ja_text": "j"},
        {"id": "cd_front_006", "bucket": "bedtime_soft_tease", "macro_group": "深夜睡前", "emotion": "被窝低声逗趣", "breath_level": 0, "contour": "question", "duration": 5.68, "priority": 1, "file": "w11.wav", "ja_text": "k?"},
        {"id": "sio-H001-0733", "bucket": "bedtime_lull_safe", "macro_group": "深夜睡前", "emotion": "深夜安心哄睡", "breath_level": 0, "contour": "statement", "duration": 7.63, "priority": 1, "file": "w12.wav", "ja_text": "l"},
        {"id": "sio-C012-0143", "bucket": "crying_sob", "macro_group": "脆弱哭腔", "emotion": "明显抽泣哭腔", "breath_level": 0, "contour": "statement", "duration": 4.91, "priority": 1, "file": "w12b.wav", "ja_text": "l2"},
        {"id": "cd_front_046", "bucket": "shy_flustered", "macro_group": "亲密梯度", "emotion": "纯净害羞心慌", "breath_level": 0, "contour": "statement", "duration": 5.38, "priority": 1, "file": "w13.wav", "ja_text": "m"},
        {"id": "sio-H001-0729", "bucket": "intimate_L0_clean_whisper", "macro_group": "亲密梯度", "emotion": "L0 贴耳柔声(零喘)", "breath_level": 0, "contour": "statement", "duration": 4.75, "priority": 1, "file": "w14.wav", "ja_text": "n"},
        {"id": "sio-H001-0585", "bucket": "intimate_L1_soft_plea", "macro_group": "亲密梯度", "emotion": "L1 贴耳软语(微气感)", "breath_level": 1, "contour": "statement", "duration": 4.08, "priority": 1, "file": "w15.wav", "ja_text": "o"},
        {"id": "sio-H001-0439", "bucket": "intimate_L2_breath_light", "macro_group": "亲密梯度", "emotion": "L2 贴耳轻喘", "breath_level": 2, "contour": "statement", "duration": 4.41, "priority": 1, "file": "w16.wav", "ja_text": "p"},
        {"id": "sio-H002-0271", "bucket": "intimate_L3_breath_medheavy", "macro_group": "亲密梯度", "emotion": "L3 情动中重喘", "breath_level": 3, "contour": "statement", "duration": 6.90, "priority": 1, "file": "w17.wav", "ja_text": "q"},
        {"id": "sio-H001-0609", "bucket": "intimate_L4_breath_climax", "macro_group": "亲密梯度", "emotion": "L4 高潮急喘", "breath_level": 4, "contour": "statement", "duration": 4.50, "priority": 1, "file": "w18.wav", "ja_text": "r"},
    ]
    secondary_manifest = [
        {"id": "01_baseline_gentle", "emotion": "日常温柔", "file": "s1.wav", "duration": 5.0, "ja_text": "s1"},
        {"id": "03_tsundere_sharp", "emotion": "毒舌嘴硬", "file": "s2.wav", "duration": 4.5, "ja_text": "s2", "infer_overrides": {"text_split_method": "cut5", "speed_factor": 1.02}},
        {"id": "09_shy_breathy", "emotion": "贴耳轻语", "file": "s3.wav", "duration": 5.0, "ja_text": "s3"},
    ]
    man_primary = tmp_path / "primary_manifest.json"
    man_secondary = tmp_path / "secondary_manifest.json"
    man_primary.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    man_secondary.write_text(json.dumps(secondary_manifest, ensure_ascii=False), encoding="utf-8")

    voices_cfg = {
        "default_voice": "sample_a",
        "voices": {
            "sample_a": {
                "id": "sample_a",
                "display_name": "音色甲",
                "aliases": ["primary"],
                "version": "v5dev",
                "catalog_mode": "v3_buckets",
                "refs_manifest": str(man_primary),
                "default_ref": "sio-C002-0101",
            },
            "sample_b": {
                "id": "sample_b",
                "display_name": "音色乙",
                "version": "v2ProPlus",
                "catalog_mode": "legacy",
                "refs_manifest": str(man_secondary),
                "default_ref": "01_baseline_gentle",
            },
        },
    }
    vpath = tmp_path / "voices.json"
    vpath.write_text(json.dumps(voices_cfg, ensure_ascii=False), encoding="utf-8")
    return vpath


def test_matrix_reaches_all_28_buckets_and_never_leaks_breath_outside_intimate() -> None:
    reachable = set()
    for scene in TTS_SCENES:
        heats = range(5) if scene == "intimate" else (0,)
        for tone in TTS_TONES:
            for intensity in TTS_INTENSITIES:
                for h in heats:
                    bucket, _, _ = resolve_tone_bucket(scene, tone, intensity, h)
                    reachable.add(bucket)
                    if scene != "intimate":
                        assert BUCKET_BREATH_LEVEL.get(bucket, 0) == 0, (
                            f"Non-intimate ({scene}, {tone}, {intensity}) leaked into {bucket}"
                        )

    assert len(reachable) == 28
    # Verify bedtime softens tease/pout/sulk, maps affection -> L0, while strong scold breaks through
    assert resolve_tone_bucket("bedtime", "tease", "normal", 0)[0] == "bedtime_soft_tease"
    assert resolve_tone_bucket("bedtime", "sulk", "normal", 0)[0] == "bedtime_soft_tease"
    assert resolve_tone_bucket("bedtime", "affection", "normal", 0)[0] == "intimate_L0_clean_whisper"
    assert resolve_tone_bucket("bedtime", "shy", "soft", 0)[0] == "intimate_L0_clean_whisper"
    assert resolve_tone_bucket("bedtime", "shy", "normal", 0)[0] == "intimate_L0_clean_whisper"
    assert resolve_tone_bucket("bedtime", "shy", "strong", 0)[0] == "shy_flustered"
    assert resolve_tone_bucket("intimate", "shy", "normal", 0)[0] == "intimate_L0_clean_whisper"
    assert resolve_tone_bucket("intimate", "shy", "normal", 1)[0] == "intimate_L1_soft_plea"
    assert resolve_tone_bucket("daily", "shy", "normal", 0)[0] == "shy_flustered"
    assert resolve_tone_bucket("bedtime", "scold", "soft", 0)[0] == "bedtime_soft_tease"
    assert resolve_tone_bucket("bedtime", "scold", "strong", 0)[0] == "stern_upset"


def test_real_primary_v3_manifest_aligns_100_percent_with_matrix(tmp_path: Path) -> None:
    if candidate := os.getenv("SILICA_TEST_VOICE_MANIFEST"):
        real_man = Path(candidate)
    else:
        # Keep an independent list of the supported buckets even on systems without the voice pack.
        real_man = tmp_path / "manifest.json"
        names = [
            "bedtime_lull_safe",
            "bedtime_sleepy",
            "bedtime_soft_chat",
            "bedtime_soft_tease",
            "choked_plea",
            "crying_sob",
            "daily_calm_narrative",
            "daily_curious_ask",
            "daily_gentle",
            "daily_warm_care",
            "fragile_whisper",
            "happy_bright",
            "healing_comfort",
            "helpless_apology",
            "intimate_L0_clean_whisper",
            "intimate_L1_soft_plea",
            "intimate_L2_breath_light",
            "intimate_L3_breath_medheavy",
            "intimate_L4_breath_climax",
            "melancholy_soft",
            "playful_tease",
            "pout_urge",
            "shy_flustered",
            "stern_upset",
            "sweet_coax",
            "tsundere_sharp",
            "warm_chuckle",
            "worried_tense",
        ]
        for name in names:
            (tmp_path / f"{name}.wav").write_bytes(b"RIFF")
        real_man.write_text(json.dumps([{"bucket": b, "file": f"{b}.wav"} for b in names]), encoding="utf-8")
    items = json.loads(real_man.read_text(encoding="utf-8"))
    manifest_buckets = {str(x["bucket"]) for x in items}
    reachable = {
        resolve_tone_bucket(scene, tone, intensity, h)[0]
        for scene in TTS_SCENES
        for tone in TTS_TONES
        for intensity in TTS_INTENSITIES
        for h in (range(5) if scene == "intimate" else (0,))
    }
    assert manifest_buckets == reachable
    assert len(items) >= len(reachable)
    for item in items:
        assert (real_man.parent / str(item["file"])).is_file()


def test_sticky_scene_heat_step_up_group_block_and_idle_decay(tmp_path: Path) -> None:
    vpath = _make_sample_primary_voices(tmp_path)
    router = TtsRouter(data_dir=tmp_path / "data", voices_config_path=vpath)

    grp = "qq:group:2000000001"
    priv = "qq:private:1000000001"

    # 1. Group chat ALWAYS blocks intimate & heat > L0
    d_grp = router.plan_route(session_id=grp, voice_id="sample_a", text="测试", tone="affection", scene="intimate", heat="L3", now=1000.0)
    assert d_grp.effective_scene == "daily"
    assert d_grp.breath_level == 0
    assert "group_chat_intimate_blocked" in d_grp.clamp_reason

    # 2. Private chat enters bedtime and stays sticky when scene omitted on next turn
    d1 = router.plan_route(session_id=priv, voice_id="sample_a", text="早点睡吧。", tone="plain", scene="bedtime", now=2000.0)
    assert d1.effective_scene == "bedtime" and d1.bucket == "bedtime_soft_chat"
    router.commit_decision(d1, display_name="私聊对象")

    d2 = router.plan_route(session_id=priv, voice_id="sample_a", text="笨蛋，还不闭眼？", tone="tease", now=2060.0)
    assert d2.effective_scene == "bedtime" and d2.scene_source == "sticky"
    assert d2.bucket == "bedtime_soft_tease" and d2.breath_level == 0
    router.commit_decision(d2, display_name="私聊对象")

    # 3. Private default max_heat=L1 clamps requested L3 -> L1
    d3 = router.plan_route(session_id=priv, voice_id="sample_a", text="再靠近一点。", tone="affection", scene="intimate", heat="L3", now=2100.0)
    assert d3.effective_scene == "intimate"
    assert d3.heat_eff == 1 and d3.bucket == "intimate_L1_soft_plea" and d3.breath_level == 1
    assert "clamped_by_max_heat(L1)" in d3.clamp_reason
    # Do NOT commit d3 -> heat must remain 0!
    snap_uncommitted = router.session_snapshot_sync(priv, now=2101.0)
    assert snap_uncommitted["runtime"]["sticky_scene"] == "bedtime"
    assert snap_uncommitted["runtime"]["current_heat"] == "L0"

    # 4. Unlock max_heat=L4 + allow_L4=True -> must still step up +1 per committed turn (L0->L1->L2->L3->L4)
    router.update_session_policy(priv, mode="auto", max_heat="L4", allow_L4=True, now=2200.0)
    expected_levels = [1, 2, 3, 4]
    t = 2210.0
    for exp_lvl in expected_levels:
        dec = router.plan_route(session_id=priv, voice_id="sample_a", text="靠近一点。", tone="affection", scene="intimate", heat="L4", now=t)
        assert dec.heat_eff == exp_lvl and dec.breath_level == exp_lvl
        router.commit_decision(dec, display_name="私聊对象")
        t += 10.0

    # 4b. After reaching L4, omitting heat eases back to L3 automatically; explicit heat="L4" remains permitted
    d_omit_after_l4 = router.plan_route(session_id=priv, voice_id="sample_a", text="慢慢来。", tone="affection", now=t)
    assert d_omit_after_l4.heat_eff == 3 and d_omit_after_l4.bucket == "intimate_L3_breath_medheavy"
    d_explicit_l4 = router.plan_route(session_id=priv, voice_id="sample_a", text="太深了。", tone="affection", heat="L4", now=t)
    assert d_explicit_l4.heat_eff == 4 and d_explicit_l4.bucket == "intimate_L4_breath_climax"

    # 5. Lull resets heat back to 0 (aftercare cool-down)
    d_lull = router.plan_route(session_id=priv, voice_id="sample_a", text="晚安，做个好梦。", tone="lull", now=t + 10.0)
    assert d_lull.bucket == "bedtime_lull_safe" and d_lull.next_heat == 0 and d_lull.breath_level == 0
    router.commit_decision(d_lull, display_name="私聊对象")
    assert router.session_snapshot_sync(priv, now=t + 11.0)["runtime"]["current_heat"] == "L0"

    # 6. Idle decay: intimate returns to prev_scene (bedtime) after 20 min; bedtime returns to daily after 90 min
    d_after_intimate = router.plan_route(session_id=priv, voice_id="sample_a", text="醒了吗", tone="plain", now=t + 10.0 + INTIMATE_IDLE_SECONDS + 5.0)
    assert d_after_intimate.effective_scene == "bedtime"
    router.commit_decision(d_after_intimate, display_name="私聊对象")
    d_after_bedtime = router.plan_route(
        session_id=priv,
        voice_id="sample_a",
        text="早安",
        tone="plain",
        now=d_after_intimate.decided_at + BEDTIME_IDLE_SECONDS + 5.0,
    )
    assert d_after_bedtime.effective_scene == "daily"


def test_intra_bucket_selector_length_question_recency_and_overrides(tmp_path: Path) -> None:
    refs_happy = [
        RefEntry(id="long_1", bucket="happy_bright", macro_group="轻快玩闹", emotion="开心", breath_level=0, contour="statement", duration=5.25, priority=1),
        RefEntry(id="short_2", bucket="happy_bright", macro_group="轻快玩闹", emotion="开心", breath_level=0, contour="statement", duration=3.57, priority=2),
    ]
    # Short text <=14 chars prefers short_2
    r_short, _ = select_ref_in_bucket(refs_happy, text="太好了！", recent_ids=[])
    assert r_short.id == "short_2"
    # Long text >14 chars prefers long_1
    r_long, _ = select_ref_in_bucket(refs_happy, text="你今天居然真的把这件事全部做完了，太厉害啦！", recent_ids=[])
    assert r_long.id == "long_1"
    # Recency penalty rotates away from just-used ref
    r_rot, _ = select_ref_in_bucket(refs_happy, text="太好了！", recent_ids=["short_2"])
    assert r_rot.id == "long_1"

    # Question contour beats equal-length statement
    refs_stern = [
        RefEntry(id="stmt_1", bucket="stern_upset", macro_group="锋芒冲突", emotion="微怒", breath_level=0, contour="statement", duration=4.06, priority=1),
        RefEntry(id="ques_2", bucket="stern_upset", macro_group="锋芒冲突", emotion="微怒", breath_level=0, contour="question", duration=4.20, priority=2),
    ]
    r_q, _ = select_ref_in_bucket(refs_stern, text="你是不是故意的？", recent_ids=[])
    assert r_q.id == "ques_2"

    # Router strips ref-level text_split_method so server exclusively owns utterance planning,
    # while preserving non-split overrides such as speed_factor.
    vpath = _make_sample_primary_voices(tmp_path)
    router = TtsRouter(data_dir=tmp_path / "data", voices_config_path=vpath)
    priv = "qq:private:1000000001"
    d1 = router.plan_route(session_id=priv, voice_id="sample_a", text="你居然记得那件事呀，我听见可开心了。", tone="laugh", now=100.0)
    assert d1.ref_id == "sio-H001-0293" and d1.infer_overrides == {}
    router.commit_decision(d1)
    d2 = router.plan_route(session_id=priv, voice_id="sample_a", text="你居然记得那件事呀，我听见可开心了。", tone="laugh", now=110.0)
    assert d2.ref_id == "cd_ending_008" and d2.infer_overrides == {"speed_factor": 0.96}

    # Legacy Secondary voice maps structured tone cleanly and strips text_split_method
    d_secondary = router.plan_route(session_id=priv, voice_id="sample_b", text="笨蛋。", tone="sulk", now=120.0)
    assert d_secondary.ref_id == "03_tsundere_sharp" and d_secondary.breath_level == 0
    assert d_secondary.infer_overrides == {"speed_factor": 1.02}
    assert d_secondary.allow_same_bucket_fallback is True

    # Explicit lock_ref disables same-bucket fallback; lock_bucket keeps same-bucket fallback enabled
    router.update_session_policy(priv, mode="lock_ref", locked_ref_id="sio-C002-0101", now=130.0)
    d_lock_ref = router.plan_route(session_id=priv, voice_id="sample_a", text="晚安。", tone="plain", now=131.0)
    assert d_lock_ref.ref_id == "sio-C002-0101"
    assert d_lock_ref.allow_same_bucket_fallback is False

    router.update_session_policy(priv, mode="lock_bucket", locked_bucket="daily_gentle", now=135.0)
    d_lock_bucket = router.plan_route(session_id=priv, voice_id="sample_a", text="晚安。", tone="plain", now=136.0)
    assert d_lock_bucket.bucket == "daily_gentle"
    assert d_lock_bucket.allow_same_bucket_fallback is True


def test_webui_tts_routing_endpoints_and_group_guardrails(tmp_path: Path) -> None:
    vpath = _make_sample_primary_voices(tmp_path)
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.voice.tts.enabled = True
    cfg.voice.tts.server_voices_config = str(vpath)
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    with db.session() as s:
        s.add(ChatSessionRecord(session_id="qq:private:1000000001", platform="qq", chat_type="private", target_id="1000000001", display_name="小舟同学", focus_group_id="default", last_active_at=time.time()))
        s.add(ChatSessionRecord(session_id="qq:group:2000000001", platform="qq", chat_type="group", target_id="2000000001", display_name="测试群", focus_group_id="default", last_active_at=time.time()))

    fm = FocusManager(cm, db)
    grants = GrantManager(db)
    img = ImagePipeline(cm, cache_dir=tmp_path / "data" / "media")
    tts = VoiceTtsService(config_manager=cm, data_dir=tmp_path / "data")
    snow = OneBotClient(cm, on_event=lambda _e: asyncio.sleep(0))  # type: ignore[arg-type]
    proto = McpProtocolService(config_manager=cm, db=db, focus_manager=fm, onebot=snow, image_pipeline=img, voice_tts=tts)
    mcp_srv = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(config_manager=cm, db=db, onebot=snow, focus_manager=fm, grants=grants, mcp_server=mcp_srv, voice_tts=tts)

    client = TestClient(app)
    token = app.state.webui_auth.token

    # Unauthenticated blocked
    assert client.get("/api/modules/tts/routing").status_code == 401
    assert client.put("/api/modules/tts/routing/sessions/qq:private:1000000001", json={"mode": "auto"}).status_code == 401

    assert client.post("/api/webui/auth/verify", json={"token": token}).status_code == 200

    # Group cannot lock intimate
    bad_grp = client.put(
        "/api/modules/tts/routing/sessions/qq:group:2000000001",
        json={"mode": "lock_scene", "locked_scene": "intimate", "max_heat": "L3", "allow_L4": True},
    )
    assert bad_grp.status_code == 400

    # Private lock bedtime tonight + max_heat=L2 persists & returns real chat name
    ok_priv = client.put(
        "/api/modules/tts/routing/sessions/qq:private:1000000001",
        json={"mode": "lock_scene", "locked_scene": "bedtime", "expire_preset": "tonight", "max_heat": "L2", "allow_L4": False},
    )
    assert ok_priv.status_code == 200
    body = ok_priv.json()
    assert body["session"]["display_name"] == "小舟同学"
    assert body["session"]["policy"]["mode"] == "lock_scene"
    assert body["session"]["policy"]["locked_scene"] == "bedtime"
    assert body["session"]["policy"]["max_heat"] == "L2"
    assert body["session"]["policy"]["lock_expires_at"] is not None

    # GET /api/modules/tts/routing reflects persisted state and grouped buckets
    snap = client.get("/api/modules/tts/routing?voice=sample_a").json()
    assert snap["ok"] is True
    assert "qq:private:1000000001" in snap["sessions"]
    assert len(snap["grouped_buckets"]) == 6

    # DELETE resets cleanly back to auto
    reset = client.delete("/api/modules/tts/routing/sessions/qq:private:1000000001")
    assert reset.status_code == 200
    assert reset.json()["session"]["policy"]["mode"] == "auto"

    db.close()


def test_virtual_runtime_override_advances_heat_and_recency_without_mutating_live_state(tmp_path: Path) -> None:
    vpath = _make_sample_primary_voices(tmp_path)
    router = TtsRouter(data_dir=tmp_path / "data", voices_config_path=vpath)
    priv = "qq:private:1000000001"
    router.update_session_policy(priv, mode="auto", max_heat="L3", allow_L4=False, now=1000.0)

    cursor = router.snapshot_runtime(priv)
    heats: list[int] = []
    for idx in range(1, 4):
        dec = router.plan_route(
            session_id=priv,
            voice_id="sample_a",
            text=f"第{idx}拍贴耳测试。",
            tone="affection",
            scene="intimate",
            heat="L3",
            now=1000.0 + idx,
            runtime_override=cursor,
        )
        heats.append(dec.heat_eff)
        cursor = advance_routing_runtime(cursor, dec)

    # Sequential virtual cursor climbs L1 -> L2 -> L3 cleanly while live router stays uncommitted at L0
    assert heats == [1, 2, 3]
    live_snap = router.session_snapshot_sync(priv, now=1010.0)
    assert live_snap["runtime"]["current_heat"] == "L0"
    assert live_snap["runtime"]["sticky_scene"] == "daily"

    # A lull beat immediately resets the virtual cursor on the very next planned beat (not 3 beats later)
    d_lull = router.plan_route(
        session_id=priv,
        voice_id="sample_a",
        text="乖，慢慢睡。",
        tone="lull",
        scene="intimate",
        now=1005.0,
        runtime_override=cursor,
    )
    cursor = advance_routing_runtime(cursor, d_lull)
    d_after_lull = router.plan_route(
        session_id=priv,
        voice_id="sample_a",
        text="还醒着呀。",
        tone="affection",
        scene="intimate",
        heat="L3",
        now=1006.0,
        runtime_override=cursor,
    )
    assert d_after_lull.heat_eff == 1

    # Multi-ref bucket rotates cleanly across prefetched beats under virtual cursor
    c_rot = router.snapshot_runtime(priv)
    d_r1 = router.plan_route(
        session_id=priv,
        voice_id="sample_a",
        text="你今天真棒，太厉害啦！",
        tone="laugh",
        scene="daily",
        now=1020.0,
        runtime_override=c_rot,
    )
    c_rot = advance_routing_runtime(c_rot, d_r1)
    d_r2 = router.plan_route(
        session_id=priv,
        voice_id="sample_a",
        text="你今天真棒，太厉害啦！",
        tone="laugh",
        scene="daily",
        now=1021.0,
        runtime_override=c_rot,
    )
    assert d_r1.ref_id != d_r2.ref_id
