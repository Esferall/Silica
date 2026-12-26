"""Unified contracts for first-party native plugins and maibot_sdk v2 bridged plugins."""

from __future__ import annotations

from .attachments import AttachmentSpec

from .extensions import SessionMode

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Literal, Optional, Sequence, Tuple, Type

from pydantic import BaseModel, Field

import asyncio

PluginKind = Literal["native", "sdk_v2"]
PluginStatus = Literal["running", "disabled", "error", "stopped"]
TriggerMode = Literal["prefix_or_at", "prefix_only", "bare_allowed"]
ChatFilterMode = Literal["all", "whitelist", "blacklist"]


class PluginHostPolicy(BaseModel):
    """Host-enforced command trigger & chat visibility policy per plugin."""

    trigger_mode: TriggerMode = "prefix_or_at"
    chat_filter_mode: ChatFilterMode = "all"
    allowed_groups: List[str] = Field(default_factory=list)
    allowed_users: List[str] = Field(default_factory=list)
    allow_send: bool = True
    allow_tool_calls: bool = True
    command_timeout_seconds: float = Field(default=30.0, ge=2.0, le=120.0)
    tool_timeout_seconds: float = Field(default=45.0, ge=2.0, le=180.0)


@dataclass(frozen=True, slots=True)
class PluginCommandSpec:
    """Declarative command descriptor registered into PluginRegistry."""

    plugin_id: str
    name: str
    pattern: str
    description: str = ""
    usage: str = ""
    examples: Tuple[str, ...] = ()
    aliases: Tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PluginToolSpec:
    """Declarative tool descriptor exposed via MCP proxy or fixed first-party top-level route."""

    plugin_id: str
    name: str
    description: str = ""
    brief_description: str = ""
    parameters_schema: Dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}, "additionalProperties": False})
    chat_scope: Literal["all", "group", "private"] = "all"
    has_side_effects: bool = True
    requires_session: bool = False
    expose_via_proxy: bool = True
    top_level_name: str = ""
    read_only_hint: bool = False
    open_world_hint: bool = True
    validate_args_in_plugin: bool = False
    timeout_override_seconds: Optional[float] = None
    allow_filtered_listing: bool = False

    @property
    def tool_id(self) -> str:
        return f"{self.plugin_id}.{self.name}"


@dataclass(frozen=True, slots=True)
class BatchUserMessageView:
    """Immutable snapshot of a user message inside an active FocusBatch."""

    platform: str
    sender_id: str
    text: str


@dataclass(slots=True)
class BatchContextView:
    """Read-only host view giving native plugins scoped access to FocusBatch/clear/recall checks."""

    grant_id: str
    allow_send: bool
    is_session_allowed: Callable[[str], bool]
    is_private_cross_session_blocked: Callable[[str, str], bool]
    clear_epoch: Callable[[str], int]
    is_batch_valid_and_unsettled: Callable[[str], bool]
    batch_session_ids: Callable[[str], List[str]]
    batch_has_session: Callable[[str, str], bool]
    batch_clear_epoch: Callable[[str, str], Optional[int]]
    is_message_recalled: Callable[[str, str], bool]
    find_batch_user_message: Callable[[str, str, str], Optional[BatchUserMessageView]]
    matches_admin_principal: Callable[[str, str, Sequence[str]], bool]
    dlp_secrets: Callable[[], List[str]]
    cancel_event: Optional[asyncio.Event] = None


@dataclass(slots=True)
class PluginCommandResult:
    """Outcome of running a plugin @Command handler."""

    handled: bool = False
    message: str = ""
    block_propagation: bool = False
    sent_any: bool = False
    send_uncertain: bool = False


