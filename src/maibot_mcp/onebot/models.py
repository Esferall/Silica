"""Transport-independent, mutable events consumed by Focus and media workers."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any


def parse_session_id(session_id: str) -> tuple[str, str, str]:
    """Keep the persisted SID stable. Never silently reinterpret an invalid chat scope."""
    parts = session_id.split(":")
    if len(parts) != 3 or parts[1] not in {"private", "group"}:
        raise ValueError("会话 ID 应为 platform:private|group:target")
    if any(not p or any(c.isspace() for c in p) for p in parts):
        raise ValueError("会话 ID 不允许空字段或空白字符")
    return parts[0], parts[1], parts[2]


def make_session_id(chat_type: str, target_id: str, platform: str = "qq") -> str:
    sid = f"{platform}:{chat_type}:{target_id}"
    parse_session_id(sid)
    return sid


@dataclass
class InboundImage:
    index: int
    file_id: str = ""
    url: str = ""
    summary: str = ""
    is_emoji: bool = False
    local_path: str = ""
    mime_type: str = ""
    sha256: str = ""


@dataclass
class InboundAudio:
    index: int
    file_id: str = ""
    url: str = ""
    local_path: str = ""
    transcript: str = ""


@dataclass
class InboundFile:
    index: int
    file_id: str = ""
    file_name: str = ""
    byte_size: int = 0
    busid: int = 0
    url: str = ""
    local_path: str = ""
    record_id: str = ""


@dataclass(kw_only=True)
class InboundEvent:
    session_id: str
    chat_type: str
    target_id: str
    sender_id: str
    platform: str = "qq"
    account_id: str = ""
    platform_msg_id: str = ""
    reply_to_msg_id: str = ""
    sender_name: str = ""
    sender_card: str = ""
    sender_nickname: str = ""
    display_name: str = ""
    timestamp: float = field(default_factory=time.time)
    received_at: float = field(default_factory=time.time)
    plain_text: str = ""
    pure_text: str = ""
    segments: list[dict[str, Any]] = field(default_factory=list)
    mentioned_user_ids: list[str] = field(default_factory=list)
    images: list[InboundImage] = field(default_factory=list)
    audios: list[InboundAudio] = field(default_factory=list)
    files: list[InboundFile] = field(default_factory=list)
    forward_ids: list[str] = field(default_factory=list)
    event_kind: str = "message"
    domain: str = "real_chat"
    is_self: bool = False
    is_notify: bool = False
    is_at_bot: bool = False
    is_command: bool = False
    clear_context_marker: bool = False
    is_bare_image: bool = False
    is_pure_emoji: bool = False
    focus_seq: int = 0
    db_id: int = 0
