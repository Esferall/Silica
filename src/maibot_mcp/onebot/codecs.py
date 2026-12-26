"""Translate OneBot 11 array messages and inbound CQ strings to Silica events."""

from __future__ import annotations

import base64
import re
import time
from typing import Any

from .models import InboundAudio, InboundEvent, InboundFile, InboundImage, make_session_id

Segment = dict[str, Any]


def _text(value: str) -> Segment:
    return {"type": "text", "data": {"text": value}}


def _unescape(text: str, *, param: bool = False) -> str:
    if param:
        text = text.replace("&#44;", ",")
    return text.replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")


def normalize_segments(message: Any) -> list[Segment]:
    if isinstance(message, list):
        return [
            {"type": item["type"], "data": dict(item["data"])}
            for item in message
            if isinstance(item, dict) and isinstance(item.get("type"), str) and isinstance(item.get("data"), dict)
        ]
    if not isinstance(message, str):
        return []
    result: list[Segment] = []
    offset = 0
    for match in re.finditer(r"\[CQ:(\w+)(,[^\[\]]*)?\]", message):
        if offset < match.start():
            result.append(_text(_unescape(message[offset : match.start()])))
        data = {}
        for item in (match[2] or "").split(","):
            key, _, value = item.partition("=")
            if key:
                data[key] = _unescape(value, param=True)
        result.append({"type": match[1], "data": data})
        offset = match.end()
    if offset < len(message):
        result.append(_text(_unescape(message[offset:])))
    return result


