"""Comprehensive tests covering Category 2 MaiBot alignment items C1-C5."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlmodel import select

import asyncio
import httpx
import json
import logging
import os
import pytest
import time

from maibot_mcp.core.config import (
    CommandPermissionConfig,
    ConfigManager,
    MemoryFilterConfig,
    MemoryRetrievalFilterConfig,
    MemorySubtypeFilterConfig,
)
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.event_loop_watchdog import EventLoopLagWatchdog, start_watchdog
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import cleanup_old_logs, setup_logging
from maibot_mcp.core.maibot_importer import parse_maibot_bot_config_toml
from maibot_mcp.core.models import (
    BackgroundTaskRecord,
    EmojiRecord,
    MessageRecord,
    ReasoningTraceRecord,
)
from maibot_mcp.emoji.manager import EmojiManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.learning.service import LearningService
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.files import ChatFileManager, validate_download_url
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.memory.a_memorix.core.storage.metadata_identity import is_valid_identity_alias
from maibot_mcp.memory.a_memorix.core.storage.metadata_store import MetadataStore
from maibot_mcp.memory.a_memorix.core.utils.person_profile_service import PersonProfileService
from maibot_mcp.memory.host_ports import bind_host_ports, global_config as host_global_config, unbind_host_ports
from maibot_mcp.memory.service import MemoryService
from maibot_mcp.onebot.models import InboundEvent, make_session_id
from maibot_mcp.webui.app import create_webui_app


class _StubOneBot:
    def __init__(self) -> None:
        self.bot_qq = "3000000001"
        self.sent: List[Dict[str, Any]] = []
        self._seq = 0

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
        self._seq += 1
        mid = f"m_{self._seq}"
        self.sent.append(
            {
                "message_id": mid,
                "chat_type": chat_type,
                "target_id": target_id,
                "text": text,
                "quote_msg_id": quote_msg_id,
                "is_emoji": is_emoji,
            }
        )
        return {"message_id": mid, "segments": [{"type": "text", "data": {"text": text}}]}


def _make_event(
    *,
    session_id: str,
    sender_id: str = "10001",
    sender_name: str = "小明",
    text: str = "你好",
    msg_id: str = "in_1",
    is_at_bot: bool = False,
    segments: Optional[List[Dict[str, Any]]] = None,
    display_name: str = "测试群聊",
    account_id: str = "3000000001",
) -> InboundEvent:
    platform, chat_type, target_id = session_id.split(":", 2)
    now = time.time()
    return InboundEvent(
        event_kind="message",
        session_id=session_id,
        platform=platform,
        chat_type=chat_type,
        target_id=target_id,
        display_name=display_name,
        account_id=account_id,
        platform_msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_card="",
        is_self=False,
        is_at_bot=is_at_bot,
        reply_to_msg_id="",
        plain_text=text,
        pure_text=text,
        segments=segments if segments is not None else [{"type": "text", "data": {"text": text}}],
        timestamp=now,
        received_at=now,
    )


# ---------------------------------------------------------------------------
# C1 & C2: filter.retrieval + dynamic integration host ports + deep tuning
# ---------------------------------------------------------------------------


def test_c1_c2_memory_kernel_config_and_dynamic_host_ports(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.memory.chat_filter = MemoryFilterConfig(
        enabled=True,
        mode="blacklist",
        chats=["qq:group:999"],
        retrieval=MemoryRetrievalFilterConfig(
            chat_stream=MemorySubtypeFilterConfig(enabled=True, mode="blacklist", chats=["qq:group:111"]),
            chat_summary=MemorySubtypeFilterConfig(enabled=True, mode="whitelist", chats=["qq:group:222"]),
            episode=MemorySubtypeFilterConfig(enabled=False, mode="blacklist", chats=["qq:private:333"]),
        ),
    )
    cfg.memory.embedding_runtime_train_threshold = 8000
    cfg.memory.retrieval_ppr_alpha = 0.65
    cfg.memory.retrieval_sparse_mode = "hybrid"
    cfg.memory.retrieval_sparse_tokenizer_mode = "char_2gram"
    cfg.memory.person_profile_refresh_debounce_seconds = 180
    cfg.memory.person_profile_max_refresh_per_cycle = 15
    cfg.memory.evolution_access_reinforcement_cooldown_minutes = 45
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    llm = OpenAICompatClient(cm)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    ms = MemoryService(config_manager=cm, db=db, llm_client=llm, focus_manager=fm, image_pipeline=img_pipe)

    kcfg = ms._build_kernel_config()
    assert kcfg["filter"]["retrieval"]["chat_stream"] == {
        "enabled": True,
        "mode": "blacklist",
        "chats": ["stream:qq:group:111", "group:111"],
    }
    assert kcfg["filter"]["retrieval"]["chat_summary"] == {
        "enabled": True,
        "mode": "whitelist",
        "chats": ["stream:qq:group:222", "group:222"],
    }
    assert kcfg["filter"]["retrieval"]["episode"]["chats"] == ["stream:qq:private:333", "private:333"]
    assert kcfg["embedding"]["runtime_train_threshold"] == 8000
    assert kcfg["retrieval"]["ppr_alpha"] == pytest.approx(0.65)
    assert kcfg["retrieval"]["sparse"]["mode"] == "hybrid"
    assert kcfg["retrieval"]["sparse"]["tokenizer_mode"] == "char_2gram"
    assert kcfg["person_profile"]["refresh_debounce_seconds"] == 180
    assert kcfg["person_profile"]["max_refresh_per_cycle"] == 15
    assert kcfg["memory"]["access_reinforcement_cooldown_minutes"] == 45

    # Dynamic host_ports integration view reflects live config changes without rebinding
    bind_host_ports(config_manager=cm, db=db, llm_client=llm)
    try:
        assert host_global_config.a_memorix.integration.fuzzy_modify_enabled is False
        assert host_global_config.a_memorix.integration.feedback_correction_enabled is False

        cfg2 = cm.config
        cfg2.memory.fuzzy_modify_enabled = True
        cfg2.memory.fuzzy_modify_confirm_threshold = 0.78
        cfg2.memory.feedback_correction_enabled = True
        cfg2.memory.feedback_correction_window_hours = 24.0
        cfg2.memory.feedback_correction_max_feedback_messages = 17
        cm.save_sync(cfg2)

        assert host_global_config.a_memorix.integration.fuzzy_modify_enabled is True
        assert host_global_config.a_memorix.integration.fuzzy_modify_confirm_threshold == pytest.approx(0.78)
        assert host_global_config.a_memorix.integration.feedback_correction_enabled is True
        assert host_global_config.a_memorix.integration.feedback_correction_window_hours == pytest.approx(24.0)
        assert host_global_config.a_memorix.integration.feedback_correction_max_feedback_messages == 17
        assert host_global_config.a_memorix.integration.feedback_correction_max_messages == 17
    finally:
        unbind_host_ports()
    db.close()


def test_c1_c5_maibot_importer_maps_category2_fields() -> None:
    toml_src = """
