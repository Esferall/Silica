"""OneBot 11 forward WebSocket event stream and HTTP action transport."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from maibot_mcp.core.turn_control import delivery_stop

from . import codecs
from .models import InboundEvent

if TYPE_CHECKING:
    from maibot_mcp.core.config import ConfigManager, OneBotConfig

logger = logging.getLogger(__name__)
FrameKey = tuple[str, str, str, str, str, float]


class OneBotError(RuntimeError):
    """Transport or protocol error. Do not expose the peer's body or credentials."""


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"} if token else {}


def _positive_id(raw: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,19}", str(raw)):
        raise OneBotError("无效的 OneBot 数字 ID")
    return int(raw)


class OneBotClient:
    def __init__(self, config_manager: ConfigManager, *, on_event: Callable[[InboundEvent], Awaitable[object]]) -> None:
        self._manager = config_manager
        self._on_event = on_event
        self._lifecycle = asyncio.Lock()
        self._http_session: aiohttp.ClientSession | None = None
        self._stream: asyncio.Task[None] | None = None
        self._connected = False
        self._authorized = False
        self._recent: OrderedDict[FrameKey, float] = OrderedDict()
        self.bot_qq = self._cfg.bot_qq
        self._nickname = ""
        self._groups: dict[str, str] = {}
        self._friends: dict[str, str] = {}
        self._error = ""

    @property
    def _cfg(self) -> OneBotConfig:
        return self._manager.config.onebot

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self._cfg.enabled,
            "ws_connected": self._connected,
            "bot_qq": self.bot_qq,
            "bot_nickname": self._nickname,
            "cached_groups": len(self._groups),
            "cached_friends": len(self._friends),
            "last_error": self._error,
        }

    async def start(self) -> None:
        async with self._lifecycle:
            self._begin()

    async def stop(self) -> None:
        async with self._lifecycle:
            await self._close()

    async def reload(self) -> None:
        async with self._lifecycle:
            await self._close()
            self._begin()

    def _begin(self) -> None:
        if self._http_session is None:
            self._http_session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(force_close=True),
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        if self._cfg.enabled and self._stream is None:
            self._stream = asyncio.create_task(self._listen(), name="onebot-events")

    async def _close(self) -> None:
        task, self._stream = self._stream, None
        session, self._http_session = self._http_session, None
        try:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            if session is not None:
                await session.close()
            self.bot_qq = self._cfg.bot_qq
            self._nickname = self._error = ""
            self._connected = False
            self._authorized = False
            self._groups.clear()
            self._friends.clear()

    async def call_action(self, action: str, params: dict[str, Any]) -> Any:
        if (stop := delivery_stop.get()) is not None and stop.is_set():
            raise OneBotError("当前回复已取消，操作未发送")
        cfg, session = self._cfg, self._http_session
        if not cfg.enabled or session is None:
            raise OneBotError("OneBot 未启用或未启动")
        if not re.fullmatch(r"[A-Za-z0-9_]+", action):
            raise OneBotError("无效的 OneBot 操作")
        if action != "get_login_info":
            if not self._authorized:
                raise OneBotError("OneBot 账号尚未验证")
            for key, chat in (("group_id", "group"), ("user_id", "private")):
                if key in params:
                    if not self._allowed_target(chat, str(params[key])):
                        raise OneBotError("目标会话不在 OneBot 许可范围内")
                    break
        url = f"{cfg.http_url.rstrip('/')}/{action}"
        try:
            async with session.post(
                url,
                json=params,
                headers=_headers(cfg.http_token),
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=cfg.http_timeout_seconds),
            ) as response:
                if not 200 <= response.status < 300:
                    raise OneBotError(f"{action} HTTP {response.status}")
                payload = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise OneBotError(f"{action} 通信失败 ({type(exc).__name__})") from None
        if not isinstance(payload, dict) or payload.get("status") != "ok" or payload.get("retcode") != 0:
            code = payload.get("retcode") if isinstance(payload, dict) else None
            raise OneBotError(f"{action} 返回失败，retcode={code if isinstance(code, int) else 'unknown'}")
        return payload.get("data")

    @property
    def verified_sender(self) -> str:
        if self._cfg.enabled and self._authorized and self._http_session is not None:
            return self.bot_qq
        return ""

    def _allowed_target(self, chat: str, target: str) -> bool:
        cfg = self._cfg
        if chat == "group":
            return cfg.allow_all_groups or target in cfg.allow_groups
        return (
            chat == "private" and target not in cfg.ban_user_ids and (cfg.allow_all_users or target in cfg.allow_users)
        )

    async def _object(self, action: str, **params: Any) -> dict[str, Any]:
        data = await self.call_action(action, params)
        if not isinstance(data, dict):
            raise OneBotError(f"{action} 未返回对象")
        return data

    async def _rows(self, action: str, **params: Any) -> list[dict[str, Any]]:
        data = await self.call_action(action, params)
        if not isinstance(data, list):
            raise OneBotError(f"{action} 未返回列表")
        return [item for item in data if isinstance(item, dict)]

    async def test_connection(self) -> dict[str, Any]:
        login = await self._object("get_login_info")
        actual = str(_positive_id(str(login.get("user_id") or "")))
        if self.bot_qq and self.bot_qq != actual:
            self._authorized = False
            raise OneBotError("OneBot HTTP 账号与目标账号不一致")
        self.bot_qq = actual
        self._nickname = str(login.get("nickname") or "")
        self._authorized = True
        return {"ok": True, **self.status()}

    async def refresh_groups(self) -> list[dict[str, Any]]:
        groups = await self._rows("get_group_list")
        self._groups = {str(x["group_id"]): str(x.get("group_name") or "") for x in groups if x.get("group_id")}
        return [{**x, "group_id": str(x["group_id"])} for x in groups if x.get("group_id")]

    async def refresh_friends(self) -> list[dict[str, Any]]:
        friends = await self._rows("get_friend_list")
        self._friends = {
            str(x["user_id"]): str(x.get("remark") or x.get("nickname") or "") for x in friends if x.get("user_id")
        }
        return [{**x, "user_id": str(x["user_id"])} for x in friends if x.get("user_id")]

    async def _group_members(self, group: str) -> list[dict[str, Any]]:
        # Look up only when an @ is present. Do not reuse another group's or
        # an earlier member's card to turn ambiguous text into an actual ping.
        try:
            return await self._rows("get_group_member_list", group_id=_positive_id(group))
        except OneBotError:
            return []

    async def _handle_frame(self, payload: dict[str, Any]) -> None:
        if not self._authorized or str(payload.get("self_id") or "") != self.bot_qq:
            return
        if str(payload.get("user_id") or "") in self._cfg.ban_user_ids:
            return
        if payload.get("post_type") == "notice":
            event = codecs.decode_notice_event(payload, bot_qq=self.bot_qq)
        else:
            event = codecs.decode_message_event(payload, bot_qq=self.bot_qq)
        if event is None or not self._allowed_target(event.chat_type, event.target_id):
            return
        # A reconnect can replay the last few frames. Only remember successful ingests.
        key = (
            event.account_id, event.session_id, event.sender_id, event.event_kind,
            event.platform_msg_id, event.timestamp if payload.get("time") and not event.is_self else 0.0,
        )
        if event.platform_msg_id and self._recent.get(key, 0) > time.monotonic():
            return
        if event.chat_type == "group":
            event.display_name = self._groups.get(event.target_id) or event.display_name or event.target_id
            if event.mentioned_user_ids:
                await self._resolve_mentions(event)
        else:
            event.display_name = self._friends.get(event.target_id) or event.display_name or event.target_id
        await self._on_event(event)
        if event.platform_msg_id:
            self._remember(key)

    async def _resolve_mentions(self, event: InboundEvent) -> None:
        members = {
            str(m.get("user_id")): str(m.get("card") or m.get("nickname") or "")
            for m in await self._group_members(event.target_id)
        }
        for segment in event.segments:
            if segment["type"] != "at":
                continue
            data = segment["data"]
            uid = str(data.get("qq") or "")
            if uid == "all" or not uid:
                continue
            name = members.get(uid, "")
            if name:
                data["name"] = name
        event.plain_text = codecs.render_outbound_plain_text(event.segments)

    def _remember(self, key: FrameKey) -> None:
        self._recent[key] = time.monotonic() + 300
        self._recent.move_to_end(key)
        if len(self._recent) > 4096:
            self._recent.popitem(last=False)

    async def _listen(self) -> None:
        session = self._http_session
        if session is None:
            return
        cfg = self._cfg
        delay = cfg.reconnect_initial_seconds
        while self._http_session is session:
            try:
                await self.test_connection()
                # Directory lookup is optional. A backend without it can still deliver events.
                await asyncio.gather(self.refresh_groups(), self.refresh_friends(), return_exceptions=True)
                async with session.ws_connect(cfg.ws_url, headers=_headers(cfg.ws_token), heartbeat=30) as ws:
                    self._connected = True
                    self._error = ""
                    async for frame in ws:
                        if frame.type == aiohttp.WSMsgType.ERROR:
                            break
                        if frame.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            payload = frame.json()
                            if isinstance(payload, dict):
                                await self._handle_frame(payload)
                            delay = cfg.reconnect_initial_seconds
                        except Exception as exc:
                            logger.warning("OneBot 事件处理失败 (%s)", type(exc).__name__)
                    self._error = "OneBot 事件连接已断开"
            except Exception as exc:
                self._error = str(exc) if isinstance(exc, OneBotError) else f"OneBot 连接失败 ({type(exc).__name__})"
            finally:
                self._connected = False
            logger.warning("%s，%.1f 秒后重试", self._error, delay)
            await asyncio.sleep(delay)
            delay = min(cfg.reconnect_max_seconds, delay * 2)

    @staticmethod
    def _destination(chat_type: str, target_id: str) -> dict[str, int]:
        if chat_type not in {"group", "private"}:
            raise OneBotError("无效的 OneBot 会话类型")
        return {"group_id" if chat_type == "group" else "user_id": _positive_id(target_id)}

    async def _deliver(
        self, chat: str, target: str, segments: list[dict[str, Any]], *, forward: bool = False
    ) -> dict[str, Any]:
        params: dict[str, Any] = self._destination(chat, target)
        params["messages" if forward else "message"] = segments
        action = f"send_{chat}_forward_msg" if forward else f"send_{chat}_msg"
        data = await self._object(action, **params)
        mid = data.get("message_id")
        if not isinstance(mid, (str, int)) or isinstance(mid, bool) or not str(mid).strip():
            raise OneBotError(f"{action} 缺少消息回执，发送结果未知")
        # Delivery callers record the self-message. Suppress the subsequent WS echo.
        self._remember((self.bot_qq, f"qq:{chat}:{target}", self.bot_qq, "message", str(mid), 0.0))
        # Never copy binary payloads into durable message history.
        history = [
            seg if seg["type"] in {"text", "at", "reply"} else {"type": seg["type"], "data": {}} for seg in segments
        ]
        return {
            "message_id": str(mid),
            "display_text": codecs.render_outbound_plain_text(segments),
            "segments": history,
        }

    async def send_message(
        self,
        *,
        chat_type: str,
        target_id: str,
        text: str = "",
        quote_msg_id: str = "",
        mention_user_ids: list[str] | None = None,
        convert_mentions: bool = True,
        image_bytes: bytes | None = None,
        is_emoji: bool = False,
    ) -> dict[str, Any]:
        at_enabled = chat_type == "group" and self._manager.config.reply_timing.enable_reply_at
        if not text.strip() and not image_bytes and not (at_enabled and mention_user_ids):
            raise OneBotError("不能发送空消息")
        parts = codecs.encode_outbound_segments(
            text=text,
            quote_msg_id=quote_msg_id,
            mention_user_ids=mention_user_ids if at_enabled else None,
            image_bytes=image_bytes,
            is_emoji=is_emoji,
        )
        if convert_mentions and at_enabled and self._cfg.enable_text_at_conversion and "@" in text:
            rows = await self._group_members(target_id)
            aliases = codecs.build_member_aliases(rows, exclude_user_id=self.bot_qq)
            parts = codecs.merge_adjacent_mentions(codecs.convert_text_mentions(parts, aliases))
        return await self._deliver(chat_type, target_id, parts)

    async def send_voice(
        self,
        *,
        chat_type: str,
        target_id: str,
        audio_bytes: bytes | None = None,
        audio_url: str = "",
        transcript: str = "",
    ) -> dict[str, Any]:
        parts = codecs.encode_voice_segment(audio_bytes=audio_bytes, audio_url=audio_url)
        result = await self._deliver(chat_type, target_id, parts)
        if transcript:
            result["display_text"] = f"[语音消息: {transcript}]"
        return result

    async def send_forward_messages(
        self, *, chat_type: str, target_id: str, nodes: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return await self._deliver(chat_type, target_id, nodes, forward=True)

    async def get_forward_messages(
        self, forward_id: str, *, max_nodes: int = 50, max_chars: int = 12000
    ) -> dict[str, Any]:
        data = await self._object("get_forward_msg", id=forward_id)
        rows = data.get("messages", [])
        if not isinstance(rows, list):
            raise OneBotError("合并转发没有有效的消息列表")
        result: list[dict[str, Any]] = []
        children: list[str] = []
        truncated = False
        for row in rows:
            if len(result) >= max_nodes or max_chars <= 0:
                truncated = True
                break
            if not isinstance(row, dict):
                continue
            if row.get("type") == "node" and isinstance(row.get("data"), dict):
                row = row["data"]
            sender = row.get("sender")
            if not isinstance(sender, dict):
                sender = row
            segments = codecs.normalize_segments(row.get("message", row.get("content")))
            text = codecs.render_outbound_plain_text(segments)
            truncated |= len(text) > max_chars
            nested = (
                [str(seg["data"]["id"]) for seg in segments if seg["type"] == "forward" and seg["data"].get("id")]
                if len(text) <= max_chars
                else []
            )
            result.append(
                {
                    "forward_ids": nested,
                    "sender_name": str(sender.get("card") or sender.get("nickname") or sender.get("name") or ""),
                    "sender_id": str(sender.get("user_id") or sender.get("uin") or ""),
                    "text": text[:max_chars],
                }
            )
            max_chars -= len(text)
            children.extend(nested)
        return {"nodes": result, "nested_forward_ids": children, "truncated": truncated}

    async def delete_msg(self, msg_id: str) -> None:
        await self.call_action("delete_msg", {"message_id": int(msg_id)})

    async def set_msg_emoji_like(self, msg_id: str, emoji_id: str, *, set_like: bool = True) -> None:
        await self.call_action("set_msg_emoji_like", {"message_id": int(msg_id), "emoji_id": emoji_id, "set": set_like})

    async def send_poke(self, *, user_id: str, group_id: str = "") -> None:
        params = {"user_id": _positive_id(user_id)}
        if group_id:
            params["group_id"] = _positive_id(group_id)
        await self.call_action("group_poke" if group_id else "friend_poke", params)

    async def upload_chat_file(self, *, chat_type: str, target_id: str, file_path: str | Path, file_name: str) -> None:
        params = self._destination(chat_type, target_id)
        await self.call_action(f"upload_{chat_type}_file", {**params, "file": str(file_path), "name": file_name})

    async def get_group_file_url(self, *, group_id: str, file_id: str, busid: int = 0) -> str:
        data = await self._object("get_group_file_url", group_id=_positive_id(group_id), file_id=file_id, busid=busid)
        return str(data.get("url") or "")

    async def get_file_info(self, *, file_id: str) -> dict[str, Any]:
        return await self._object("get_file", file_id=file_id)

    async def get_record(self, *, file: str, out_format: str = "mp3") -> dict[str, Any]:
        return await self._object("get_record", file=file, out_format=out_format)
