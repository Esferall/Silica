"""End-to-end test: real loopback mock OneBot HTTP+WS + real McpHttpServer + official MCP streamable_http_client."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List

from aiohttp import web
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image

import asyncio
import httpx
import json

from maibot_mcp.core.config import ConfigManager
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.focus.group_manager import FocusManager
from maibot_mcp.mcp_gateway.auth import GrantManager
from maibot_mcp.mcp_gateway.protocol import McpProtocolService
from maibot_mcp.mcp_gateway.server import McpHttpServer
from maibot_mcp.media.images import ImagePipeline
from maibot_mcp.onebot.client import OneBotClient
from maibot_mcp.onebot.codecs import (
    build_member_aliases,
    convert_text_mentions,
    encode_outbound_segments,
    merge_adjacent_mentions,
)


class MockOneBotServer:
    """Real loopback OneBot v11 HTTP + Forward WebSocket + test image server."""

    def __init__(self) -> None:
        self.ws_clients: List[web.WebSocketResponse] = []
        self.actions: List[Dict[str, Any]] = []
        self.ws_connected = asyncio.Event()
        self._runner: web.AppRunner | None = None
        self.port: int = 0

        img = Image.new("RGB", (800, 600), color=(40, 120, 220))
        buf = BytesIO()
        img.save(buf, format="PNG")
        self._png_bytes = buf.getvalue()

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_get("/img.png", self._handle_image)
        app.router.add_post("/{action}", self._handle_action)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = int(site._server.sockets[0].getsockname()[1])  # type: ignore[union-attr]

    async def stop(self) -> None:
        for ws in list(self.ws_clients):
            await ws.close()
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws_clients.append(ws)
        self.ws_connected.set()
        try:
            async for _ in ws:
                pass
        finally:
            if ws in self.ws_clients:
                self.ws_clients.remove(ws)
        return ws

    async def _handle_image(self, _request: web.Request) -> web.Response:
        return web.Response(body=self._png_bytes, content_type="image/png")

    async def _handle_action(self, request: web.Request) -> web.Response:
        action = request.match_info["action"]
        body = await request.json()
        self.actions.append({"action": action, "params": body})
        if action == "get_login_info":
            return web.json_response({"status": "ok", "retcode": 0, "data": {"user_id": 888001, "nickname": "测试麦麦"}})
        if action == "get_group_list":
            return web.json_response(
                {"status": "ok", "retcode": 0, "data": [{"group_id": 555666, "group_name": "E2E 联调群", "member_count": 12}]}
            )
        if action == "get_group_member_list":
            return web.json_response(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": [
                        {"user_id": 888001, "nickname": "测试麦麦", "card": "echo（示例助手）"},
                        {"user_id": 12345, "nickname": "小明", "card": "明哥"},
                        {"user_id": 23456, "nickname": "小红", "card": "重名群友"},
                        {"user_id": 34567, "nickname": "小刚", "card": "重名群友"},
                    ],
                }
            )
        if action == "get_friend_list":
            return web.json_response({"status": "ok", "retcode": 0, "data": [{"user_id": 12345, "nickname": "小明"}]})
        if action == "send_group_msg":
            return web.json_response({"status": "ok", "retcode": 0, "data": {"message_id": 70001}})
        if action == "set_msg_emoji_like":
            return web.json_response({"status": "ok", "retcode": 0, "data": {}})
        if action == "get_forward_msg":
            return web.json_response(
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": {
                        "messages": [
                            {"sender": {"nickname": "小明"}, "message": [{"type": "text", "data": {"text": "转发正文1"}}]}
                        ]
                    },
                }
            )
        return web.json_response({"status": "ok", "retcode": 0, "data": {}})

    async def push_event(self, payload: Dict[str, Any]) -> None:
        for ws in list(self.ws_clients):
            await ws.send_json(payload)


async def test_full_loopback_onebot_to_mcp_sdk_e2e(tmp_path: Path) -> None:
    onebot = MockOneBotServer()
    await onebot.start()

    cm = ConfigManager(tmp_path)
    cfg = cm.config
    cfg.onebot.enabled = True
    cfg.onebot.http_url = f"http://127.0.0.1:{onebot.port}"
    cfg.onebot.ws_url = f"ws://127.0.0.1:{onebot.port}/ws"
    cfg.onebot.allow_all_groups = True
    cfg.onebot.allow_all_users = True
    cfg.onebot.ban_user_ids = ["1000000005", "1000000004"]
    cfg.reply_timing.group_debounce_mode = "off"
    cfg.post_process.typing_speed = 0.0
    cm.save_sync(cfg)

    db = DatabaseManager(tmp_path / "data" / "app.sqlite3")
    fm = FocusManager(cm, db)
    snow = OneBotClient(cm, on_event=fm.ingest_event)
    img_pipe = ImagePipeline(cm, tmp_path / "data" / "media_cache")
    grants = GrantManager(db)
    _grant, token = grants.create_grant_sync(name="e2e-client", focus_group_id="default")
    proto = McpProtocolService(
        config_manager=cm,
        db=db,
        focus_manager=fm,
        onebot=snow,
        image_pipeline=img_pipe,
    )
    mcp_server = McpHttpServer(config_manager=cm, grants=grants, protocol_service=proto)

    try:
        await snow.start()
        await asyncio.wait_for(onebot.ws_connected.wait(), timeout=5.0)
        port = await mcp_server.start(port_override=0)
        mcp_url = f"http://127.0.0.1:{port}/mcp"

        # 1. Verify transport security guards (401, 403, 405)
        async with httpx.AsyncClient() as raw_http:
            r_no_auth = await raw_http.post(mcp_url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert r_no_auth.status_code == 401

            r_bad_host = await raw_http.post(
                mcp_url,
                headers={"Host": f"evil.example:{port}", "Authorization": f"Bearer {token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_bad_host.status_code == 403

            r_bad_origin = await raw_http.post(
                mcp_url,
                headers={"Origin": "http://evil.example", "Authorization": f"Bearer {token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            )
            assert r_bad_origin.status_code == 403

            r_get = await raw_http.get(mcp_url, headers={"Authorization": f"Bearer {token}"})
            assert r_get.status_code == 405

        # 2. Official MCP SDK client E2E
        async with httpx.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30.0) as auth_http:
            async with streamable_http_client(mcp_url, http_client=auth_http) as (read_stream, write_stream, _):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    tools_resp = await session.list_tools()
                    tool_names = {t.name for t in tools_resp.tools}
                    assert {"list_focus_chats", "wait_events", "plan_reply", "send_and_wait", "get_recent_messages", "read_forward"} <= tool_names

                    # Push an event from a banned QQ user -> must be dropped before Focus/DB
                    await onebot.push_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888001,
                            "group_id": 555666,
                            "user_id": 1000000004,
                            "message_id": 60000,
                            "sender": {"nickname": "被拉黑机器人", "card": "被拉黑机器人"},
                            "message": [{"type": "text", "data": {"text": "这条黑名单消息绝不应入库"}}],
                        }
                    )

                    # Push an inbound group message containing an image via OneBot Forward WS
                    await onebot.push_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888001,
                            "group_id": 555666,
                            "user_id": 12345,
                            "message_id": 60001,
                            "sender": {"nickname": "小明", "card": "明哥"},
                            "message": [
                                {"type": "text", "data": {"text": "快看这张图"}},
                                {"type": "image", "data": {"url": f"http://127.0.0.1:{onebot.port}/img.png", "summary": "蓝图"}},
                            ],
                        }
                    )

                    wait_res = await session.call_tool("wait_events", {"timeout_seconds": 5})
                    assert len(wait_res.content) == 2  # TextContent + normalized ImageContent
                    data = json.loads(wait_res.content[0].text)  # type: ignore[union-attr]
                    assert data["status"] == "events"
                    assert data["attached_image_count"] == 1
                    assert data["sessions"][0]["display_name"] == "E2E 联调群"
                    assert wait_res.content[1].type == "image"
                    assert wait_res.content[1].mimeType == "image/jpeg"

                    # Step 1: plan_reply with reaction side-effect
                    plan_res = await session.call_tool(
                        "plan_reply",
                        {
                            "batch_id": data["batch_id"],
                            "action": "reply",
                            "reactions": [{"message_id": "60001", "emoji_id": "76"}],
                        },
                    )
                    plan_data = json.loads(plan_res.content[0].text)  # type: ignore[union-attr]
                    assert plan_data["ok"] is True
                    assert plan_data["side_effects"]["reactions"][0]["ok"] is True

                    # Step 2: send_and_wait sends to OneBot AND receives next message in-place!
                    async def push_followup() -> None:
                        await asyncio.sleep(0.15)
                        await onebot.push_event(
                            {
                                "post_type": "message",
                                "message_type": "group",
                                "self_id": 888001,
                                "group_id": 555666,
                                "user_id": 12345,
                                "message_id": 60002,
                                "sender": {"nickname": "小明", "card": "明哥"},
                                "message": [
                                    {"type": "text", "data": {"text": "收到你的回复了"}},
                                    {"type": "forward", "data": {"id": "fwd_1"}},
                                ],
                            }
                        )

                    follow_task = asyncio.create_task(push_followup())
                    send_res = await session.call_tool(
                        "send_and_wait",
                        {
                            "plan_id": plan_data["plan_id"],
                            "idempotency_key": "e2e_idem_1",
                            "text": "看到了，真蓝呀",
                            "quote": True,
                            "wait_timeout_seconds": 5,
                        },
                    )
                    await follow_task
                    send_data = json.loads(send_res.content[0].text)  # type: ignore[union-attr]
                    assert send_data["ok"] is True
                    assert 1 <= send_data["send_receipt"]["sent_count"] <= 2
                    joined_sent = "，".join(m["text"] for m in send_data["send_receipt"]["messages"])
                    assert "看到了" in joined_sent and "真蓝呀" in joined_sent
                    assert send_data["wait_result"]["status"] == "events"
                    assert send_data["wait_result"]["sessions"][0]["events"][0]["text"].startswith("收到你的回复了")

                    # Verify OneBot HTTP actually received set_msg_emoji_like & send_group_msg
                    action_names = [a["action"] for a in onebot.actions]
                    assert "set_msg_emoji_like" in action_names
                    assert "send_group_msg" in action_names

                    # Verify get_recent_messages and read_forward
                    hist_res = await session.call_tool("get_recent_messages", {"session_id": "qq:group:555666", "limit": 10})
                    hist_data = json.loads(hist_res.content[0].text)  # type: ignore[union-attr]
                    assert hist_data["ok"] is True
                    assert hist_data["display_name"] == "E2E 联调群"
                    assert hist_data["count"] >= 3  # m1 + bot reply + m2
                    assert all("绝不应入库" not in str(m) for m in hist_data["messages"])

                    forged_fwd_res = await session.call_tool(
                        "read_forward", {"session_id": "qq:group:555666", "forward_id": "fwd_unowned_999"}
                    )
                    forged_fwd_data = json.loads(forged_fwd_res.content[0].text)  # type: ignore[union-attr]
                    assert forged_fwd_data["ok"] is False
                    assert forged_fwd_data["error_type"] == "forward_not_in_session"

                    fwd_res = await session.call_tool("read_forward", {"session_id": "qq:group:555666", "forward_id": "fwd_1"})
                    fwd_data = json.loads(fwd_res.content[0].text)  # type: ignore[union-attr]
                    assert fwd_data["ok"] is True
                    assert fwd_data["nodes"][0]["text"] == "转发正文1"

                    # send_and_wait returned the follow-up as an outstanding batch. Settle it
                    # before waiting again, or the MCP client can receive 60002 a second time.
                    followup = send_data["wait_result"]
                    assert followup["sessions"][0]["events"][-1]["msg_id"] == "60002"
                    before_silence = sum(a["action"] == "send_group_msg" for a in onebot.actions)
                    silence = await session.call_tool(
                        "plan_reply",
                        {"batch_id": followup["batch_id"], "action": "silence", "wait_after_action": False},
                    )
                    settled = json.loads(getattr(silence.content[0], "text", ""))
                    assert settled["ok"] and settled["action"] == "silence"
                    assert "qq:group:555666" in settled["acknowledged_watermarks"]
                    assert sum(a["action"] == "send_group_msg" for a in onebot.actions) == before_silence

                    # 3. Verify 1:1 MaiBot @ alignment (inbound bare-qq resolution + outbound text->at + attach_at dedup)
                    await onebot.push_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888001,
                            "group_id": 555666,
                            "user_id": 23456,
                            "message_id": 60003,
                            "sender": {"nickname": "小红", "card": "重名群友"},
                            "message": [
                                {"type": "at", "data": {"qq": "12345"}},
                                {"type": "text", "data": {"text": " 帮我叫他一下"}},
                            ],
                        }
                    )
                    w_at = await session.call_tool("wait_events", {"timeout_seconds": 5, "session_id": "qq:group:555666"})
                    w_at_data = json.loads(w_at.content[0].text)  # type: ignore[union-attr]
                    assert w_at_data["status"] == "events"
                    assert w_at_data["batch_id"] != followup["batch_id"]
                    assert w_at_data["sessions"][0]["events"][-1]["msg_id"] == "60003"
                    assert all(e.get("msg_id") != "60002" for e in w_at_data["sessions"][0]["events"])
                    assert sum(a["action"] == "send_group_msg" for a in onebot.actions) == before_silence
                    ev_texts = [e["text"] for e in w_at_data["sessions"][0]["events"]]
                    assert any("@明哥 帮我叫他一下" in t for t in ev_texts)

                    exec_res = await session.call_tool(
                        "execute_reply",
                        {
                            "batch_id": w_at_data["batch_id"],
                            "session_id": "qq:group:555666",
                            "target_msg_id": "60003",
                            "attach_at": ["60003"],
                            "bubbles": ["@重名群友 @明哥 来啦"],
                            "wait_after_send": False,
                        },
                    )
                    exec_data = json.loads(exec_res.content[0].text)  # type: ignore[union-attr]
                    assert exec_data["ok"] is True
                    last_send_group = [a for a in onebot.actions if a["action"] == "send_group_msg"][-1]
                    sent_segs = last_send_group["params"]["message"]
                    at_qqs = [s["data"]["qq"] for s in sent_segs if s["type"] == "at"]
                    # attach_at(["60003"]) -> 23456; "@重名群友" is ambiguous so stays literal text; "@明哥" -> 12345
                    assert at_qqs == ["23456", "12345"]
                    joined_txt = "".join(s["data"]["text"] for s in sent_segs if s["type"] == "text")
                    assert "@重名群友" in joined_txt and "@明哥" not in joined_txt

                    # Also verify enable_reply_at=False blocks attach_at with 1:1 MaiBot error AND keeps text @ literal
                    await cm.update({"reply_timing": {"enable_reply_at": False}})
                    await onebot.push_event(
                        {
                            "post_type": "message",
                            "message_type": "group",
                            "self_id": 888001,
                            "group_id": 555666,
                            "user_id": 12345,
                            "message_id": 60004,
                            "sender": {"nickname": "小明", "card": "明哥"},
                            "message": [{"type": "text", "data": {"text": "还在吗"}}],
                        }
                    )
                    w_off = await session.call_tool("wait_events", {"timeout_seconds": 5, "session_id": "qq:group:555666"})
                    w_off_data = json.loads(w_off.content[0].text)  # type: ignore[union-attr]
                    rej_res = await session.call_tool(
                        "execute_reply",
                        {
                            "batch_id": w_off_data["batch_id"],
                            "session_id": "qq:group:555666",
                            "attach_at": ["60004"],
                            "bubbles": ["在"],
                            "wait_after_send": False,
                        },
                    )
                    rej_data = json.loads(rej_res.content[0].text)  # type: ignore[union-attr]
                    assert rej_data["ok"] is False
                    assert "回复时 @ 用户已关闭" in rej_data["error"]

                    # Retry without attach_at while enable_reply_at=False: text "@明哥" must NOT convert to at segment
                    ok_off_res = await session.call_tool(
                        "execute_reply",
                        {
                            "batch_id": w_off_data["batch_id"],
                            "session_id": "qq:group:555666",
                            "bubbles": ["@明哥 在"],
                            "wait_after_send": False,
                        },
                    )
                    ok_off_data = json.loads(ok_off_res.content[0].text)  # type: ignore[union-attr]
                    assert ok_off_data["ok"] is True
                    off_segs = [a for a in onebot.actions if a["action"] == "send_group_msg"][-1]["params"]["message"]
                    assert all(s["type"] != "at" for s in off_segs)
                    assert "@明哥 在" in "".join(s["data"]["text"] for s in off_segs if s["type"] == "text")
    finally:
        await mcp_server.stop()
        await snow.stop()
        await fm.stop_all()
        await img_pipe.close()
        db.close()
        await onebot.stop()


def test_outbound_mentions_1to1_parity() -> None:
    members = [
        {"user_id": "3000000001", "nickname": "echo", "card": "echo（示例助手）"},
        {"user_id": "1000000001", "nickname": "小舟同学", "card": "小舟同学"},
        {"user_id": "10001", "nickname": "路人", "card": "重名"},
        {"user_id": "10002", "nickname": "路人乙", "card": "重名"},
        {"user_id": "10003", "nickname": "小舟", "card": ""},
    ]
    aliases = build_member_aliases(members, exclude_user_id="3000000001")
    # Self QQ/card/nick excluded; duplicate card "重名" excluded; unique "小舟同学" and "小舟" both present
    assert "3000000001" not in aliases
    assert "echo" not in aliases
    assert "重名" not in aliases
    assert aliases["小舟同学"] == "1000000001"
    assert aliases["小舟"] == "10003"

    # Longest alias matches first ("@小舟同学" -> 1000000001, not "@小舟" + "同学"); emails/paths/prefixes untouched
    segs = encode_outbound_segments(
        text="@小舟同学 你才返厂 mail@小舟同学.com /path/@小舟 @小舟同学酱",
        quote_msg_id="999",
        mention_user_ids=["1000000001"],
    )
    converted = merge_adjacent_mentions(convert_text_mentions(segs, aliases))
    # attach_at(1000000001) + " " + "@小舟同学" must merge into a SINGLE at(1000000001)
    assert converted[0] == {"type": "reply", "data": {"id": "999"}}
    assert converted[1] == {"type": "at", "data": {"qq": "1000000001"}}
    assert sum(1 for s in converted if s["type"] == "at") == 1
    rem_text = "".join(s["data"]["text"] for s in converted if s["type"] == "text")
    assert rem_text == " 你才返厂 mail@小舟同学.com /path/@小舟 @小舟同学酱"