[log]
log_level = "DEBUG"
log_file_max_bytes = 20971520
max_log_files = 15
log_cleanup_days = 45
suppress_libraries = ["httpx", "custom_noisy_lib"]
event_loop_watchdog_enabled = true
event_loop_watchdog_warn_seconds = 0.75

[chat]
creative_mode = true

[debug]
save_reasoning_trace = true
reasoning_trace_limit = 350

[visual.image_cache_cleanup]
no_file_result_retention_days = 60

[emoji.cache_cleanup]
no_file_record_retention_days = 45

[files]
max_concurrent_transfers = 8
trusted_download_origins = ["http://127.0.0.1:3000"]

[plugin]
command_require_self_mention = false
silent_permission_denied = false
disabled_commands = ["core.clear"]

[plugin.command_permissions."core.clear"]
allow_users = ["qq:1000000001"]
allow_chats = ["qq:group:2000000001"]

[a_memorix.filter.retrieval.chat_stream]
enabled = true
mode = "blacklist"
chats = ["qq:group:100"]

[a_memorix.filter.retrieval.chat_summary]
enabled = true
mode = "whitelist"
chats = ["qq:group:200"]

[a_memorix.embedding]
runtime_train_threshold = 9000

[a_memorix.retrieval]
ppr_alpha = 0.7

