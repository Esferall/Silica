"""OneBot 11 transport acceptance tests. All network endpoints are loopback fixtures."""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from aiohttp import web

import pytest

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.codecs import decode_message_event, decode_notice_event
from maibot_mcp.onebot.client import OneBotClient, OneBotError
from maibot_mcp.onebot.models import InboundEvent, make_session_id, parse_session_id


def test_session_contract() -> None:
    assert parse_session_id(make_session_id("private", "10001")) == ("qq", "private", "10001")
    assert make_session_id("group", "10001") != make_session_id("private", "10001")
    for malformed in ("qq:group:", "qq:profile:10001", "qq:group:11:22", "private:10001"):
        with pytest.raises(ValueError):
            parse_session_id(malformed)


async def test_offline_lifecycle(tmp_path: Path) -> None:
    manager = ConfigManager(tmp_path)
    received: asyncio.Queue[InboundEvent] = asyncio.Queue()
    client = OneBotClient(manager, on_event=received.put)
    await client.start()
    assert not client.status()["ws_connected"]
    with pytest.raises(OneBotError):
        await client.send_message(chat_type="private", target_id="10001", text="offline")
    assert received.empty()
    await client.stop()
    await client.stop()


def test_decode_message_media_and_notices() -> None:
    source = {
        "post_type": "message",
        "message_type": "group",
        "user_id": 3001,
        "group_id": 4001,
        "self_id": 7001,
        "message_id": -12,
        "sender": {"nickname": "用户", "card": "群昵称"},
        "message": [
            {"type": "at", "data": {"qq": "7001"}},
            {"type": "reply", "data": {"id": "8"}},
            {"type": "text", "data": {"text": "看看"}},
            {"type": "image", "data": {"file": "photo", "sub_type": 0}},
            {"type": "image", "data": {"file": "sticker", "subType": 1, "summary": "笑脸"}},
            {"type": "record", "data": {"file": "demo.silk"}},
            {"type": "file", "data": {"file_id": "doc", "file": "demo.pdf", "file_size": "30"}},
            {"type": "forward", "data": {"id": "record-01"}},
        ],
    }
    event = decode_message_event(source, bot_qq="7001")
    assert event is not None
    assert event.session_id == "qq:group:4001" and event.platform_msg_id == "-12"
    assert event.sender_nickname == "用户" and event.sender_card == "群昵称"
    assert event.is_at_bot and event.mentioned_user_ids == ["7001"]
    assert event.reply_to_msg_id == "8" and event.pure_text == "看看"
    assert "[表情包#1 笑脸]" in event.plain_text and "[语音消息]" in event.plain_text
    assert [img.is_emoji for img in event.images] == [False, True]
    assert event.audios[0].file_id == "demo.silk"
    assert event.files[0].file_name == "demo.pdf" and event.files[0].byte_size == 30
    assert event.forward_ids == ["record-01"]
    assert decode_message_event(source, bot_qq="7002") is None
    cq = decode_message_event(
        {**source, "message": "&#91;CQ:at,qq=all&#93;[CQ:image,file=one&#44;two][CQ:at,qq=7001]"}, bot_qq="7001"
    )
    assert cq is not None and cq.mentioned_user_ids == ["7001"]
    assert cq.images[0].file_id == "one,two" and cq.pure_text == "[CQ:at,qq=all]"
    notice = {**source, "post_type": "notice"}
    recall = decode_notice_event({**notice, "notice_type": "group_recall"}, bot_qq="7001")
    assert recall and recall.reply_to_msg_id == "-12" and recall.is_notify
    poke = decode_notice_event(
        {**notice, "notice_type": "notify", "sub_type": "poke", "target_id": 7001}, bot_qq="7001"
    )
    assert poke and poke.is_at_bot and poke.event_kind == "poke"
    upload = decode_notice_event(
        {**notice, "notice_type": "group_upload", "file": {"name": "plan.txt", "id": "abc", "busid": 7}}, bot_qq="7001"
    )
    assert upload and upload.files[0].file_name == "plan.txt" and upload.files[0].busid == 7