@dataclass(slots=True)
class PluginToolResult:
    """Typed outcome of a plugin @Tool call, supporting text, structured data, and preview images."""

    ok: bool = True
    text: str = ""
    data: Dict[str, Any] = field(default_factory=dict)
    images: List[Tuple[bytes, str]] = field(default_factory=list)  # (raw_bytes, mime_type)
    preview_paths: List[str] = field(default_factory=list)  # host-validated whitelisted local image paths for read_file
    error: str = ""
    sent_any: bool = False


@dataclass(slots=True)
class PluginCommandContext:
    """Minimal trusted command execution context passed to a native plugin."""

    plugin_id: str
    session_id: str
    platform: str
    chat_type: str
    target_id: str
    display_name: str
    sender_id: str
    sender_name: str
    platform_msg_id: str
    raw_text: str
    matched_text: str
    is_at_bot: bool
    matched_groups: Dict[str, str]
    send_text: Callable[[str], Awaitable[Dict[str, Any]]]
    send_image: Callable[[bytes, str], Awaitable[Dict[str, Any]]]


@dataclass(slots=True)
class PluginToolContext:
    """Minimal trusted MCP tool execution context passed to a native plugin."""

    plugin_id: str
    grant_id: str
    session_id: str
    chat_type: str
    target_id: str
    display_name: str
    allow_send: bool
    batch_id: str
    send_text: Callable[[str], Awaitable[Dict[str, Any]]]
    send_image: Callable[[bytes, str], Awaitable[Dict[str, Any]]]
    batch_view: Optional[BatchContextView] = None


@dataclass(frozen=True, slots=True)
class NativePluginMeta:
    """Metadata for a first-party in-process plugin."""

    plugin_id: str
    name: str
    version: str
    description: str
    author: str = "Silica"
    capabilities: Tuple[str, ...] = ("send.text", "send.image")
    default_enabled: bool = True
    hide_command_image_replies: bool = False


