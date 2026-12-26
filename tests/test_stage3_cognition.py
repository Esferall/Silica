"""Stage 3 verification tests: domain isolation, canonical person card, rotation handoff, hygiene, and passive floor."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

from sqlmodel import select

import asyncio
import json
import sqlite3
import time

import pytest

from maibot_mcp.core.config import ConfigManager, MemoryConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import ExpressionRecord, JargonRecord, MessageRecord
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import (
    FocusBatch,
    FocusManager,
    compact_base64_segments_sync,
    sanitize_segments_for_storage,
)
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.wait_delivery import apply_context_budget
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.a_memorix.core.runtime.services.background_task_service import MemoryBackgroundTaskService
from maibot_mcp.memory.a_memorix.core.utils.profile_policy import should_auto_enqueue_episode
from maibot_mcp.memory.injection import MemoryInjectionMixin, _is_phatic_only_query
from maibot_mcp.memory.profile_ops import format_canonical_person_card
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.models import InboundEvent, make_session_id


def _make_event(
    *,
    session_id: str = "qq:private:1000000001",
    chat_type: str = "private",
    target_id: str = "1000000001",
    sender_id: str = "1000000001",
    sender_name: str = "小舟同学",
    msg_id: str = "m1",
    text: str = "测试消息",
    is_self: bool = False,
    domain: str = "real_chat",
) -> InboundEvent:
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform="qq",
        chat_type=chat_type,
        target_id=target_id,
        display_name=sender_name,
        account_id="999999",
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=is_self,
        is_at_bot=False,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        timestamp=now,
        received_at=now,
        domain=domain,
    )




@pytest.mark.asyncio
async def test_chat_learn_domain_isolation_blocks_rp_pollution(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update({"learning": {"chat_learn_message_threshold": 3, "enabled": True}})
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "media_cache")
    emoji = EmojiManager(config_manager=cm, db=db, llm_client=llm)

    summary_calls: List[Dict[str, Any]] = []
    fact_calls: List[Dict[str, Any]] = []

    class _FakeMemory:
        async def ingest_summary(self, **kwargs: Any) -> Dict[str, Any]:
            summary_calls.append(kwargs)
            return {"ok": True}

        async def save_person_fact(self, **kwargs: Any) -> Dict[str, Any]:
            fact_calls.append(kwargs)
            return {"ok": True}

    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=_FakeMemory(),  # type: ignore[arg-type]
        emoji_manager=emoji,
        image_pipeline=img_pipe,
    )

    try:
        # 1) Pure audio RP window -> blocks person_facts, expressions, jargons; summary tagged domain='example_rp'
        sid_audio = make_session_id("private", "10001")
        fm.register_session_domain_resolver(lambda _s: "example_rp")
        for i in range(3):
            await fm.ingest_event(
                _make_event(session_id=sid_audio, target_id="10001", sender_id="10001", msg_id=f"a{i}", text=f"晚安贴耳第{i}句")
            )

        # 2) Pure roleplay window -> allows summary (domain='example_game'), blocks person_facts
        sid_tav = make_session_id("private", "10002")
        fm.register_session_domain_resolver(lambda _s: "example_game")
        for i in range(3):
            await fm.ingest_event(
                _make_event(session_id=sid_tav, target_id="10002", sender_id="10002", msg_id=f"t{i}", text=f"一起玩桌游第{i}楼")
            )

        # 3) Mixed real_chat + example_rp window -> allows real_chat source_line, blocks example_rp source_line
        sid_mix = make_session_id("private", "10003")
        fm.register_session_domain_resolver(lambda _s: "real_chat")
        await fm.ingest_event(
            _make_event(session_id=sid_mix, target_id="10003", sender_id="10003", msg_id="x1", text="现实里刚写完代码")
        )
        await fm.ingest_event(
            _make_event(session_id=sid_mix, target_id="10003", sender_id="10003", msg_id="x2", text="现实里去吃拉面")
        )
        fm.register_session_domain_resolver(lambda _s: "example_rp")
        await fm.ingest_event(
            _make_event(session_id=sid_mix, target_id="10003", sender_id="10003", msg_id="x3", text="贴耳气声哄睡")
        )

        enq = await learning.scan_and_enqueue_chat_windows()
        assert enq == 3

        claimed_payload, _ = await learning.claim_tasks(grant_id="g1", limit=10)
        tasks_by_sid = {t["session_id"]: t for t in claimed_payload["tasks"]}

        assert tasks_by_sid[sid_audio]["payload"]["domain"] == "example_rp"
        assert tasks_by_sid[sid_audio]["payload"]["allow_expressions"] is False
        assert tasks_by_sid[sid_audio]["payload"]["allow_jargons"] is False
        assert tasks_by_sid[sid_audio]["payload"]["person_fact_writeback_enabled"] is False

        assert tasks_by_sid[sid_tav]["payload"]["domain"] == "example_game"
        assert tasks_by_sid[sid_tav]["payload"]["allow_expressions"] is False
        assert tasks_by_sid[sid_tav]["payload"]["allow_jargons"] is False
        assert tasks_by_sid[sid_tav]["payload"]["person_fact_writeback_enabled"] is False

        assert tasks_by_sid[sid_mix]["payload"]["domain"] == "real_chat"
        assert tasks_by_sid[sid_mix]["payload"]["person_fact_writeback_enabled"] is True

        submit_res = await learning.submit_results(
            grant_id="g1",
            results=[
                {
                    "task_id": tasks_by_sid[sid_audio]["task_id"],
                    "lease_token": tasks_by_sid[sid_audio]["lease_token"],
                    "summary": "睡前语音片段摘要",
                    "person_facts": [{"person_id": "qq:10001", "nickname": "A", "fact": "不应写入的RP事实"}],
                    "expressions": [{"situation": "哄睡时", "style": "贴耳呼气", "source_line": 1}],
                    "jargons": [{"content": "哄睡词", "meaning": "不应入库", "source_line": 1}],
                },
                {
                    "task_id": tasks_by_sid[sid_tav]["task_id"],
                    "lease_token": tasks_by_sid[sid_tav]["lease_token"],
                    "summary": "两人一起玩桌游角色卡并吐槽剧情",
                    "person_facts": [{"person_id": "qq:10002", "nickname": "B", "fact": "角色是魔王"}],
                    "expressions": [{"situation": "跑团时", "style": "重roll一次", "source_line": 1}],
                    "jargons": [{"content": "重roll", "meaning": "桌游骰点重试", "source_line": 1}],
                },
                {
                    "task_id": tasks_by_sid[sid_mix]["task_id"],
                    "lease_token": tasks_by_sid[sid_mix]["lease_token"],
                    "summary": "现实聊代码与拉面",
                    "person_facts": [{"person_id": "qq:10003", "nickname": "C", "fact": "喜欢吃拉面"}],
                    "expressions": [
                        {"situation": "聊完工作放松时", "style": "去整碗拉面", "source_line": 2},
                        {"situation": "睡前时", "style": "乖乖闭眼", "source_line": 3},
                    ],
                    "jargons": [],
                },
            ],
        )
        receipts = {r["task_id"]: r for r in submit_res["receipts"]}
        assert receipts[tasks_by_sid[sid_audio]["task_id"]]["person_facts_stored"] == 0
        assert receipts[tasks_by_sid[sid_audio]["task_id"]]["expressions_upserted"] == 0
        assert receipts[tasks_by_sid[sid_audio]["task_id"]]["jargons_upserted"] == 0

        assert receipts[tasks_by_sid[sid_tav]["task_id"]]["summary_stored"] is True
        assert receipts[tasks_by_sid[sid_tav]["task_id"]]["person_facts_stored"] == 0
        assert receipts[tasks_by_sid[sid_tav]["task_id"]]["expressions_upserted"] == 0
        assert receipts[tasks_by_sid[sid_tav]["task_id"]]["jargons_upserted"] == 0

        assert receipts[tasks_by_sid[sid_mix]["task_id"]]["person_facts_stored"] == 1
        assert receipts[tasks_by_sid[sid_mix]["task_id"]]["expressions_upserted"] == 1

        by_sum_sid = {c["session_id"]: c for c in summary_calls}
        assert by_sum_sid[sid_audio]["domain"] == "example_rp"
        assert by_sum_sid[sid_tav]["domain"] == "example_game"
        assert by_sum_sid[sid_mix]["domain"] == "real_chat"
        assert len(fact_calls) == 1 and fact_calls[0]["fact"] == "喜欢吃拉面"
    finally:
        await fm.stop_all()
        await img_pipe.close()
        await llm.close()
        db.close()


@pytest.mark.asyncio
async def test_memory_ingest_summary_strips_person_ids_for_example_rp(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "media_cache")
    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    recorded: List[Dict[str, Any]] = []

    class _FakeKernel:
        async def ingest_summary(self, **kwargs: Any) -> Dict[str, Any]:
            recorded.append(kwargs)
            return {"success": True}

    ms._kernel = _FakeKernel()  # type: ignore[assignment]
    ms._state = "ready"
    try:
        await ms.ingest_summary(
            text="睡前哄睡摘要",
            session_id="qq:private:1000000001",
            person_ids=["qq:1000000001"],
            participants=["小舟同学"],
            domain="example_rp",
        )
        await ms.ingest_summary(
            text="一起玩桌游的剧情摘要",
            session_id="qq:private:1000000001",
            person_ids=["qq:1000000001"],
            participants=["小舟同学"],
            domain="example_game",
        )
        await ms.ingest_summary(
            text="【桌游共玩回忆】和用户一起玩了桌游角色卡",
            session_id="qq:private:1000000001",
            person_ids=["qq:1000000001"],
            participants=["小舟同学"],
            domain="example_recap",
        )
        assert recorded[0]["person_ids"] == []
        assert recorded[0]["participants"] == []
        assert recorded[0]["metadata"]["domain"] == "example_rp"
        assert "domain:example_rp" in recorded[0]["tags"]

        assert recorded[1]["person_ids"] == []
        assert recorded[1]["participants"] == []
        assert recorded[1]["metadata"]["domain"] == "example_game"
        assert "domain:example_game" in recorded[1]["tags"]

        assert recorded[2]["person_ids"] == []
        assert recorded[2]["participants"] == []
        assert recorded[2]["metadata"]["domain"] == "example_recap"
        assert "domain:example_recap" in recorded[2]["tags"]
    finally:
        await fm.stop_all()
        await img_pipe.close()
        await llm.close()
        db.close()


def test_canonical_person_card_strips_boilerplate_and_prioritizes_sections() -> None:
    raw = (
        "# 人物画像\n"
        "人物ID: qq:1000000001\n"
        "主称呼: 小舟同学\n"
        "别名: 1000000001、小舟同学、小帆君\n\n"
        "## 身份设定\n"
        "- 开发者与剧情设定爱好者\n\n"
        "## 关系设定\n"
        "- 暂无\n\n"
        "## 稳定了解\n"
        "- 喜欢简洁直接的对话\n"
        "- 常用模型调优工具\n\n"
        "## 相处偏好\n"
        "- 不喜欢现实聊天里的反驳型人格\n"
        "- 忙完一天后偏爱轻松对话\n\n"
        "## 近期互动\n"
        "- 12月13日：讨论了架构优化与性能测试细节，确认不乱改线上配置。\n\n"
        "## 不确定信息\n"
        "- 暂无\n\n"
        "## 维护备注\n"
        "- 自动画像仅供内部参考；若与当前对话冲突，以当前对话为准。\n"
    )
    card = format_canonical_person_card(raw, max_chars=520)
    assert len(card) <= 520
    assert "# 人物画像" not in card
    assert "人物ID:" not in card
    assert "1000000001" not in card
    assert "别名: 小帆君" in card
    assert "暂无" not in card
    assert "维护备注" not in card
    assert "不确定信息" not in card
    assert card.startswith("主称呼: 小舟同学")
    assert "## 相处偏好" in card
    assert card.index("## 相处偏好") < card.index("## 稳定了解")


@pytest.mark.asyncio
async def test_rotation_handoff_packet_and_context_budget_trim(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    await cm.update({"reply_timing": {"private_debounce_mode": "off", "group_debounce_mode": "off"}})
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    fm.register_session_domain_resolver(lambda _s: "example_game")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="priv_g", focus_group_id="default", allowed_chat_type="private")

    class _FakeSnow:
        bot_qq = "999999"

    class _FakeMem:
        def get_recent_session_summaries_sync(self, *_a: Any, **_kw: Any) -> List[str]:
            return ["[12-12 22:00] 讨论了桌游卡角色设定"]

        def get_recent_session_episodes_sync(self, *_a: Any, **_kw: Any) -> List[str]:
            return ["[12-12] 魔法少女设定：敲定使魔初始形态与短杖设定"]

    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=_FakeSnow(),  # type: ignore[arg-type]
        image_pipeline=ImagePipeline(cm, tmp_path / "media_cache"),
        memory_service=_FakeMem(),  # type: ignore[arg-type]
    )

    async def _fake_board_hook(_batch: FocusBatch) -> Dict[str, Any]:
        return {"sample_board": {"mode": "active", "floor": 5}}

    proto.register_pre_injection_hook(_fake_board_hook, state_key="sample_board")

    try:
        sid = make_session_id("private", "1000000001")
        await fm.ingest_event(_make_event(session_id=sid, msg_id="h1", text="我刚换完窗，接着聊"))
        res = await proto.call_tool(
            grant=grant,
            name="wait_events",
            arguments={"timeout_seconds": 1, "compact_wait_result": True, "session_epoch": 2},
            cancel_event=asyncio.Event(),
        )
        payload = json.loads(res[0].text)  # type: ignore[union-attr]
        assert payload["status"] == "events"
        sess = payload["sessions"][0]
        handoff = sess["rotation_handoff"]
        assert handoff["epoch"] == 2
        assert handoff["domain"] == "example_game"
        assert "sample_board" in handoff["active_modes"]
        assert any("魔法少女设定" in ep for ep in handoff["recent_episodes"])

        # Verify ContextBudget trims rotation_handoff.recent_episodes cleanly when over cap
        bloated = {
            "status": "events",
            "sessions": [
                {
                    "session_id": sid,
                    "events": [{"text": "重要消息"}],
                    "rotation_handoff": {
                        "epoch": 2,
                        "domain": "example_game",
                        "recent_episodes": ["长情景" * 400, "第二条" * 400],
                    },
                }
            ],
        }
        trimmed_payload, stats = apply_context_budget(bloated, max_total_chars=2100)
        assert "rotation_handoff.recent_episodes" in stats["trimmed"]
        assert trimmed_payload["sessions"][0]["events"] == [{"text": "重要消息"}]
    finally:
        await proto.close()
        await fm.stop_all()
        db.close()


def test_memory_service_get_recent_session_episodes_sync(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "media_cache")
    ms = MemoryService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        image_pipeline=img_pipe,
    )
    mem_db = tmp_path / "metadata.db"
    conn = sqlite3.connect(str(mem_db))
    conn.execute(
        "CREATE TABLE episodes ("
        "episode_id TEXT PRIMARY KEY, source TEXT, title TEXT, summary TEXT, "
        "event_time_start REAL, event_time_end REAL, created_at REAL, updated_at REAL)"
    )
    now = time.time()
    conn.execute(
        "INSERT INTO episodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("ep1", "chat_summary:qq:private:1000000001", "旧话题", "早些时候讨论了绘图参数", now - 3600, now - 3500, now - 3500, now - 3500),
    )
    conn.execute(
        "INSERT INTO episodes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("ep2", "chat_summary:qq:private:1000000001", "新话题", "刚刚确定了三阶段认知改造方案", now - 100, now - 50, now - 50, now - 50),
    )
    conn.commit()

    class _FakeMetaStore:
        def transaction(self, *, immediate: bool = False) -> Any:
            del immediate
            from contextlib import nullcontext

            return nullcontext(conn)

    class _FakeKernel:
        metadata_store = _FakeMetaStore()

    ms._kernel = _FakeKernel()  # type: ignore[assignment]
    ms._state = "ready"
    try:
        eps = ms.get_recent_session_episodes_sync("qq:private:1000000001", limit=2, max_chars=400)
        assert len(eps) == 2
        assert "旧话题" in eps[0]
        assert "新话题" in eps[1]
    finally:
        conn.close()
        db.close()


def test_expression_and_jargon_hygiene_and_cleanup(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "media_cache")
    emoji = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=emoji,
        image_pipeline=img_pipe,
    )
    sid = "qq:group:2000000001"
    try:
        # Write-time hygiene blocks protocol/URL/placeholder/punctuation-only items
        up_expr = learning._upsert_expressions_sync(
            sid,
            [
                {"situation": "表达疑惑", "style": "只发一个“？”"},
                {"situation": "贴链接", "style": "https://example.com/a"},
                {"situation": "带协议词", "style": "记得传 batch_id 哦"},
                {"situation": "带图片标签", "style": "[图片#0]真好看"},
                {"situation": "发现离谱操作时", "style": "这也能行"},
            ],
        )
        assert up_expr == 1

        up_jargon = learning._upsert_jargons_sync(
            sid,
            [
                {"content": "草", "meaning": "单字不应入库"},
                {"content": "12345", "meaning": "纯数字不应入库"},
                {"content": "batch_id", "meaning": "协议字段不应入库"},
                {"content": "这是一句很长很长带标点的话，超过长度限制", "meaning": "句子不应入库"},
                {"content": "空义项", "meaning": ""},
                {"content": "反重力", "meaning": "指代 Antigravity 工具"},
            ],
        )
        assert up_jargon == 1

        # Seed legacy dirty records directly in SQLite and verify dry_run + execute cleanup
        now = time.time()
        with db.session() as s:
            s.add(ExpressionRecord(session_id=sid, situation="疑惑", style="单发“？”", count=1.0, checked=False, rejected=False, last_active_time=now))
            s.add(ExpressionRecord(session_id=sid, situation="套话", style="一整个大无语住", count=1.0, checked=False, rejected=False, last_active_time=now))
            s.add(ExpressionRecord(session_id=sid, situation="重复", style="这也能行！", count=1.0, checked=False, rejected=False, last_active_time=now))
            s.add(ExpressionRecord(session_id=sid, situation="人工核准", style="只发一个“？”", count=2.0, checked=True, rejected=False, last_active_time=now))
            s.add(JargonRecord(session_id=sid, content="空释义", meaning="", count=1, is_jargon=False, created_by="AI"))
            s.add(JargonRecord(session_id=sid, content="啊", meaning="单字旧条目", count=1, is_jargon=False, created_by="AI"))
            s.add(JargonRecord(session_id=sid, content="手", meaning="人工保留单字", count=5, is_jargon=True, created_by="MANUAL"))

        audit = learning.cleanup_noisy_expressions_and_jargons_sync(dry_run=True)
        assert audit["dry_run"] is True
        assert audit["expressions_noisy"] == 1
        assert audit["expressions_cliche"] == 1
        assert audit["expressions_duplicates"] == 1
        assert audit["expressions_rejected"] == 0
        assert audit["jargons_empty_meaning"] == 1
        assert audit["jargons_invalid"] == 1
        assert audit["jargons_removed"] == 0

        applied = learning.cleanup_noisy_expressions_and_jargons_sync(dry_run=False)
        assert applied["expressions_rejected"] == 3
        assert applied["jargons_removed"] == 2

        with db.session(auto_commit=False) as s:
            active_exprs = list(s.exec(select(ExpressionRecord).where(ExpressionRecord.rejected == False)).all())  # noqa: E712
            remaining_jargons = list(s.exec(select(JargonRecord)).all())
        assert {e.situation for e in active_exprs} == {"发现离谱操作时", "人工核准"}
        assert {j.content for j in remaining_jargons} == {"反重力", "手"}
    finally:
        db.close()


@pytest.mark.asyncio
async def test_passive_recall_floor_phatic_skip_domain_gate_and_idle_loops(tmp_path: Path) -> None:
    cfg_default = MemoryConfig()
    assert cfg_default.retrieval_enable_ppr is False
    assert cfg_default.passive_retrieval_min_results == 0
    assert cfg_default.passive_retrieval_min_score == pytest.approx(0.32)
    assert cfg_default.feedback_correction_enabled is False
    assert MemoryConfig(retrieval_min_results=0).retrieval_min_results == 0

    assert _is_phatic_only_query("早安呀") is True
    assert _is_phatic_only_query("嗯嗯！") is True
    assert _is_phatic_only_query("哈哈哈") is True
    assert _is_phatic_only_query("桌游角色卡的设定怎么改") is False

    # 1) BackgroundTaskService skips feedback_correction loops when disabled
    class _FakeKernelObj:
        def __init__(self, enabled: bool) -> None:
            self._background_lock = asyncio.Lock()
            self._background_stopping = False
            self._background_tasks: Dict[str, Any] = {}
            self.image_memory_runtime = None
            self._legacy_vector_view = None
            self._enabled = enabled
            self.spawned: List[str] = []

        def _cfg(self, key: str, default: Any = None) -> Any:
            if key == "feedback_correction.enabled":
                return self._enabled
            return default

        def _should_start_dual_vector_auto_migration(self) -> bool:
            return False

        def __getattr__(self, name: str) -> Any:
            if name.endswith("_loop"):
                async def _noop() -> None:
                    return None

                return _noop
            raise AttributeError(name)

    class _BgHarness(MemoryBackgroundTaskService):
        def _ensure_background_task(self, name: str, factory: Any) -> None:
            del factory
            self._kernel.spawned.append(name)

    k_off = _FakeKernelObj(enabled=False)
    await _BgHarness(k_off)._start_background_tasks()
    assert "feedback_correction" not in k_off.spawned
    assert "feedback_correction_reconcile" not in k_off.spawned

    k_on = _FakeKernelObj(enabled=True)
    await _BgHarness(k_on)._start_background_tasks()
    assert "feedback_correction" in k_on.spawned
    assert "feedback_correction_reconcile" in k_on.spawned

    # 2) MemoryInjectionMixin: phatic skip + passive score floor + domain isolation
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    sid = "qq:private:1000000001"

    class _InjHarness(MemoryInjectionMixin):
        def __init__(self) -> None:
            self._config_manager = cm
            self._db = db
            self._focus_manager = fm
            self._kernel = object()  # type: ignore[assignment]
            self._state = "ready"
            self._bot_qq_getter = lambda: "999999"
            self._session_msg_counter: Dict[str, int] = {}
            self._recall_cache: Dict[str, Tuple[float, int, List[Dict[str, Any]]]] = {}
            self._delivered_profile_hashes: Dict[Tuple[str, str], str] = {}
            self.search_calls: List[str] = []
            self.mock_hits: List[Dict[str, Any]] = []

        def is_chat_allowed_for_memory(self, session_id: str) -> bool:
            del session_id
            return True

        def _resolve_allowed_memory_chat_ids(self, session_id: str) -> List[str]:
            return [session_id]

        async def search_memory(self, query: str, **_kwargs: Any) -> Dict[str, Any]:
            self.search_calls.append(query)
            return {"ok": True, "hits": list(self.mock_hits)}

        async def get_person_profile(self, *_a: Any, **_kw: Any) -> Dict[str, Any]:
            return {"ok": False}

        async def _build_image_memory_injections(self, _by_session: Any) -> List[Dict[str, Any]]:
            return []

    h = _InjHarness()
    try:
        # Phatic greeting skips search_memory completely
        phatic_batch = FocusBatch(
            batch_id="b_phatic",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
            events=[_make_event(session_id=sid, text="早安呀")],
            session_watermarks={sid: 1},
            session_names={sid: "小舟同学"},
        )
        res_phatic = await h.build_pre_injections(phatic_batch)
        assert "memories" not in res_phatic
        assert h.search_calls == []

        # Clear throttle cache & test low-score rejection + audio/example_game plot blocking vs example_recap & real_chat hits
        h._recall_cache.clear()
        h.mock_hits = [
            {"id": "low1", "text": "低分噪声记忆", "score": 0.18, "source": f"chat_summary:{sid}", "metadata": {"chat_id": sid, "domain": "real_chat"}},
            {"id": "rp1", "text": "贴耳哄睡台词", "score": 0.88, "source": f"chat_summary:{sid}", "metadata": {"chat_id": sid, "domain": "example_rp"}},
            {"id": "tav_plot", "text": "水母首领战况与骰点剧情细节", "score": 0.85, "source": f"chat_summary:{sid}", "metadata": {"chat_id": sid, "domain": "example_game"}},
            {"id": "tav_recap", "text": "【桌游共玩回忆】一起玩了桌游角色卡", "score": 0.61, "source": f"chat_summary:{sid}", "metadata": {"chat_id": sid, "domain": "example_recap"}},
            {"id": "real1", "text": "真实高分回忆", "score": 0.72, "source": f"chat_summary:{sid}", "metadata": {"chat_id": sid, "domain": "real_chat"}},
        ]
        substantive_batch = FocusBatch(
            batch_id="b_sub",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
            events=[_make_event(session_id=sid, text="昨天咱们聊的桌游角色卡设定怎么样")],
            session_watermarks={sid: 2},
            session_names={sid: "小舟同学"},
        )
        res_sub = await h.build_pre_injections(substantive_batch)
        assert len(h.search_calls) == 1
        texts = [m["text"] for m in res_sub["memories"]]
        assert "真实高分回忆" in texts
        assert "【桌游共玩回忆】一起玩了桌游角色卡" in texts
        assert "水母首领战况与骰点剧情细节" not in texts
        assert "低分噪声记忆" not in texts
        assert "贴耳哄睡台词" not in texts

        # Cross-domain cache leak regression: example_rp caches audio hit within 300s TTL,
        # switching back to real_chat MUST invalidate cache and MUST NOT leak audio memory.
        h._recall_cache.clear()
        h._last_recall_domain = {}
        active_dom = {"v": "example_rp"}
        fm.register_session_domain_resolver(lambda _s: active_dom["v"])
        cm.config.memory.heuristic_recall_cache_ttl_seconds = 300.0
        cm.config.memory.heuristic_recall_min_interval_seconds = 180.0
        h.mock_hits = [
            {"id": "rp_only", "text": "贴耳哄睡独白缓存测试", "score": 0.91, "source": f"chat_summary:{sid}", "metadata": {"chat_id": sid, "domain": "example_rp"}},
        ]
        audio_batch = FocusBatch(
            batch_id="b_audio_cache",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
            events=[_make_event(session_id=sid, text="继续轻声哄睡")],
            session_watermarks={sid: 3},
            session_names={sid: "小舟同学"},
        )
        res_audio = await h.build_pre_injections(audio_batch)
        assert any("贴耳哄睡独白缓存测试" in m["text"] for m in res_audio.get("memories", []))

        # Switch back to real_chat immediately (still within 300s TTL)
        active_dom["v"] = "real_chat"
        real_batch = FocusBatch(
            batch_id="b_real_after_audio",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
            events=[_make_event(session_id=sid, text="白天聊下项目架构")],
            session_watermarks={sid: 4},
            session_names={sid: "小舟同学"},
        )
        res_real_after = await h.build_pre_injections(real_batch)
        assert not any("贴耳哄睡独白缓存测试" in m["text"] for m in res_real_after.get("memories", []))
    finally:
        await fm.stop_all()
        db.close()


def test_context_budget_hard_ceiling_for_arbitrary_plugin_blocks() -> None:
    # 1) 26,000-char arbitrary plugin injection + large plugin_tools MUST compress/drop under 18,000 cap
    payload: Dict[str, Any] = {
        "status": "events",
        "plugin_tools": [f"plugin.tool_{i}(arg): " + ("描述" * 40) for i in range(40)],
        "pre_injections": {
            "custom_plugin_blob": {"notes": "甲" * 26000, "extra": ["乙" * 2000 for _ in range(5)]},
            "memories": [{"text": "普通记忆"}],
        },
        "sessions": [
            {
                "session_id": "qq:private:1000000001",
                "events": [{"text": "重要实时消息"}],
                "delivery_notices": [{"reason": "user_interrupted", "dropped_count": 1}],
            }
        ],
    }
    trimmed, stats = apply_context_budget(payload, max_total_chars=18000)
    assert stats["after_chars"] <= 18000
    assert stats["exceeded"] is False
    assert stats["trimmed"]
    assert trimmed["sessions"][0]["events"] == [{"text": "重要实时消息"}]
    assert trimmed["sessions"][0]["delivery_notices"] == [{"reason": "user_interrupted", "dropped_count": 1}]

    # 2) Uncompressible plugin dict with thousands of short keys MUST hard-drop & record context_budget_dropped
    huge_keys_payload: Dict[str, Any] = {
        "status": "events",
        "pre_injections": {
            "huge_kv_plugin": {f"k{i}": i for i in range(3000)},
        },
        "sessions": [{"session_id": "qq:private:1", "events": [{"text": "保留"}]}],
    }
    trimmed2, stats2 = apply_context_budget(huge_keys_payload, max_total_chars=4000)
    assert stats2["after_chars"] <= 4000
    assert "pre_injections.huge_kv_plugin" in trimmed2.get("context_budget_dropped", [])
    assert trimmed2["sessions"][0]["events"] == [{"text": "保留"}]

    # 3) When Priority 1 live events alone exceed cap, keep events intact and mark context_budget_exceeded
    p1_overflow: Dict[str, Any] = {
        "status": "events",
        "sessions": [{"session_id": "qq:private:1", "events": [{"text": "活" * 5000}]}],
    }
    trimmed3, stats3 = apply_context_budget(p1_overflow, max_total_chars=2500)
    assert stats3["exceeded"] is True
    assert trimmed3.get("context_budget_exceeded") is True
    assert trimmed3["sessions"][0]["events"][0]["text"] == "活" * 5000


@pytest.mark.asyncio
async def test_outbound_base64_stripped_on_persist_and_offline_compaction(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db_path = tmp_path / "app.sqlite3"
    db = DatabaseManager(db_path)
    fm = FocusManager(cm, db)
    sid = make_session_id("private", "1000000001")

    raw_img_b64 = "base64://" + ("A" * 12000)
    raw_rec_b64 = "base64://" + ("B" * 24000)
    orig_segs = [
        {"type": "image", "data": {"file": raw_img_b64, "summary": "表情图"}},
        {"type": "record", "data": {"file": raw_rec_b64}},
        {"type": "forward", "data": {"id": "fwd_999"}},
    ]
    sanitized, n_stripped = sanitize_segments_for_storage(orig_segs)
    assert n_stripped == 2
    assert orig_segs[0]["data"]["file"] == raw_img_b64  # input must not be mutated
    assert sanitized[0]["data"]["file"].startswith("base64_stripped:sha256:")
    assert sanitized[0]["data"]["summary"] == "表情图"
    assert sanitized[2] == {"type": "forward", "data": {"id": "fwd_999"}}

    try:
        await fm.record_self_message(
            session_id=sid,
            platform="qq",
            chat_type="private",
            target_id="1000000001",
            display_name="小舟同学",
            account_id="999999",
            platform_msg_id="self_b64_1",
            text="[语音消息: 测试]",
            segments=orig_segs,
        )
        with db.session(auto_commit=False) as s:
            rec = s.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "self_b64_1")).first()
            assert rec is not None
            assert "base64://" not in rec.segments_json
            assert "base64_stripped:sha256:" in rec.segments_json
            assert "fwd_999" in rec.segments_json

        # Seed a legacy raw base64:// row and verify offline compaction
        with db.session() as s:
            s.add(
                MessageRecord(
                    session_id=sid,
                    platform_msg_id="legacy_b64",
                    sender_id="999999",
                    is_self=True,
                    plain_text="[图片]",
                    segments_json=json.dumps([{"type": "image", "data": {"file": raw_img_b64}}]),
                )
            )
    finally:
        await fm.stop_all()
        db.close()

    dry = compact_base64_segments_sync(db_path, dry_run=True, vacuum=False)
    assert dry["rows_updated"] == 1
    assert dry["blobs_stripped"] == 1

    done = compact_base64_segments_sync(db_path, dry_run=False, vacuum=True)
    assert done["rows_updated"] == 1
    assert done["segments_bytes_after"] < done["segments_bytes_before"] // 10

    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM messages WHERE segments_json LIKE '%base64://%'").fetchone()[0] == 0
    finally:
        conn.close()


def test_episode_disabled_source_types_supports_group_scoped_image_caption() -> None:
    cfg = MemoryConfig()
    assert "image_caption:group" in cfg.episode_disabled_source_types

    def _cfg_getter(key: str, default: Any = None) -> Any:
        mapping = {
            "episode.enabled": True,
            "episode.generation_enabled": True,
            "episode.disabled_source_types": list(cfg.episode_disabled_source_types),
        }
        return mapping.get(key, default)

    assert should_auto_enqueue_episode(_cfg_getter, source_type="image_caption", source="image_caption:qq:group:2000000001") is False
    assert should_auto_enqueue_episode(_cfg_getter, source_type="image_caption", source="image_caption:qq:private:1000000001") is True
    assert should_auto_enqueue_episode(_cfg_getter, source_type="chat_summary", source="chat_summary:qq:group:2000000001") is True
    assert should_auto_enqueue_episode(_cfg_getter, source_type="chat_summary", source="chat_summary:qq:private:1000000001") is True
    assert should_auto_enqueue_episode(_cfg_getter, source_type="person_fact", source="person_fact:qq:1000000001") is False


def test_expression_and_jargon_domain_column_filters_non_real_chat(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "media_cache")
    emoji = EmojiManager(config_manager=cm, db=db, llm_client=llm)
    learning = LearningService(
        config_manager=cm,
        db=db,
        llm_client=llm,
        focus_manager=fm,
        memory_service=None,  # type: ignore[arg-type]
        emoji_manager=emoji,
        image_pipeline=img_pipe,
    )
    sid = "qq:private:1000000001"
    try:
        with db.session() as s:
            s.add(JargonRecord(session_id=sid, content="重roll", meaning="桌游骰点", is_jargon=True, count=5, created_by="AI", domain="example_game"))
            s.add(JargonRecord(session_id=sid, content="反重力", meaning="Antigravity 工具", is_jargon=True, count=5, created_by="AI", domain="real_chat"))
        batch = FocusBatch(
            batch_id="b_jdom",
            group_id="default",
            created_at=time.time(),
            expires_at=time.time() + 60.0,
            events=[_make_event(session_id=sid, text="反重力今天重roll了吗")],
            session_watermarks={sid: 1},
            session_names={sid: "小舟同学"},
        )
        matched = learning._match_jargons_sync(batch, 6)
        terms = [item["term"] for item in matched.get("jargons", [])]
        assert "反重力" in terms
        assert "重roll" not in terms
    finally:
        db.close()
