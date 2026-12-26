"""Host-to-MCP profile evidence tests using a new local database and no inference service."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
import time
from typing import Any

import pytest
from mcp import types
from sqlalchemy import Table, inspect
from sqlmodel import select

from maibot_mcp.bridge.mcp_client import _parse_call_tool_result
from maibot_mcp.bridge.prompts import format_turn_message
from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.models import (
    BackgroundTaskRecord, ChatSessionRecord, MessageRecord, PersonRecord, PersonWritebackCandidate,
)
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusBatch, FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.a_memorix.core.storage import MetadataStore
from maibot_mcp.memory.host_ports import unbind_host_ports
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.models import InboundEvent


GROUP = "qq:group:500001"
PRIVATE = "qq:private:700001"
ME = "qq:700001"
PEER = "qq:700002"
LABEL = "未确认，不可当作确定事实"


@dataclass
class Host:
    db: DatabaseManager
    cfg: ConfigManager
    fm: FocusManager
    service: MemoryService
    store: MetadataStore
    learning: LearningService
    protocol: McpProtocolService

    def say(self, pid: str, text: str, key: str, sid: str = GROUP, **kwargs: Any) -> None:
        with self.db.session() as session:
            if not session.get(ChatSessionRecord, sid):
                platform, kind, target = sid.split(":")
                session.add(ChatSessionRecord(session_id=sid, platform=platform, chat_type=kind, target_id=target))
            session.add(MessageRecord(
                session_id=sid, sender_name="同名", sender_id=pid.split(":")[1], platform_msg_id=key, plain_text=text,
                **kwargs,
            ))

    def claim(self, pid: str, fact: str, key: str, sid: str = GROUP, *, people: list[str] | None = None) -> str:
        paragraph = self.store.add_paragraph(
            fact, source="person_fact:" + pid,
            metadata={"person_ids": people or [pid], "chat_id": sid, "platform": "qq", "source_type": "person_fact",
                      "evidence_message_ids": [key], "person_name": "同名"},
        )
        self.store.upsert_fact_claim(
            scope_type="person", scope_id=pid, fact_key=key, value_text=fact,
            authority="summary_derived", stability="uncertain", profile_section="uncertain_notes",
            evidence_type="paragraph", evidence_id=paragraph,
        )
        return paragraph

    def event(self, query: str, pid: str = ME, sid: str = GROUP, **kwargs: Any) -> InboundEvent:
        platform, kind, target = sid.split(":")
        return InboundEvent(session_id=sid, platform=platform, chat_type=kind, target_id=target,
                            sender_id=pid.split(":")[1], sender_name="同名", plain_text=query, pure_text=query,
                            platform_msg_id=str(time.monotonic_ns()), **kwargs)

    async def injected(self, *events: InboundEvent) -> dict[str, str]:
        batch = FocusBatch(batch_id="b", group_id="default", created_at=time.time(), expires_at=time.time() + 30,
                           events=list(events), session_watermarks={GROUP: 6}, session_names={GROUP: "group"})
        result = await self.service.build_pre_injections(batch)
        return {item["person_id"]: item["summary"] for item in result.get("person_profiles", [])}


@pytest.fixture
async def h(tmp_path: Path) -> AsyncIterator[Host]:
    cm = ConfigManager(tmp_path)
    await cm.update({
        "reply_timing": {"group_debounce_mode": "off", "group_dynamic_gate_enabled": False},
        "learning": {"enabled": True, "llm_executor": "hybrid", "chat_learn_message_threshold": 3},
        "memory": {"enabled": True, "auto_pre_inject": False, "person_profile_enabled": True,
                   "person_profile_injection_enabled": True, "image_memory_enabled": False},
    })
    db = DatabaseManager(cm.data_dir / "app.sqlite3")
    fm = FocusManager(cm, db)
    images = ImagePipeline(cm, cm.data_dir / "images")
    llm = OpenAICompatClient(cm)
    service = MemoryService(config_manager=cm, db=db, llm_client=llm, image_pipeline=images, focus_manager=fm)
    learning = LearningService(config_manager=cm, db=db, focus_manager=fm, image_pipeline=images,
                               emoji_manager=EmojiManager(config_manager=cm, db=db, llm_client=llm),
                               llm_client=llm, memory_service=service)
    protocol = McpProtocolService(config_manager=cm, db=db, focus_manager=fm,
                                  onebot=OneBotClient(cm, on_event=fm.ingest_event), image_pipeline=images,
                                  memory_service=service)
    protocol.register_pre_injection_hook(service.build_pre_injections)
    try:
        await service.start()
        assert service.kernel and service.kernel.metadata_store
        with db.session() as session:
            session.add(PersonRecord(person_id=ME, user_id=ME.split(":")[1], nickname="同名", profile_summary="明确事实保留"))
            session.add(PersonRecord(person_id=PEER, user_id=PEER.split(":")[1], nickname="同名"))
        yield Host(db, cm, fm, service, service.kernel.metadata_store, learning, protocol)
    finally:
        await protocol.close()
        await service.stop()
        await fm.stop_all()
        await images.close()
        db.close()
        unbind_host_ports()


async def test_mcp_current_topic_rechecks_original_and_preserves_confirmed(h: Host) -> None:
    h.say(ME, "我喜欢天文摄影。", "origin")
    h.claim(ME, "喜欢天文摄影", "origin")
    # Keep the evidence sentence outside recent_dialogue so the final prompt measures profile injection only.
    for index in range(36):
        h.say(PEER, "日常对话", f"other{index}")
    grant, _ = GrantManager(h.db).create_grant_sync(name="local")

    version = ""

    async def turn(query: str, cold: bool) -> str:
        nonlocal version
        await h.fm.ingest_event(h.event(query))
        data = await h.protocol.call_tool(grant=grant, name="wait_events", cancel_event=asyncio.Event(),
                                           arguments={"session_id": GROUP, "timeout_seconds": 2,
                                                      "known_prompt_version": version, "compact_wait_result": True})
        page, _ = _parse_call_tool_result(types.CallToolResult(content=[*data]))
        assert page["status"] == "events"
        version = page.get("prompt_version", version)
        assert version
        prompt = format_turn_message(session_id=GROUP, chat_type="group", batch_payload=page,
                                     attached_image_files=[], is_first_turn=cold, codex=True)
        settled = await h.protocol.call_tool(
            grant=grant, name="plan_reply", cancel_event=asyncio.Event(),
            arguments={"batch_id": page["batch_id"], "session_id": GROUP, "action": "silence",
                       "wait_after_action": False, "intent": "local_test"},
        )
        result, _ = _parse_call_tool_result(types.CallToolResult(content=[*settled]))
        assert result["ok"], result
        return prompt

    first = await turn("聊聊天文望远镜", True)
    assert LABEL in first and "喜欢天文摄影" in first and "明确事实保留" in first
    hot = await turn("那天文台呢", False)
    assert "喜欢天文摄影" not in hot and "明确事实保留" not in hot
    switched = await turn("明天想打羽毛球", False)
    assert LABEL not in switched and "明确事实保留" in switched
    assert LABEL in await turn("天文课讲啥呢", False)
    with h.db.session() as session:
        row = session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "origin")).one()
        row.recalled = True
        session.add(row)
    revoked = await turn("来聊聊天文台", False)
    assert "喜欢天文摄影" not in revoked and "明确事实保留" in revoked


async def test_candidates_require_scoped_single_owner_and_limit(h: Host) -> None:
    for index, item in enumerate(["天文摄影", "天文望远镜", "天文学史"]):
        h.say(ME, "我喜欢" + item, str(index))
        h.claim(ME, "喜欢" + item, str(index))
    for i, (pid, subject, sid) in enumerate([
        (PEER, "天文串人", GROUP), (ME, "天文私聊", PRIVATE), (ME, "天文撤回", GROUP),
        (ME, "天文群体", GROUP), (ME, "天文夹带", GROUP), (ME, "天文表演", GROUP),
    ]):
        key = "bad" + str(i)
        h.say(pid, "我喜欢" + subject, key, sid, recalled=i == 2, domain="example_game" if i == 5 else "real_chat")
        h.claim(ME, "喜欢" + subject + ("伪造" if i == 4 else ""), key, sid,
                people=[ME, PEER] if i == 3 else None)
    h.claim(ME, "喜欢天文缺证", "orphan")
    out = await h.injected(h.event("天文", mentioned_user_ids=["700002"]))
    assert PEER not in out
    assert LABEL in out[ME] and out[ME].count("喜欢天文") == 2
    assert all(text not in str(out) for text in ["串人", "私聊", "撤回", "群体", "夹带", "表演", "缺证"])
    assert "喜欢天文私聊" in (await h.injected(h.event("天文", sid=PRIVATE)))[ME]
    h.store.set_person_profile_override(ME, "手工覆盖，喜欢手冲咖啡")
    override = await h.injected(h.event("天文"))
    assert "手工覆盖" in override[ME] and "喜欢天文" not in override[ME]
    h.store.delete_person_profile_override(ME)
    h.store.set_person_profile_switch(GROUP, "700001", False)
    assert not await h.injected(h.event("天文"))


async def test_agent_fact_evidence_cannot_be_forged(h: Host) -> None:
    h.say(ME, "我喜欢攀岩。", "a")
    h.say(PEER, "我喜欢冲浪。", "b")
    h.say(ME, "听说别人喜欢唱歌。", "c")
    assert await h.learning.scan_and_enqueue_chat_windows() == 1
    tasks, _ = await h.learning.claim_tasks(grant_id="local", task_types=["chat_learn"])
    task, = tasks["tasks"]
    reply = await h.learning.submit_results(grant_id="local", results=[{
        "task_id": task["task_id"], "lease_token": task["lease_token"], "summary": "",
        "person_facts": [
            {"person_id": ME, "source_line": 1, "fact": "喜欢攀岩"},
            {"person_id": PEER, "source_line": 1, "fact": "喜欢攀岩"},
            {"person_id": ME, "source_line": 2, "fact": "喜欢冲浪", "evidence_message_ids": ["a"]},
            {"person_id": ME, "source_line": 3, "fact": "喜欢唱歌"},
            {"person_id": PEER, "source_line": 90, "fact": "喜欢冲浪"},
        ],
    }])
    assert reply["receipts"][0]["person_facts_stored"] == 1, reply
    assert "冲浪" not in str(reply)
    with h.db.session() as session:
        task_row = session.exec(select(BackgroundTaskRecord)).one()
        assert "冲浪" in task_row.payload_json and "冲浪" in task_row.result_json
        owner = session.get(PersonRecord, ME)
        other = session.get(PersonRecord, PEER)
        assert owner is not None and owner.profile_summary == "明确事实保留"
        assert other is not None and not other.profile_summary
    shown = await h.injected(h.event("最近攀岩冲浪唱歌"))
    assert LABEL in shown[ME] and "喜欢攀岩" in shown[ME]
    assert all(bad not in str(shown) for bad in ("冲浪", "唱歌"))
    assert LABEL not in (await h.injected(h.event("今天天气")))[ME]



async def _submit_pending_fact(h: Host) -> None:
    h.say(ME, "我喜欢航海。", "pending", segments_json="{")
    h.say(PEER, "我喜欢冲浪。", "other")
    h.say(ME, "今天出门。", "third")
    assert await h.learning.scan_and_enqueue_chat_windows() == 1
    tasks, _ = await h.learning.claim_tasks(grant_id="local", task_types=["chat_learn"])
    task, = tasks["tasks"]
    fact = {"person_id": ME, "source_line": 1, "fact": "喜欢航海"}
    reply = await h.learning.submit_results(grant_id="local", results=[{
        "task_id": task["task_id"], "lease_token": task["lease_token"], "summary": "",
        "person_facts": [fact, fact, {"person_id": ME, "source_line": 2, "fact": "喜欢冲浪"},
                         {"person_id": ME, "source_line": 99, "fact": "喜欢冒险"}],
    }])
    assert reply["receipts"][0]["person_facts_stored"] == 0
    assert "航海" not in str(reply) and "person_fact_review" not in str(reply)


def test_retry_schema_upgrade_keeps_old_reviews_local_and_does_not_enqueue_them(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite3"
    db = DatabaseManager(db_path)
    task = BackgroundTaskRecord(task_id="old", task_type="chat_learn", dedup_key="old", status="COMPLETED",
                                result_json='{"person_fact_review":[{"person_id":"qq:700001","fact":"喜欢历史"}]}')
    try:
        with db.session() as session:
            session.add(task)
        table = inspect(PersonWritebackCandidate).local_table
        assert isinstance(table, Table)
        table.drop(db.engine)
        assert not inspect(db.engine).has_table(table.name)
    finally:
        db.close()
    for _ in range(2):
        db = DatabaseManager(db_path)
        try:
            assert inspect(db.engine).has_table(table.name)
            with db.session() as session:
                assert session.exec(select(BackgroundTaskRecord)).one().result_json == task.result_json
                assert not session.exec(select(PersonWritebackCandidate)).first()
        finally:
            db.close()


async def test_retry_recovers_evidence_only_after_delay_and_keeps_read_check(h: Host) -> None:
    started = time.time()
    await _submit_pending_fact(h)
    table = inspect(PersonWritebackCandidate).local_table
    assert isinstance(table, Table) and inspect(h.db.engine).has_table(table.name)
    with h.db.session() as session:
        pending = session.exec(select(PersonWritebackCandidate)).one()
        assert pending.attempts == 0 and started + 3600 <= pending.retry_at <= time.time() + 3600
        msg = session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "pending")).one()
        msg.segments_json = "[]"
    assert not await h.learning.retry_person_fact_once()
    assert "航海" not in str(await h.injected(h.event("最近航海吗")))
    with h.db.session() as session:
        session.exec(select(PersonWritebackCandidate)).one().retry_at = 1
    await h.cfg.update({"memory": {"person_fact_retry_enabled": False}, "learning": {"llm_executor": "agent"}})
    assert not await h.learning.retry_person_fact_once()
    with h.db.session() as session:
        assert session.exec(select(PersonWritebackCandidate)).one().attempts == 0
    await h.cfg.update({"memory": {"person_fact_retry_enabled": True}})
    await h.learning.start()
    try:
        for _ in range(100):
            with h.db.session() as session:
                if not session.exec(select(PersonWritebackCandidate)).first():
                    break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("Due fact was not settled on startup")
    finally:
        await h.learning.stop()
    shown = await h.injected(h.event("最近航海吗"))
    assert LABEL in shown[ME] and "喜欢航海" in shown[ME]
    assert "冲浪" not in str(shown)
    await h.cfg.update({"memory": {"person_fact_retry_enabled": False}})
    with h.db.session() as session:
        session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "pending")).one().recalled = True
    assert "航海" not in str(await h.injected(h.event("最近航海吗")))


async def test_retry_budget_is_per_source_and_survives_overdue_and_concurrent_pollers(h: Host) -> None:
    await _submit_pending_fact(h)
    for attempt in range(1, 4):
        with h.db.session() as session:
            row = session.exec(select(PersonWritebackCandidate)).one()
            assert row.attempts == attempt - 1
            row.retry_at = 1  # Even a long shutdown grants only one attempt at a time.
        before = time.time()
        assert not any(await asyncio.gather(*(h.learning.retry_person_fact_once() for _ in range(3))))
        with h.db.session() as session:
            row = session.exec(select(PersonWritebackCandidate)).one()
            assert row.attempts == attempt
            assert before + 3600 <= row.retry_at <= time.time() + 3600
        assert not await h.learning.retry_person_fact_once()
    with h.db.session() as session:
        session.exec(select(PersonWritebackCandidate)).one().retry_at = 1
        session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "pending")).one().segments_json = "[]"
    assert not await h.learning.retry_person_fact_once()
    with h.db.session() as session:
        assert session.exec(select(PersonWritebackCandidate)).one().attempts == 3
        task = session.exec(select(BackgroundTaskRecord)).one()
        assert task.status == "COMPLETED" and "喜欢航海" in task.result_json
    assert not h.store.list_uncertain_person_fact_claims(ME)


@pytest.mark.parametrize("change", ["recalled", "replaced", "duplicate", "blacklist", "sender"])
async def test_retry_cannot_override_revoked_or_ambiguous_sources(h: Host, change: str) -> None:
    await _submit_pending_fact(h)
    if change == "blacklist":
        await h.cfg.update({"learning": {"expression_blacklist_users": ["700001"]}})
    elif change == "duplicate":
        h.say(ME, "我喜欢航海。", "pending")
    with h.db.session() as session:
        session.exec(select(PersonWritebackCandidate)).one().retry_at = 1
        msg = session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "pending")).first()
        assert msg is not None
        msg.segments_json = "[]"
        if change == "recalled":
            msg.recalled = True
        if change == "replaced":
            msg.platform_msg_id = "new"
        if change == "sender":
            msg.sender_id = PEER.split(":")[1]
    assert not await h.learning.retry_person_fact_once()
    with h.db.session() as session:
        assert not session.exec(select(PersonWritebackCandidate)).first()
    assert not h.store.list_uncertain_person_fact_claims(ME)
    assert not h.store.list_uncertain_person_fact_claims(PEER)


async def test_retry_cannot_outlive_its_learning_task(h: Host) -> None:
    await _submit_pending_fact(h)
    with h.db.session() as session:
        assert session.exec(select(PersonWritebackCandidate)).one().attempts == 0
        session.delete(session.exec(select(BackgroundTaskRecord)).one())
    with h.db.session() as session:
        assert not session.exec(select(PersonWritebackCandidate)).first()


async def test_retry_worker_restarts_after_storage_failure_and_obeys_master_switch(h: Host) -> None:
    await h.cfg.update({"learning": {"llm_executor": "agent"}, "memory": {"person_fact_retry_enabled": False}})
    await _submit_pending_fact(h)
    with h.db.session() as session:
        session.exec(select(PersonWritebackCandidate)).one().retry_at = 1
        session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "pending")).one().segments_json = "[]"
    await h.cfg.update({"memory": {"person_fact_retry_enabled": True, "person_fact_writeback_enabled": False}})
    assert not await h.learning.retry_person_fact_once()
    await h.cfg.update({"memory": {"person_fact_writeback_enabled": True}})
    with h.store.transaction(immediate=True) as conn:
        conn.execute("CREATE TRIGGER fail_write BEFORE INSERT ON fact_claims BEGIN SELECT RAISE(ABORT, 'disk'); END")
    for fail in (True, False):
        await h.learning.start()
        await h.learning.start()
        try:
            for _ in range(150):
                with h.db.session() as session:
                    row = session.exec(select(PersonWritebackCandidate)).first()
                    if (fail and row and row.attempts == 1) or (not fail and not row):
                        break
                await asyncio.sleep(0.02)
            else:
                pytest.fail("Retry worker did not advance a due candidate on start")
        finally:
            await h.learning.stop()
        if fail:
            assert not h.store.list_uncertain_person_fact_claims(ME)
            with h.store.transaction(immediate=True) as conn:
                conn.execute("DROP TRIGGER fail_write")
            with h.db.session() as session:
                row = session.exec(select(PersonWritebackCandidate)).one()
                assert row.attempts == 1 and row.retry_at > time.time()
                row.retry_at = 1
    claim, = h.store.list_uncertain_person_fact_claims(ME)
    assert claim["value_text"] == "喜欢航海" and claim["stability"] == "uncertain"


async def test_old_snapshot_keeps_proven_statements_without_rewriting_historical_rows(h: Host) -> None:
    from maibot_mcp.memory.a_memorix.core.utils.profile_text import build_structured_profile_text

    h.say(ME, "我擅长编织。", "old")
    key = h.store.add_paragraph(
        "擅长编织", source="person_fact:" + ME,
        metadata={"person_ids": [ME], "platform": "qq", "chat_id": GROUP, "evidence_message_ids": ["old"]},
    )
    h.store.upsert_person_profile_snapshot(
        ME, build_structured_profile_text(
            person_id=ME, primary_name="同名", stable_facts=["擅长编织", "别人的群聊经历"],
            uncertain_notes=["无来源的编织猜测"], interaction_preferences=["相似名称推断"],
        ), evidence_ids=[key], source_note="memory_ingest",
    )
    h.store.upsert_fact_claim(scope_type="person", scope_id=ME, value_text="人工保留配色", fact_key="配色",
                              authority="manual")
    snapshot = h.store.get_latest_person_profile_snapshot(ME)
    paragraph = h.store.get_paragraph(key)
    first = (await h.injected(h.event("聊聊编织")))[ME]
    assert all(value in first for value in ["擅长编织", "明确事实保留", "人工保留配色"])
    assert not any(value in first for value in ["群聊经历", "无来源", "相似名称"])
    assert "擅长编织" not in (await h.injected(h.event("还有编织", sid=PRIVATE)))[ME]
    assert not (await h.service.get_person_profile("同名", session_id=GROUP)).get("summary")
    assert h.store.get_latest_person_profile_snapshot(ME) == snapshot and h.store.get_paragraph(key) == paragraph
    h.store.mark_as_deleted([key], "paragraph", reason="test")
    assert "擅长编织" not in (await h.injected(h.event("聊聊编织")))[ME]


async def test_invalid_or_revoked_message_never_verifies_a_candidate(h: Host) -> None:
    h.say(ME, "我喜欢雕刻。", "twice")
    h.say(PEER, "我喜欢雕刻。", "twice")
    h.claim(ME, "喜欢雕刻", "twice")
    h.say(ME, "我喜欢雕刻松木。", "forward", segments_json='[{"type":"forward"}]')
    h.claim(ME, "喜欢雕刻松木", "forward")
    h.say(ME, "我喜欢雕刻树根。", "bot", is_self=True)
    h.claim(ME, "喜欢雕刻树根", "bot")
    h.say(ME, "我喜欢雕刻砖。", "quoted", reply_to_msg_id="reply")
    h.claim(ME, "喜欢雕刻砖", "quoted")
    h.say(ME, "我喜欢雕刻肥皂。", "actual")
    h.claim(ME, "喜欢雕刻肥皂", "actual")
    assert LABEL not in (await h.injected(h.event("雕刻", domain="example_game")))[ME]
    out = (await h.injected(h.event("雕刻")))[ME]
    assert out.count("喜欢雕刻") == 1 and "肥皂" in out
    h.cfg.config.memory.chat_filter.enabled = True
    h.cfg.config.memory.chat_filter.chats = [GROUP]
    assert not await h.injected(h.event("雕刻"))
    assert not (await h.service.get_person_profile(ME, session_id=GROUP)).get("summary")



async def test_document_extraction_tracks_source_across_agents_without_auto_confirmation(
    h: Host, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await h.learning.enqueue_memory_extract_text(text="来源材料\n同名昨天说喜欢潜水。", session_id=GROUP)
    tasks, _ = await h.learning.claim_tasks(grant_id="local", task_types=["memory_extract"])
    task, = tasks["tasks"]
    with h.db.session(auto_commit=False) as session:
        record = session.exec(select(BackgroundTaskRecord)).one()
        payload = json.loads(record.payload_json)
    evidence = {"person_id": ME, "nickname": "同名", "fact": "喜欢潜水", "source_line": 2}
    captured = []

    async def answer(name: Any, messages: Any, **kwargs: Any) -> str:
        captured.append(str(messages))
        return json.dumps({"person_facts": [evidence]})

    monkeypatch.setattr(h.learning.codex_pool, "chat_completion", answer)
    monkeypatch.setattr(h.learning._llm, "chat_completion", answer)
    monkeypatch.setattr(h.learning._quota_fallback, "send_turn_checked", answer)
    for output in (
        await h.learning._execute_api_task(record, payload, "token", "memory"),
        await h.learning._execute_api_task(record, payload, "token", "memory", h.learning.codex_pool),
        await h.learning._execute_task_via_agy_fallback(object(), record, payload, "token"),
    ):
        assert output["person_facts"] == [evidence]
    assert len(captured) == 3 and all("source_line" in t and "喜欢潜水" in t for t in captured)
    assert "source_line" in tasks["submit_instructions"].split("- memory_extract:")[1]
    receipt = await h.learning.submit_results(grant_id="local", results=[{
        "task_id": task["task_id"], "lease_token": task["lease_token"],
        "person_facts": [evidence, {**evidence, "source_line": 1}, {**evidence, "fact": "捏造"}],
    }])
    assert receipt["receipts"][0]["person_facts_stored"] == 1
    claim, = h.store.list_uncertain_person_fact_claims(ME)
    proof, = h.store.get_fact_evidence(claim["claim_id"])
    assert proof["evidence_id"] == task["task_id"] and proof["metadata"]["source_line"] == 2
    assert "潜水" not in str(await h.injected(h.event("潜水")))
    assert "潜水" not in str(await h.service.get_person_profile(ME, session_id=GROUP))
    with h.db.session() as session:
        assert not session.exec(select(PersonWritebackCandidate)).first()



async def test_legacy_chat_results_can_only_use_unique_verbatim_source(h: Host) -> None:
    h.say(ME, "我喜欢摄影。", "u1")
    h.say(PEER, "我喜欢摄影。", "u2")
    h.say(ME, "我喜欢排球。", "u3")
    assert await h.learning.scan_and_enqueue_chat_windows() == 1
    bundle, _ = await h.learning.claim_tasks(grant_id="local", task_types=["chat_learn"])
    task, = bundle["tasks"]
    result = await h.learning.submit_results(grant_id="local", results=[{
        "task_id": task["task_id"], "lease_token": task["lease_token"],
        "person_facts": [{"person_id": ME, "fact": term} for term in ("喜欢摄影", "喜欢排球")],
    }])
    assert result["receipts"][0]["person_facts_stored"] == 1
    assert "喜欢摄影" not in str(await h.injected(h.event("摄影")))
    assert "喜欢排球" in str(await h.injected(h.event("排球")))


async def test_bad_evidence_does_not_lose_authoritative_facts_or_contaminate_other_speakers(h: Host) -> None:
    h.say(ME, "我喜欢枫叶。", "m1")
    h.claim(ME, "喜欢枫叶", "m1")
    h.say(PEER, "我喜欢摄影。", "m2")
    h.claim(PEER, "喜欢摄影", "m2")
    mixed = await h.injected(h.event("摄影", ME), h.event("枫叶", PEER))
    assert "喜欢摄影" not in str(mixed) and "喜欢枫叶" not in str(mixed)
    candidates = await h.injected(h.event("枫叶", ME), h.event("摄影", PEER))
    assert "喜欢枫叶" in candidates[ME] and "摄影" not in candidates[ME]
    assert "喜欢摄影" in candidates[PEER] and "枫叶" not in candidates[PEER]
    with h.db.session() as session:
        row = session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "m1")).one()
        row.segments_json = "{"
        session.add(row)
    safe = await h.injected(h.event("枫叶", ME), h.event("摄影", PEER))
    assert safe[ME] == "明确事实保留" and "喜欢摄影" in safe[PEER]



async def test_forced_snapshot_does_not_promote_old_claims_or_trust_another_author(h: Host) -> None:
    h.say(PEER, "我喜欢横笛。", "x")
    h.claim(ME, "喜欢横笛", "x")
    h.say(ME, "我喜欢竹笛。", "y")
    h.claim(ME, "喜欢竹笛", "y")
    h.store.upsert_fact_claim(scope_type="person", scope_id=ME, value_text="已确认学过乐理", fact_key="theory",
                              authority="manual")
    h.store.upsert_fact_claim(scope_type="person", scope_id=ME, value_text="无证据的室内乐经历", fact_key="auto",
                              authority="summary_derived")
    assert h.service.kernel is not None
    profile = await h.service.kernel.refresh_person_profile(person_id=ME)
    assert "已确认学过乐理" in profile["profile_text"]
    assert "横笛" not in str(profile) and "室内乐" not in str(profile)
    assert "喜欢竹笛" in profile["profile_text"].split("## 不确定信息")[1]
    assert "喜欢竹笛" not in profile["profile_text"].split("## 不确定信息")[0]
    with h.db.session() as session:
        row = session.exec(select(MessageRecord).where(MessageRecord.platform_msg_id == "y")).one()
        row.recalled = True
        session.add(row)
    refreshed = await h.service.kernel.memory_profile_admin(action="query", person_id=ME, context_text="乐器竹笛")
    assert "竹笛" not in str(refreshed) and "已确认学过乐理" in refreshed["profile_text"]