def _number(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _file(index: int, data: Segment) -> InboundFile:
    return InboundFile(
        index=index,
        file_id=str(data.get("file_id") or data.get("id") or ""),
        file_name=str(data.get("file_name") or data.get("name") or data.get("file") or ""),
        byte_size=max(0, _number(data.get("file_size") or data.get("size"))),
        busid=_number(data.get("busid")),
        url=str(data.get("url") or ""),
    )


def _base_event(payload: Segment, bot_qq: str, chat: str) -> InboundEvent | None:
    uid = str(payload.get("user_id") or "")
    me = str(payload.get("self_id") or bot_qq)
    sent = payload.get("post_type") == "message_sent" or uid == me
    if chat == "group":
        target = str(payload.get("group_id") or "")
    elif chat == "private":
        target = str(payload.get("target_id") or uid) if sent else uid
    else:
        return None
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", s) for s in (uid, target, me)) or (bot_qq and me != bot_qq):
        return None
    sender = payload.get("sender")
    if not isinstance(sender, dict):
        sender = {}
    nick = str(sender.get("nickname") or "").strip()
    card = str(sender.get("card") or "").strip() if chat == "group" else ""
    return InboundEvent(
        session_id=make_session_id(chat, target),
        chat_type=chat,
        target_id=target,
        sender_id=me if sent else uid,
        account_id=me,
        is_self=sent,
        sender_name=card or nick or uid,
        sender_card=card,
        sender_nickname=nick,
        display_name=str(payload.get("group_name") or "") if chat == "group" else ("" if sent else nick),
        timestamp=float(_number(payload.get("time")) or time.time()),
    )


def _image(index: int, data: Segment) -> InboundImage:
    summary = str(data.get("summary") or "")
    return InboundImage(
        index=index,
        file_id=str(data.get("file_id") or data.get("file") or ""),
        url=str(data.get("url") or ""),
        summary=summary,
        is_emoji=bool(_number(data.get("sub_type") or data.get("subType"))) or summary in ("[动画表情]", "[表情包]"),
    )


def _render(segments: list[Segment], event: InboundEvent | None = None) -> str:
    parts: list[str] = []
    image_index = 0
    for seg in segments:
        kind, data = seg["type"], seg["data"]
        if kind == "text":
            parts.append(str(data.get("text") or ""))
        elif kind == "at":
            uid = str(data.get("qq") or "")
            parts.append("@" + ("全体成员" if uid == "all" else str(data.get("name") or uid)))
            if event and uid:
                event.mentioned_user_ids.append(uid)
                event.is_at_bot |= uid == event.account_id
        elif kind == "reply":
            if event:
                event.reply_to_msg_id = str(data.get("id") or "")
        elif kind == "image":
            image = _image(image_index, data)
            if event:
                event.images.append(image)
            label = "表情包" if image.is_emoji else "图片"
            summary = (" " + image.summary) if image.summary else ""
            parts.append(f"[{label}#{image_index}{summary}]")
            image_index += 1
        elif kind == "record":
            parts.append("[语音消息]")
            if event:
                event.audios.append(
                    InboundAudio(
                        index=len(event.audios),
                        file_id=str(data.get("file") or data.get("file_id") or ""),
                        url=str(data.get("url") or ""),
                    )
                )
        elif kind == "forward":
            fid = str(data.get("id") or "")
            if event and fid:
                event.forward_ids.append(fid)
            parts.append("[合并转发]")
        elif kind == "file":
            item = _file(len(event.files) if event else 0, data)
            if event:
                event.files.append(item)
            parts.append(f"[文件: {item.file_name}]")
        elif kind == "face":
            parts.append(f"[表情: {data.get('id', '')}]")
        else:
            parts.append(f"[{kind}]")
    return "".join(parts).strip()


def render_outbound_plain_text(segments: list[Segment]) -> str:
    return _render(segments)


def decode_message_event(payload: Segment, *, bot_qq: str) -> InboundEvent | None:
    if payload.get("post_type") not in {"message", "message_sent"}:
        return None
    event = _base_event(payload, bot_qq, str(payload.get("message_type") or ""))
    if event is None:
        return None
    event.platform_msg_id = str(payload.get("message_id", ""))
    event.segments = normalize_segments(payload.get("message", payload.get("raw_message")))
    event.plain_text = _render(event.segments, event)
    if not event.plain_text:
        return None
    event.pure_text = "".join(
        str(seg["data"].get("text") or "") for seg in event.segments if seg["type"] == "text"
    ).strip()
    kinds = {seg["type"] for seg in event.segments} - {"text", "at", "reply"}
    event.is_bare_image = not event.pure_text and kinds == {"image"}
    event.is_pure_emoji = (
        not event.pure_text and bool(kinds) and kinds <= {"face", "image"} and all(img.is_emoji for img in event.images)
    )
    return event


def decode_notice_event(payload: Segment, *, bot_qq: str) -> InboundEvent | None:
    if payload.get("post_type") != "notice":
        return None
    kind = payload.get("notice_type")
    event = _base_event(payload, bot_qq, "group" if payload.get("group_id") else "private")
    if event is None:
        return None
    event.is_notify = True
    if kind in {"group_recall", "friend_recall"}:
        event.event_kind = "recall"
        event.reply_to_msg_id = str(payload.get("message_id") or "")
        event.plain_text = "[撤回消息]"
    elif kind == "group_upload" and isinstance(payload.get("file"), dict):
        event.event_kind = "file"
        event.files.append(_file(0, payload["file"]))
        event.plain_text = f"[文件: {event.files[0].file_name}]"
    elif kind == "notify" and payload.get("sub_type") == "poke":
        event.event_kind = "poke"
        target = str(payload.get("target_id") or "")
        event.is_at_bot = target == event.account_id
        event.plain_text = f"[戳了戳{'我' if event.is_at_bot else target}]"
    else:
        return None
    return event


def _binary(payload: bytes) -> str:
    return "base64://" + base64.b64encode(payload).decode("ascii")


def encode_voice_segment(*, audio_bytes: bytes | None = None, audio_url: str = "") -> list[Segment]:
    if audio_bytes:
        value = _binary(audio_bytes)
    elif audio_url.startswith(("https://", "http://")):
        value = audio_url
    else:
        raise ValueError("请提供有效的音频数据或 HTTP(S) 链接")
    return [{"type": "record", "data": {"file": value}}]


def encode_outbound_segments(
    *,
    text: str = "",
    quote_msg_id: str = "",
    mention_user_ids: list[str] | None = None,
    image_bytes: bytes | None = None,
    is_emoji: bool = False,
) -> list[Segment]:
    parts: list[Segment] = []
    if quote_msg_id:
        parts.append({"type": "reply", "data": {"id": str(quote_msg_id)}})
    for uid in dict.fromkeys(mention_user_ids or []):
        if not re.fullmatch(r"[1-9][0-9]{0,19}", str(uid)):
            raise ValueError("请指定有效的用户 ID")
        parts.extend(({"type": "at", "data": {"qq": str(uid)}}, _text(" ")))
    if text:
        parts.append(_text(text))
    if image_bytes:
        data: Segment = {"file": _binary(image_bytes)}
        if is_emoji:
            data["sub_type"] = 1
        parts.append({"type": "image", "data": data})
    return parts


def build_member_aliases(members: list[Segment], *, exclude_user_id: str = "") -> dict[str, str]:
    owners: dict[str, set[str]] = {}
    for member in members:
        user = str(member.get("user_id") or "")
        if not user.isdecimal():
            continue
        for key in ("user_id", "nickname", "card"):
            alias = str(member.get(key) or "").strip()
            if alias and alias != "all":
                owners.setdefault(alias, set()).add(user)
    return {
        alias: next(iter(users)) for alias, users in owners.items() if len(users) == 1 and exclude_user_id not in users
    }


def convert_text_mentions(segments: list[Segment], aliases: dict[str, str]) -> list[Segment]:
    if not aliases:
        return segments
    names = "|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))
    mention = re.compile(rf"(?<![\w/@\\])@({names})(?![\w/@\\])")
    result: list[Segment] = []
    for seg in segments:
        if seg["type"] != "text":
            result.append(seg)
            continue
        raw = seg["data"]["text"]
        offset = 0
        for match in mention.finditer(raw):
            if offset < match.start():
                result.append(_text(raw[offset : match.start()]))
            result.append({"type": "at", "data": {"qq": aliases[match[1]]}})
            offset = match.end()
        if offset < len(raw):
            result.append(_text(raw[offset:]))
    return result


def merge_adjacent_mentions(segments: list[Segment]) -> list[Segment]:
    result: list[Segment] = []
    last_at = -1
    for segment in segments:
        if segment["type"] == "at":
            if last_at >= 0 and segment["data"]["qq"] == result[last_at]["data"]["qq"]:
                del result[last_at + 1 :]
                continue
            last_at = len(result)
        elif segment["type"] != "text" or segment["data"]["text"].strip():
            last_at = -1
        result.append(segment)
    return result
