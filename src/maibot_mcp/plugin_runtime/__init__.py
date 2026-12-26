"""Unified plugin runtime supporting first-party native plugins and unmodified maibot_sdk v2 workers."""

from .contracts import (
    BatchContextView,
    BatchUserMessageView,
    InstalledPluginRecord,
    NativePlugin,
    NativePluginMeta,
    PluginCommandContext,
    PluginCommandResult,
    PluginCommandSpec,
    PluginHostPolicy,
    PluginToolContext,
    PluginToolResult,
    PluginToolSpec,
)
from .host_embedding import HostEmbeddingFacade, LlmClientEmbeddingFacade
from .host_send import HostSendService, ScopedSendGuard
from .manager import PluginRuntimeManager, validate_tool_arguments

__all__ = [
    "BatchContextView",
    "BatchUserMessageView",
    "HostEmbeddingFacade",
    "HostSendService",
    "InstalledPluginRecord",
    "LlmClientEmbeddingFacade",
    "NativePlugin",
    "NativePluginMeta",
    "PluginCommandContext",
    "PluginCommandResult",
    "PluginCommandSpec",
    "PluginHostPolicy",
    "PluginRuntimeManager",
    "PluginToolContext",
    "PluginToolResult",
    "PluginToolSpec",
    "ScopedSendGuard",
    "validate_tool_arguments",
]
