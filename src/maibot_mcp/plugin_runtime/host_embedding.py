"""Narrow host embedding facade injected into first-party native plugins."""

from __future__ import annotations

from typing import TYPE_CHECKING, List, Optional, Protocol, Sequence

if TYPE_CHECKING:
    from maibot_mcp.core.config import ConfigManager
    from maibot_mcp.core.llm_client import OpenAICompatClient


class HostEmbeddingFacade(Protocol):
    """Minimal embedding capability exposed to native plugins without leaking full LLM client/config."""

    def is_configured(self) -> bool: ...

    def model_name(self) -> str: ...

    async def create_embeddings(self, texts: Sequence[str]) -> List[List[float]]: ...


class LlmClientEmbeddingFacade:
    """Adapter binding HostEmbeddingFacade strictly to the host 'embedding' model slot."""

    def __init__(
        self,
        *,
        config_manager: "ConfigManager",
        llm_client: Optional["OpenAICompatClient"] = None,
    ) -> None:
        self._config_manager = config_manager
        self._llm = llm_client

    def is_configured(self) -> bool:
        return self._llm is not None and self._llm.is_task_configured("embedding")

    def model_name(self) -> str:
        return self._config_manager.config.models.embedding.model

    async def create_embeddings(self, texts: Sequence[str]) -> List[List[float]]:
        if self._llm is None or not self._llm.is_task_configured("embedding"):
            raise RuntimeError("宿主 embedding 模型未配置")
        return await self._llm.create_embeddings("embedding", list(texts))