class LocalPeer:
    """Exercise the real HTTP and WebSocket paths. All credentials and accounts are synthetic."""

    def __init__(self) -> None:
        self.connections: asyncio.Queue[web.WebSocketResponse] = asyncio.Queue()
        self.attempts: list[tuple[str, dict[str, Any]]] = []
        self.failed = asyncio.Event()
        self.fail_send_number = 0
        self.sends: list[dict[str, Any]] = []
        self.login_id = 7001

    async def stream(self, request: web.Request) -> web.WebSocketResponse:
        if request.headers.get("Authorization") != "Bearer ws-fixture":
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await self.connections.put(ws)
        async for _ in ws:
            pass
        return ws

    async def action(self, request: web.Request) -> web.Response:
        if request.headers.get("Authorization") != "Bearer http-fixture":
            self.failed.set()
            raise web.HTTPUnauthorized(text="unused sensitive backend trace")
        key = request.match_info["name"]
        args = await request.json()
        self.attempts.append((key, args))
        data: Any = {}
        if key == "get_login_info":
            data = {"user_id": self.login_id, "nickname": "fixture"}
        elif key == "get_friend_list":
            data = [{"user_id": 3001, "nickname": "peer"}]
        elif key == "get_group_list":
            data = [{"group_id": 4001, "group_name": "fixture group"}]
        elif key == "get_record":
            data = {"base64": "YWI="}
        elif key in ("get_group_file_url", "get_file"):
            data = {"url": "https://example.invalid/fixture"}
        elif key == "get_forward_msg":
            data = {
                "messages": [
                    {"sender": {"nickname": "user"}, "message": [{"type": "forward", "data": {"id": "nested"}}]},
                    {"type": "node", "data": {"name": "other", "content": "other node"}},
                ]
            }
        elif key.startswith("send_"):
            self.sends.append(args)
            if len(self.sends) == self.fail_send_number:
                return web.json_response({"status": "failed", "retcode": 42, "message": "private backend trace"})
            data = {"message_id": 8999 + len(self.sends)}
        elif key == "bad_status":
            return web.Response(status=500, text="private backend trace")
        elif key == "malformed":
            return web.Response(text="private backend trace")
        return web.json_response({"status": "ok", "retcode": 0, "data": data})

    @asynccontextmanager
    async def running(self, cm: ConfigManager) -> AsyncIterator[None]:
        app = web.Application()
        app.router.add_get("/events", self.stream)
        app.router.add_post("/{name}", self.action)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            port = runner.addresses[0][1]
            cfg = cm.config.onebot
            cfg.enabled = True
            cfg.http_url = f"http://127.0.0.1:{port}"
            cfg.http_token = "http-fixture"
            cfg.ws_url = f"ws://127.0.0.1:{port}/events"
            cfg.ws_token = "ws-fixture"
            cfg.allow_groups = ["4001"]
            cfg.allow_users = ["3001"]
            cfg.ban_user_ids = ["3002"]
            cfg.reconnect_initial_seconds = 0.2
            yield
        finally:
            await runner.cleanup()

    async def next_ws(self) -> web.WebSocketResponse:
        return await asyncio.wait_for(self.connections.get(), 3)


