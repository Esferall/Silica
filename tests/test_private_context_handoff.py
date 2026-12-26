"""Regression tests for Phase-1 private context handoff, profile delivery fixes, and history filtering."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

import asyncio
import json
import pytest
import sqlite3
import time

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.wait_delivery import (
    COMPACT_MAX_TEXT_BYTES,
    WaitDeliveryController,
    measure_mcp_json_bytes,
)
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.profile_ops import _compact_profile_summary_for_inject
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.postprocess.anti_slop import sanitize_historical_bot_line
from maibot_mcp.onebot.models import InboundEvent, make_session_id


class _StubOneBot:
    bot_qq = "3000000001"

    def status(self) -> Dict[str, Any]:
        return {"enabled": True, "ws_connected": True, "bot_qq": self.bot_qq, "bot_nickname": "echo"}


class _FakeMetadataStore:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        conn = sqlite3.connect(str(db_path))
        conn.execute(
            """
            CREATE TABLE paragraphs (
                hash TEXT PRIMARY KEY,
                content TEXT,
                created_at REAL,
                event_time REAL,
                event_time_end REAL,
                source TEXT,
                is_deleted INTEGER DEFAULT 0
            )
            """
        )
        conn.commit()
        conn.close()

    @contextmanager
    def transaction(self, *, immediate: bool = False):
        _ = immediate
        conn = sqlite3.connect(str(self._db_path))
        try:
            yield conn
        finally:
            conn.close()


class _FakeKernel:
    def __init__(self, db_path: Path) -> None:
        self.metadata_store = _FakeMetadataStore(db_path)


class _SpyLearningService:
    def __init__(self) -> None:
        self.cleared_jargons: List[str] = []

    def clear_delivered_jargons(self, session_id: str) -> None:
        self.cleared_jargons.append(session_id)


class _SpyMemoryProxy:
    def __init__(self, meta_db: Path, profile_summary: str) -> None:
        self._kernel = _FakeKernel(meta_db)
        self._state = "ready"
        self.profile_summary = profile_summary
        self.cleared_profiles: List[str] = []
        self._get_summaries = MemoryService.get_recent_session_summaries_sync.__get__(self, _SpyMemoryProxy)
        self._get_episodes = MemoryService.get_recent_session_episodes_sync.__get__(self, _SpyMemoryProxy)

    def get_recent_session_summaries_sync(self, *args: Any, **kwargs: Any) -> List[str]:
        return self._get_summaries(*args, **kwargs)

    def get_recent_session_episodes_sync(self, *args: Any, **kwargs: Any) -> List[str]:
        return self._get_episodes(*args, **kwargs)

    def clear_delivered_profiles(self, session_id: str) -> None:
        self.cleared_profiles.append(session_id)

    async def build_pre_injections(self, batch: FocusBatch) -> Dict[str, Any]:
        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for ev in batch.events:
            if ev.is_self or ev.sender_id in seen:
                continue
            seen.add(ev.sender_id)
            out.append(
                {
                    "session_id": ev.session_id,
                    "person_id": f"qq:{ev.sender_id}",
                    "nickname": ev.sender_name,
                    "summary": _compact_profile_summary_for_inject(self.profile_summary),
                }
            )
        return {"person_profiles": out} if out else {}


def _make_event(
    *,
    session_id: str,
    chat_type: str,
    target_id: str,
    msg_id: str,
    sender_id: str,
    sender_name: str,
    text: str,
    ts: Optional[float] = None,
) -> InboundEvent:
    now = ts if ts is not None else time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name="私聊" if chat_type == "private" else "测试群",
        account_id="3000000001",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        timestamp=now,
        received_at=now,
    )


def test_compact_profile_preserves_identity_and_newest_tail_facts() -> None:
    old_lines = [f"较早的历史记录事实条目{i}，包含一些常规背景描述" for i in range(25)]
    newest = "连续熬夜调试机器人记忆系统，很看重换窗后的真实亲近感"
    summary_no_marker = "\n".join(old_lines + [newest])
    compacted = _compact_profile_summary_for_inject(summary_no_marker, max_chars=520)
    assert len(compacted) <= 520
    assert newest in compacted
    assert old_lines[0] not in compacted

    summary_with_identity = "主称呼: 小舟同学\n" + "\n".join(old_lines + [newest])
    compacted_id = _compact_profile_summary_for_inject(summary_with_identity, max_chars=520)
    assert len(compacted_id) <= 520
    assert compacted_id.startswith("主称呼: 小舟同学\n")
    assert newest in compacted_id


def test_sanitize_historical_bot_line_strips_cliches_without_corrupting_english() -> None:
    assert sanitize_historical_bot_line("草，Beta版本现在支持Auto Save了，少往自己脸上贴金") == (
        "Beta版本现在支持Auto Save了"
    )
    assert sanitize_historical_bot_line("演都不演了是吧") == "演都不演"
    assert sanitize_historical_bot_line("不是吧") == "不是吧"
    assert len(sanitize_historical_bot_line("这是一段非常长的机器人历史发言" * 5, max_chars=45)) <= 45


def test_pagination_prioritizes_pre_injections_before_recent_dialogue() -> None:
    ctrl = WaitDeliveryController()
    payload: Dict[str, Any] = {
        "status": "events",
        "batch_id": "b_prio",
        "pre_injections": {
            "person_profiles": [
                {"person_id": "qq:1000000001", "nickname": "小舟同学", "summary": "重要的人物画像内容"}
            ],
            "memories": [{"session_id": "qq:private:1000000001", "text": "昨晚聊了记忆方案"}],
        },
        "sessions": [
            {
                "session_id": "qq:private:1000000001",
                "display_name": "私聊",
                "chat_type": "private",
                "events": [{"msg_id": "m1", "sender_name": "小舟同学", "text": "继续看方案"}],
                "recent_dialogue": [f"[小舟同学]: 第{i}条历史对话记录" + ("内容" * 40) for i in range(40)],
            }
        ],
    }
    page0 = ctrl.fit_compact_wait_payload(
        payload,
        grant_id="g1",
        clear_epochs={},
        bound_scope_type="private",
        max_bytes=COMPACT_MAX_TEXT_BYTES,
    )
    assert measure_mcp_json_bytes(page0) <= COMPACT_MAX_TEXT_BYTES
    assert page0["continuation"]["has_more"] is True
    # Page 1 MUST carry events AND pre_injections (person_profiles + memories) BEFORE spilling recent_dialogue!
    assert page0["sessions"][0]["events"][0]["msg_id"] == "m1"
    assert page0["pre_injections"]["person_profiles"][0]["person_id"] == "qq:1000000001"
    assert page0["pre_injections"]["memories"][0]["text"] == "昨晚聊了记忆方案"


@pytest.mark.asyncio
async def test_private_first_touch_handoff_periodic_profile_refresh_and_clear_reset(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.reply_timing.group_debounce_mode = "off"
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    img_pipe = ImagePipeline(cm, cache_dir=tmp_path / "media")
    meta_db = tmp_path / "metadata.db"
    mem = _SpyMemoryProxy(meta_db, "旧事实1\n旧事实2\n最新事实：很看重跨窗情感延续")
    learning_spy = _SpyLearningService()
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=_StubOneBot(),  # type: ignore[arg-type]
        image_pipeline=img_pipe,
        memory_service=mem,  # type: ignore[arg-type]
        learning_service=learning_spy,  # type: ignore[arg-type]
    )
    proto.register_pre_injection_hook(mem.build_pre_injections)

    grants = GrantManager(db)
    grant_priv, _ = grants.create_grant_sync(
        name="priv_only",
        focus_group_id="default",
        allowed_chat_type="private",
        allowed_session_ids="qq:private:1000000001",
    )
    grant_shared, _ = grants.create_grant_sync(name="shared", focus_group_id="default")
    rt = fm.get_runtime("default")
    assert rt is not None

    priv_sid = make_session_id("private", "1000000001")
    grp_sid = make_session_id("group", "2000000001")
    now = time.time()

    # Seed 5 days of stratified chat_summary rows in metadata.db
    with mem._kernel.metadata_store.transaction(immediate=True) as conn:
        for idx, (hours_ago, text) in enumerate(
            [
                (1.0, "一小时前讨论私聊交接方案"),
                (3.0, "三小时前调试表情包索引"),
                (6.0, "六小时前做魔法少女关键帧"),
                (30.0, "前一天晚上聊吉他谱与和弦"),
                (54.0, "两天前聊币安与贴封条"),
                (78.0, "三天前聊AI订阅额度"),
                (102.0, "四天前聊画图提示词规范"),
            ]
        ):
            ts_v = now - hours_ago * 3600.0
            conn.execute(
                "INSERT INTO paragraphs (hash, content, created_at, event_time_end, source, is_deleted) VALUES (?, ?, ?, ?, ?, 0)",
                (f"h{idx}", text, ts_v, ts_v, f"chat_summary:{priv_sid}"),
            )
        conn.commit()

    # Seed 65 historical messages in private chat (older bot messages include clichés that must be sanitized in handoff!)
    with db.session() as s:
        s.add(ChatSessionRecord(session_id=priv_sid, platform="qq", chat_type="private", target_id="1000000001", display_name="私聊"))
        s.add(ChatSessionRecord(session_id=grp_sid, platform="qq", chat_type="group", target_id="2000000001", display_name="测试群"))
        for i in range(65):
            ts_m = now - (65 - i) * 60.0
            if i == 30:
                ts_m = now - 5 * 3600.0  # cross-gap anchor
            is_bot = i % 2 == 1
            txt = (
                f"草，第{i}条历史回复，少往自己脸上贴金" if (is_bot and i < 20) else f"第{i}条对话内容"
            )
            s.add(
                MessageRecord(
                    session_id=priv_sid,
                    platform_msg_id=f"hist_{i}",
                    sender_id="3000000001" if is_bot else "1000000001",
                    sender_name="echo" if is_bot else "小舟同学",
                    is_self=is_bot,
                    plain_text=txt,
                    timestamp=ts_m,
                    received_at=ts_m,
                )
            )
        # Also add a recalled message that get_recent_messages MUST filter out
        s.add(
            MessageRecord(
                session_id=priv_sid,
                platform_msg_id="hist_recalled",
                sender_id="1000000001",
                sender_name="小舟同学",
                is_self=False,
                plain_text="已撤回的敏感关键词测试",
                recalled=True,
                timestamp=now - 30.0,
                received_at=now - 30.0,
            )
        )

    ev_priv = _make_event(
        session_id=priv_sid,
        chat_type="private",
        target_id="1000000001",
        msg_id="live_p1",
        sender_id="1000000001",
        sender_name="小舟同学",
        text="早上好",
        ts=now,
    )
    batch_priv = FocusBatch(
        batch_id="b_priv_1",
        group_id="default",
        events=[ev_priv],
        session_watermarks={priv_sid: 100},
        session_names={priv_sid: "私聊"},
        created_at=now,
        expires_at=now + 60.0,
    )

    try:
        # 1) Cold-start empty version idle poll MUST NOT swallow subsequent private first-touch handoff!
        idle_p, _ = await proto._render_wait_outcome(
            grant=grant_priv,
            runtime=rt,
            batch=None,
            known_prompt_version="",
            compact=True,
            scope_sid=priv_sid,
        )
        ver = idle_p["prompt_version"]

        p1, _ = await proto._render_wait_outcome(
            grant=grant_priv,
            runtime=rt,
            batch=batch_priv,
            known_prompt_version=ver,
            compact=True,
            scope_sid=priv_sid,
        )
        assert measure_mcp_json_bytes(p1) <= COMPACT_MAX_TEXT_BYTES
        assert "continuation" not in p1
        s1 = p1["sessions"][0]
        assert len(s1["recent_timeline"]) >= 5  # latest 3 + earlier calendar days
        assert "person_profiles" in p1["pre_injections"]
        assert "最新事实" in p1["pre_injections"]["person_profiles"][0]["summary"]
        # Older bot clichés sanitized in handoff zone
        joined_d1 = "\n".join(s1["recent_dialogue"])
        assert "少往自己脸上贴金" not in joined_d1
        assert "第19条历史回复" in joined_d1

        # 2) Hot turn 2: no timeline, profile deduped, dialogue thickened but compact
        p2, _ = await proto._render_wait_outcome(
            grant=grant_priv,
            runtime=rt,
            batch=batch_priv,
            known_prompt_version=ver,
            compact=True,
            scope_sid=priv_sid,
        )
        assert "recent_timeline" not in p2["sessions"][0]
        assert "person_profiles" not in (p2.get("pre_injections") or {})

        # 3) After 8 total private event batches (batches 2..8 = 7 skipped, batch 9 refreshes!), profile refreshes to heal silent /compact
        refreshed = False
        for step in range(3, 10):
            pk, _ = await proto._render_wait_outcome(
                grant=grant_priv,
                runtime=rt,
                batch=batch_priv,
                known_prompt_version=ver,
                compact=True,
                scope_sid=priv_sid,
            )
            if step == 9:
                refreshed = "person_profiles" in (pk.get("pre_injections") or {})
        assert refreshed is True

        # 4) Shared mixed channel (compact=False) gets context_scope='private_only' and STILL respects <= 9800B!
        p_shared, _ = await proto._render_wait_outcome(
            grant=grant_shared,
            runtime=rt,
            batch=batch_priv,
            known_prompt_version="skip",
            compact=False,
        )
        assert measure_mcp_json_bytes(p_shared) <= COMPACT_MAX_TEXT_BYTES
        assert p_shared["sessions"][0]["context_scope"] == "private_only"
        assert "recent_timeline" in p_shared["sessions"][0]

        # 5) Group batch on shared channel NEVER receives private handoff or private timeline
        ev_grp = _make_event(
            session_id=grp_sid,
            chat_type="group",
            target_id="2000000001",
            msg_id="live_g1",
            sender_id="11111",
            sender_name="群友A",
            text="聊啥呢",
            ts=now,
        )
        batch_grp = FocusBatch(
            batch_id="b_grp_1",
            group_id="default",
            events=[ev_grp],
            session_watermarks={grp_sid: 1},
            session_names={grp_sid: "测试群"},
            created_at=now,
            expires_at=now + 60.0,
        )
        p_grp, _ = await proto._render_wait_outcome(
            grant=grant_shared,
            runtime=rt,
            batch=batch_grp,
            known_prompt_version="skip",
            compact=True,
        )
        assert "recent_timeline" not in p_grp["sessions"][0]
        assert "context_scope" not in p_grp["sessions"][0]

        # 6) on_session_cleared clears handed_off_sids, delivered_profiles, memory profiles, AND learning jargons!
        proto.on_session_cleared(priv_sid)
        assert priv_sid in mem.cleared_profiles
        assert priv_sid in learning_spy.cleared_jargons

        # After clear, next private batch triggers fresh handoff + profile re-delivery
        p_after_clear, _ = await proto._render_wait_outcome(
            grant=grant_priv,
            runtime=rt,
            batch=batch_priv,
            known_prompt_version=ver,
            compact=True,
            scope_sid=priv_sid,
        )
        assert "recent_timeline" in p_after_clear["sessions"][0]
        assert "person_profiles" in p_after_clear["pre_injections"]

        # 7) get_recent_messages filters recalled, supports keyword and since_hours
        res_kw = json.loads(
            (
                await proto.call_tool(
                    grant=grant_priv,
                    name="get_recent_messages",
                    arguments={"session_id": priv_sid, "keyword": "第60条", "since_hours": 2.0},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert res_kw["ok"] is True
        assert [m["msg_id"] for m in res_kw["messages"]] == ["hist_60"]

        res_recalled = json.loads(
            (
                await proto.call_tool(
                    grant=grant_priv,
                    name="get_recent_messages",
                    arguments={"session_id": priv_sid, "keyword": "已撤回"},
                    cancel_event=asyncio.Event(),
                )
            )[0].text  # type: ignore[union-attr]
        )
        assert res_recalled["count"] == 0
    finally:
        db.close()


def test_person_profile_populates_recent_interactions_and_strips_fact_prefix(tmp_path: Path) -> None:
    from maibot_mcp.memory.a_memorix.core.utils.person_profile_service import PersonProfileService

    meta_db = tmp_path / "profile_meta.db"
    store = _FakeMetadataStore(meta_db)
    now = time.time()
    priv_sid = "qq:private:1000000001"
    grp_sid = "qq:group:2000000001"

    # Seed: 1 legacy private chat_summary with empty person_ids=[], 1 new group summary WITH person_ids, 1 unrelated group summary
    with store.transaction(immediate=True) as conn:
        conn.execute(
            "INSERT INTO paragraphs (hash, content, created_at, event_time_end, source, is_deleted) VALUES (?, ?, ?, ?, ?, 0)",
            ("s_priv", "深夜讨论了私聊上下文交接方案", now - 600, now - 600, f"chat_summary:{priv_sid}"),
        )
        conn.execute(
            "INSERT INTO paragraphs (hash, content, created_at, event_time_end, source, is_deleted) VALUES (?, ?, ?, ?, ?, 0)",
            ("s_grp", "群里聊到了表情包匹配修复", now - 3600, now - 3600, f"chat_summary:{grp_sid}"),
        )
        conn.execute(
            "INSERT INTO paragraphs (hash, content, created_at, event_time_end, source, is_deleted) VALUES (?, ?, ?, ?, ?, 0)",
            ("s_other", "陌生群友聊天气", now - 300, now - 300, f"chat_summary:{grp_sid}"),
        )
        conn.commit()
    # Add metadata column to _FakeMetadataStore table for this test
    with store.transaction(immediate=True) as conn:
        conn.execute("ALTER TABLE paragraphs ADD COLUMN metadata TEXT DEFAULT '{}'")
        conn.execute(
            "UPDATE paragraphs SET metadata=? WHERE hash='s_priv'",
            (json.dumps({"source_type": "chat_summary", "person_ids": []}, ensure_ascii=False),),
        )
        conn.execute(
            "UPDATE paragraphs SET metadata=? WHERE hash='s_grp'",
            (json.dumps({"source_type": "chat_summary", "person_ids": ["qq:1000000001"]}, ensure_ascii=False),),
        )
        conn.execute(
            "UPDATE paragraphs SET metadata=? WHERE hash='s_other'",
            (json.dumps({"source_type": "chat_summary", "person_ids": ["qq:99999"]}, ensure_ascii=False),),
        )
        conn.commit()

    # Add stub methods required by _filter_stale_paragraph_evidence
    store.get_paragraph_stale_relation_marks_batch = lambda hashes: {}  # type: ignore[attr-defined]
    store.get_relation_status_batch = lambda hashes: {}  # type: ignore[attr-defined]

    svc = PersonProfileService(metadata_store=store, graph_store=None, vector_store=None, retriever=None)  # type: ignore[arg-type]
    recents = svc._collect_recent_chat_summary_evidence("qq:1000000001", limit=3)
    assert [r["hash"] for r in recents] == ["s_priv", "s_grp"]

    rendered = svc._build_profile_text(
        person_id="qq:1000000001",
        primary_name="小舟同学",
        aliases=["小舟同学"],
        relation_edges=[],
        vector_evidence=[
            {
                "hash": "f1",
                "type": "paragraph",
                "score": 1.1,
                "content": "[人物事实] 小舟同学(qq:1000000001)：情绪低落时希望机器人温柔顺毛哄人",
                "source": "person_fact:qq:1000000001",
                "metadata": {"source_type": "person_fact", "person_ids": ["qq:1000000001"]},
            },
            *recents,
        ],
        memory_traits=[],
    )
    assert "## 近期互动\n- 暂无" not in rendered
    assert "深夜讨论了私聊上下文交接方案" in rendered
    assert "群里聊到了表情包匹配修复" in rendered
    assert "陌生群友聊天气" not in rendered
    assert "[人物事实]" not in rendered
    assert "1000000001)：" not in rendered
    assert "- 情绪低落时希望机器人温柔顺毛哄人" in rendered


@pytest.mark.asyncio
async def test_ingest_summary_infers_private_person_id_and_forwards_person_ids(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(config_manager=cm, db=db)
    img_pipe = ImagePipeline(cm, cache_dir=tmp_path / "media")
    captured: Dict[str, Any] = {}

    class _CapKernel:
        async def ingest_summary(self, **kwargs: Any) -> Dict[str, Any]:
            captured.update(kwargs)
            return {"success": True}

    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=None,  # type: ignore[arg-type]
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    ms._kernel = _CapKernel()  # type: ignore[assignment]
    ms._state = "ready"
    try:
        res = await ms.ingest_summary(
            text="讨论记忆优化",
            session_id="qq:private:1000000001",
            external_id="chat_learn:qq:private:1000000001:1-10",
            participants=["小舟同学"],
        )
        assert res["ok"] is True
        assert captured["person_ids"] == ["qq:1000000001"]

        captured.clear()
        res_grp = await ms.ingest_summary(
            text="群聊讨论",
            session_id="qq:group:2000000001",
            external_id="chat_learn:qq:group:2000000001:1-10",
            person_ids=["1000000001", "qq:12345"],
            participants=["小舟同学", "群友B"],
        )
        assert res_grp["ok"] is True
        assert captured["person_ids"] == ["qq:1000000001", "qq:12345"]
    finally:
        db.close()
