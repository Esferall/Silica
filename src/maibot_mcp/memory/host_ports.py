"""Six typed Host Ports decoupling vendored A_Memorix (schema v26) from MaiBot internals.

Ports:
1. Config Port (`config_manager`, `global_config`, `get_instance_root`, `APIProvider`, `ModelInfo`, `TaskConfig`)
2. LLM Port (`llm_service`, `LLMServiceClient`, `LLMServiceRequest`, `LLMServiceResult`, `LLMGenerationOptions`)
3. Embedding Port (`EmbeddingRequest`, `client_registry`, `EmbeddingServiceClient`, `NetworkConnectionError`)
4. Identity & Chat Port (`chat_manager`, `get_person_id`, `is_bot_self`, `PersonInfo`, `Messages`)
5. Message & DB Port (`get_db_session`, `find_messages`, `message_service`, `_render_without_reply_components`, components)
6. Prompt & Async Port (`load_prompt`, `load_prompt_template`, `extract_prompt_placeholders`, `run_sync_work`, `chat_migration_gate`)
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, Generator, List, Optional, Tuple
from urllib.parse import urlsplit

from sqlalchemy import Column, Float, Integer, String, literal
from sqlalchemy.orm import column_property, declarative_base, synonym
from sqlmodel import Session, select

import asyncio
import json
import re
import threading

from maibot_mcp.core.config import ConfigManager, ModelTaskConfig
from maibot_mcp.core.database import DatabaseManager
from maibot_mcp.core.llm_client import OpenAICompatClient
from maibot_mcp.core.logging import get_logger
from maibot_mcp.core.models import ChatSessionRecord, MessageRecord
from maibot_mcp.core.quota_fallback import QuotaFallbackBroker
from maibot_mcp.onebot.models import parse_session_id

if TYPE_CHECKING:
    from maibot_mcp.learning.codex_pool import CodexPool

logger = get_logger("memory.host_ports")

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"


# ---------------------------------------------------------------------------
# Runtime Host Binding Container
# ---------------------------------------------------------------------------


@dataclass
class _HostRuntimeState:
    config_manager: Optional[ConfigManager] = None
    db: Optional[DatabaseManager] = None
    llm_client: Optional[OpenAICompatClient] = None
    bot_qq_getter: Optional[Callable[[], str]] = None
    quota_fallback: Optional[QuotaFallbackBroker] = None
    codex_pool: Optional[CodexPool] = None


_state_lock = threading.RLock()
_state = _HostRuntimeState()


def bind_host_ports(
    *,
    config_manager: ConfigManager,
    db: DatabaseManager,
    llm_client: OpenAICompatClient,
    bot_qq_getter: Optional[Callable[[], str]] = None,
    quota_fallback: Optional[QuotaFallbackBroker] = None,
    codex_pool: Optional[CodexPool] = None,
) -> None:
    """Bind active Silica runtime objects for the vendored A_Memorix kernel."""
    with _state_lock:
        _state.config_manager = config_manager
        _state.db = db
        _state.llm_client = llm_client
        _state.bot_qq_getter = bot_qq_getter
        _state.quota_fallback = quota_fallback
        _state.codex_pool = codex_pool


def unbind_host_ports() -> None:
    """Clear active host port bindings (primarily for test isolation)."""
    with _state_lock:
        _state.config_manager = None
        _state.db = None
        _state.llm_client = None
        _state.bot_qq_getter = None
        _state.quota_fallback = None
        _state.codex_pool = None


def get_instance_root() -> Path:
    with _state_lock:
        if _state.config_manager is not None:
            return _state.config_manager.root_dir
    return Path.cwd().resolve()


# ---------------------------------------------------------------------------
# Port 1: Config Port
# ---------------------------------------------------------------------------


class NetworkConnectionError(RuntimeError):
    """Retriable network error raised by embedding clients."""


@dataclass
class APIProvider:
    name: str
    base_url: str
    api_key: str = ""
    client_type: str = "openai"
    timeout: float = 120.0
    max_retry: int = 2
    retry_interval: float = 2.0


@dataclass
class ModelInfo:
    name: str
    model_identifier: str
    api_provider: str
    extra_params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class TaskConfig:
    model_list: List[str] = field(default_factory=list)
    max_tokens: int = 4096
    temperature: float = 0.5
    selection_strategy: str = "random"
    hard_timeout: float = 120.0


@dataclass
class _ModelTaskConfigView:
    embedding: TaskConfig
    memory: TaskConfig
    fast_model: TaskConfig
    utils: TaskConfig
    vlm: TaskConfig
    image_embedding: TaskConfig


@dataclass
class _ModelConfigView:
    api_providers: List[APIProvider]
    models: List[ModelInfo]
    models_dict: Dict[str, ModelInfo]
    model_task_config: _ModelTaskConfigView


class _ConfigManagerPort:
    """Bridges A_Memorix config_manager lookups onto Silica ConfigManager."""

    def __init__(self) -> None:
        self._callbacks: List[Callable[..., Any]] = []

    def get_model_config(self) -> _ModelConfigView:
        with _state_lock:
            cm = _state.config_manager
            pool = _state.codex_pool
        if cm is None:
            empty = TaskConfig()
            return _ModelConfigView(
                api_providers=[],
                models=[],
                models_dict={},
                model_task_config=_ModelTaskConfigView(
                    embedding=empty,
                    memory=empty,
                    fast_model=empty,
                    utils=empty,
                    vlm=empty,
                    image_embedding=empty,
                ),
            )
        mcfg = cm.config.models
        providers = [
            APIProvider(
                name=p.name,
                base_url=p.base_url,
                api_key=p.api_key,
                timeout=p.timeout_seconds,
            )
            for p in mcfg.providers
        ]
        models: List[ModelInfo] = []
        models_dict: Dict[str, ModelInfo] = {}

        def _make_task(task_name: str, task: ModelTaskConfig) -> TaskConfig:
            if not task.provider or not task.model:
                pooled = task_name in ("memory", "vlm") and pool is not None and pool.active
                return TaskConfig(
                    model_list=["codex-pool"] if pooled else [],
                    max_tokens=task.max_tokens,
                    temperature=task.temperature,
                )
            # Keep raw model identifier as ModelInfo.name when non-colliding so A_Memorix
            # text embedding vector space fingerprints match MaiBot's model_config.toml bit-for-bit.
            model_key = task.model if task.model not in models_dict else f"{task_name}:{task.model}"
            extra: Dict[str, Any] = {}
            dim_mode = cm.config.memory.embedding_dimension_request_mode
            if task_name == "embedding":
                if dim_mode == "always":
                    target_dim = task.dimension if task.dimension > 0 else cm.config.memory.embedding_dimension
                    if target_dim > 0:
                        extra["dimensions"] = target_dim
                elif dim_mode == "explicit" and task.dimension > 0:
                    extra["dimensions"] = task.dimension
            elif task.dimension > 0:
                extra["dimensions"] = task.dimension
            info = ModelInfo(
                name=model_key,
                model_identifier=task.model,
                api_provider=task.provider,
                extra_params=extra,
            )
            models.append(info)
            models_dict[model_key] = info
            return TaskConfig(
                model_list=[model_key],
                max_tokens=task.max_tokens,
                temperature=task.temperature,
            )

        emb_task = _make_task("embedding", mcfg.embedding)
        mem_task = _make_task("memory", mcfg.memory)
        fast_task = _make_task("fast_model", mcfg.fast_model)
        utils_task = fast_task if fast_task.model_list else mem_task
        vlm_task = _make_task("vlm", mcfg.vlm)
        img_emb_task = _make_task("image_embedding", mcfg.image_embedding)

        return _ModelConfigView(
            api_providers=providers,
            models=models,
            models_dict=models_dict,
            model_task_config=_ModelTaskConfigView(
                embedding=emb_task,
                memory=mem_task,
                fast_model=fast_task,
                utils=utils_task,
                vlm=vlm_task,
                image_embedding=img_emb_task,
            ),
        )

    def register_reload_callback(self, callback: Callable[..., Any], **_kwargs: Any) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def unregister_reload_callback(self, callback: Callable[..., Any]) -> None:
        if callback in self._callbacks:
            self._callbacks.remove(callback)


class _IntegrationConfigView:
    """Dynamic view over live AppConfig.memory for A_Memorix integration policies."""

    @staticmethod
    def _mem() -> Any:
        with _state_lock:
            cm = _state.config_manager
        return cm.config.memory if cm is not None else None

    @property
    def feedback_correction_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_enabled) if m is not None else False

    @property
    def feedback_correction_window_hours(self) -> float:
        m = self._mem()
        return float(m.feedback_correction_window_hours) if m is not None else 12.0

    @property
    def feedback_correction_check_interval_minutes(self) -> int:
        m = self._mem()
        return int(m.feedback_correction_check_interval_minutes) if m is not None else 30

    @property
    def feedback_correction_batch_size(self) -> int:
        m = self._mem()
        return int(m.feedback_correction_batch_size) if m is not None else 20

    @property
    def feedback_correction_auto_apply_threshold(self) -> float:
        m = self._mem()
        return float(m.feedback_correction_auto_apply_threshold) if m is not None else 0.85

    @property
    def feedback_correction_max_feedback_messages(self) -> int:
        m = self._mem()
        return int(m.feedback_correction_max_feedback_messages) if m is not None else 30

    @property
    def feedback_correction_max_messages(self) -> int:
        return self.feedback_correction_max_feedback_messages

    @property
    def feedback_correction_prefilter_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_prefilter_enabled) if m is not None else True

    @property
    def feedback_correction_paragraph_mark_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_paragraph_mark_enabled) if m is not None else True

    @property
    def feedback_correction_paragraph_hard_filter_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_paragraph_hard_filter_enabled) if m is not None else True

    @property
    def feedback_correction_episode_query_block_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_episode_query_block_enabled) if m is not None else True

    @property
    def feedback_correction_episode_rebuild_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_episode_rebuild_enabled) if m is not None else False

    @property
    def feedback_correction_profile_refresh_enabled(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_profile_refresh_enabled) if m is not None else True

    @property
    def feedback_correction_profile_force_refresh_on_read(self) -> bool:
        m = self._mem()
        return bool(m.feedback_correction_profile_force_refresh_on_read) if m is not None else False

    @property
    def feedback_correction_reconcile_batch_size(self) -> int:
        m = self._mem()
        return int(m.feedback_correction_reconcile_batch_size) if m is not None else 20

    @property
    def feedback_correction_reconcile_interval_minutes(self) -> int:
        m = self._mem()
        return int(m.feedback_correction_reconcile_interval_minutes) if m is not None else 30

    @property
    def fuzzy_modify_enabled(self) -> bool:
        m = self._mem()
        return bool(m.fuzzy_modify_enabled) if m is not None else False

    @property
    def fuzzy_modify_allow_global_scope(self) -> bool:
        m = self._mem()
        return bool(m.fuzzy_modify_allow_global_scope) if m is not None else False

    @property
    def fuzzy_modify_auto_execute_enabled(self) -> bool:
        m = self._mem()
        return bool(m.fuzzy_modify_auto_execute_enabled) if m is not None else False

    @property
    def fuzzy_modify_candidate_limit(self) -> int:
        m = self._mem()
        return int(m.fuzzy_modify_candidate_limit) if m is not None else 20

    @property
    def fuzzy_modify_confirm_threshold(self) -> float:
        m = self._mem()
        return float(m.fuzzy_modify_confirm_threshold) if m is not None else 0.85

    @property
    def fuzzy_modify_max_targets(self) -> int:
        m = self._mem()
        return int(m.fuzzy_modify_max_targets) if m is not None else 5

    @property
    def episode_auto_build_enabled(self) -> bool:
        m = self._mem()
        return bool(m.episode_enabled and m.episode_generation_enabled) if m is not None else False

    @property
    def episode_rebuild_on_feedback(self) -> bool:
        return self.feedback_correction_episode_rebuild_enabled

    @property
    def person_profile_refresh_enabled(self) -> bool:
        m = self._mem()
        return bool(m.person_profile_enabled) if m is not None else True

    @property
    def person_profile_refresh_debounce_seconds(self) -> float:
        m = self._mem()
        return float(m.person_profile_refresh_debounce_seconds) if m is not None else 60.0

    @property
    def person_profile_refresh_max_retry(self) -> int:
        return 3

    @property
    def person_profile_refresh_queue_batch_size(self) -> int:
        m = self._mem()
        return int(m.person_profile_max_refresh_per_cycle) if m is not None else 10

    @property
    def person_profile_refresh_queue_interval_seconds(self) -> float:
        return 60.0

    @property
    def person_profile_refresh_retry_backoff_seconds(self) -> float:
        return 30.0


class _AMemorixConfigSection:
    integration = _IntegrationConfigView()


class _BotConfigView:
    @property
    def nickname(self) -> str:
        with _state_lock:
            cm = _state.config_manager
        return cm.config.personality.nickname if cm is not None else "麦麦"


class _PersonalityConfigView:
    @property
    def personality(self) -> str:
        with _state_lock:
            cm = _state.config_manager
        return cm.config.personality.personality if cm is not None else ""


class _GlobalConfigPort:
    bot = _BotConfigView()
    personality = _PersonalityConfigView()
    a_memorix = _AMemorixConfigSection()


config_manager = _ConfigManagerPort()
global_config = _GlobalConfigPort()


# ---------------------------------------------------------------------------
# Port 2: LLM Port
# ---------------------------------------------------------------------------


@dataclass
class LLMGenerationOptions:
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    response_format: Optional[Dict[str, Any]] = None


@dataclass
class LLMServiceRequest:
    task_name: str
    request_type: str = ""
    prompt: str = ""
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None


@dataclass
class LLMServiceResult:
    success: bool
    response: str = ""
    reasoning: str = ""
    model_name: str = ""
    error: str = ""

    @property
    def completion(self) -> "LLMServiceResult":
        """兼容 A_Memorix 上游对 result.completion.response 的契约访问。"""
        return self

    @classmethod
    def from_response_result(cls, completion: Any) -> "LLMServiceResult":
        if isinstance(completion, LLMServiceResult):
            return completion
        if isinstance(completion, tuple):
            text = str(completion[0] or "")
            return cls(success=True, response=text)
        text = str(getattr(completion, "response", "") or getattr(completion, "content", "") or completion or "")
        return cls(success=True, response=text)

    @classmethod
    def from_error(cls, message: str, detail: str = "") -> "LLMServiceResult":
        return cls(success=False, response="", error=detail or message)


class _DummyOrchestrator:
    def __init__(self, task_config: Optional[TaskConfig] = None) -> None:
        self.model_for_task = task_config or TaskConfig()
        self.model_usage: Dict[str, Tuple[int, int, int]] = {}

    def _refresh_task_config(self) -> TaskConfig:
        return self.model_for_task


class LLMServiceClient:
    """Adapter presenting MaiBot's LLMServiceClient interface over OpenAICompatClient."""

    def __init__(self, *, task_name: str = "memory", request_type: str = "") -> None:
        self.task_name = self._normalize_task_name(task_name)
        self.request_type = request_type
        self._orchestrator = _DummyOrchestrator()

    @staticmethod
    def _normalize_task_name(name: str) -> str:
        token = str(name or "memory").strip().lower()
        if token in ("fast_model", "utils"):
            with _state_lock:
                client = _state.llm_client
            if client is not None and client.is_task_configured("fast_model"):
                return "fast_model"
            return "memory"
        if token in ("memory", "learner", "emoji", "vlm"):
            return token
        return "memory"

    async def generate_response(
        self,
        *,
        prompt: str,
        options: Optional[LLMGenerationOptions] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> LLMServiceResult:
        with _state_lock:
            client = _state.llm_client
            quota_fallback = _state.quota_fallback
            pool = _state.codex_pool
        if client is None:
            return LLMServiceResult.from_error("LLM 客户端未绑定")
        eff_temp = options.temperature if options is not None and options.temperature is not None else temperature
        eff_max = options.max_tokens if options is not None and options.max_tokens is not None else max_tokens
        eff_fmt = options.response_format if options is not None else None
        try:
            if self.task_name == "memory" and pool is not None:
                pooled = await pool.try_memory_call(prompt=prompt, response_format=eff_fmt)
                if pooled is not None:
                    return LLMServiceResult(success=True, response=pooled, model_name="codex-pool")
            if quota_fallback is not None:
                text, eff_model = await quota_fallback.chat_completion_with_fallback(
                    client,
                    self.task_name,
                    [{"role": "user", "content": prompt}],
                    temperature=eff_temp,
                    max_tokens=eff_max,
                    response_format=eff_fmt,
                )
            else:
                text = await client.chat_completion(
                    self.task_name,
                    [{"role": "user", "content": prompt}],
                    temperature=eff_temp,
                    max_tokens=eff_max,
                    response_format=eff_fmt,
                )
                eff_model = self.task_name
            return LLMServiceResult(success=True, response=text, model_name=eff_model)
        except Exception as exc:
            logger.warning("A_Memorix LLM 调用失败 (task=%s): %s", self.task_name, exc)
            return LLMServiceResult.from_error(str(exc))

    async def generate_response_async(
        self,
        prompt: str,
        *,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
    ) -> Tuple[str, Tuple[str, str, None]]:
        res = await self.generate_response(prompt=prompt, temperature=temperature, max_tokens=max_tokens)
        if not res.success:
            raise RuntimeError(res.error or "LLM 生成失败")
        return res.response, (res.reasoning, res.model_name, None)


class _LLMServiceModule:
    LLMServiceClient = LLMServiceClient
    LLMServiceRequest = LLMServiceRequest
    LLMServiceResult = LLMServiceResult
    LLMGenerationOptions = LLMGenerationOptions

    @staticmethod
    def get_available_models() -> Dict[str, TaskConfig]:
        mcfg = config_manager.get_model_config().model_task_config
        result: Dict[str, TaskConfig] = {}
        if mcfg.memory.model_list:
            result["memory"] = mcfg.memory
        if mcfg.fast_model.model_list:
            result["fast_model"] = mcfg.fast_model
        if mcfg.utils.model_list:
            result["utils"] = mcfg.utils
        return result

    @staticmethod
    async def generate(request: LLMServiceRequest) -> LLMServiceResult:
        client = LLMServiceClient(task_name=request.task_name, request_type=request.request_type)
        return await client.generate_response(
            prompt=request.prompt,
            temperature=request.temperature,
            max_tokens=request.max_tokens,
        )


llm_service = _LLMServiceModule()


# ---------------------------------------------------------------------------
# Port 3: Embedding Port (Text + Image)
# ---------------------------------------------------------------------------


@dataclass
class EmbeddingRequest:
    model_info: ModelInfo
    embedding_input: str
    extra_params: Dict[str, Any] = field(default_factory=dict)


@dataclass
class _EmbeddingResponse:
    embedding: List[float]


class _OpenAIEmbeddingClientAdapter:
    def __init__(self, provider: APIProvider) -> None:
        self.provider = provider

    async def get_embedding(self, request: EmbeddingRequest) -> _EmbeddingResponse:
        with _state_lock:
            client = _state.llm_client
        if client is None:
            raise RuntimeError("OpenAICompatClient 未绑定")
        vectors = await client.create_embeddings("embedding", [request.embedding_input])
        if not vectors:
            raise RuntimeError("embedding 接口返回为空")
        return _EmbeddingResponse(embedding=vectors[0])


class _ClientRegistryPort:
    @staticmethod
    def get_client_class_instance(api_provider: APIProvider) -> _OpenAIEmbeddingClientAdapter:
        return _OpenAIEmbeddingClientAdapter(api_provider)


client_registry = _ClientRegistryPort()


@dataclass
class _ImageEmbeddingResult:
    embedding: List[float]
    model_identifier: str
    model_name: str
    api_provider: str
    request_protocol_hash: str


class EmbeddingServiceClient:
    """Adapter for A_Memorix HostImageEmbedder."""

    def __init__(self, *, task_name: str = "image_embedding", request_type: str = "", session_id: str = "") -> None:
        self.task_name = task_name
        self.request_type = request_type
        self.session_id = session_id

    async def embed_image(
        self,
        image_bytes: bytes,
        *,
        mime_type: str = "image/jpeg",
        preprocess_version: str = "identity_v1",
        session_id: str = "",
    ) -> _ImageEmbeddingResult:
        with _state_lock:
            client = _state.llm_client
        if client is None:
            raise RuntimeError("OpenAICompatClient 未绑定")
        resolved = client.resolve_task_info(self.task_name)
        if resolved is None:
            raise RuntimeError(f"图片嵌入任务 '{self.task_name}' 未配置")
        provider, task = resolved
        vector = await client.create_image_embedding(self.task_name, image_bytes, mime_type=mime_type)
        parsed_url = urlsplit(provider.base_url.strip())
        if parsed_url.hostname in {"api.siliconflow.cn", "api.siliconflow.com"} and parsed_url.path.rstrip("/") == "/v1":
            # Match MaiBot's build_compatible_image_embedding_fingerprint bit-for-bit
            # so migrated SiliconFlow image vector stores reuse existing embeddings directly.
            proto_raw = json.dumps(
                {
                    "input": {"image": "{data_uri}"},
                    "body": None,
                    "task": None,
                    "dimensions": task.dimension if task.dimension > 0 else None,
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            proto_hash = sha256(proto_raw.encode("utf-8")).hexdigest()
        else:
            proto_raw = json.dumps(
                {
                    "base_url": provider.base_url.rstrip("/"),
                    "model": task.model,
                    "dimension": task.dimension,
                    "preprocess_version": preprocess_version,
                },
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            proto_hash = sha256(proto_raw.encode("utf-8")).hexdigest()
        return _ImageEmbeddingResult(
            embedding=vector,
            model_identifier=task.model,
            model_name=task.model,
            api_provider=provider.name,
            request_protocol_hash=proto_hash,
        )


# ---------------------------------------------------------------------------
# Port 4 & 5: Identity, Chat, DB, and Message Ports
# ---------------------------------------------------------------------------


_PortBase = declarative_base()


class PersonInfo(_PortBase):
    """Read-only SQLAlchemy view mapping A_Memorix PersonInfo queries onto `persons` table."""

    __tablename__ = "persons"

    person_id = Column("person_id", String, primary_key=True)
    platform = Column("platform", String)
    user_id = Column("user_id", String)
    user_nickname = Column("nickname", String)
    person_name = synonym("user_nickname")
    group_cardname = Column("cardname", String)
    memory_points = Column("profile_summary", String)


class Messages(_PortBase):
    """Read-only SQLAlchemy view mapping A_Memorix Messages queries onto `messages` table."""

    __tablename__ = "messages"

    id = Column("id", Integer, primary_key=True)
    session_id = Column("session_id", String)
    platform = column_property(literal("qq"))
    user_id = Column("sender_id", String)
    user_nickname = Column("sender_name", String)
    user_cardname = Column("sender_card", String)
    timestamp = Column("timestamp", Float)


@contextmanager
def get_db_session(*, auto_commit: bool = True) -> Generator[Session, None, None]:
    with _state_lock:
        db = _state.db
    if db is None:
        raise RuntimeError("DatabaseManager 未绑定到 A_Memorix Host Port")
    with db.session(auto_commit=auto_commit) as session:
        yield session


def get_person_id(platform: str, user_id: str) -> str:
    norm_platform = str(platform or "qq").strip().lower()
    if "-" in norm_platform:
        norm_platform = norm_platform.split("-", 1)[1]
    return f"{norm_platform}:{str(user_id or '').strip()}"


def is_bot_self(platform: str, user_id: str) -> bool:
    _ = platform
    with _state_lock:
        getter = _state.bot_qq_getter
        cm = _state.config_manager
    bot_qq = getter() if getter is not None else (cm.config.onebot.bot_qq if cm is not None else "")
    return bool(bot_qq and str(user_id or "").strip() == str(bot_qq).strip())


@dataclass
class _SessionView:
    session_id: str
    platform: str
    group_id: str
    user_id: str
    display_name: str


class _ChatManagerPort:
    @staticmethod
    def get_existing_session_by_session_id(session_id: str) -> Optional[_SessionView]:
        token = str(session_id or "").strip()
        if not token:
            return None
        with _state_lock:
            db = _state.db
        if db is not None:
            with db.session(auto_commit=False) as session:
                rec = session.get(ChatSessionRecord, token)
                if rec is not None:
                    return _SessionView(
                        session_id=rec.session_id,
                        platform=rec.platform,
                        group_id=rec.target_id if rec.chat_type == "group" else "",
                        user_id=rec.target_id if rec.chat_type == "private" else "",
                        display_name=rec.display_name or rec.session_id,
                    )
        try:
            platform, chat_type, target_id = parse_session_id(token)
        except ValueError:
            return None
        return _SessionView(
            session_id=token,
            platform=platform,
            group_id=target_id if chat_type == "group" else "",
            user_id=target_id if chat_type == "private" else "",
            display_name=token,
        )


chat_manager = _ChatManagerPort()


# Minimal message component stubs for A_Memorix summary_identity compatibility
@dataclass
class TextComponent:
    text: str = ""


@dataclass
class AtComponent:
    target_user_id: str = ""
    target_user_nickname: str = ""
    target_user_cardname: str = ""


@dataclass
class ReplyComponent:
    target_message_id: str = ""
    target_message_sender_id: str = ""
    target_message_sender_nickname: str = ""
    target_message_content: str = ""


@dataclass
class ForwardNodeComponent:
    user_id: str = ""
    user_nickname: str = ""
    content: List[Any] = field(default_factory=list)


SessionMessage = Any


def _render_without_reply_components(message: Any) -> str:
    return str(getattr(message, "plain_text", "") or getattr(message, "processed_plain_text", "") or "")


def find_messages(
    message_filter: Optional[Dict[str, Any]] = None,
    *,
    limit: int = 50,
    **_kwargs: Any,
) -> List[Any]:
    with _state_lock:
        db = _state.db
    if db is None:
        return []
    flt = message_filter or {}
    session_id = str(flt.get("session_id") or flt.get("chat_id") or "").strip()
    with db.session(auto_commit=False) as session:
        stmt = select(MessageRecord)
        if session_id:
            stmt = stmt.where(MessageRecord.session_id == session_id)
        stmt = stmt.order_by(MessageRecord.id.desc()).limit(max(1, int(limit)))  # type: ignore[union-attr]
        return list(reversed(list(session.exec(stmt).all())))


class _MessageServicePort:
    @staticmethod
    def find_messages(message_filter: Optional[Dict[str, Any]] = None, *, limit: int = 50, **kwargs: Any) -> List[Any]:
        return find_messages(message_filter, limit=limit, **kwargs)


message_service = _MessageServicePort()


# ---------------------------------------------------------------------------
# Port 6: Prompt & Async Ports
# ---------------------------------------------------------------------------

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")


def load_prompt_template(name: str, *, locale: str = "zh-CN") -> str:
    _ = locale
    candidate = PROMPTS_DIR / f"{name}.prompt"
    if not candidate.is_file():
        raise FileNotFoundError(f"缺少 A_Memorix 提示词模板: {candidate}")
    return candidate.read_text(encoding="utf-8")


def extract_prompt_placeholders(template: str) -> List[str]:
    return sorted(set(_PLACEHOLDER_RE.findall(template)))


def load_prompt(name: str, *, locale: str = "zh-CN", **kwargs: Any) -> str:
    template = load_prompt_template(name, locale=locale)
    if not kwargs:
        return template
    rendered = template
    for key, value in kwargs.items():
        rendered = rendered.replace("{" + str(key) + "}", str(value))
    return rendered


async def run_sync_work(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return await asyncio.to_thread(func, *args, **kwargs)


class _NoopMigrationGate:
    blocked: set[str] = set()

    @asynccontextmanager
    async def activity(self, _owner: str) -> Any:
        yield


chat_migration_gate = _NoopMigrationGate()
