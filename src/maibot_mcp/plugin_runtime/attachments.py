"""Per-request attachment state. Only the host binds outbound capabilities."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, TYPE_CHECKING

if TYPE_CHECKING:
    from .contracts import PluginToolResult


@dataclass(frozen=True)
class AttachmentSpec:
    argument: str
    receipt: str
    label: str
    invalid_error: str
    id_field: str
    schema: dict[str, Any]
    validate: Callable[[list[str], str], Awaitable[tuple[list[str], list[dict[str, str]]]]]
    send: Callable[[AttachmentSend], Awaitable[None]]


@dataclass
class PendingAttachment:
    plugin_id: str
    spec: AttachmentSpec
    ids: list[str]
    options: dict[str, Any]
    skipped: list[dict[str, str]] = field(default_factory=list)
    sent: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AttachmentSend:
    request: PendingAttachment
    session_id: str
    still_valid: Callable[[], bool]
    record: Callable[[dict[str, Any]], None]
    send_image: Callable[[bytes, str], Awaitable[dict[str, Any]]]
    invoke_tool: Callable[[str, dict[str, Any]], Awaitable[PluginToolResult]]