class NativePlugin:
    """Base class for first-party in-process Silica plugins."""

    meta: NativePluginMeta
    session_mode: SessionMode | None = None
    session_editor: dict[str, Any] | None = None
    # Optional link to a pre-existing configuration field. New packages own their settings.
    enabled_path: tuple[str, ...] = ()
    workspace: str = ""
    idle_sender: str = ""

    def reply_attachment(self) -> AttachmentSpec | None:
        return None


    def on_session_activity(self, session_id: str) -> None:
        """Receive activity notifications without depending on the originating plugin."""


    def mount_routes(self, router: Any) -> None:
        """Optional authenticated management endpoints for native plugins."""

    config_model: Optional[Type[BaseModel]] = None

    def __init__(self, *, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._config: Optional[BaseModel] = None

    @property
    def config(self) -> Any:
        if self._config is None and self.config_model is not None:
            self._config = self.config_model()
        return self._config

    def load_config_dict(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        if self.config_model is None:
            return {}
        validated = self.config_model.model_validate(raw or {})
        self._config = validated
        return validated.model_dump(mode="json")

    def dump_config_dict(self) -> Dict[str, Any]:
        if self.config_model is None:
            return {}
        return self.config.model_dump(mode="json")

    def config_json_schema(self) -> Dict[str, Any]:
        if self.config_model is None:
            return {}
        return self.config_model.model_json_schema()

    def get_commands(self) -> Sequence[PluginCommandSpec]:
        return ()

    def get_tools(self) -> Sequence[PluginToolSpec]:
        return ()

    def check_before_image_send(self, session_id: str, caption_note: str) -> Optional[str]:
        """Optional synchronous final policy gate invoked right before adapter image delivery (no await gap)."""
        return None

    async def on_start(self) -> None:
        return None

    async def on_stop(self) -> None:
        return None

    async def on_config_updated(self) -> None:
        return None

    async def on_inbound_event(self, event: Any) -> None:
        return None

    def on_session_cleared(self, session_id: str) -> None:
        return None

    def get_recent_logs(self, limit: int = 100) -> List[str]:
        return []

    def get_dlp_secrets(self) -> List[str]:
        return []

    async def build_pre_injections(self, batch: Any) -> Dict[str, Any]:
        return {}

    async def handle_command(
        self,
        command_name: str,
        ctx: PluginCommandContext,
    ) -> PluginCommandResult:
        return PluginCommandResult(handled=False)

    async def handle_tool(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        ctx: PluginToolContext,
    ) -> PluginToolResult:
        return PluginToolResult(ok=False, error=f"未知插件工具: {tool_name}")


@dataclass(slots=True)
class InstalledPluginRecord:
    """Persisted metadata for an installed (native or market SDK v2) plugin, including version lock and rollback info."""

    plugin_id: str
    kind: PluginKind
    name: str
    version: str
    description: str = ""
    author: str = ""
    enabled: bool = True
    install_dir: str = ""
    release_id: str = ""
    venv_dir: str = ""
    source: str = "builtin"
    source_ref: str = ""
    repository_url: str = ""
    target_ref: str = ""
    resolved_commit: str = ""
    archive_url: str = ""
    archive_sha256: str = ""
    capabilities: List[str] = field(default_factory=list)
    policy: PluginHostPolicy = field(default_factory=PluginHostPolicy)
    previous_snapshot: Optional[Dict[str, Any]] = None
    install_history: List[Dict[str, Any]] = field(default_factory=list)
    installed_at: float = 0.0
    updated_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "kind": self.kind,
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "author": self.author,
            "enabled": self.enabled,
            "install_dir": self.install_dir,
            "release_id": self.release_id,
            "venv_dir": self.venv_dir,
            "source": self.source,
            "source_ref": self.source_ref,
            "repository_url": self.repository_url,
            "target_ref": self.target_ref,
            "resolved_commit": self.resolved_commit,
            "archive_url": self.archive_url,
            "archive_sha256": self.archive_sha256,
            "capabilities": list(self.capabilities),
            "policy": self.policy.model_dump(mode="json"),
            "previous_snapshot": dict(self.previous_snapshot) if isinstance(self.previous_snapshot, dict) else None,
            "install_history": [dict(h) for h in self.install_history if isinstance(h, dict)],
            "installed_at": self.installed_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "InstalledPluginRecord":
        pol = PluginHostPolicy.model_validate(raw.get("policy") or {})
        prev_raw = raw.get("previous_snapshot")
        prev_snap = dict(prev_raw) if isinstance(prev_raw, dict) else None
        hist_raw = raw.get("install_history")
        history = [dict(h) for h in hist_raw if isinstance(h, dict)] if isinstance(hist_raw, list) else []
        return cls(
            plugin_id=str(raw.get("plugin_id") or "").strip(),
            kind="sdk_v2" if raw.get("kind") == "sdk_v2" else "native",
            name=str(raw.get("name") or raw.get("plugin_id") or "").strip(),
            version=str(raw.get("version") or "0.0.0").strip(),
            description=str(raw.get("description") or "").strip(),
            author=str(raw.get("author") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            install_dir=str(raw.get("install_dir") or "").strip(),
            release_id=str(raw.get("release_id") or "").strip(),
            venv_dir=str(raw.get("venv_dir") or "").strip(),
            source=str(raw.get("source") or "builtin").strip(),
            source_ref=str(raw.get("source_ref") or "").strip(),
            repository_url=str(raw.get("repository_url") or "").strip(),
            target_ref=str(raw.get("target_ref") or "").strip(),
            resolved_commit=str(raw.get("resolved_commit") or "").strip(),
            archive_url=str(raw.get("archive_url") or "").strip(),
            archive_sha256=str(raw.get("archive_sha256") or "").strip(),
            capabilities=[str(c).strip() for c in (raw.get("capabilities") or []) if str(c).strip()],
            policy=pol,
            previous_snapshot=prev_snap,
            install_history=history[-12:],
            installed_at=float(raw.get("installed_at") or 0.0),
            updated_at=float(raw.get("updated_at") or 0.0),
        )