def _private(msg_id: int, text: str) -> dict[str, Any]:
    return {
        "post_type": "message",
        "message_type": "private",
        "self_id": 7001,
        "user_id": 3001,
        "message_id": msg_id,
        "sender": {"nickname": "peer"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


async def test_reconnect_whitelist_replay_and_reload(tmp_path: Path) -> None:
    cm, peer = ConfigManager(tmp_path), LocalPeer()
    accepted: asyncio.Queue[InboundEvent] = asyncio.Queue()
    async with peer.running(cm):
        client = OneBotClient(cm, on_event=accepted.put)
        try:
            await client.start()
            await client.start()
            ws = await peer.next_ws()
            message = _private(41, "first")
            await ws.send_str("not JSON")
            await ws.send_json({**message, "user_id": 3999})
            await ws.send_json({**message, "self_id": 7002})
            await ws.send_json({**message, "message_type": "group", "group_id": 4002})
            await ws.send_json({**message, "message_type": "group", "group_id": 4001, "user_id": 3002})
            await ws.send_json(message)
            first = await asyncio.wait_for(accepted.get(), 2)
            assert first.session_id == "qq:private:3001" and first.account_id == "7001"
            assert first.platform_msg_id == "41" and first.display_name == "peer"
            assert accepted.empty() and peer.connections.empty()
            await ws.close()
            after = await peer.next_ws()
            await after.send_json(message)
            await after.send_json(_private(42, "next"))
            second = await asyncio.wait_for(accepted.get(), 2)
            assert second.platform_msg_id == "42"
            assert accepted.empty()
            with pytest.raises(OneBotError):
                await client.send_message(chat_type="private", target_id="3999", text="denied")
            assert not peer.sends
            cm.config.onebot.enabled = False
            await client.reload()
            assert not client.status()["ws_connected"] and not client.status()["enabled"]
            cm.config.onebot.enabled = True
            await client.reload()
            fresh = await peer.next_ws()
            await fresh.send_json(_private(43, "resumed"))
            assert (await asyncio.wait_for(accepted.get(), 2)).plain_text == "resumed"
        finally:
            await client.stop()
        assert not client.status()["ws_connected"]


async def test_unauthorized_stop_and_redacted_errors(tmp_path: Path) -> None:
    cm, peer = ConfigManager(tmp_path), LocalPeer()
    events: asyncio.Queue[InboundEvent] = asyncio.Queue()
    async with peer.running(cm):
        cm.config.onebot.http_token = "invalid-fixture"
        client = OneBotClient(cm, on_event=events.put)
        try:
            await client.start()
            await asyncio.wait_for(peer.failed.wait(), 2)
            with pytest.raises(OneBotError, match="401") as fail:
                await client.test_connection()
            assert "fixture" not in str(fail.value) and "trace" not in str(fail.value)
            with pytest.raises(OneBotError):
                await client.send_message(chat_type="private", target_id="3001", text="denied")
            assert peer.connections.empty() and not peer.sends
            cm.config.onebot.http_token = "http-fixture"
            await client.reload()
            await peer.next_ws()
            for action in ("bad_status", "malformed"):
                with pytest.raises(OneBotError) as malformed:
                    await client.call_action(action, {})
                assert "trace" not in str(malformed.value)
            peer.login_id = 7002
            with pytest.raises(OneBotError, match="账号"):
                await client.test_connection()
            with pytest.raises(OneBotError):
                await client.send_message(chat_type="private", target_id="3001", text="wrong account")
            assert not peer.sends
        finally:
            await client.stop()


async def test_forward_file_voice_quote_receipts_and_self_echo(tmp_path: Path) -> None:
    cm, peer = ConfigManager(tmp_path), LocalPeer()
    received: asyncio.Queue[InboundEvent] = asyncio.Queue()
    async with peer.running(cm):
        client = OneBotClient(cm, on_event=received.put)
        try:
            await client.start()
            ws = await peer.next_ws()
            assert client.status()["cached_groups"] == 1
            photo = await client.send_message(
                chat_type="private", target_id="3001", quote_msg_id="12", text="[CQ:at,qq=all]", image_bytes=b"abc"
            )
            segments = peer.sends[0]["message"]
            assert segments[0] == {"type": "reply", "data": {"id": "12"}}
            assert segments[1] == {"type": "text", "data": {"text": "[CQ:at,qq=all]"}}
            assert segments[2]["data"]["file"] == "base64://YWJj"
            assert "base64://" not in str(photo) and photo["message_id"] == "9000"
            await ws.send_json(
                {**_private(9000, "echo"), "post_type": "message_sent", "user_id": 7001, "target_id": 3001}
            )
            await ws.send_json(_private(9001, "received"))
            assert (await asyncio.wait_for(received.get(), 2)).platform_msg_id == "9001"
            voice = await client.send_voice(chat_type="group", target_id="4001", audio_bytes=b"ab", transcript="测试")
            assert voice["display_text"] == "[语音消息: 测试]"
            assert peer.sends[1]["message"] == [{"type": "record", "data": {"file": "base64://YWI="}}]
            assert (await client.get_record(file="fixture.silk"))["base64"] == "YWI="
            assert (
                await client.get_group_file_url(group_id="4001", file_id="doc", busid=5)
                == "https://example.invalid/fixture"
            )
            assert (await client.get_file_info(file_id="doc"))["url"] == "https://example.invalid/fixture"
            await client.upload_chat_file(
                chat_type="group", target_id="4001", file_path="mock.pdf", file_name="file.pdf"
            )
            assert peer.attempts[-1] == (
                "upload_group_file",
                {"group_id": 4001, "file": "mock.pdf", "name": "file.pdf"},
            )
            nodes = [{"type": "node", "data": {"user_id": 7001, "nickname": "fixture", "content": "sample"}}]
            await client.send_forward_messages(chat_type="private", target_id="3001", nodes=nodes)
            assert peer.attempts[-1] == ("send_private_forward_msg", {"user_id": 3001, "messages": nodes})
            forward = await client.get_forward_messages("outer", max_nodes=1)
            assert forward["nested_forward_ids"] == forward["nodes"][0]["forward_ids"] == ["nested"]
            assert forward["truncated"] and len(forward["nodes"]) == 1
            limited = await client.get_forward_messages("outer", max_chars=1)
            assert limited["truncated"] and limited["nested_forward_ids"] == []
            await client.delete_msg("-34")
            assert peer.attempts[-1] == ("delete_msg", {"message_id": -34})
            await client.send_poke(user_id="3001", group_id="4001")
            assert peer.attempts[-1] == ("group_poke", {"group_id": 4001, "user_id": 3001})
        finally:
            await client.stop()


async def test_private_mcp_stale_partial_retry_expiry(tmp_path: Path) -> None:
    cm, peer = ConfigManager(tmp_path), LocalPeer()
    cm.config.reply_timing.private_debounce_mode = "off"
    cm.config.post_process.typing_speed = 0
    cm.config.post_process.async_bubble_pacer_enabled = False
    async with peer.running(cm):
        db = DatabaseManager(cm.data_dir / "local.db")
        focus = FocusManager(cm, db)
        persisted: asyncio.Queue[InboundEvent] = asyncio.Queue()

        async def ingest(event: InboundEvent) -> None:
            await focus.ingest_event(event)
            await persisted.put(event)

        client = OneBotClient(cm, on_event=ingest)
        images = ImagePipeline(cm, cm.data_dir / "media_cache")
        grants = GrantManager(db)
        grant, _ = grants.create_grant_sync(name="fixture")
        readonly, _ = grants.create_grant_sync(name="observer", allow_send=False)
        service = McpProtocolService(
            config_manager=cm, db=db, focus_manager=focus, onebot=client, image_pipeline=images
        )

        async def tool(name: str, *, observer: bool = False, **params: Any) -> dict[str, Any]:
            items = await service.call_tool(
                grant=readonly if observer else grant, name=name, arguments=params, cancel_event=asyncio.Event()
            )
            return json.loads(getattr(items[0], "text", ""))

        try:
            await client.start()
            ws = await peer.next_ws()
            await ws.send_json(_private(21, "第一条"))
            first = await asyncio.wait_for(persisted.get(), 2)
            assert first.db_id > 0
            initial = await tool("wait_events", timeout_seconds=2)
            assert initial["sessions"][0]["session_id"] == first.session_id
            refused = await tool("execute_reply", observer=True, batch_id=initial["batch_id"], bubbles=["无权限"])
            assert not refused["ok"] and "allow_send=false" in refused["error"]
            plan = await tool("plan_reply", batch_id=initial["batch_id"], action="reply")
            assert plan["ok"]
            await ws.send_json(_private(22, "又一条"))
            assert (await asyncio.wait_for(persisted.get(), 2)).db_id > first.db_id
            stale = await tool("send_and_wait", plan_id=plan["plan_id"], idempotency_key="old", text="旧回复")
            assert stale["stale"] and stale["sent_count"] == 0 and not peer.sends
            peer.fail_send_number = 2
            request = dict(
                batch_id=stale["updated_chat"]["batch_id"],
                bubbles=["第一条回复", "第二条回复"],
                session_id=first.session_id,
                idempotency_key="partial",
                wait_after_send=False,
            )
            partial = await tool("execute_reply", **request)
            assert not partial["ok"] and partial["send_receipt"]["partial_sent"]
            assert partial["send_receipt"]["sent_count"] == 1 and len(peer.sends) == 2
            assert partial["send_receipt"]["messages"][0]["message_id"] == "9000"
            assert "private backend trace" not in str(partial)
            assert all(send["user_id"] == 3001 for send in peer.sends)
            replay = await tool("execute_reply", **request)
            assert not replay["ok"] and replay["send_receipt"]["replayed"] and len(peer.sends) == 2
            await ws.send_json(_private(23, "下一条"))
            next_batch = await tool("wait_events", timeout_seconds=2)
            assert next_batch["sessions"][0]["target_msg_id"] == "23"
            rt = focus.get_runtime("default")
            assert rt is not None
            expired = rt.get_batch(next_batch["batch_id"])
            assert expired is not None
            query = dict(batch_id=next_batch["batch_id"], session_id=first.session_id, limit=10)
            history = await tool("get_recent_messages", **query)
            assert history["ok"] and "第一条回复" in str(history["messages"])
            assert "第二条回复" not in str(history["messages"]) and "过期" not in str(history["messages"])
            expired.expires_at = 0
            rejected = await tool("execute_reply", batch_id=next_batch["batch_id"], bubbles=["过期"])
            assert not rejected["ok"] and "过期" in rejected["error"] and len(peer.sends) == 2
            refused_history = await tool("get_recent_messages", **query)
            assert not refused_history["ok"] and refused_history["error_type"] == "cross_session_denied"
        finally:
            await client.stop()
            await focus.stop_all()
            await images.close()
            db.close()