[a_memorix.retrieval.sparse]
mode = "fallback_only"
tokenizer_mode = "jieba"

[a_memorix.person_profile]
refresh_debounce_seconds = 240
max_refresh_per_cycle = 12

[a_memorix.memory]
access_reinforcement_cooldown_minutes = 90

[a_memorix.integration]
fuzzy_modify_enabled = true
fuzzy_modify_candidate_limit = 35
feedback_correction_enabled = true
feedback_correction_window_hours = 24.0
"""
    patch, imported, _ = parse_maibot_bot_config_toml(toml_src)
    assert patch["server"]["log_file_max_bytes"] == 20971520
    assert patch["server"]["max_log_files"] == 15
    assert patch["server"]["log_cleanup_days"] == 45
    assert "custom_noisy_lib" in patch["server"]["suppress_libraries"]
    assert patch["server"]["event_loop_watchdog_warn_seconds"] == pytest.approx(0.75)
    assert patch["server"]["reasoning_trace_limit"] == 350
    assert patch["reply_timing"]["creative_mode"] is True
    assert patch["visual"]["no_file_result_retention_days"] == 60
    assert patch["learning"]["emoji_no_file_record_retention_days"] == 45
    assert patch["files"]["max_concurrent_transfers"] == 8
    assert patch["files"]["trusted_download_origins"] == ["http://127.0.0.1:3000"]
    assert patch["modules"]["command_require_self_mention"] is False
    assert patch["modules"]["silent_permission_denied"] is False
    assert patch["modules"]["disabled_commands"] == ["core.clear"]
    assert patch["modules"]["command_permissions"]["core.clear"]["allow_users"] == ["qq:1000000001"]
    assert patch["memory"]["chat_filter"]["retrieval"]["chat_stream"]["chats"] == ["qq:group:100"]
    assert patch["memory"]["chat_filter"]["retrieval"]["chat_summary"]["mode"] == "whitelist"
    assert patch["memory"]["embedding_runtime_train_threshold"] == 9000
    assert patch["memory"]["retrieval_ppr_alpha"] == pytest.approx(0.7)
    assert patch["memory"]["retrieval_sparse_mode"] == "fallback_only"
    assert patch["memory"]["retrieval_sparse_tokenizer_mode"] == "jieba"
    assert patch["memory"]["person_profile_refresh_debounce_seconds"] == 240
    assert patch["memory"]["person_profile_max_refresh_per_cycle"] == 12
    assert patch["memory"]["evolution_access_reinforcement_cooldown_minutes"] == 90
    assert patch["memory"]["fuzzy_modify_enabled"] is True
    assert patch["memory"]["fuzzy_modify_candidate_limit"] == 35
    assert patch["memory"]["feedback_correction_enabled"] is True
    assert patch["memory"]["feedback_correction_window_hours"] == pytest.approx(24.0)
    assert len(imported) == 7


# ---------------------------------------------------------------------------
# C3: ReasoningTraceRecord + Live Chat Monitor REST APIs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c3_reasoning_traces_and_monitor_endpoints(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.server.save_reasoning_trace = True
    cfg.server.reasoning_trace_limit = 60
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.reply_timing.private_debounce_mode = "off"
    cfg.reply_timing.group_dynamic_gate_enabled = False
    cfg.post_process.typing_speed = 0.0
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = _StubOneBot()
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    grant, _ = grants.create_grant_sync(name="monitor_test", focus_group_id="default")
    protocol = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,  # type: ignore[arg-type]
        image_pipeline=img_pipe,
    )
    mcp_srv = McpHttpServer(config_manager=cm, grants=grants, protocol_service=protocol)
    app = create_webui_app(
        config_manager=cm,
        db=db,
        onebot=snow,  # type: ignore[arg-type]
        focus_manager=fm,
        grants=grants,
        mcp_server=mcp_srv,
        watchdog_status_getter=lambda: {
            "loop_name": "main",
            "enabled": True,
            "interval_seconds": 1.0,
            "warn_threshold_seconds": 0.5,
            "lag_count": 2,
            "max_lag_seconds": 0.91,
            "last_lag_seconds": 0.72,
            "last_lag_at": time.time(),
            "started_at": time.time(),
            "recent_lags": [],
        },
    )

    sid = make_session_id("private", "777888")
    await fm.ingest_event(
        _make_event(session_id=sid, sender_id="777888", sender_name="测试好友", text="在吗看看监控", display_name="测试好友的私聊")
    )

    cancel = asyncio.Event()
    wait_res = await protocol.call_tool(
        grant=grant,
        name="wait_events",
        arguments={"timeout_seconds": 2.0},
        cancel_event=cancel,
    )
    wait_data = json.loads(wait_res[0].text)  # type: ignore[union-attr]
    batch_id = wait_data["batch_id"]

    await protocol.call_tool(
        grant=grant,
        name="stage_batch_notes",
        arguments={"batch_id": batch_id, "session_id": sid, "chat_anlyze": "好友打招呼测试", "reply_style": "简短表达"},
        cancel_event=cancel,
    )
    exec_res = await protocol.call_tool(
        grant=grant,
        name="execute_reply",
        arguments={"batch_id": batch_id, "session_id": sid, "text": "在的呀，监控一切正常", "wait_after_send": False},
        cancel_event=cancel,
    )
    exec_data = json.loads(exec_res[0].text)  # type: ignore[union-attr]
    assert exec_data["ok"] is True

    # Verify traces persisted across wait_events -> stage_batch_notes -> execute_reply
    with db.session(auto_commit=False) as session:
        traces = list(session.exec(select(ReasoningTraceRecord).order_by(ReasoningTraceRecord.id.asc())).all())  # type: ignore[union-attr]
    stages = [t.stage for t in traces]
    assert "wait_events" in stages
    assert "stage_batch_notes" in stages
    assert "execute_reply" in stages
    exec_trace = next(t for t in traces if t.stage == "execute_reply")
    assert exec_trace.latency_ms is not None and exec_trace.latency_ms >= 0

    # Verify WebUI monitor APIs + real display_name + watchdog status
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1",
        headers={"Authorization": f"Bearer {app.state.webui_auth.token}"},
    ) as client:
        st_resp = await client.get("/api/status")
        assert st_resp.status_code == 200
        st_body = st_resp.json()
        assert st_body["watchdog"]["lag_count"] == 2
        assert st_body["stats"]["traces"] >= 3

        chats_resp = await client.get("/api/monitor/chats")
        assert chats_resp.status_code == 200
        chats_body = chats_resp.json()
        assert chats_body["save_reasoning_trace"] is True
        chat_item = next(c for c in chats_body["items"] if c["session_id"] == sid)
        assert chat_item["display_name"] == "测试好友的私聊"
        assert chat_item["trace_count"] >= 3

        tl_resp = await client.get(f"/api/monitor/chats/{sid}/timeline")
        assert tl_resp.status_code == 200
        tl_body = tl_resp.json()
        assert tl_body["chat"]["display_name"] == "测试好友的私聊"
        assert len(tl_body["messages"]) >= 2
        assert any(t["stage"] == "execute_reply" for t in tl_body["traces"])

        tr_resp = await client.get("/api/monitor/traces", params={"stage": "execute_reply"})
        assert tr_resp.status_code == 200
        assert len(tr_resp.json()["items"]) == 1

        del_resp = await client.delete("/api/monitor/traces", params={"session_id": sid})
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] >= 3

    # Verify bounded pruning respects reasoning_trace_limit (min 50)
    cfg3 = cm.config
    cfg3.server.reasoning_trace_limit = 50
    cm.save_sync(cfg3)
    for idx in range(58):
        protocol._record_trace_sync(
            session_id=sid,
            display_name="测试好友的私聊",
            stage="plan_reply",
            action="silence",
            summary=f"row-{idx}",
        )
    with db.session(auto_commit=False) as session:
        remaining = list(session.exec(select(ReasoningTraceRecord)).all())
    assert len(remaining) == 50
    assert any(r.summary == "row-57" for r in remaining)

    await fm.stop_all()
    db.close()


# ---------------------------------------------------------------------------
# C4: EventLoopLagWatchdog + Logging + Files SSRF/Concurrency + Retention
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c4_event_loop_watchdog_detects_stall(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="maibot_mcp.event_loop_watchdog")
    wd, task = start_watchdog("test_loop", enabled=True, warn_threshold_seconds=0.05, interval_seconds=0.1)
    assert isinstance(wd, EventLoopLagWatchdog)
    assert task is not None
    try:
        await asyncio.sleep(0.02)
        time.sleep(0.18)  # intentionally block loop briefly to trigger watchdog
        await asyncio.sleep(0.15)
        st = wd.status()
        assert st["lag_count"] >= 1
        assert st["max_lag_seconds"] >= 0.05
        assert any("事件循环卡顿: loop=test_loop" in rec.message for rec in caplog.records)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_c4_logging_cleanup_and_suppress_libraries(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    old_rotated = log_dir / "maibot-mcp.log.1"
    old_rotated.write_text("old", encoding="utf-8")
    old_ts = time.time() - 40 * 86400
    os.utime(old_rotated, (old_ts, old_ts))

    fresh_rotated = log_dir / "maibot-mcp.log.2"
    fresh_rotated.write_text("fresh", encoding="utf-8")

    setup_logging(
        log_dir,
        level="INFO",
        max_bytes=2 * 1024 * 1024,
        backup_count=5,
        cleanup_days=30,
        suppress_libraries=["my_noisy_sdk_test"],
    )
    assert not old_rotated.exists()
    assert fresh_rotated.exists()
    assert logging.getLogger("my_noisy_sdk_test").level == logging.WARNING
    assert cleanup_old_logs(log_dir, 0) == 0


def test_c4_files_trusted_origins_and_concurrency_cap(tmp_path: Path) -> None:
    # Private/loopback blocked unless explicitly listed in trusted_download_origins
    with pytest.raises(PermissionError):
        validate_download_url("http://127.0.0.1:3000/file.txt", [])
    with pytest.raises(PermissionError):
        validate_download_url("http://192.168.1.10/a.bin", [])
    with pytest.raises(PermissionError):
        validate_download_url("http://localhost:8080/x", [])
    with pytest.raises(ValueError):
        validate_download_url("http://user:pass@example.com/a.bin", [])

    assert validate_download_url("http://127.0.0.1:3000/file.txt", ["http://127.0.0.1:3000"]) is True
    assert validate_download_url("https://8.8.8.8/public.txt", []) is False

    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.files.max_concurrent_transfers = 2
    cm.save_sync(cfg)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = ChatFileManager(config_manager=cm, db=db, onebot=_StubOneBot())  # type: ignore[arg-type]

    assert fm.try_acquire_transfer() is True
    assert fm.try_acquire_transfer() is True
    assert fm.try_acquire_transfer() is False
    assert fm.active_transfers == 2
    fm.release_transfer()
    fm.release_transfer()
    assert fm.active_transfers == 0
    db.close()


@pytest.mark.asyncio
async def test_c4_no_file_retention_cleanup(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.visual.no_file_result_retention_days = 7
    cfg.learning.emoji_no_file_record_retention_days = 5
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    llm = OpenAICompatClient(cm)
    fm = FocusManager(cm, db)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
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

    old_ts = time.time() - 10 * 86400
    with db.session() as session:
        # Missing-file unregistered emoji older than 5 days -> should be cleaned
        session.add(
            EmojiRecord(
                emoji_hash="missing_old_emoji",
                file_path=str(tmp_path / "does_not_exist.gif"),
                is_registered=False,
                is_banned=False,
                created_at=old_ts,
            )
        )
        # Missing-file completed image_caption older than 7 days -> should be cleaned
        session.add(
            BackgroundTaskRecord(
                task_id="tsk_old_img",
                task_type="image_caption",
                session_id="qq:group:1",
                dedup_key="img_cap:old:1",
                status="COMPLETED",
                payload_json=json.dumps({"local_path": str(tmp_path / "gone.jpg")}),
                created_at=old_ts,
                updated_at=old_ts,
            )
        )

    res = await ls.run_cache_cleanup_now()
    assert res["emojis_removed"] == 1
    assert res["image_results_removed"] == 1
    db.close()


# ---------------------------------------------------------------------------
# C5: Built-in /clear command permissions & creative_mode prompt wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_c5_command_permissions_and_creative_mode(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.reply_timing.group_dynamic_gate_enabled = False
    cfg.modules.clear_context_enabled = True
    cfg.modules.command_require_self_mention = True
    cfg.modules.silent_permission_denied = False
    cfg.modules.clear_context_admin_users = ["90001"]
    cfg.modules.command_permissions = {
        "core.clear": CommandPermissionConfig(
            allow_users=["qq:90002"],
            allow_chats=["qq:group:55555"],
        )
    }
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    denied_calls: List[str] = []

    async def _on_denied(ev: InboundEvent, msg: str) -> None:
        denied_calls.append(f"{ev.sender_id}:{msg}")

    fm.set_command_denied_hook(_on_denied)
    sid_other = make_session_id("group", "44444")
    sid_allowed_chat = make_session_id("group", "55555")

    # 1. @other /clear -> NOT treated as command for bot (command_require_self_mention=True)
    ev_at_other = _make_event(
        session_id=sid_other,
        sender_id="90001",
        text="/clear",
        msg_id="m_at_other",
        is_at_bot=False,
        segments=[{"type": "at", "data": {"qq": "88888"}}, {"type": "text", "data": {"text": " /clear"}}],
    )
    await fm.ingest_event(ev_at_other)
    assert ev_at_other.clear_context_marker is False
    assert ev_at_other.is_command is False

    # 2. Unauthorized user sends /clear -> intercepted as command, denial notice sent, NOT marker
    ev_denied = _make_event(session_id=sid_other, sender_id="77777", text="/clear", msg_id="m_denied")
    await fm.ingest_event(ev_denied)
    assert ev_denied.is_command is True
    assert ev_denied.clear_context_marker is False
    assert len(denied_calls) == 1
    assert "你没有权限使用此命令。" in denied_calls[0]

    # 3. User listed in command_permissions["core.clear"].allow_users -> ALLOWED
    ev_rule_user = _make_event(session_id=sid_other, sender_id="90002", text="/clear", msg_id="m_ok_user")
    await fm.ingest_event(ev_rule_user)
    assert ev_rule_user.clear_context_marker is True

    # 4. Any user in command_permissions["core.clear"].allow_chats -> ALLOWED (OR semantics)
    ev_rule_chat = _make_event(session_id=sid_allowed_chat, sender_id="77777", text="/clear", msg_id="m_ok_chat")
    await fm.ingest_event(ev_rule_chat)
    assert ev_rule_chat.clear_context_marker is True

    # 5. disabled_commands = ["core.clear"] -> treated as normal message (no marker, no denial)
    cfg2 = cm.config
    cfg2.modules.disabled_commands = ["core.clear"]
    cm.save_sync(cfg2)
    ev_disabled = _make_event(session_id=sid_other, sender_id="90001", text="/clear", msg_id="m_disabled")
    await fm.ingest_event(ev_disabled)
    assert ev_disabled.clear_context_marker is False
    assert ev_disabled.is_command is False

    # 6. creative_mode toggles prompt_version and chat_prompt hint
    ver_off = cm.config.prompt_version()
    prompt_off = McpProtocolService._build_chat_prompt(cm.config)
    assert prompt_off["reply_timing"]["creative_mode"] is False
    assert prompt_off["reply_timing"]["creative_mode_hint"] == ""

    cfg3 = cm.config
    cfg3.reply_timing.creative_mode = True
    cm.save_sync(cfg3)
    ver_on = cm.config.prompt_version()
    prompt_on = McpProtocolService._build_chat_prompt(cm.config)
    assert ver_on != ver_off
    assert prompt_on["reply_timing"]["creative_mode"] is True
    assert "创造模式已开启" in prompt_on["reply_timing"]["creative_mode_hint"]

    with db.session(auto_commit=False) as session:
        markers = list(
            session.exec(select(MessageRecord).where(MessageRecord.clear_context_marker == True)).all()  # noqa: E712
        )
    assert len(markers) == 2

    await fm.stop_all()
    db.close()


@pytest.mark.asyncio
async def test_person_identity_alias_filter_and_profile_refresh_skips_invalid(tmp_path: Path) -> None:
    for bad in ("", "   ", "?", "？", "???", ".", "未知", "unknown"):
        assert is_valid_identity_alias(bad) is False
    for good in ("玖", "桂", "🖱️", "🍒ᗜ‸ᗜ🍒", "꧁绿♛叶꧂", "echo", "小舟同学"):
        assert is_valid_identity_alias(good) is True

    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    llm = OpenAICompatClient(cm)
    bind_host_ports(config_manager=cm, db=db, llm_client=llm)

    meta = MetadataStore(data_dir=tmp_path / "meta")
    meta.connect()
    try:
        ident = meta.observe_person_identity(
            person_id="qq:1000000001",
            platform="qq",
            user_id="1000000001",
            aliases=["?", "   ", "小舟同学", "."],
            group_id="2000000001",
        )
        assert "?" not in ident["aliases"]
        assert "." not in ident["aliases"]
        assert "小舟同学" in ident["aliases"]

        # Simulate legacy migrated '?' row in person_identity_aliases and verify sanitizer removes it
        with meta.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO person_identity_aliases(person_id, alias, group_id, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                ("qq:1000000001", "?", "2000000001", 1.0, 1.0),
            )
            conn.execute(
                "INSERT INTO person_identity_aliases(person_id, alias, group_id, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)",
                ("qq:1000000001", "???", "2000000001", 1.0, 1.0),
            )

        queried_aliases: List[str] = []

        class _StubRetriever:
            async def retrieve(self, query: str, top_k: int = 4) -> List[Any]:
                _ = top_k
                queried_aliases.append(query)
                return []

        svc = PersonProfileService(metadata_store=meta, retriever=_StubRetriever())  # type: ignore[arg-type]
        profile = await svc.query_person_profile(person_id="qq:1000000001", force_refresh=True)
        assert profile["success"] is True
        assert "?" not in queried_aliases
        assert "???" not in queried_aliases
        assert "小舟同学" in queried_aliases

        purged = MemoryService._sanitize_identity_aliases_sync(meta)
        assert purged == 2
        with meta.transaction(immediate=False) as conn:
            rem = [
                r[0]
                for r in conn.execute(
                    "SELECT alias FROM person_identity_aliases WHERE person_id = 'qq:1000000001'"
                ).fetchall()
            ]
        assert "?" not in rem
        assert "???" not in rem
        assert "小舟同学" in rem
    finally:
        meta.close()
        unbind_host_ports()
        db.close()


def test_list_person_profile_fact_claims_does_not_starve_later_sections(tmp_path: Path) -> None:
    meta = MetadataStore(data_dir=tmp_path)
    meta.connect()
    try:
        person_id = "qq:1000000001"
        for i in range(110):
            meta.upsert_fact_claim(
                scope_type="person",
                scope_id=person_id,
                fact_key=f"statement:bulk_{i:03d}",
                value_text=f"稳定事实 {i}",
                profile_section="stable_facts",
                authority="direct_user",
                stability="stable",
            )
        manual_pref = meta.upsert_fact_claim(
            scope_type="person",
            scope_id=person_id,
            fact_key="preference:manual_rule",
            value_text="手工设置的相处偏好",
            profile_section="interaction_preferences",
            authority="manual",
            stability="stable",
        )
        direct_pref = meta.upsert_fact_claim(
            scope_type="person",
            scope_id=person_id,
            fact_key="preference:direct_rule",
            value_text="用户直接表达的相处偏好",
            profile_section="interaction_preferences",
            authority="direct_user",
            stability="stable",
        )

        claims = meta.list_person_profile_fact_claims(person_id, limit=80)
        assert len(claims) == 80
        claim_ids = [item["claim_id"] for item in claims]
        assert manual_pref["claim_id"] in claim_ids
        assert direct_pref["claim_id"] in claim_ids
        # Output order still keeps profile_section order (stable_facts before interaction_preferences)
        sections = [item["profile_section"] for item in claims]
        assert sections.index("stable_facts") < sections.index("interaction_preferences")
        # Within interaction_preferences, manual precedes direct_user
        pref_ids = [item["claim_id"] for item in claims if item["profile_section"] == "interaction_preferences"]
        assert pref_ids == [manual_pref["claim_id"], direct_pref["claim_id"]]
    finally:
        meta.close()


@pytest.mark.asyncio
async def test_resolve_retrieval_scope_materialized_and_off_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from maibot_mcp.memory.a_memorix.core.runtime.models import KernelSearchRequest
    from maibot_mcp.memory.a_memorix.core.runtime.sdk_memory_kernel import SDKMemoryKernel

    kernel = SDKMemoryKernel(
        plugin_root=tmp_path,
        config={
            "storage": {"data_dir": str(tmp_path / "amem")},
            "sparse": {"enabled": True, "mode": "fallback_only"},
            "person_profile": {"enabled": False},
            "image_memory": {"enabled": False},
        },
    )
    await kernel.initialize()
    try:
        assert kernel.metadata_store is not None
        ms = kernel.metadata_store
        now = time.time()
        with ms.transaction(immediate=True) as conn:
            conn.execute(
                "INSERT INTO paragraphs (hash, content, source, metadata, created_at, is_deleted) VALUES (?, ?, ?, ?, ?, 0)",
                ("p_in_scope", "测试群段落内容", "chat_summary:qq:group:1001", '{"chat_id":"qq:group:1001"}', now),
            )
            conn.execute(
                "INSERT INTO paragraphs (hash, content, source, metadata, created_at, is_deleted) VALUES (?, ?, ?, ?, ?, 0)",
                ("p_other", "无关群段落内容", "chat_summary:qq:group:9999", '{"chat_id":"qq:group:9999"}', now),
            )
            conn.execute(
                "INSERT INTO entities (hash, name, created_at, is_deleted) VALUES ('e_ok', '有效实体', ?, 0), ('e_del', '已删实体', ?, 1)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO paragraph_entities (paragraph_hash, entity_hash) VALUES ('p_in_scope', 'e_ok'), ('p_in_scope', 'e_del'), ('p_other', 'e_ok')"
            )
            conn.execute(
                "INSERT INTO relations (hash, subject, predicate, object, source_paragraph, created_at, retention_anchor_at, is_inactive) "
                "VALUES ('r_ok', 'A', '关联', 'B', 'p_in_scope', ?, ?, 0), ('r_off', 'A', '失效', 'C', 'p_in_scope', ?, ?, 1)",
                (now, now, now, now),
            )
            conn.execute(
                "INSERT INTO episodes (episode_id, title, summary, source, created_at, updated_at) VALUES ('ep_1', '标题', '摘要', 'chat_summary:qq:group:1001', ?, ?)",
                (now, now),
            )
            conn.execute(
                "INSERT INTO episode_paragraphs (episode_id, paragraph_hash, position) VALUES ('ep_1', 'p_in_scope', 0)"
            )

        hit_service = kernel._get_search_hit_service()
        orig_resolve = type(hit_service)._resolve_retrieval_scope
        observed_threads: List[int] = []

        def _spy_resolve(svc: Any, chat_id: str, shared_chat_ids: Any = ()) -> Any:
            observed_threads.append(threading.get_ident())
            return orig_resolve(svc, chat_id, shared_chat_ids)

        monkeypatch.setattr(type(hit_service), "_resolve_retrieval_scope", _spy_resolve)

        scope = hit_service._resolve_retrieval_scope("qq:group:1001", ())
        assert scope is not None
        assert scope.paragraph_ids == frozenset({"p_in_scope"})
        assert scope.entity_ids == frozenset({"e_ok"})
        assert scope.relation_ids == frozenset({"r_ok"})
        assert scope.episode_ids == frozenset({"ep_1"})

        observed_threads.clear()
        loop_thread_id = threading.get_ident()
        await kernel.search_memory(KernelSearchRequest(query="测试群", chat_id="qq:group:1001", limit=5))
        assert observed_threads
        assert all(tid != loop_thread_id for tid in observed_threads)
    finally:
        await kernel.shutdown()
