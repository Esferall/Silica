"""Targeted regression tests for every confirmed defect from the full re-audit."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock

from PIL import Image

import asyncio
import json
import pytest
import random
import time

from maibot_mcp.core.config import ConfigManager, ModelProviderConfig, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import BackgroundTaskRecord, EmojiRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.reply_delivery import deliver_execute_reply
from maibot_mcp.mcp_gateway.wait_delivery import (
    COMPACT_MAX_TEXT_BYTES,
    WaitDeliveryController,
    measure_mcp_json_bytes,
)
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.plugin_runtime.contracts import InstalledPluginRecord
from maibot_mcp.plugin_runtime.deployment import activate_sdk_release, install_sdk_from_local_dir, upgrade_sdk_plugin
from maibot_mcp.plugin_runtime.manager import PluginRuntimeManager
from maibot_mcp.postprocess.splitter import ProcessedSegment
from maibot_mcp.onebot.models import InboundEvent, InboundImage, make_session_id


def _png_bytes(w: int = 32, h: int = 32, color: Tuple[int, int, int] = (80, 140, 220)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_ev(
    *,
    session_id: str,
    target_id: str,
    display_name: str,
    msg_id: str,
    sender_id: str,
    sender_name: str,
    plain_text: str,
    chat_type: str = "group",
    images: Optional[List[InboundImage]] = None,
) -> InboundEvent:
    return InboundEvent(
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name=display_name,
        event_kind="message",
        account_id="10000",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=plain_text,
        images=images or [],
    )


class _FakeOneBot:
    def __init__(self) -> None:
        self.bot_qq = "10000"
        self.sent: List[Dict[str, Any]] = []

    def status(self) -> Dict[str, Any]:
        return {"enabled": False, "ws_connected": False}

    async def send_message(self, **kwargs: Any) -> Dict[str, Any]:
        self.sent.append(kwargs)
        return {"message_id": f"m_{len(self.sent)}", "segments": []}


# ---------------------------------------------------------------------------
# 1. Emoji calibrated matching, lexical intersection, eligibility & model switch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emoji_calibrated_no_match_and_lexical_intersection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.models.providers = [ModelProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key="k")]
    cfg.models.embedding = ModelTaskConfig(provider="p", model="aniso-emb", dimension=16)
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    llm = OpenAICompatClient(cm)

    # Simulate high-baseline anisotropic embedding space (shared dominant component -> ~0.64 off-diag cosine).
    vocab_axes = {
        "开心": 1,
        "愉快": 1,
        "无语": 2,
        "冷漠": 2,
        "委屈": 3,
        "难过": 3,
        "震惊": 4,
        "得意": 5,
        "害羞": 6,
        "嫌弃": 7,
        "赞同": 8,
        "调侃": 9,
        "摸鱼": 10,
        "猫": 11,
        "比心": 12,
    }

    async def _aniso_embed(_task: str, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        for t in texts:
            v = [0.0] * 16
            v[0] = 0.80  # strong shared isotropic bias (~0.64 baseline cosine between unrelated tokens!)
            if t == "高兴":
                v[1] = 0.52
                v[13] = 0.08
            elif t == "点头":
                v[14] = 0.60  # OOV
            elif t == "摸摸头":
                v[15] = 0.60  # OOV
            elif t in vocab_axes:
                v[vocab_axes[t]] = 0.60
            else:
                v[15] = 0.60
            norm = sum(x * x for x in v) ** 0.5
            out.append([x / norm for x in v])
        return out

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_aniso_embed))
    mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    try:
        samples = [
            (["开心", "愉快"], ["猫"]),
            (["无语", "冷漠", "摸鱼"], ["流汗"]),
            (["委屈", "难过"], ["含泪"]),
            (["震惊"], ["瞪眼"]),
            (["得意"], ["叉腰"]),
            (["害羞"], ["脸红"]),
            (["嫌弃"], ["白眼"]),
            (["赞同"], ["比心"]),
            (["调侃"], ["坏笑"]),
        ]
        for idx, (emos, cnts) in enumerate(samples):
            res = await mgr.upload_emoji(
                raw_bytes=_png_bytes(24, 24, (idx * 20, 80, 160)),
                description="、".join(emos),
                emotion_tags=emos,
                content_tags=cnts,
            )
            assert res["ok"] is True

        # Exact tag and close synonym match accurately
        m_happy = await mgr.match_emoji(emotion="开心", rng=random.Random(1))
        assert m_happy is not None and "开心" in m_happy["emotion_tags"]

        m_syn = await mgr.match_emoji(emotion="高兴", rng=random.Random(2))
        assert m_syn is not None and "开心" in m_syn["emotion_tags"]

        # OOV action queries on anisotropic embeddings MUST return None (never send 无语/冷漠/摸鱼 or 大笑!)
        assert await mgr.match_emoji(emotion="点头", rng=random.Random(3)) is None
        assert await mgr.match_emoji(emotion="摸摸头", rng=random.Random(4)) is None

        s_oov = await mgr.search_emoji(emotion="摸摸头", limit=3)
        assert s_oov["ok"] is True
        assert s_oov["matched"] is False
        assert s_oov["selected_hash"] == ""

        # Offline lexical intersection bug check: emotion has ZERO match + content has exact match -> MUST stay empty!
        cfg2 = cm.config
        cfg2.models.embedding = ModelTaskConfig(provider="", model="", dimension=0)
        cm.save_sync(cfg2)
        lex_res = await mgr.match_emoji(emotion="不存在的情绪XYZ", content="比心")
        assert lex_res is None
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_emoji_space_slash_split_multitoken_ranking_query_merge_and_quoted_tags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from maibot_mcp.emoji.manager import _normalize_tag_list, _split_query_tags

    # 1) Quote-aware stored tag normalization keeps inner commas inside quoted captions intact,
    #    while query splitter splits on commas, spaces, slashes, and pipes.
    assert _normalize_tag_list(['图中文字“不是，哥们”', "二次元,少女"]) == [
        '图中文字“不是，哥们”',
        "二次元",
        "少女",
    ]
    assert _split_query_tags("得意 可爱/开心|乖巧，卖萌") == ["得意", "可爱", "开心", "乖巧", "卖萌"]

    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.models.providers = [ModelProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key="k")]
    cfg.models.embedding = ModelTaskConfig(provider="p", model="aniso-emb", dimension=16)
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    llm = OpenAICompatClient(cm)

    vocab_axes = {
        "开心": 1,
        "可爱": 2,
        "得意": 3,
        "乖巧": 4,
        "挑衅": 5,
        "嚣张": 6,
        "无语": 7,
        "委屈": 8,
        "二次元少女": 9,
        "甜笑": 10,
        "爱心": 11,
        "绿猪": 12,
    }

    async def _aniso_embed(_task: str, texts: List[str]) -> List[List[float]]:
        out: List[List[float]] = []
        for t in texts:
            v = [0.0] * 16
            v[0] = 0.80  # anisotropic baseline (~0.64 between unrelated tags)
            if t in vocab_axes:
                v[vocab_axes[t]] = 0.60
            else:
                # Unsplit compound strings like "得意 可爱 开心" collapse into weak noise
                v[15] = 0.60
            norm = sum(x * x for x in v) ** 0.5
            out.append([x / norm for x in v])
        return out

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_aniso_embed))
    mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    try:
        # Partial 1/3 meme pig vs full 3/3 cute girl + extra distractors to reach _AFFINE_MIN_VOCAB >= 8
        u_pig = await mgr.upload_emoji(
            raw_bytes=_png_bytes(16, 16, (10, 180, 10)),
            description="挑衅绿猪",
            emotion_tags=["得意", "挑衅", "嚣张"],
            content_tags=["绿猪", '图中文字“不是，哥们”'],
        )
        u_girl = await mgr.upload_emoji(
            raw_bytes=_png_bytes(16, 16, (250, 180, 210)),
            description="得意可爱开心少女",
            emotion_tags=["得意", "可爱", "开心", "乖巧"],
            content_tags=["二次元少女", "甜笑", "爱心"],
        )
        for idx, (e_tags, c_tags) in enumerate(
            [
                (["无语"], ["流汗"]),
                (["委屈"], ["含泪"]),
                (["震惊"], ["瞪眼"]),
                (["害羞"], ["脸红"]),
                (["嫌弃"], ["白眼"]),
            ]
        ):
            await mgr.upload_emoji(
                raw_bytes=_png_bytes(16, 16, (50 + idx * 30, 50, 100)),
                description=f"干扰{idx}",
                emotion_tags=e_tags,
                content_tags=c_tags,
            )
        h_pig = u_pig["emoji"]["emoji_hash"]
        h_girl = u_girl["emoji"]["emoji_hash"]

        # 2) Space-separated single-axis query MUST match (no content required!) AND 3/3 match MUST strictly outrank 1/3 pig!
        res_space = await mgr.search_emoji(emotion="得意 可爱 开心", limit=5, rng=random.Random(7))
        assert res_space["matched"] is True
        assert res_space["mode"] == "dual_axis_cosine"
        scores_by_h = {hit["emoji_hash"]: hit["score"] for hit in res_space["hits"]}
        assert scores_by_h[h_girl] == 1.0
        assert scores_by_h[h_girl] - scores_by_h[h_pig] > 0.25
        assert res_space["selected_hash"] == h_girl

        # 3) Dual-axis space/slash query matches cleanly without collapsing below 0.56
        res_dual = await mgr.search_emoji(
            emotion="开心 可爱/乖巧",
            content="二次元少女 甜笑 爱心",
            limit=5,
            rng=random.Random(11),
        )
        assert res_dual["matched"] is True
        assert res_dual["selected_hash"] == h_girl
        assert res_dual["hits"][0]["score"] == 1.0

        # 4) Passing BOTH emotion and query merges query tokens instead of silently discarding query!
        res_merge = await mgr.search_emoji(emotion="不存在的词", query="得意 可爱 开心", limit=5, rng=random.Random(13))
        assert res_merge["matched"] is True
        assert res_merge["selected_hash"] == h_girl

        # 5) Offline Levenshtein fallback also splits space/slash queries and ranks 3/3 above 1/3
        cfg2 = cm.config
        cfg2.models.embedding = ModelTaskConfig(provider="", model="", dimension=0)
        cm.save_sync(cfg2)
        res_lex = await mgr.search_emoji(emotion="得意 可爱/开心", limit=5, rng=random.Random(17))
        assert res_lex["matched"] is True
        assert res_lex["mode"] == "levenshtein"
        lex_scores = {hit["emoji_hash"]: hit["score"] for hit in res_lex["hits"]}
        assert lex_scores[h_girl] > lex_scores[h_pig]
        assert res_lex["selected_hash"] == h_girl
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_emoji_eligibility_eviction_tag_clear_and_model_switch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.learning.emoji_max_count = 20
    cfg.learning.emoji_do_replace = False
    cfg.models.providers = [ModelProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key="k")]
    cfg.models.embedding = ModelTaskConfig(provider="p", model="model-v1", dimension=4)
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    llm = OpenAICompatClient(cm)
    call_dims = [4]

    async def _dyn_embed(_task: str, texts: List[str]) -> List[List[float]]:
        d = call_dims[0]
        out: List[List[float]] = []
        for t in texts:
            v = [0.0] * d
            if "开心" in t:
                v[0] = 1.0
            elif "比心" in t:
                v[1] = 1.0
            elif "无语" in t:
                v[2] = 1.0
            else:
                v[min(3, d - 1)] = 1.0
            out.append(v)
        return out

    monkeypatch.setattr(llm, "create_embeddings", AsyncMock(side_effect=_dyn_embed))
    mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    try:
        u1 = await mgr.upload_emoji(raw_bytes=_png_bytes(16, 16, (10, 10, 10)), emotion_tags=["开心"], content_tags=["比心"])
        u2 = await mgr.upload_emoji(raw_bytes=_png_bytes(16, 16, (20, 20, 20)), emotion_tags=["无语"], content_tags=["流汗"])
        assert u1["ok"] and u2["ok"]
        h1 = u1["emoji"]["emoji_hash"]

        # 1) Read-only load_emoji_bytes_sync does NOT mutate usage_count; record_emoji_sent_sync does!
        loaded = mgr.load_emoji_bytes_sync(h1, require_registered=True)
        assert loaded is not None and loaded[0].usage_count == 0
        assert len(mgr.recent_emoji_hashes) == 0
        mgr.record_emoji_sent_sync(h1)
        loaded2 = mgr.load_emoji_bytes_sync(h1, require_registered=True)
        assert loaded2 is not None and loaded2[0].usage_count == 1
        assert list(mgr.recent_emoji_hashes) == [h1]

        # 2) Clearing content_tags removes emoji from content search immediately
        assert await mgr.match_emoji(content="比心") is not None
        upd_clear = await mgr.update_emoji(h1, content_tags=[])
        assert upd_clear["ok"] is True
        assert await mgr.match_emoji(content="比心") is None

        # 3) Switching embedding model & dimension rebuilds cleanly instead of falling back to lexical mode
        call_dims[0] = 6
        cfg_new = cm.config
        cfg_new.models.embedding = ModelTaskConfig(provider="p", model="model-v2", dimension=6)
        cm.save_sync(cfg_new)
        m_after = await mgr.match_emoji(emotion="开心")
        assert m_after is not None and m_after["mode"] == "dual_axis_cosine" and m_after["emoji_hash"] == h1

        # 4) Banned/unregistered emoji is rejected by require_registered=True; adopting past emoji_max_count=20 fails
        with db.session() as session:
            for i in range(18):
                raw_d = _png_bytes(16, 16, (40 + i * 5, 40, 40))
                hd = sha256(raw_d).hexdigest()
                fd = mgr.emoji_dir / f"{hd}.png"
                fd.write_bytes(raw_d)
                session.add(
                    EmojiRecord(
                        emoji_hash=hd,
                        file_path=str(fd),
                        description=f"填充{i}",
                        emotion_tags_json='["无语"]',
                        content_tags_json="[]",
                        is_registered=True,
                        is_banned=False,
                    )
                )
        raw3 = _png_bytes(16, 16, (30, 30, 30))
        h3 = sha256(raw3).hexdigest()
        f3 = mgr.emoji_dir / f"{h3}.png"
        f3.write_bytes(raw3)
        with db.session() as session:
            session.add(
                EmojiRecord(
                    emoji_hash=h3,
                    file_path=str(f3),
                    description="待审",
                    emotion_tags_json='["开心"]',
                    content_tags_json="[]",
                    is_registered=False,
                    is_banned=False,
                )
            )
        assert mgr.load_emoji_bytes_sync(h3, require_registered=True) is None
        # With 20 registered and do_replace=False, adopting 21st via update_emoji MUST fail
        adopt_fail = await mgr.update_emoji(h3, status="adopted")
        assert adopt_fail["ok"] is False and "上限" in adopt_fail["error"]
    finally:
        await mgr.close()


# ---------------------------------------------------------------------------
# 2. Image caption idempotency, provenance, supervision & bg task transitions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_image_caption_idempotency_and_bg_transitions(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    img_pipe = ImagePipeline(cm, cache_dir=cm.data_dir / "media_cache")
    llm = OpenAICompatClient(cm)
    ms = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)

    class _FakeMetaStore:
        def __init__(self) -> None:
            self.refs: Dict[str, Dict[str, Any]] = {}
            self.paras: Dict[str, Dict[str, Any]] = {}

        def get_external_memory_ref(self, ext_id: str) -> Optional[Dict[str, Any]]:
            return self.refs.get(ext_id)

        def get_paragraph(self, phash: str) -> Optional[Dict[str, Any]]:
            return self.paras.get(phash)

    class _FakeKernel:
        def __init__(self) -> None:
            self.metadata_store = _FakeMetaStore()
            self.image_memory_runtime = None
            self.ingest_calls: List[Dict[str, Any]] = []

        async def ingest_text(self, **kwargs: Any) -> Dict[str, Any]:
            ext_id = kwargs["external_id"]
            text = kwargs["text"]
            if ext_id in self.metadata_store.refs:
                ph = self.metadata_store.refs[ext_id]["paragraph_hash"]
                if self.metadata_store.paras[ph]["content"] != text:
                    raise ValueError(f"external_id={ext_id} 与已保存的段落正文不一致或段落已删除")
            ph = sha256(f"{ext_id}:{text}".encode("utf-8")).hexdigest()[:16]
            self.metadata_store.refs[ext_id] = {
                "external_id": ext_id,
                "source_type": kwargs["source_type"],
                "paragraph_hash": ph,
                "metadata": {"chat_id": kwargs["chat_id"]},
            }
            self.metadata_store.paras[ph] = {"hash": ph, "content": text, "is_deleted": 0}
            self.ingest_calls.append(kwargs)
            return {"stored_ids": [ph]}

    fake_kernel = _FakeKernel()
    ms._kernel = fake_kernel  # type: ignore[assignment]
    ms._state = "ready"

    sha_a = "a" * 64
    sid = "qq:group:2000000001"
    # Pre-seed legacy external_id format from production DB!
    legacy_id = f"img_{sha_a[:16]}_9001"
    fake_kernel.metadata_store.refs[legacy_id] = {
        "external_id": legacy_id,
        "source_type": "image_caption",
        "paragraph_hash": "p_legacy",
        "metadata": {"chat_id": sid},
    }
    fake_kernel.metadata_store.paras["p_legacy"] = {
        "hash": "p_legacy",
        "content": "[图片记忆] 小明 发送了一张图片：原始已存描述",
        "is_deleted": 0,
    }

    # Second writer with DIFFERENT wording MUST resolve canonically without ValueError!
    r_dup = await ms.commit_image_caption(
        image_sha256=sha_a,
        description="另一个版本的描述",
        session_id=sid,
        sender_name="小明",
        platform_msg_id="9001",
        external_ref=f"chat:{sid}:9001:0",
    )
    assert r_dup["ok"] is True
    assert r_dup["already_committed"] is True
    assert r_dup["canonical_description"] == "原始已存描述"
    assert ms.get_cached_image_caption(sha_a, session_id=sid) == "原始已存描述"

    # Filtered session MUST NOT cache caption and bg worker MUST report skipped_filtered
    cfg = cm.config
    cfg.memory.chat_filter.enabled = True
    cfg.memory.chat_filter.mode = "blacklist"
    cfg.memory.chat_filter.chats = [sid]
    cm.save_sync(cfg)
    sha_b = "b" * 64
    r_flt = await ms.commit_image_caption(
        image_sha256=sha_b,
        description="被过滤会话的图片",
        session_id=sid,
        platform_msg_id="9002",
    )
    assert r_flt["ok"] is False and r_flt["filtered"] is True
    assert ms.get_cached_image_caption(sha_b, session_id=sid) == ""

    # Transient memory unavailability in bg submit_results MUST mark task FAILED (not COMPLETED!)
    emoji_mgr = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    ls = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=ms,
        emoji_manager=emoji_mgr,
        image_pipeline=img_pipe,
    )
    cfg.memory.chat_filter.enabled = False
    cm.save_sync(cfg)
    ms._state = "stopped"
    ls._enqueue_task_sync(
        task_type="image_caption",
        session_id=sid,
        dedup_key=f"img_cap:{sha_b}:9003",
        payload={"image_sha256": sha_b, "session_id": sid, "platform_msg_id": "9003"},
    )
    claimed, _imgs = await ls.claim_tasks(grant_id="g1", limit=5)
    tid = claimed["tasks"][0]["task_id"]
    ltok = claimed["tasks"][0]["lease_token"]
    sub = await ls.submit_results(
        grant_id="g1",
        results=[{"task_id": tid, "lease_token": ltok, "description": "一张测试图"}],
    )
    assert sub["receipts"][0]["ok"] is False
    with db.session(auto_commit=False) as session:
        rec = session.get(BackgroundTaskRecord, 1)
        assert rec is not None and rec.status == "FAILED"
    await emoji_mgr.close()


@pytest.mark.asyncio
async def test_inline_image_caption_exact_occurrence_provenance(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    snow = _FakeOneBot()
    img_pipe = ImagePipeline(cm, cache_dir=cm.data_dir / "media_cache")
    llm = OpenAICompatClient(cm)
    ms = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    em = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    ls = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=ms,
        emoji_manager=em,
        image_pipeline=img_pipe,
    )
    captured: List[Dict[str, str]] = []

    async def _fake_submit_inline(*, occurrences: Optional[List[Dict[str, str]]] = None, **_kw: Any) -> int:
        captured.extend(occurrences or [])
        return len(occurrences or [])

    ls.submit_inline_image_captions = _fake_submit_inline  # type: ignore[method-assign]
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="t", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=ms,
        emoji_manager=em,
        learning_service=ls,
    )
    same_sha = "c" * 64
    sid1 = make_session_id("group", "111")
    sid2 = make_session_id("group", "222")
    ev1 = _make_ev(
        session_id=sid1,
        target_id="111",
        display_name="群1",
        msg_id="m1",
        sender_id="u1",
        sender_name="甲",
        plain_text="[图片]",
        images=[InboundImage(index=0, sha256=same_sha, is_emoji=False)],
    )
    ev2 = _make_ev(
        session_id=sid2,
        target_id="222",
        display_name="群2",
        msg_id="m2",
        sender_id="u2",
        sender_name="乙",
        plain_text="[图片]",
        images=[InboundImage(index=0, sha256=same_sha, is_emoji=False)],
    )

    from maibot_mcp.focus.group_manager import FocusBatch

    batch = FocusBatch(
        batch_id="b1",
        group_id="default",
        events=[ev1, ev2],
        session_watermarks={sid1: 1, sid2: 2},
        session_names={sid1: "群1", sid2: "群2"},
        created_at=time.time(),
        expires_at=time.time() + 60.0,
    )
    rt = fm.get_runtime("default")
    assert rt is not None
    # Index "0" MUST attribute to ev1 (sid1/m1/甲), NOT get overwritten by ev2 (sid2/m2/乙);
    # ambiguous bare hash spanning two chats MUST be skipped instead of misattributed!
    queued = proto._queue_batch_image_captions(
        grant=grant,
        runtime=rt,
        batch=batch,
        raw_captions={"0": "群1的猫", same_sha: "歧义哈希描述"},
    )
    assert queued == 1
    await asyncio.gather(*list(proto._bg_tasks), return_exceptions=True)
    assert len(captured) == 1
    assert captured[0]["session_id"] == sid1
    assert captured[0]["platform_msg_id"] == "m1"
    assert captured[0]["sender_name"] == "甲"
    await em.close()


# ---------------------------------------------------------------------------
# 3. Parallel reply delivery settles both sends and preserves confirmed receipts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_parallel_reply_partial_failure_and_history_error_resilience(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    rt = fm.get_runtime("default")
    assert rt is not None
    sid = make_session_id("private", "1000000001")

    class _RaceSnow:
        bot_qq = "10000"

        async def send_message(self, **kwargs: Any) -> Dict[str, Any]:
            if kwargs.get("is_emoji"):
                raise RuntimeError("sticker upload failed")
            await asyncio.sleep(0.05)
            return {"message_id": "msg_text_ok", "segments": []}

    # Also test that a local record_self_message DB error does NOT erase confirmed transport receipt!
    async def _broken_record(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("sqlite busy")

    fm.record_self_message = _broken_record  # type: ignore[method-assign]
    emoji_acks: List[str] = []

    async def _on_emo(h: str) -> None:
        emoji_acks.append(h)

    outcome = await deliver_execute_reply(
        cfg=cm.config,
        onebot=_RaceSnow(),  # type: ignore[arg-type]
        focus_manager=fm,
        plugin_runtime=None,
        runtime=rt,
        grant_id="g1",
        grant_allow_send=True,
        plan_id="p1",
        batch_id="b1",
        idempotency_key="k1",
        target_session_id=sid,
        platform="qq",
        chat_type="private",
        target_id="1000000001",
        display_name="私聊",
        expected_exec_epoch=rt.clear_epoch(sid),
        expected_watermark=1,
        max_consecutive_stale=0,
        stale_bypassed=False,
        deadline=time.monotonic() + 10.0,
        cancel_event=asyncio.Event(),
        quote_msg_id="",
        effective_mentions=None,
        segments=[ProcessedSegment(text="你好")],
        emoji_payload=("ehash1", "开心", _png_bytes()),
        emoji_position="parallel",
        emoji_requested=True,
        emoji_matched=True,
        on_emoji_sent=_on_emo,
        attached_pic_payloads=[],
        attachments=(),
        side_effects={},
    )
    assert outcome.any_delivered is True
    assert len(outcome.sent_messages) == 1
    assert outcome.sent_messages[0]["message_id"] == "msg_text_ok"
    assert outcome.emoji_sent is None
    assert emoji_acks == []  # sticker failed -> usage MUST NOT be incremented!
    assert outcome.receipt["partial_sent"] is True
    assert outcome.op_status == "UNKNOWN"


# ---------------------------------------------------------------------------
# 4 & 5. Idle prompt version vs per-session rules & lossless compact pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idle_prompt_version_does_not_suppress_session_custom_prompt(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    sid = make_session_id("group", "2000000001")
    cfg = cm.config
    cfg.personality.chat_prompts = {sid: "本群专属规则：称呼群主为老板"}
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    snow = _FakeOneBot()
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="agent", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=ImagePipeline(cm, cache_dir=cm.data_dir / "media_cache"),
    )
    rt = fm.get_runtime("default")
    assert rt is not None

    # 1) Cold-start unscoped idle poll: omits per-session chat_prompts, returns prompt_version
    idle_payload, _ = await proto._render_wait_outcome(
        grant=grant,
        runtime=rt,
        batch=None,
        known_prompt_version="",
        compact=True,
    )
    assert idle_payload["status"] == "idle"
    assert "chat_prompts" not in idle_payload.get("chat_prompt", {})
    ver = idle_payload["prompt_version"]

    # 2) Next events poll echoes known_prompt_version=ver -> MUST still deliver chat_prompts[sid]!
    from maibot_mcp.focus.group_manager import FocusBatch

    ev = _make_ev(
        session_id=sid,
        target_id="2000000001",
        display_name="小书屋",
        msg_id="m10",
        sender_id="u1",
        sender_name="阿明",
        plain_text="你好呀",
    )
    batch = FocusBatch(
        batch_id="b_ev1",
        group_id="default",
        events=[ev],
        session_watermarks={sid: 1},
        session_names={sid: "小书屋"},
        created_at=time.time(),
        expires_at=time.time() + 60.0,
    )
    ev_payload, _ = await proto._render_wait_outcome(
        grant=grant,
        runtime=rt,
        batch=batch,
        known_prompt_version=ver,
        compact=True,
    )
    assert ev_payload["chat_prompt"]["updated_fields_only"] is True
    assert ev_payload["chat_prompt"]["chat_prompts"][sid] == "本群专属规则：称呼群主为老板"

    # 3) Subsequent poll for the same session does NOT resend the already-delivered override
    ev_payload2, _ = await proto._render_wait_outcome(
        grant=grant,
        runtime=rt,
        batch=batch,
        known_prompt_version=ver,
        compact=True,
    )
    assert "chat_prompt" not in ev_payload2


def test_compact_pagination_preserves_full_header_and_oversized_pre_injections() -> None:
    ctrl = WaitDeliveryController()
    sid = "qq:private:1000000001"
    long_ev_text = "事件正文内容" * 1600
    long_scene = "模拟场景设定细节" * 1400
    payload: Dict[str, Any] = {
        "status": "events",
        "batch_id": "b_big",
        "sessions": [
            {
                "session_id": sid,
                "display_name": "私聊",
                "chat_type": "private",
                "turn_posture": {"only_for_batch": "b_big", "move": "direct", "soft_bubble_cap": 2, "hint": "保持精简"},
                "events": [{"msg_id": "m1", "sender_name": "对方", "text": long_ev_text}],
            }
        ],
        "pre_injections": {
            "scenario": {
                "scene_title": "咖啡馆夜谈",
                "scene_prompt": long_scene,
            }
        },
    }
    first = ctrl.fit_compact_wait_payload(
        payload,
        grant_id="g1",
        clear_epochs={sid: 0},
        bound_scope_type="private",
        max_bytes=COMPACT_MAX_TEXT_BYTES,
    )
    stored = ctrl._continuation_pages[("g1", "b_big")][5]
    assert len(stored) >= 3
    # Every page MUST strictly stay <= COMPACT_MAX_TEXT_BYTES
    for page in stored:
        assert measure_mcp_json_bytes(page) <= COMPACT_MAX_TEXT_BYTES
    # Full header (turn_posture) MUST NOT be dropped!
    assert any(
        s.get("turn_posture", {}).get("move") == "direct"
        for page in stored
        for s in (page.get("sessions") or [])
    )
    # Oversized pre_injections.scenario MUST NOT be dropped — reassembled scene_prompt matches verbatim!
    reassembled_scene = "".join(
        str(page.get("pre_injections", {}).get("scenario", {}).get("scene_prompt") or "")
        for page in stored
    )
    assert reassembled_scene == long_scene
    assert first["continuation"]["total_pages"] == len(stored)


# ---------------------------------------------------------------------------
# 8. Plugin runtime cancellation-safe cutover & upgrade-vs-uninstall guard
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_plugin_cutover_cancel_safe_and_upgrade_respects_uninstall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    snow = _FakeOneBot()
    mgr = PluginRuntimeManager(config_manager=cm, onebot=snow, focus_manager=fm)  # type: ignore[arg-type]

    class _DummyWorker:
        def __init__(self, ver: str) -> None:
            self.ver = ver
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    w1 = _DummyWorker("1.0.0")
    w2 = _DummyWorker("2.0.0")
    rec1 = InstalledPluginRecord(plugin_id="demo.plug", kind="sdk_v2", name="Demo", version="1.0.0", enabled=True, installed_at=100.0)
    rec2 = InstalledPluginRecord(plugin_id="demo.plug", kind="sdk_v2", name="Demo", version="2.0.0", enabled=True, installed_at=100.0)
    mgr._records["demo.plug"] = rec1
    mgr._sdk_workers["demo.plug"] = w1  # type: ignore[assignment]

    from maibot_mcp.plugin_runtime.sdk_worker_client import WorkerHandshake

    async def _fake_spawn(_m: Any, _r: Any) -> Tuple[Any, WorkerHandshake]:
        return w2, WorkerHandshake(plugin_id="demo.plug", version="2.0.0", commands=[], tools=[], config_data={})

    monkeypatch.setattr("maibot_mcp.plugin_runtime.deployment.spawn_verified_sdk_worker", _fake_spawn)

    save_started = asyncio.Event()
    orig_save = mgr._save_registry_sync

    def _slow_save() -> None:
        save_started.set()
        time.sleep(0.05)
        orig_save()

    monkeypatch.setattr(mgr, "_save_registry_sync", _slow_save)

    async def _run_activate() -> None:
        async with mgr._lock:
            await activate_sdk_release(mgr, rec2, is_new_release=False, action_label="upgrade")

    task = asyncio.create_task(_run_activate())
    await save_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Registry on disk AND active in-memory worker MUST both reflect v2.0.0 (zero split-brain!)
    disk = json.loads(mgr._registry_path.read_text("utf-8"))
    assert disk["plugins"][0]["version"] == "2.0.0"
    assert mgr._records["demo.plug"].version == "2.0.0"
    assert mgr._sdk_workers["demo.plug"] is w2
    assert w1.stopped is True

    # Upgrade-vs-uninstall race: if uninstalled before lock acquisition, install_sdk_from_local_dir aborts with KeyError
    src_dir = tmp_path / "pkg"
    src_dir.mkdir()
    (src_dir / "_manifest.json").write_text(json.dumps({"id": "demo.plug", "name": "Demo", "version": "3.0.0"}), encoding="utf-8")
    mgr._records.pop("demo.plug", None)
    with pytest.raises(KeyError, match="已被卸载"):
        await install_sdk_from_local_dir(
            mgr,
            src_dir,
            expected_plugin_id="demo.plug",
            require_existing_installed_at=100.0,
            action="upgrade",
        )
    assert "demo.plug" not in mgr._records
    _ = upgrade_sdk_plugin


# ---------------------------------------------------------------------------
# 9. VLM wait predicate & execute_reply compact envelope budget
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_vlm_caption_wait_and_execute_reply_envelope_budget(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.memory.llm_executor = "hybrid"
    cfg.visual.wait_image_recognize_max_time = 2.0
    cfg.models.providers = [ModelProviderConfig(name="p", base_url="http://127.0.0.1:1/v1", api_key="k")]
    cfg.models.vlm = ModelTaskConfig(provider="p", model="vlm-1")
    cm.save_sync(cfg)

    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    snow = _FakeOneBot()
    img_pipe = ImagePipeline(cm, cache_dir=cm.data_dir / "media_cache")
    llm = OpenAICompatClient(cm)
    ms = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)
    wait_calls: List[Tuple[str, str]] = []

    async def _fake_wait_cap(sha: str, timeout: float, *, session_id: str = "") -> str:
        _ = timeout
        wait_calls.append((session_id, sha))
        return "一只橘猫趴在窗台"

    ms.wait_for_image_caption = _fake_wait_cap  # type: ignore[method-assign]
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="agent", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=ms,
        llm_client=llm,
    )
    rt = fm.get_runtime("default")
    assert rt is not None

    sid = make_session_id("private", "1000000001")
    p_file = tmp_path / "cat.png"
    p_file.write_bytes(_png_bytes(32, 32))
    sha = sha256(p_file.read_bytes()).hexdigest()
    from maibot_mcp.focus.group_manager import FocusBatch

    ev_img = _make_ev(
        session_id=sid,
        target_id="1000000001",
        display_name="私聊",
        msg_id="m_img",
        sender_id="1000000001",
        sender_name="小舟同学",
        plain_text="[图片]",
        chat_type="private",
        images=[InboundImage(index=0, local_path=str(p_file), sha256=sha, is_emoji=False)],
    )
    batch = FocusBatch(
        batch_id="b_vlm",
        group_id="default",
        events=[ev_img],
        session_watermarks={sid: 1},
        session_names={sid: "私聊"},
        created_at=time.time(),
        expires_at=time.time() + 60.0,
    )
    res_payload, _ = await proto._render_wait_outcome(
        grant=grant,
        runtime=rt,
        batch=batch,
        known_prompt_version="skip",
        compact=True,
    )
    # Previously unreachable because protocol checked learning.llm_executor == "local_api"!
    assert wait_calls == [(sid, sha)]
    assert res_payload["sessions"][0]["events"][0]["image_refs"][0]["caption"] == "一只橘猫趴在窗台"

    # Also verify execute_reply(..., wait_after_send=True, compact_wait_result=True) stays <= COMPACT_MAX_TEXT_BYTES
    await fm.ingest_event(
        _make_ev(
            session_id=sid,
            target_id="1000000001",
            display_name="私聊",
            msg_id="m_q1",
            sender_id="1000000001",
            sender_name="小舟同学",
            plain_text="第一条消息",
            chat_type="private",
        )
    )
    w_init = json.loads(
        (
            await proto.call_tool(
                grant=grant,
                name="wait_events",
                arguments={"timeout_seconds": 1, "known_prompt_version": "skip", "compact": True},
                cancel_event=asyncio.Event(),
            )
        )[0].text  # type: ignore[union-attr]
    )
    # Queue a very large next message so wait_result must paginate to fit inside the outer send_receipt envelope!
    await fm.ingest_event(
        _make_ev(
            session_id=sid,
            target_id="1000000001",
            display_name="私聊",
            msg_id="m_big2",
            sender_id="1000000001",
            sender_name="小舟同学",
            plain_text="这是一段非常长的测试文本" * 450,
            chat_type="private",
        )
    )
    exec_contents = await proto.call_tool(
        grant=grant,
        name="execute_reply",
        arguments={
            "batch_id": w_init["batch_id"],
            "session_id": sid,
            "bubbles": ["收到", "马上看", "稍等一下"],
            "quote": False,
            "wait_after_send": True,
            "wait_timeout_seconds": 1,
            "compact_wait_result": True,
            "known_prompt_version": "skip",
        },
        cancel_event=asyncio.Event(),
    )
    outer_text = exec_contents[0].text  # type: ignore[union-attr]
    outer_bytes = len(outer_text.encode("utf-8"))
    outer_obj = json.loads(outer_text)
    assert outer_obj["ok"] is True
    assert outer_obj["wait_result"]["status"] == "events"
    assert outer_bytes <= COMPACT_MAX_TEXT_BYTES
