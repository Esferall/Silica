"""Real loopback reconnect across cold application restarts."""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any

from sqlmodel import select

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.models import MessageRecord
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.codecs import decode_message_event
from maibot_mcp.onebot.models import InboundEvent
from test_transport_and_mcp_e2e import MockOneBotServer


def _payload(**overrides: Any) -> dict[str, Any]:
    return {
        "post_type": "message", "message_type": "group",
        "self_id": 888001, "user_id": 12345, "group_id": 555666,
        "message_id": 60001, "time": 1734501234, "sender": {"nickname": "小明"},
        "message": [{"type": "text", "data": {"text": "本机接续测试"}}],
        **overrides,
    }


async def test_cold_reconnect_skips_persisted_frame_before_commands_and_focus(tmp_path: Path) -> None:
    received: list[str] = []
    hook_ids: list[str] = []
    for lap in range(2):
        stub = MockOneBotServer()
        await stub.start()
        cm = ConfigManager(tmp_path)
        cfg = cm.config
        cfg.onebot.enabled = True
        cfg.onebot.bot_qq = "888001"
        cfg.onebot.http_url = f"http://127.0.0.1:{stub.port}"
        cfg.onebot.ws_url = f"ws://127.0.0.1:{stub.port}/ws"
        cfg.onebot.allow_groups = ["555666"]
        cm.save_sync(cfg)
        db = DatabaseManager(tmp_path / "data/app.sqlite3")
        fm = FocusManager(cm, db)
        sentinel = asyncio.Event()

        async def pre(event: InboundEvent) -> None:
            hook_ids.append(event.platform_msg_id)

        async def post(
            event: InboundEvent, *, done: asyncio.Event = sentinel, last: str = "60001" if lap == 0 else "60002",
        ) -> None:
            received.append(event.platform_msg_id)
            if event.platform_msg_id == last:
                done.set()

        fm.register_pre_ingest_hook(pre)
        fm.register_post_ingest_hook(post)
        client = OneBotClient(cm, on_event=fm.ingest_event)
        try:
            await client.start()
            await asyncio.wait_for(stub.ws_connected.wait(), timeout=5)
            await stub.push_event(_payload())
            if lap:
                await stub.push_event(_payload(time=1734501235))
                await stub.push_event(_payload(message_id=60002))
            await asyncio.wait_for(sentinel.wait(), timeout=5)
            with db.session(auto_commit=False) as s:
                stored = sorted(row.timestamp for row in s.exec(select(MessageRecord)).all())
                expected = [1734501234, 1734501234, 1734501235] if lap else [1734501234]
                assert stored == expected
        finally:
            await client.stop()
            await fm.stop_all()
            await stub.stop()
            db.close()
    assert received == hook_ids == ["60001", "60001", "60002"]


async def test_replay_identity_preserves_other_senders_chats_accounts_and_newer_events(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    db = DatabaseManager(tmp_path / "data/app.sqlite3")
    fm = FocusManager(cm, db)

    async def inject(**params: Any) -> None:
        frame = _payload(**params)
        event = decode_message_event(frame, bot_qq=str(frame["self_id"]))
        assert event is not None
        await fm.ingest_event(event)

    try:
        await asyncio.gather(inject(), inject())
        await inject(user_id=77777)
        await inject(group_id=555667)
        await inject(self_id=888002)
        await inject()
        await inject(self_id=888002)
        await inject(self_id=888002, time=1734501298)
        await inject(self_id=888002, time=1734501298, message_id=60002)
        with db.session(auto_commit=False) as s:
            rows = list(s.exec(select(MessageRecord)).all())
            assert len(rows) == 6
            assert sum(r.sender_id == "77777" for r in rows) == 1
            assert sum(r.session_id == "qq:group:555667" for r in rows) == 1
            assert sum(r.timestamp == 1734501298 for r in rows) == 2
            assert sum(r.account_id == "888002" for r in rows) == 3
    finally:
        await fm.stop_all()
        db.close()


async def test_legacy_replay_remains_bound_to_original_bot_after_account_switch(tmp_path: Path) -> None:
    cm = ConfigManager(tmp_path)
    path = tmp_path / "data/app.sqlite3"
    db = DatabaseManager(path)
    fm = FocusManager(cm, db)

    async def inject(manager: FocusManager, account: int, mid: int) -> None:
        event = decode_message_event(_payload(self_id=account, message_id=mid), bot_qq=str(account))
        assert event is not None
        await manager.ingest_event(event)

    try:
        await inject(fm, 888001, 60001)
        await inject(fm, 888001, 60002)
    finally:
        await fm.stop_all()
        db.close()
    with closing(sqlite3.connect(path)) as legacy:
        legacy.execute("ALTER TABLE messages DROP COLUMN account_id")
        legacy.commit()
    dispatched: list[tuple[str, str]] = []

    async def command(event: InboundEvent) -> bool:
        dispatched.append((event.account_id, event.platform_msg_id))
        return False

    for _ in range(2):
        db = DatabaseManager(path)
        fm = FocusManager(cm, db)
        fm.set_plugin_command_hook(command)
        try:
            await inject(fm, 888001, 60001)
            await inject(fm, 888002, 60001)
            await inject(fm, 888002, 60002)
            await inject(fm, 888001, 60002)
            with db.session(auto_commit=False) as s:
                records = list(s.exec(select(MessageRecord)).all())
                assert len(records) == 4
                assert all(r.plain_text == "本机接续测试" for r in records)
                assert sorted(r.account_id for r in records) == ["888001", "888001", "888002", "888002"]
        finally:
            await fm.stop_all()
            db.close()
    assert dispatched == [("888002", "60001"), ("888002", "60002")]
