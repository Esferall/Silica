"""Comprehensive regression tests covering MaiBot 1:1 alignment items A1-A8 and B1-B6."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from PIL import Image
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock

from sqlmodel import select

import asyncio
import httpx
import json
import pytest
import random
import time

from maibot_mcp.core.config import (
    ConfigManager,
    FocusTargetRule,
    KeywordReactionConfig,
    KeywordReactionRule,
    ModelProviderConfig,
    ModelTaskConfig,
    PostProcessConfig,
    TypoConfig,
)
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import EmojiRecord, ExpressionRecord, JargonRecord, MessageRecord
from maibot_mcp.emoji.manager import EmojiManager, select_emoji_match
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.learning.expression_selector import (
    sample_expression_candidates,
    select_mmr_diverse_expressions,
)
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import EMOJI_MAX_SIDE, ImagePipeline
from maibot_mcp.media.voice import VoiceTranscriber
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.modules.schedule import ScheduleService
from maibot_mcp.postprocess.chinese_typo import (
    ChineseTypoGenerator,
    build_keyword_reaction_prompt,
    create_dictionary_typo,
)
from maibot_mcp.postprocess.splitter import process_reply_text
from maibot_mcp.onebot.codecs import decode_notice_event
from maibot_mcp.onebot.models import InboundAudio, InboundEvent, InboundImage, make_session_id
from maibot_mcp.webui.app import create_webui_app


class FakeOneBot:
    """In-memory OneBot stub capturing text, image, recall, and record calls."""

    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []
        self.deleted_msg_ids: List[str] = []
        self._next_id = 1000

    def status(self) -> Dict[str, Any]:
        return {"enabled": True, "ws_connected": True, "bot_qq": self.bot_qq, "bot_nickname": "echo"}

    async def send_message(
        self,
        *,
        chat_type: str,
        target_id: str,
        text: str = "",
        quote_msg_id: str = "",
        mention_user_ids: Optional[List[str]] = None,
        image_bytes: Optional[bytes] = None,
        image_url: str = "",
        is_emoji: bool = False,
    ) -> Dict[str, Any]:
        self._next_id += 1
        mid = f"bot_{self._next_id}"
        self.sent.append(
            {
                "message_id": mid,
                "chat_type": chat_type,
                "target_id": target_id,
                "text": text,
                "quote_msg_id": quote_msg_id,
                "mention_user_ids": list(mention_user_ids or []),
                "has_image": image_bytes is not None,
                "image_bytes": image_bytes,
                "is_emoji": is_emoji,
            }
        )
        return {"message_id": mid, "segments": [{"type": "text", "data": {"text": text}}]}

    async def delete_msg(self, message_id: str) -> Dict[str, Any]:
        self.deleted_msg_ids.append(str(message_id))
        return {"ok": True}

    async def get_record(self, file_id: str, out_format: str = "mp3") -> Dict[str, Any]:
        return {"file": "", "url": ""}


def _make_png_bytes(width: int = 64, height: int = 64, color: tuple[int, int, int] = (200, 120, 80)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_event(
    *,
    chat_type: str = "group",
    target_id: str = "2000000001",
    msg_id: str = "m1",
    sender_id: str = "1000000001",
    sender_name: str = "小舟同学",
    text: str = "你好",
    pure_text: Optional[str] = None,
    is_self: bool = False,
    is_at_bot: bool = False,
    is_notify: bool = False,
    event_kind: str = "message",
    reply_to_msg_id: str = "",
    mentioned_user_ids: Optional[List[str]] = None,
    images: Optional[List[InboundImage]] = None,
    audios: Optional[List[InboundAudio]] = None,
    segments: Optional[List[Dict[str, Any]]] = None,
) -> InboundEvent:
    sid = make_session_id(chat_type, target_id)
    now = time.time()
    return InboundEvent(
        event_kind=event_kind,
        session_id=sid,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="小书屋" if chat_type == "group" else "小舟同学的私聊",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=is_self,
        is_at_bot=is_at_bot,
        reply_to_msg_id=reply_to_msg_id,
        mentioned_user_ids=list(mentioned_user_ids or []),
        plain_text=text,
        pure_text=text if pure_text is None else pure_text,
        segments=segments if segments is not None else [{"type": "text", "data": {"text": text}}],
        images=list(images or []),
        audios=list(audios or []),
        timestamp=now,
        received_at=now,
        is_notify=is_notify,
    )


def _json_payload(contents: List[Any]) -> Dict[str, Any]:
    return json.loads(contents[0].text)


# ---------------------------------------------------------------------------
# A1: Recall & Notify Alignment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a1_recall_notify_no_wake_and_omits_msg_id(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.reply_timing.group_debounce_mode = "off"
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="a1", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        # Recall decoded via OneBot codec has is_notify=True
        recall_ev = decode_notice_event(
            {
                "post_type": "notice",
                "notice_type": "friend_recall",
                "self_id": 3000000001,
                "user_id": 1000000001,
                "message_id": 88801,
                "time": int(time.time()),
            },
            bot_qq="3000000001",
        )
        assert recall_ev is not None
        assert recall_ev.is_notify is True
        await fm.ingest_event(recall_ev)

        # Standalone recall MUST NOT wake wait_events
        idle = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.0, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert idle["status"] == "idle"

        # Reaction notice attached to a real message batch omits msg_id and is_notify=True
        await fm.ingest_event(_make_event(chat_type="private", target_id="1000000001", msg_id="p_real", text="你好呀"))
        batch_data = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1.5, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert batch_data["status"] == "events"
        sess = batch_data["sessions"][0]
        assert sess["target_msg_id"] == "p_real"
        assert all((ev.get("is_notify") and "msg_id" not in ev) or (not ev.get("is_notify") and "msg_id" in ev) for ev in sess["events"])
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


# ---------------------------------------------------------------------------
# A2: Emoji Dual-Axis Semantic Index + Softmax Sampling + Cooldown + Eviction
# ---------------------------------------------------------------------------


def test_a2_select_emoji_match_softmax_and_cooldown() -> None:
    now = time.time()
    scores = {"h1": 0.90, "h2": 0.89, "h3": 0.88, "h_far": 0.40}
    records = {
        h: EmojiRecord(emoji_hash=h, file_path=f"{h}.png", is_registered=True, last_used_at=0.0)
        for h in scores
    }
    # 1) Softmax sampling draws across close candidates (not always top-1), never drawing far outlier
    rng = random.Random(12345)
    base_picks = [select_emoji_match(scores, records, now, [], rng=rng) for _ in range(60)]
    assert len(set(base_picks)) >= 2
    assert "h_far" not in base_picks

    # 2) Cooldown (600s) + recent_hashes window applies _RECENT_USE_WEIGHT=0.2 penalty to h1 so h2/h3 dominate
    records["h1"].last_used_at = now - 5.0
    rng2 = random.Random(99)
    post_picks = [select_emoji_match(scores, records, now, ["h1"], rng=rng2) for _ in range(60)]
    assert post_picks.count("h1") < base_picks.count("h1")
    assert post_picks.count("h2") + post_picks.count("h3") > 45


@pytest.mark.asyncio
async def test_a2_dual_axis_emoji_match_and_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.learning.emoji_max_count = 20
    cfg.learning.emoji_do_replace = True
    cfg.models.providers = [ModelProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key="k")]
    cfg.models.embedding = ModelTaskConfig(provider="p", model="emb", dimension=4)
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    llm = OpenAICompatClient(cm)

    async def _fake_embed(_task: str, texts: List[str]) -> List[List[float]]:
        vecs: List[List[float]] = []
        for t in texts:
            if "开心" in t or "大笑" in t:
                vecs.append([1.0, 0.0, 0.0, 0.0])
            elif "无语" in t:
                vecs.append([0.0, 1.0, 0.0, 0.0])
            elif "猫" in t:
                vecs.append([0.0, 0.0, 1.0, 0.0])
            else:
                vecs.append([0.0, 0.0, 0.0, 1.0])
        return vecs

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_fake_embed))
    mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    try:
        # Upload two stickers with identical emotion="开心" but different content ("猫" vs "狗")
        up_cat = await mgr.upload_emoji(
            raw_bytes=_make_png_bytes(32, 32, (255, 0, 0)),
            description="开心大笑的橘猫",
            emotion_tags=["开心", "大笑"],
            content_tags=["猫"],
        )
        up_dog = await mgr.upload_emoji(
            raw_bytes=_make_png_bytes(32, 32, (0, 255, 0)),
            description="开心大笑的小狗",
            emotion_tags=["开心", "大笑"],
            content_tags=["狗"],
        )
        assert up_cat["ok"] and up_dog["ok"]
        cat_hash = up_cat["emoji"]["emoji_hash"]

        # Dual-axis query emotion="开心" + content="猫" MUST prefer the cat sticker
        res = await mgr.search_emoji(emotion="开心", content="猫", limit=2)
        assert res["mode"] == "dual_axis_cosine"
        assert res["hits"][0]["emoji_hash"] == cat_hash
        assert res["hits"][0]["score"] > res["hits"][1]["score"]

        # Eviction with 1/(usage_count+1) weighting: insert 20 emojis, make one heavily used (usage_count=5000)
        with db.session() as session:
            cat_rec = session.get(EmojiRecord, cat_hash)
            assert cat_rec is not None
            cat_rec.usage_count = 5000
            session.add(cat_rec)
            for idx in range(19):
                raw = _make_png_bytes(16, 16, (idx, idx, 100))
                h = sha256(raw).hexdigest()
                f = mgr.emoji_dir / f"{h}.png"
                f.write_bytes(raw)
                session.add(
                    EmojiRecord(
                        emoji_hash=h,
                        file_path=str(f),
                        description=f"测试表情{idx}",
                        emotion_tags_json="[]",
                        content_tags_json="[]",
                        usage_count=0,
                        is_registered=True,
                        is_banned=False,
                    )
                )
        with db.session() as session:
            allowed, evicted_hash = mgr._enforce_registration_limit_sync(session, incoming_hash="incoming_new_hash")
            assert allowed is True
            assert evicted_hash is not None and evicted_hash != cat_hash
        with db.session(auto_commit=False) as session:
            # High-usage cat emoji survived eviction and total registered <= 20
            assert session.get(EmojiRecord, cat_hash) is not None
            reg_count = len(list(session.exec(select(EmojiRecord).where(EmojiRecord.is_registered == True)).all()))  # noqa: E712
            assert reg_count <= 20
    finally:
        await mgr.close()
        await llm.close()
        db.close()


# ---------------------------------------------------------------------------
# A3: Expression Weighted Sampling + last_active_time + MMR Diversity
# ---------------------------------------------------------------------------


def test_a3_expression_weighted_sampling_and_mmr(tmp_path: Path) -> None:
    pool = [{"id": i, "situation": f"场景{i}", "style": f"表达{i}", "count": float(i % 5 + 1)} for i in range(1, 25)]
    draws = {tuple(x["id"] for x in sample_expression_candidates(pool, limit=8, rng=random.Random(seed))) for seed in range(15)}
    # Weighted random sampling must not collapse to a single static Top-N order
    assert len(draws) > 5

    # MMR diversity: c1 and c2 are nearly identical vectors; c3 is slightly lower relevance but orthogonal to c1
    q = [1.0, 0.0, 0.0]
    c1 = ({"id": 1, "situation": "a", "style": "1"}, [0.71, 0.70, 0.0])
    c2 = ({"id": 2, "situation": "b", "style": "2"}, [0.70, 0.71, 0.0])
    c3 = ({"id": 3, "situation": "c", "style": "3"}, [0.69, -0.72, 0.0])
    mmr_out = select_mmr_diverse_expressions(q, [c1, c2, c3], limit=2, diversity_lambda=0.85)
    assert [x["id"] for x in mmr_out] == [1, 3]

    # DB integration: _fetch_expressions_sync updates ExpressionRecord.last_active_time
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        sid = "qq:group:2000000001"
        with db.session() as session:
            for i in range(12):
                session.add(
                    ExpressionRecord(
                        session_id=sid,
                        situation=f"情况{i}",
                        style=f"说法{i}",
                        count=float(i + 1),
                        last_active_time=0.0,
                    )
                )
        sampled = proto._fetch_expressions_sync(sid, limit=6, touch_active=True)
        assert 5 <= len(sampled) <= 6
        sampled_ids = {item["id"] for item in sampled}
        with db.session(auto_commit=False) as session:
            for rec in session.exec(select(ExpressionRecord)).all():
                if rec.id in sampled_ids:
                    assert rec.last_active_time > 0.0
    finally:
        db.close()


# ---------------------------------------------------------------------------
# A4: Jargon Pure-Text Matcher & Short ASCII Boundary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a4_jargon_pure_text_and_ascii_word_boundary(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    mem = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    em = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    ls = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=em,
        image_pipeline=img_pipe,
    )
    try:
        sid = "qq:group:2000000001"
        with db.session() as session:
            for term, meaning in (
                ("b", "测试单字母黑话"),
                ("M", "测试大写单字母"),
                ("md", "Markdown文档或吐槽"),
                ("ns", "任天堂Switch"),
                ("中杯", "表现一般"),
            ):
                session.add(
                    JargonRecord(
                        session_id=sid,
                        content=term,
                        meaning=meaning,
                        is_jargon=True,
                        count=5,
                    )
                )

        # Event with @bot and base64 forward id containing b/M/md/ns, but pure_text has NONE of them
        ev_noise = _make_event(
            msg_id="j1",
            text="@bot [合并转发:bMmdns1234] 今天去看电影吧",
            pure_text="今天去看电影吧",
            segments=[
                {"type": "at", "data": {"qq": "3000000001", "name": "bot"}},
                {"type": "forward", "data": {"id": "bMmdns1234"}},
                {"type": "text", "data": {"text": "今天去看电影吧"}},
            ],
        )
        batch1 = FocusBatch(
            batch_id="b1",
            group_id="default",
            events=[ev_noise],
            session_watermarks={sid: 1},
            session_names={sid: "小书屋"},
            created_at=time.time(),
            expires_at=time.time() + 60.0,
        )
        res1 = await ls.build_jargon_pre_injections(batch1)
        assert res1 == {}

        # Event with real pure_text: "benchmark" MUST NOT trigger "b"; standalone "md" & "中杯" MUST trigger
        ev_hit = _make_event(
            msg_id="j2",
            text="这个 benchmark 里的 md 文档挺中杯的",
            pure_text="这个 benchmark 里的 md 文档挺中杯的",
        )
        batch2 = FocusBatch(
            batch_id="b2",
            group_id="default",
            events=[ev_hit],
            session_watermarks={sid: 2},
            session_names={sid: "小书屋"},
            created_at=time.time(),
            expires_at=time.time() + 60.0,
        )
        res2 = await ls.build_jargon_pre_injections(batch2)
        terms = {item["term"] for item in res2.get("jargons", [])}
        assert terms == {"md", "中杯"}

        # Immediately repeating same batch is deduplicated per session
        res3 = await ls.build_jargon_pre_injections(batch2)
        assert res3 == {}
    finally:
        await em.close()
        await img_pipe.close()
        await llm.close()
        db.close()


# ---------------------------------------------------------------------------
# A5: Visual Style, 256px Emoji Cap & Known Emoji Inline Description
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a5_visual_style_emoji_cap_and_known_emoji_inline(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.visual.inline_known_emoji_description = True
    cfg.visual.visual_style = "enable"
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    em = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="a5", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        emoji_manager=em,
    )
    try:
        # 1) Emoji thumbnail side capped at 256px (EMOJI_MAX_SIDE)
        big_emoji_path = tmp_path / "big_emoji.png"
        big_emoji_bytes = _make_png_bytes(600, 400, (120, 80, 200))
        big_emoji_path.write_bytes(big_emoji_bytes)
        asset = await img_pipe.fetch_and_normalize(
            InboundImage(index=0, local_path=str(big_emoji_path), is_emoji=True)
        )
        assert asset is not None
        assert max(asset.width, asset.height) <= EMOJI_MAX_SIDE

        # 2) visual_style="only_emoji" drops normal photo; "disable" drops all
        photo_path = tmp_path / "photo.png"
        photo_path.write_bytes(_make_png_bytes(400, 300, (10, 200, 50)))
        cfg.visual.visual_style = "only_emoji"
        cm.save_sync(cfg)
        only_em = await img_pipe.prepare_for_mcp(
            [
                InboundImage(index=0, local_path=str(photo_path), is_emoji=False),
                InboundImage(index=1, local_path=str(big_emoji_path), is_emoji=True),
            ],
            respect_visual_style=True,
        )
        assert len(only_em) == 1 and only_em[0][0].is_emoji is True

        cfg.visual.visual_style = "disable"
        cm.save_sync(cfg)
        assert await img_pipe.prepare_for_mcp([InboundImage(index=0, local_path=str(big_emoji_path), is_emoji=True)]) == []

        # 3) Known registered emoji is inlined as text and SKIPPED from ImageContent
        cfg.visual.visual_style = "enable"
        cm.save_sync(cfg)
        up = await em.upload_emoji(
            raw_bytes=big_emoji_bytes,
            description="一只摊手无语的小猫",
            emotion_tags=["无语"],
            content_tags=["小猫"],
        )
        assert up["ok"] is True
        known_sha = up["emoji"]["emoji_hash"]

        await fm.ingest_event(
            _make_event(
                chat_type="private",
                target_id="1000000001",
                msg_id="p_em1",
                text="[表情包#0 动画表情]",
                images=[InboundImage(index=0, local_path=str(big_emoji_path), is_emoji=True, sha256=known_sha)],
            )
        )
        res = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
            cancel_event=asyncio.Event(),
        )
        payload = _json_payload(res)
        assert payload["attached_image_count"] == 0
        assert len(res) == 1  # No ImageContent attached!
        ev_out = payload["sessions"][0]["events"][0]
        assert ev_out["text"] == "[表情包: 一只摊手无语的小猫]"
        assert ev_out["image_refs"][0]["known_description"] == "一只摊手无语的小猫"
    finally:
        await fm.stop_all()
        await em.close()
        await img_pipe.close()
        await llm.close()
        db.close()


# ---------------------------------------------------------------------------
# A6: Postprocess & Splitter 1:1 Alignment
# ---------------------------------------------------------------------------


def test_a6_postprocess_overlength_and_sentence_overflow() -> None:
    cfg = PostProcessConfig(
        enable_post_process=True,
        remove_bracket_content=True,
        splitter_enable=True,
        max_length=40,
        max_sentence_num=3,
        max_split_num=4,
        enable_overflow_return_all=False,
    )
    # 1) Bracket-only returns "呃呃"
    assert [s.text for s in process_reply_text("（笑死）", cfg)] == ["呃呃"]

    # 2) Chinese over-length (> max_length * 2, western_ratio < 0.1) returns random default reply
    long_zh = "这是一段非常非常长的中文回复内容用来测试超长拦截逻辑。" * 6
    segs_long = process_reply_text(long_zh, cfg, bot_nickname="echo", rng=random.Random(7))
    assert len(segs_long) == 1
    assert len(segs_long[0].text) < 40

    # 3) max_sentence_num overflow returns random default reply when enable_overflow_return_all=False
    many_sents = "\n".join(f"这是第{i}段独立的长句内容不会被随意合并到一起呀。" for i in range(1, 7))
    segs_over = process_reply_text(many_sents, cfg, bot_nickname="echo", rng=random.Random(7))
    assert len(segs_over) == 1
    assert segs_over[0].text != many_sents


# ---------------------------------------------------------------------------
# A7 & A8 & B1: Memory Source Auth, 3-Tier Profiles, ImageMemoryInjector
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a7_a8_b1_memory_source_auth_profiles_and_image_memory_inject(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.enabled = True
    cfg.memory.auto_pre_inject = False
    cfg.memory.person_profile_enabled = True
    cfg.memory.person_profile_injection_enabled = True
    cfg.memory.person_profile_injection_max_profiles = 3
    cfg.memory.image_memory_enabled = True
    cfg.memory.image_memory_pre_inject_enabled = True
    cfg.memory.cross_chat_recall_enabled = True
    cfg.memory.group_to_private_recall_enabled = False
    cfg.memory.private_to_group_recall_enabled = False
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    ms = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    try:
        # A7: _is_heuristic_hit_allowed source authorization
        grp_sid = "qq:group:2000000001"
        priv_sid = "qq:private:1000000001"
        assert ms._is_heuristic_hit_allowed({"kind": "episode", "metadata": {"chat_id": grp_sid}}, session_id=grp_sid, active_person_ids={"qq:1"}) is True
        assert ms._is_heuristic_hit_allowed({"kind": "episode", "metadata": {"chat_id": "qq:group:999"}}, session_id=grp_sid, active_person_ids={"qq:1"}) is False
        assert ms._is_heuristic_hit_allowed({"metadata": {"source_type": "person_fact", "person_id": "qq:1"}}, session_id=grp_sid, active_person_ids={"qq:1"}) is True
        assert ms._is_heuristic_hit_allowed({"metadata": {"source_type": "person_fact", "person_id": "qq:2"}}, session_id=grp_sid, active_person_ids={"qq:1"}) is False
        assert ms._is_heuristic_hit_allowed({"metadata": {"source": f"chat_summary:{grp_sid}", "chat_id": grp_sid}}, session_id=priv_sid, active_person_ids={"qq:1"}) is False
        assert ms._is_heuristic_hit_allowed({"metadata": {"source": f"chat_summary:{priv_sid}", "chat_id": priv_sid}}, session_id=grp_sid, active_person_ids={"qq:1"}) is False

        # A8 + B1: Mock kernel with person profiles & image memory search
        class _FakeKernel:
            image_memory_runtime = object()

            async def get_person_profile(
                self, person_id: str, chat_id: str = "", allow_refresh: bool = True
            ) -> Dict[str, Any]:
                del chat_id, allow_refresh
                return {"person_id": person_id, "summary": f"画像:{person_id}"}

            async def image_memory(self, *, action: str, content_hash: str, **_kw: Any) -> Dict[str, Any]:
                return {
                    "success": True,
                    "hits": [
                        {
                            "match_kind": "exact_hash",
                            "similarity": 1.0,
                            "observations": [{"text": "之前在小书屋发过的猫猫照片"}],
                            "related_memories": [{"target_type": "paragraph", "target_id": "p1", "content": "群友夸这只猫很胖"}],
                        }
                    ],
                }

        ms._kernel = _FakeKernel()  # type: ignore[assignment]
        ms._state = "ready"

        # Persist replied-to message from user 3003
        await fm.ingest_event(_make_event(msg_id="m_replied", sender_id="3003", sender_name="被回复者", text="原消息"))

        ev = _make_event(
            msg_id="m_cur",
            sender_id="1001",
            sender_name="发送者",
            text="@被提及者 看这张图",
            mentioned_user_ids=["2002"],
            reply_to_msg_id="m_replied",
            images=[InboundImage(index=0, sha256="deadbeef1234", is_emoji=False)],
        )
        batch = FocusBatch(
            batch_id="b_a8",
            group_id="default",
            events=[ev],
            session_watermarks={grp_sid: 2},
            session_names={grp_sid: "小书屋"},
            created_at=time.time(),
            expires_at=time.time() + 60.0,
        )
        inj = await ms.build_pre_injections(batch)
        # A8: Exact candidate priority order: sender(1001) -> @mentioned(2002) -> reply_sender(3003)
        assert [p["person_id"] for p in inj["person_profiles"]] == ["qq:1001", "qq:2002", "qq:3003"]
        # B1: ImageMemoryInjector pre-injects exact-hash observation + related memory
        assert len(inj["image_memories"]) == 2
        assert inj["image_memories"][0]["match_kind"] == "同一图片"
        assert "猫猫照片" in inj["image_memories"][0]["text"]
    finally:
        await img_pipe.close()
        await llm.close()
        db.close()


# ---------------------------------------------------------------------------
# B2: Chinese Typo (Rule & Dictionary + quote_previous) & Keyword Reaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b2_chinese_typo_and_keyword_reaction(tmp_path: Path) -> None:
    # 1) Dictionary typo mode produces typo + original word pair from typo_words.tsv
    dict_hit = create_dictionary_typo([("我们应该觉得这样挺好的", "")], probability=1.0, rng=random.Random(1))
    assert dict_hit is not None
    assert dict_hit[1] != "我们应该觉得这样挺好的"

    # 2) Rule typo mode with high error_rate on common characters produces typo + correction
    rule_gen = ChineseTypoGenerator(
        error_rate=0.5,
        min_freq=1,
        tone_error_rate=0.2,
        word_replace_rate=0.3,
    )
    got_typo, got_corr = rule_gen.create_typo_sentence("我们今天晚上一起去吃饭吧真的很好吃", rng=random.Random(42))
    assert got_typo != "我们今天晚上一起去吃饭吧真的很好吃"
    assert got_corr != ""

    # 3) process_reply_text appends a quote_previous correction segment, and execute_reply quotes preceding typo msg_id!
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.post_process.typing_speed = 0.0
    cfg.post_process.typo = TypoConfig(
        enabled=True, mode="rule", error_rate=0.5, min_freq=1, tone_error_rate=0.2, word_replace_rate=0.3
    )
    cfg.post_process.keyword_reaction = KeywordReactionConfig(
        enabled=True,
        rules=[
            KeywordReactionRule(enabled=True, keywords=["晚安"], reaction="祝对方做个好梦"),
            KeywordReactionRule(enabled=True, regex=[r"想吃(?P<food>[^\s，。]+)"], reaction="顺口调侃一下 [food]"),
        ],
    )
    cm.save_sync(cfg)

    # Keyword + regex named group substitution
    kw_prompt = build_keyword_reaction_prompt("晚安，明天想吃火锅", cfg.post_process.keyword_reaction.rules)
    assert "祝对方做个好梦" in kw_prompt
    assert "顺口调侃一下 火锅" in kw_prompt

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="b2", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        await fm.ingest_event(_make_event(chat_type="private", target_id="1000000001", msg_id="kw1", text="晚安，明天想吃烤肉"))
        wb = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert "顺口调侃一下 烤肉" in wb["sessions"][0]["keyword_reaction"]

        random.seed(42)
        ex = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb["batch_id"],
                    "session_id": "qq:private:1000000001",
                    "bubbles": ["我们今天晚上一起去吃饭吧真的很好吃"],
                    "quote": False,
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert ex["ok"] is True
        if len(snow.sent) >= 2:
            # Correction bubble quotes the typo bubble's message_id!
            assert snow.sent[1]["quote_msg_id"] == snow.sent[0]["message_id"]
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


# ---------------------------------------------------------------------------
# B3: Context Emoji & Attach Pics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b3_context_emoji_and_attach_pics(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.post_process.typing_speed = 0.0
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="b3", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    try:
        em_file = tmp_path / "ctx_em.png"
        pic_file = tmp_path / "ctx_pic.png"
        em_bytes = _make_png_bytes(40, 40, (250, 10, 10))
        pic_bytes = _make_png_bytes(80, 60, (10, 10, 250))
        em_file.write_bytes(em_bytes)
        pic_file.write_bytes(pic_bytes)

        await fm.ingest_event(
            _make_event(
                chat_type="private",
                target_id="1000000001",
                msg_id="m_ctx_media",
                text="[表情包#0] [图片#1]",
                images=[
                    InboundImage(index=0, local_path=str(em_file), is_emoji=True),
                    InboundImage(index=1, local_path=str(pic_file), is_emoji=False),
                ],
            )
        )
        wb = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        ex = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="execute_reply",
                arguments={
                    "batch_id": wb["batch_id"],
                    "session_id": "qq:private:1000000001",
                    "text": "我也发一张",
                    "context_emoji": {"msg_id": "m_ctx_media", "index": 0},
                    "attach_pics": [{"msg_id": "m_ctx_media", "index": 1}],
                    "quote": False,
                    "wait_after_send": False,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert ex["ok"] is True
        assert ex["send_receipt"]["emoji_matched"] is True
        assert len(ex["send_receipt"]["attached_pics"]) == 1
        assert any(m["is_emoji"] is True and m["has_image"] is True and len(m["image_bytes"]) > 0 for m in snow.sent)
        assert any(m["is_emoji"] is False and m["has_image"] is True and len(m["image_bytes"]) > 0 for m in snow.sent)
    finally:
        await fm.stop_all()
        await img_pipe.close()
        db.close()


# ---------------------------------------------------------------------------
# B4: Inbound Voice ASR Pre-Ingest Hook
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b4_voice_asr_pre_ingest_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.voice.enable_asr = True
    cfg.models.providers = [ModelProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key="k")]
    cfg.models.voice = ModelTaskConfig(provider="p", model="FunAudioLLM/SenseVoiceSmall")
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    llm = OpenAICompatClient(cm)
    monkeypatch.setattr(llm, "transcribe_audio", AsyncMock(return_value="明天出门记得带伞"))
    transcriber = VoiceTranscriber(config_manager=cm, llm_client=llm, onebot=snow)  # type: ignore[arg-type]
    fm.register_pre_ingest_hook(transcriber.on_before_ingest)
    try:
        audio_file = tmp_path / "sample.mp3"
        audio_file.write_bytes(b"ID3FAKEAUDIOBYTES")
        ev = _make_event(
            chat_type="private",
            target_id="1000000001",
            msg_id="v1",
            text="[语音消息]",
            pure_text="",
            audios=[InboundAudio(index=0, local_path=str(audio_file), file_id="f_v1")],
        )
        await fm.ingest_event(ev)
        assert ev.plain_text == "[语音消息: 明天出门记得带伞]"
        assert ev.pure_text == "明天出门记得带伞"
        with db.session(auto_commit=False) as session:
            rec = session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "v1")).first()
            assert rec is not None
            assert "明天出门记得带伞" in rec.plain_text
    finally:
        await fm.stop_all()
        await transcriber.close()
        await llm.close()
        db.close()


# ---------------------------------------------------------------------------
# B5: Schedule + /clear Context Boundary + recall_message
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b5_schedule_clear_context_and_recall_message(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.modules.schedule_enabled = True
    cfg.modules.clear_context_enabled = True
    cfg.modules.clear_context_admin_users = ["1000000001"]
    cfg.modules.recall_message_enabled = True
    cfg.modules.recall_allowed_groups = ["2000000001"]
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    sched = ScheduleService(config_manager=cm, db=db, focus_manager=fm)
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="b5", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        schedule_service=sched,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_server,
        schedule_service=sched,
    )
    try:
        # 1) Schedule MCP tool: add -> list -> update -> due tick -> wait_events wakeup + WebUI API
        sid_priv = "qq:private:1000000001"
        # Mixed grant without batch_id cannot touch private schedule
        denied_sched = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="schedule",
                arguments={"action": "add", "session_id": sid_priv, "text": "越权日程", "delay_seconds": 30},
                cancel_event=asyncio.Event(),
            )
        )
        assert denied_sched["ok"] is False
        assert denied_sched["error_type"] == "cross_session_denied"

        priv_grant, _ = grants.create_grant_sync(
            name="b5_priv",
            focus_group_id="default",
            allowed_chat_type="private",
            allowed_session_ids=[sid_priv],
        )
        add_res = _json_payload(
            await proto.call_tool(
                grant=priv_grant,
                name="schedule",
                arguments={"action": "add", "session_id": sid_priv, "text": "提醒喝水", "delay_seconds": 30},
                cancel_event=asyncio.Event(),
            )
        )
        assert add_res["ok"] is True
        todo_id = add_res["item"]["todo_id"]

        upd_res = _json_payload(
            await proto.call_tool(
                grant=priv_grant,
                name="schedule",
                arguments={
                    "action": "update",
                    "session_id": sid_priv,
                    "todo_id": todo_id,
                    "text": "提醒喝温水",
                    "delay_seconds": 0.05,
                },
                cancel_event=asyncio.Event(),
            )
        )
        assert upd_res["ok"] is True
        assert upd_res["item"]["text"] == "提醒喝温水"

        # Check WebUI GET /api/modules/schedules
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 18780))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:18780",
            headers={"Authorization": f"Bearer {app.state.webui_auth.token}"},
        ) as client:
            r_list = await client.get("/api/modules/schedules")
            assert r_list.status_code == 200
            assert len(r_list.json()["schedules"]) == 1

        await asyncio.sleep(0.08)
        fired = await sched.tick()
        assert fired == 1

        wb_sched = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        assert wb_sched["status"] == "events"
        sched_ev = wb_sched["sessions"][0]["events"][0]
        assert sched_ev["event_kind"] == "schedule"
        assert sched_ev["schedule_event"] is True
        assert "提醒喝温水" in sched_ev["text"]
        assert "msg_id" not in sched_ev

        # 2) /clear inbound command (admin allowed, non-admin ignored) + clear_context tool
        sid_grp = "qq:group:2000000001"
        await fm.ingest_event(_make_event(msg_id="g_old", sender_id="999999", text="旧对话内容"))
        # Non-admin sending /clear is NOT treated as command
        await fm.ingest_event(_make_event(msg_id="g_nonadmin", sender_id="999999", text="/clear"))
        recent_before = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="get_recent_messages",
                arguments={"session_id": sid_grp, "limit": 20},
                cancel_event=asyncio.Event(),
            )
        )
        assert any(m["msg_id"] == "g_old" for m in recent_before["messages"])

        # Admin sending /clear truncates short-term dialogue history!
        await fm.ingest_event(_make_event(msg_id="g_admin_clear", sender_id="1000000001", text="/clear"))
        await fm.ingest_event(_make_event(msg_id="g_new", sender_id="999999", text="清理后的新消息"))
        recent_after = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="get_recent_messages",
                arguments={"session_id": sid_grp, "limit": 20},
                cancel_event=asyncio.Event(),
            )
        )
        assert [m["msg_id"] for m in recent_after["messages"]] == ["g_new"]

        # clear_context MCP tool is NOT exposed to LLM and rejects direct MCP invocation (prompt-injection defense)
        clr_tool = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="clear_context",
                arguments={"session_id": sid_grp},
                cancel_event=asyncio.Event(),
            )
        )
        assert clr_tool["ok"] is False
        assert clr_tool["error_type"] == "permission_denied"

        # System/WebUI clear marker helper still truncates short-term window as expected
        await fm.insert_clear_context_marker(sid_grp, sender_id="webui")
        recent_empty = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="get_recent_messages",
                arguments={"session_id": sid_grp, "limit": 20},
                cancel_event=asyncio.Event(),
            )
        )
        assert recent_empty["messages"] == []

        # 3) recall_message: only recalls own message in whitelisted group
        await fm.record_self_message(
            session_id=sid_grp,
            platform="qq",
            chat_type="group",
            target_id="2000000001",
            display_name="小书屋",
            account_id="3000000001",
            platform_msg_id="bot_msg_1",
            text="说错话了",
            segments=[{"type": "text", "data": {"text": "说错话了"}}],
        )
        # Reject recalling someone else's message
        bad_recall = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="recall_message",
                arguments={"session_id": sid_grp, "msg_id": "g_new"},
                cancel_event=asyncio.Event(),
            )
        )
        assert bad_recall["ok"] is False

        # Reject group outside whitelist
        disallowed = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="recall_message",
                arguments={"session_id": "qq:group:999999", "msg_id": "bot_msg_1"},
                cancel_event=asyncio.Event(),
            )
        )
        assert disallowed["ok"] is False

        # Allow own message in whitelisted group
        good_recall = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="recall_message",
                arguments={"session_id": sid_grp, "msg_id": "bot_msg_1"},
                cancel_event=asyncio.Event(),
            )
        )
        assert good_recall["ok"] is True
        assert snow.deleted_msg_ids == ["bot_msg_1"]
    finally:
        await sched.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()


# ---------------------------------------------------------------------------
# B6: lightweight_private_chats
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_b6_lightweight_private_chats_skips_auto_injections(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.reply_timing.lightweight_private_chats = [
        FocusTargetRule(platform="qq", chat_type="private", item_id="1000000001")
    ]
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = FakeOneBot()
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, cm.data_dir / "media_cache")
    mem = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    em = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    ls = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=mem,
        emoji_manager=em,
        image_pipeline=img_pipe,
    )
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="b6", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=mem,
        emoji_manager=em,
        learning_service=ls,
    )
    proto.register_pre_injection_hook(mem.build_pre_injections)
    proto.register_pre_injection_hook(ls.build_jargon_pre_injections)
    try:
        sid = "qq:private:1000000001"
        with db.session() as session:
            session.add(ExpressionRecord(session_id=sid, situation="问好", style="早呀", count=5.0))
            session.add(JargonRecord(session_id=sid, content="中杯", meaning="一般般", is_jargon=True, count=5))

        await fm.ingest_event(_make_event(chat_type="private", target_id="1000000001", msg_id="lw1", text="今天有点中杯"))
        wb = _json_payload(
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 2, "known_prompt_version": "skip"},
                cancel_event=asyncio.Event(),
            )
        )
        sess = wb["sessions"][0]
        assert sess["lightweight_mode"] is True
        assert "expression_candidates" not in sess
        assert "jargons" not in wb["pre_injections"]
    finally:
        await fm.stop_all()
        await em.close()
        await img_pipe.close()
        await llm.close()
        db.close()
