"""Trusted in-process extension API. Separate from the sandboxed market worker API."""

from __future__ import annotations

from maibot_mcp.source_extensions import source_entries
from maibot_mcp.plugin_runtime.ports import (
    ChatPort,
    MemoryPort,
    ModelPort,
    SessionPort,
    SettingsPort,
    StoragePort,
    VoicePort,
)
from dataclasses import dataclass
from functools import cache
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any, TYPE_CHECKING, Callable, Iterator
import re

if TYPE_CHECKING:
    from .contracts import NativePlugin
    from .host_embedding import HostEmbeddingFacade


@dataclass(frozen=True, slots=True)
class PluginHost:
    """Explicit capabilities for trusted code. No application or peer plugin references."""

    plugins_root: Path
    db: StoragePort
    config_manager: SettingsPort
    llm_client: ModelPort
    focus_manager: SessionPort
    onebot: ChatPort
    voice_tts: VoicePort
    memory_service: MemoryPort
    embedding: HostEmbeddingFacade
    session_allowed: Callable[[str, str], bool]
    suppress_idle: Callable[[str], bool]
    higher_priority_active: Callable[[str, int], bool]
    notify_activity: Callable[[str], None]

    def data_dir_for(self, plugin_id: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", plugin_id):
            raise ValueError("Invalid native plugin ID")
        return self.plugins_root / plugin_id / "data"


def bundled_modules() -> Iterator[ModuleType]:
    """Discover trusted source packages only. Never search the instance or sys.path."""
    for name, entry in source_entries():
        module = import_module(f"maibot_mcp.plugins.{name}")
        if not module.__file__ or Path(module.__file__).resolve() != entry:
            raise ImportError(f"Native plugin path mismatch: {name}")
        if callable(getattr(module, "create_plugin", None)):
            yield module


def bundled_factories() -> list[Callable[[PluginHost], NativePlugin]]:
    return [module.create_plugin for module in bundled_modules()]


@dataclass(frozen=True, slots=True)
class AgentFeatures:
    """Static contributions of an installed distribution to agent transports."""

    tools: tuple[str, ...] = ()
    preview_tools: tuple[str, ...] = ()
    preview_dirs: tuple[str, ...] = ()
    protected_paths: tuple[str, ...] = ()
    reply_example: str = ""
    guide: Callable[[bool, str, str], str] | None = None
    prompt_data: Callable[[Any], dict[str, Any]] | None = None
    long_tools: tuple[str, ...] = ()
    uncertain_timeout_tools: tuple[str, ...] = ()


@cache
def agent_features() -> tuple[AgentFeatures, ...]:
    # Installation and removal take effect on process restart.
    return tuple(
        features for mod in bundled_modules() if isinstance(features := getattr(mod, "AGENT", None), AgentFeatures)
    )
