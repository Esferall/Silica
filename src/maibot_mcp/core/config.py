"""TOML-backed Pydantic configuration with atomic persistence and prompt version hashing."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Literal, Tuple
from urllib.parse import urlsplit
from maibot_mcp.source_extensions import setting_hooks

from pydantic import BaseModel, Field, model_validator

import asyncio
import json
import os
import threading
import tomlkit

from .local_dir_security import check_forbidden_local_dir_path, normalize_local_dir_path_str
from .logging import get_logger

logger = get_logger("config")

DebounceMode = Literal["off", "fast", "natural", "steady"]
QuoteFrequency = Literal["never", "occasionally", "often"]
ImageQuality = Literal["normal", "high"]
VisualStyle = Literal["enable", "only_emoji", "disable"]
TypoMode = Literal["rule", "dictionary"]
LlmExecutorMode = Literal["agent", "api", "hybrid"]
ModelKind = Literal["text_embedding", "image_embedding", "chat", "vlm", "voice"]
TriState = Literal["inherit", "on", "off"]
DimensionRequestMode = Literal["explicit", "always", "never"]
DriftLevel = Literal["subtle", "active", "scattered", "wild"]
AnchorPolicy = Literal["strict", "balanced", "loose"]
ReactionStyle = Literal["reserved", "natural", "lively"]
FilterMode = Literal["blacklist", "whitelist"]
VectorPoolsMode = Literal["single", "dual"]
EffortLevel = Literal["", "low", "medium", "high", "xhigh", "max"]


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    webui_port: int = Field(default=18780, ge=1024, le=65535)
    mcp_port: int = Field(default=18781, ge=1024, le=65535)
    mcp_enabled: bool = True
    default_wait_timeout_seconds: float = Field(default=260.0, ge=5.0, le=600.0)
    max_wait_timeout_seconds: float = Field(default=300.0, ge=10.0, le=600.0)
    plan_ttl_seconds: float = Field(default=240.0, ge=10.0, le=900.0)
    batch_ttl_seconds: float = Field(default=420.0, ge=15.0, le=1200.0)
    log_level: str = "INFO"
    log_file_max_bytes: int = Field(default=5 * 1024 * 1024, ge=256 * 1024, le=100 * 1024 * 1024)
    max_log_files: int = Field(default=5, ge=1, le=50)
    log_cleanup_days: int = Field(default=14, ge=1, le=365)
    suppress_libraries: List[str] = Field(default_factory=list)
    event_loop_watchdog_enabled: bool = True
    event_loop_watchdog_warn_seconds: float = Field(default=0.5, ge=0.05, le=30.0)
    save_reasoning_trace: bool = True
    reasoning_trace_limit: int = Field(default=500, ge=50, le=5000)
    webui_auth_enabled: bool = True
    enforce_public_outbound_url: bool = True


class OneBotConfig(BaseModel):
    enabled: bool = False
    http_url: str = "http://127.0.0.1:3000"
    ws_url: str = "ws://127.0.0.1:3001/"
    http_token: str = ""
    ws_token: str = ""
    bot_qq: str = ""
    allow_groups: List[str] = Field(default_factory=list)
    allow_users: List[str] = Field(default_factory=list)
    ban_user_ids: List[str] = Field(default_factory=list)
    allow_all_groups: bool = False
    allow_all_users: bool = False
    reconnect_initial_seconds: float = Field(default=1.0, ge=0.2, le=30.0)
    reconnect_max_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    http_timeout_seconds: float = Field(default=15.0, ge=2.0, le=120.0)
    enable_text_at_conversion: bool = True


class FocusTargetRule(BaseModel):
    platform: str = "qq"
    chat_type: Literal["group", "private"] = "group"
    item_id: str = "*"


class FocusGroupConfig(BaseModel):
    id: str
    name: str
    enabled: bool = True
    targets: List[FocusTargetRule] = Field(default_factory=list)


class SharingGroupConfig(BaseModel):
    id: str
    name: str
    enabled: bool = True
    color: str = "#5b8cff"
    notes: str = ""
    targets: List[FocusTargetRule] = Field(default_factory=list)
    share_memory: bool = True
    share_expression: bool = True
    share_jargon: bool = True


class PersonalityProfileConfig(BaseModel):
    id: str
    name: str
    personality: str = ""
    behavior_style: str = ""
    reply_style: str = ""
    group_chat_prompt: str = ""
    private_chat_prompt: str = ""


class PersonalityConfig(BaseModel):
    nickname: str = "麦麦"
    alias_names: List[str] = Field(default_factory=list)
    personality: str = "你是群里的一个自然、随意的 AI 群友，说话口语简短，结合语境自然接话。"
    behavior_style: str = "先看清大家在聊什么，有话自然接，不强行插话；收到图片或转发时按需阅读。"
    reply_style: str = "口语自然、简短直接，少套固定话术。"
    multiple_reply_style: List[str] = Field(default_factory=list)
    multiple_probability: float = Field(default=0.0, ge=0.0, le=1.0)
    group_chat_prompt: str = "回复尽量简短，一次围绕一个话题或对象，不复读、不长篇大论。"
    private_chat_prompt: str = "结合对方发言节奏自然回复，保持简短真诚。"
    chat_prompts: Dict[str, str] = Field(default_factory=dict)
    active_profile_id: str = ""
    profiles: List[PersonalityProfileConfig] = Field(default_factory=list)


class TalkRuleItem(BaseModel):
    enabled: bool = True
    platform: str = "qq"
    chat_type: Literal["group", "private"] = "group"
    item_id: str = ""
    time: str = "*"  # "*" | "" | "HH:MM-HH:MM"
    value: float = Field(default=0.5, ge=0.0, le=1.0)


class TalkRuleGroup(BaseModel):
    name: str = "默认"
    rules: List[TalkRuleItem] = Field(default_factory=list)


class TalkRuleGroups(BaseModel):
    active_group: str = "默认"
    groups: List[TalkRuleGroup] = Field(default_factory=lambda: [TalkRuleGroup()])


class ChatOverrideConfig(BaseModel):
    paused: TriState = "inherit"
    learn_expression: TriState = "inherit"
    use_expression: TriState = "inherit"
    learn_jargon: TriState = "inherit"
    use_jargon: TriState = "inherit"
    custom_prompt: str = ""


class MessageFilterConfig(BaseModel):
    ban_words: List[str] = Field(default_factory=list)
    ban_msgs_regex: List[str] = Field(default_factory=list)


class AttentionDriftConfig(BaseModel):
    enabled: bool = False
    drift_level: DriftLevel = "scattered"
    anchor_policy: AnchorPolicy = "balanced"
    reaction_style: ReactionStyle = "lively"


class ReplyTimingConfig(BaseModel):
    max_context_size: int = Field(default=50, ge=5, le=200)
    max_private_context_size: int = Field(default=75, ge=5, le=200)
    talk_value: float = Field(default=1.0, ge=0.0, le=1.0)
    mentioned_bot_reply: bool = True
    inevitable_at_reply: bool = True
    private_reply_paused: bool = False
    group_continue_chat: bool = False
    group_debounce_mode: DebounceMode = "natural"
    private_debounce_mode: DebounceMode = "natural"
    group_quote_frequency: QuoteFrequency = "occasionally"
    private_quote_frequency: QuoteFrequency = "occasionally"
    enable_reply_at: bool = True
    creative_mode: bool = False
    group_dynamic_gate_enabled: bool = True
    no_action_backoff_enabled: bool = False
    no_action_backoff_base_seconds: float = Field(default=10.0, ge=1.0, le=300.0)
    no_action_backoff_cap_seconds: float = Field(default=120.0, ge=5.0, le=1800.0)
    no_action_backoff_start_count: int = Field(default=2, ge=1, le=20)
    no_action_backoff_bypass_pending_count: int = Field(default=4, ge=0, le=50)
    group_attention_drift: AttentionDriftConfig = Field(default_factory=AttentionDriftConfig)
    private_attention_drift: AttentionDriftConfig = Field(default_factory=AttentionDriftConfig)
    talk_rule_groups: TalkRuleGroups = Field(default_factory=TalkRuleGroups)
    lightweight_private_chats: List[FocusTargetRule] = Field(default_factory=list)


class TypoConfig(BaseModel):
    enabled: bool = False
    mode: TypoMode = "rule"
    dictionary_probability: float = Field(default=0.1, ge=0.0, le=1.0)
    enable_correction_quote: bool = True
    correction_quote_probability: float = Field(default=1.0, ge=0.0, le=1.0)
    error_rate: float = Field(default=0.01, ge=0.0, le=1.0)
    min_freq: int = Field(default=9, ge=0, le=1000)
    tone_error_rate: float = Field(default=0.1, ge=0.0, le=1.0)
    word_replace_rate: float = Field(default=0.006, ge=0.0, le=1.0)


class KeywordReactionRule(BaseModel):
    enabled: bool = True
    keywords: List[str] = Field(default_factory=list)
    regex: List[str] = Field(default_factory=list)
    reaction: str = ""


class KeywordReactionConfig(BaseModel):
    enabled: bool = True
    rules: List[KeywordReactionRule] = Field(default_factory=list)


class AntiSlopConfig(BaseModel):
    enabled: bool = True
    radar_enabled: bool = True
    radar_inject_enabled: bool = True
    window_turns: int = Field(default=20, ge=8, le=60)
    min_turns_before_inject: int = Field(default=8, ge=4, le=30)
    cooldown_turns: int = Field(default=6, ge=1, le=20)
    max_injections_per_window: int = Field(default=3, ge=1, le=10)
    opener_judge_threshold: int = Field(default=4, ge=2, le=15)
    intensifier_frame_threshold: int = Field(default=4, ge=2, le=15)
    tail_hook_threshold: int = Field(default=4, ge=2, le=15)
    casual_3plus_ratio_threshold: float = Field(default=0.38, ge=0.15, le=0.9)
    triad_threshold: int = Field(default=3, ge=2, le=10)
    posture_sampling_rate: float = Field(default=0.0, ge=0.0, le=0.5)
    expr_exposure_decay_enabled: bool = True
    expr_min_similarity: float = Field(default=0.32, ge=0.0, le=0.9)
    expr_cliche_filter_enabled: bool = True
    suppress_expr_on_posture: bool = True


class PostProcessConfig(BaseModel):
    enable_post_process: bool = True
    enable_draft_guard: bool = True
    enable_gemini_guard: bool = True
    remove_bracket_content: bool = True
    typing_speed: float = Field(default=1.0, ge=0.0, le=5.0)
    async_bubble_pacer_enabled: bool = True
    splitter_enable: bool = True
    max_length: int = Field(default=512, ge=32, le=4096)
    max_sentence_num: int = Field(default=8, ge=1, le=32)
    max_split_num: int = Field(default=4, ge=1, le=10)
    enable_kaomoji_protection: bool = True
    enable_overflow_return_all: bool = True
    typo: TypoConfig = Field(default_factory=TypoConfig)
    keyword_reaction: KeywordReactionConfig = Field(default_factory=KeywordReactionConfig)
    anti_slop: AntiSlopConfig = Field(default_factory=AntiSlopConfig)


class VisualConfig(BaseModel):
    pass_images_to_mcp: bool = True
    visual_style: VisualStyle = "enable"
    inline_known_emoji_description: bool = True
    image_quality: ImageQuality = "normal"
    max_image_num: int = Field(default=16, ge=1, le=32)
    wait_image_recognize_max_time: float = Field(default=0.0, ge=0.0, le=120.0)
    max_image_size_mb: float = Field(default=16.0, ge=1.0, le=64.0)
    handle_oversized_images: bool = True
    oversized_image_handle_method: Literal["compress", "discard"] = "compress"
    image_cache_cleanup_enabled: bool = True
    image_cache_cleanup_interval_hours: float = Field(default=24.0, ge=1.0, le=720.0)
    image_cache_retention_days: int = Field(default=14, ge=1, le=365)
    no_file_result_retention_days: int = Field(default=30, ge=1, le=365)


class TtsConfig(BaseModel):
    """Outbound local GPT-SoVITS Text-to-Speech configuration, chat permissions, and frequency guardrails."""

    enabled: bool = False
    base_url: str = "http://127.0.0.1:9880/v1"
    model: str = "gpt-sovits-local"
    voice: str = ""
    default_style: str = ""
    timeout_seconds: float = Field(default=60.0, ge=5.0, le=180.0)
    max_text_chars: int = Field(default=120, ge=10, le=500)
    chat_filter_mode: Literal["all", "whitelist", "blacklist"] = "all"
    allow_group: bool = True
    allow_private: bool = True
    allowed_chats: List[str] = Field(default_factory=list)
    blocked_chats: List[str] = Field(default_factory=list)
    cooldown_seconds: float = Field(default=60.0, ge=0.0, le=86400.0)
    max_per_session_per_hour: int = Field(default=6, ge=0, le=200)
    max_per_day_global: int = Field(default=60, ge=0, le=2000)
    allow_agent_voice_switch: bool = False
    server_python_path: str = ""
    server_script_path: str = ""
    server_gsv_root: str = ""
    server_voices_config: str = ""
    server_idle_unload_seconds: int = Field(default=600, ge=0, le=86400)
    auto_start_server: bool = False

    @model_validator(mode="before")
    @classmethod
    def _migrate_legacy_cloud_config(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw = dict(data)
        legacy_backend = str(raw.get("backend") or "").strip().lower()
        raw_base = str(raw.get("base_url") or "").strip().lower()
        is_legacy_gemini = legacy_backend == "gemini" or "generativelanguage.googleapis.com" in raw_base
        if is_legacy_gemini:
            if not raw_base or "generativelanguage.googleapis.com" in raw_base:
                raw["base_url"] = "http://127.0.0.1:9880/v1"
                raw["enabled"] = False
            if str(raw.get("model") or "").strip().lower().startswith("gemini"):
                raw["model"] = "gpt-sovits-local"
            raw_voice = str(raw.get("voice") or "").strip()
            if not raw_voice or raw_voice.startswith("voice_") or raw_voice in ("Aoede", "Leda", "Zephyr", "Kore"):
                raw["voice"] = ""
        return raw

    @model_validator(mode="after")
    def _normalize_lists_and_url(self) -> "TtsConfig":
        self.allowed_chats = list(dict.fromkeys(str(x).strip() for x in self.allowed_chats if str(x).strip()))
        self.blocked_chats = list(dict.fromkeys(str(x).strip() for x in self.blocked_chats if str(x).strip()))
        cleaned_url = self.base_url.strip()
        if cleaned_url:
            parsed = urlsplit(cleaned_url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError("voice.tts.base_url 必须是合法的 http:// 或 https:// 地址")
            if parsed.query or parsed.fragment:
                raise ValueError("voice.tts.base_url 不应包含查询参数或锚点")
        self.base_url = cleaned_url
        return self


class VoiceConfig(BaseModel):
    enable_asr: bool = False
    max_audio_mb: float = Field(default=10.0, ge=0.5, le=32.0)
    tts: TtsConfig = Field(default_factory=TtsConfig)


class MemorySubtypeFilterConfig(BaseModel):
    enabled: bool = False
    mode: FilterMode = "blacklist"
    chats: List[str] = Field(default_factory=list)


class MemoryRetrievalFilterConfig(BaseModel):
    chat_stream: MemorySubtypeFilterConfig = Field(default_factory=MemorySubtypeFilterConfig)
    chat_summary: MemorySubtypeFilterConfig = Field(default_factory=MemorySubtypeFilterConfig)
    episode: MemorySubtypeFilterConfig = Field(default_factory=MemorySubtypeFilterConfig)


class MemoryFilterConfig(BaseModel):
    enabled: bool = False
    mode: FilterMode = "blacklist"
    chats: List[str] = Field(default_factory=list)
    retrieval: MemoryRetrievalFilterConfig = Field(default_factory=MemoryRetrievalFilterConfig)


class MemoryConfig(BaseModel):
    enabled: bool = True
    llm_executor: LlmExecutorMode = "agent"
    # Tool & integration switches
    enable_memory_query_tool: bool = True
    memory_query_default_limit: int = Field(default=5, ge=1, le=20)
    enable_person_profile_query_tool: bool = True
    auto_pre_inject: bool = True
    pre_inject_limit: int = Field(default=5, ge=1, le=20)
    topic_index_snapshot: bool = False
    topic_graph_input: Literal["window", "filtered"] = "window"
    topic_build_scratch_dir: str = ""
    heuristic_recall_window_size: int = Field(default=20, ge=3, le=100)
    heuristic_recall_max_chars: int = Field(default=900, ge=100, le=8000)
    heuristic_recall_min_interval_seconds: float = Field(default=180.0, ge=0.0, le=3600.0)
    heuristic_recall_min_new_messages: int = Field(default=60, ge=0, le=200)
    heuristic_recall_cache_ttl_seconds: float = Field(default=300.0, ge=0.0, le=3600.0)
    cross_chat_recall_enabled: bool = False
    group_to_private_recall_enabled: bool = False
    private_to_group_recall_enabled: bool = False
    image_memory_pre_inject_enabled: bool = True
    # Person profile & writeback
    person_profile_enabled: bool = True
    person_profile_injection_enabled: bool = True
    person_profile_injection_max_profiles: int = Field(default=3, ge=1, le=12)
    person_fact_writeback_enabled: bool = True
    person_fact_retry_enabled: bool = True
    background_ingest_enabled: bool = True
    ingest_message_threshold: int = Field(default=18, ge=3, le=200)
    ingest_context_length: int = Field(default=36, ge=5, le=200)
    ingest_interval_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)
    # Embedding API tuning
    embedding_dimension: int = Field(default=1024, ge=16, le=8192)
    embedding_dimension_request_mode: DimensionRequestMode = "explicit"
    embedding_batch_size: int = Field(default=32, ge=1, le=256)
    embedding_max_concurrent: int = Field(default=5, ge=1, le=32)
    embedding_enable_cache: bool = False
    embedding_runtime_train_threshold: int = Field(default=256, ge=16, le=100000)
    paragraph_index_cache_mib: int = Field(default=0, ge=0)
    graph_index_cache_mib: int = Field(default=0, ge=0)
    sparse_only_when_no_embedding: bool = True
    # Image memory tuning
    image_memory_enabled: bool = True
    image_memory_similarity_threshold: float = Field(default=0.72, ge=0.0, le=1.0)
    image_memory_candidate_limit: int = Field(default=8, ge=1, le=50)
    image_memory_max_bytes: int = Field(default=10 * 1024 * 1024, ge=102400, le=64 * 1024 * 1024)
    image_memory_max_pixels: int = Field(default=16_000_000, ge=65536, le=100_000_000)
    # Retrieval, fusion & dynamic threshold
    retrieval_similarity_threshold: float = Field(default=0.29, ge=0.0, le=1.0)
    retrieval_max_threshold: float = Field(default=0.95, ge=0.0, le=1.0)
    retrieval_percentile: float = Field(default=75.0, ge=0.0, le=100.0)
    retrieval_min_results: int = Field(default=4, ge=0, le=20)
    passive_retrieval_min_results: int = Field(default=0, ge=0, le=20)
    passive_retrieval_min_score: float = Field(default=0.32, ge=0.0, le=1.0)
    retrieval_vector_weight: float = Field(default=0.7, ge=0.0, le=1.0)
    retrieval_bm25_weight: float = Field(default=0.3, ge=0.0, le=1.0)
    retrieval_rrf_k: int = Field(default=60, ge=1, le=500)
    retrieval_top_k_paragraphs: int = Field(default=20, ge=1, le=100)
    retrieval_top_k_relations: int = Field(default=10, ge=1, le=100)
    retrieval_top_k_final: int = Field(default=10, ge=1, le=50)
    retrieval_enable_ppr: bool = False
    retrieval_ppr_alpha: float = Field(default=0.85, ge=0.05, le=0.99)
    retrieval_sparse_mode: Literal["auto", "fallback_only", "hybrid"] = "auto"
    retrieval_sparse_tokenizer_mode: Literal["jieba", "mixed", "char_2gram"] = "mixed"
    vector_pools_mode: VectorPoolsMode = "dual"
    relation_vectorization_enabled: bool = False
    # Chat memory filter (including per-subtype cross-chat retrieval filter)
    chat_filter: MemoryFilterConfig = Field(default_factory=MemoryFilterConfig)
    # Episode, person profile maintenance & memory evolution
    episode_enabled: bool = True
    episode_generation_enabled: bool = True
    episode_disabled_source_types: List[str] = Field(default_factory=lambda: ["person_fact", "image_caption:group"])
    person_profile_refresh_interval_minutes: int = Field(default=30, ge=1, le=1440)
    person_profile_active_window_hours: int = Field(default=72, ge=1, le=720)
    person_profile_top_k_evidence: int = Field(default=12, ge=1, le=50)
    person_profile_refresh_debounce_seconds: int = Field(default=60, ge=0, le=3600)
    person_profile_max_refresh_per_cycle: int = Field(default=10, ge=1, le=100)
    evolution_enabled: bool = True
    evolution_half_life_hours: float = Field(default=24.0, ge=1.0, le=8760.0)
    evolution_prune_threshold: float = Field(default=0.1, ge=0.0, le=1.0)
    evolution_freeze_duration_hours: float = Field(default=24.0, ge=1.0, le=8760.0)
    evolution_revive_threshold: float = Field(default=0.15, ge=0.0, le=1.0)
    evolution_access_reinforcement_alpha: float = Field(default=0.05, ge=0.0, le=1.0)
    evolution_access_reinforcement_cooldown_minutes: float = Field(default=60.0, ge=0.0, le=10080.0)
    # Fuzzy modify & feedback correction (default disabled to avoid unsolicited background LLM calls)
    fuzzy_modify_enabled: bool = False
    fuzzy_modify_auto_execute_enabled: bool = False
    fuzzy_modify_confirm_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    fuzzy_modify_candidate_limit: int = Field(default=20, ge=1, le=100)
    fuzzy_modify_max_targets: int = Field(default=5, ge=1, le=50)
    fuzzy_modify_allow_global_scope: bool = False
    feedback_correction_enabled: bool = False
    feedback_correction_window_hours: float = Field(default=12.0, ge=0.1, le=168.0)
    feedback_correction_check_interval_minutes: int = Field(default=30, ge=1, le=1440)
    feedback_correction_batch_size: int = Field(default=20, ge=1, le=200)
    feedback_correction_auto_apply_threshold: float = Field(default=0.85, ge=0.0, le=1.0)
    feedback_correction_max_feedback_messages: int = Field(default=30, ge=1, le=200)
    feedback_correction_prefilter_enabled: bool = True
    feedback_correction_paragraph_mark_enabled: bool = True
    feedback_correction_paragraph_hard_filter_enabled: bool = True
    feedback_correction_profile_refresh_enabled: bool = True
    feedback_correction_profile_force_refresh_on_read: bool = False
    feedback_correction_episode_rebuild_enabled: bool = False
    feedback_correction_episode_query_block_enabled: bool = True
    feedback_correction_reconcile_interval_minutes: int = Field(default=30, ge=1, le=1440)
    feedback_correction_reconcile_batch_size: int = Field(default=20, ge=1, le=200)


class LearningConfig(BaseModel):
    enabled: bool = True
    llm_executor: LlmExecutorMode = "agent"
    use_expression: bool = True
    learn_expression: bool = True
    expression_checked_only: bool = False
    expression_self_reflect: bool = False
    use_vector_expression: bool = False
    expression_blacklist_users: List[str] = Field(default_factory=list)
    use_jargon: bool = True
    learn_jargon: bool = True
    jargon_blacklist_users: List[str] = Field(default_factory=list)
    jargon_min_count: int = Field(default=4, ge=1, le=50)
    chat_learn_message_threshold: int = Field(default=36, ge=3, le=200)
    chat_learn_interval_seconds: float = Field(default=120.0, ge=10.0, le=3600.0)
    claim_lease_seconds: float = Field(default=300.0, ge=30.0, le=3600.0)
    emoji_steal_enabled: bool = True
    emoji_max_count: int = Field(default=500, ge=20, le=5000)
    emoji_do_replace: bool = True
    max_emoji_size_mb: float = Field(default=5.0, ge=0.5, le=32.0)
    emoji_content_filtration: bool = False
    emoji_cache_cleanup_enabled: bool = True
    emoji_cache_cleanup_interval_hours: float = Field(default=24.0, ge=1.0, le=720.0)
    emoji_retention_days: int = Field(default=30, ge=1, le=365)
    emoji_no_file_record_retention_days: int = Field(default=30, ge=1, le=365)
    emoji_semantic_top_k: int = Field(default=5, ge=1, le=20)
    jargon_pre_inject_limit: int = Field(default=6, ge=1, le=20)
    expression_plan_limit: int = Field(default=8, ge=1, le=20)
    api_quota_fallback_to_agy: bool = False
    api_quota_fallback_model: str = "gemini-4-neon-high"
    api_quota_cooldown_minutes: int = Field(default=30, ge=1, le=1440)


class BridgeSettingsConfig(BaseModel):
    enabled: bool = False
    backend: Literal["agy", "codex"] = "agy"
    codex_model: str = ""
    codex_effort: str = Field(default="", pattern=r"^[a-z0-9_-]{0,32}$")
    model: str = "gemini-4-carbon-medium"
    effort: EffortLevel = ""
    agy_executable: str = ""
    sessions: List[str] = Field(default_factory=list)
    auto_discover: bool = True
    wait_timeout_seconds: float = Field(default=180.0, ge=15.0, le=280.0)
    turn_timeout_seconds: float = Field(default=150.0, ge=30.0, le=900.0)
    turn_idle_timeout_seconds: float = Field(default=0.0, ge=0.0, le=3600.0)
    max_turns_per_session: int = Field(default=0, ge=0, le=500)
    soft_rotate_context_tokens: int = Field(default=220_000, ge=0, le=800_000)
    soft_rotate_idle_seconds: float = Field(default=1200.0, ge=60.0, le=86400.0)
    max_context_tokens: int = Field(default=350_000, ge=20_000, le=800_000)
    max_idle_rotate_seconds: float = Field(default=21600.0, ge=300.0, le=86400.0)
    dangerously_skip_permissions: bool = False
    enable_hook_turn_termination: bool = True

    @model_validator(mode="after")
    def _validate_bridge(self) -> "BridgeSettingsConfig":
        self.codex_model = self.codex_model.strip()
        if self.backend == "codex" and not self.codex_model:
            raise ValueError("请先选择 Codex 模型")
        self.model = self.model.strip() or "gemini-4-carbon-medium"
        exe = self.agy_executable.strip()
        if exe:
            basename = Path(exe).name.lower()
            if basename not in ("agy", "agy.exe"):
                raise ValueError(f"bridge.agy_executable 仅允许留空或指向 agy / agy.exe，收到: {exe!r}")
        self.agy_executable = exe
        self.sessions = [s.strip() for s in self.sessions if s and s.strip()]
        if self.soft_rotate_context_tokens > self.max_context_tokens:
            raise ValueError(
                f"bridge.soft_rotate_context_tokens ({self.soft_rotate_context_tokens}) "
                f"不能大于 bridge.max_context_tokens ({self.max_context_tokens})"
            )
        return self


class ModelProviderConfig(BaseModel):
    name: str
    base_url: str
    api_key: str = ""
    timeout_seconds: float = Field(default=120.0, ge=5.0, le=600.0)


class ModelTaskConfig(BaseModel):
    provider: str = ""
    model: str = ""
    temperature: float = Field(default=0.5, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=64, le=65536)
    dimension: int = Field(default=0, ge=0, le=16384)
    reasoning_effort: EffortLevel = ""


class ModelEntryConfig(BaseModel):
    name: str
    model_identifier: str
    provider: str
    model_type: ModelKind = "text_embedding"
    dimension: int = Field(default=0, ge=0, le=16384)


class ModelsConfig(BaseModel):
    providers: List[ModelProviderConfig] = Field(default_factory=list)
    catalog: List[ModelEntryConfig] = Field(default_factory=list)
    memory: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    embedding: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    image_embedding: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    vlm: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    emoji: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    learner: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    fast_model: ModelTaskConfig = Field(default_factory=ModelTaskConfig)
    voice: ModelTaskConfig = Field(default_factory=ModelTaskConfig)


class LocalDirRule(BaseModel):
    """One host directory exposed to authorized private sessions."""

    id: str = ""
    name: str = ""
    path: str = ""
    enabled: bool = True
    writable: bool = False
    note: str = ""

    @model_validator(mode="after")
    def _validate_rule(self) -> "LocalDirRule":
        self.path = normalize_local_dir_path_str(self.path)
        reason = check_forbidden_local_dir_path(self.path)
        if reason is not None:
            raise ValueError(reason)
        self.id = self.id.strip()
        if not self.id:
            digest = sha256(os.path.normcase(self.path).encode("utf-8")).hexdigest()[:8]
            self.id = f"dir_{digest}"
        self.name = self.name.strip() or Path(self.path).name or self.id
        self.note = self.note.strip()
        return self


class LocalDirsConfig(BaseModel):
    """Host local directory whitelist configuration (strictly private chats only)."""

    enabled: bool = False
    allow_sessions: List[str] = Field(default_factory=list)
    directories: List[LocalDirRule] = Field(default_factory=list)
    max_list_entries: int = Field(default=100, ge=10, le=500)
    max_search_results: int = Field(default=50, ge=5, le=200)
    max_write_mib: float = Field(default=2.0, ge=0.1, le=20.0)

    @model_validator(mode="after")
    def _validate_local_dirs(self) -> "LocalDirsConfig":
        clean_sessions: List[str] = []
        seen_sessions: set[str] = set()
        for raw in self.allow_sessions:
            sid = str(raw).strip()
            if not sid:
                continue
            parts = sid.split(":", 2)
            if len(parts) != 3 or not parts[0] or parts[0] == "*" or parts[1] != "private" or not parts[2] or "*" in parts[2]:
                raise ValueError(
                    f"本机目录白名单仅允许精确私聊会话（如 qq:private:123456），不允许群聊或通配符：{sid!r}"
                )
            if sid not in seen_sessions:
                seen_sessions.add(sid)
                clean_sessions.append(sid)
        self.allow_sessions = clean_sessions

        seen_paths: set[str] = set()
        seen_ids: set[str] = set()
        for rule in self.directories:
            norm_key = os.path.normcase(rule.path)
            if norm_key in seen_paths:
                raise ValueError(f"白名单目录存在重复路径：{rule.path}")
            seen_paths.add(norm_key)
            if rule.id in seen_ids:
                raise ValueError(f"白名单目录存在重复 ID：{rule.id}")
            seen_ids.add(rule.id)
        return self


class FilesConfig(BaseModel):
    enabled: bool = False
    allow_outbound_send: bool = True
    max_file_mib: int = Field(default=50, ge=1, le=512)
    max_storage_gib: float = Field(default=10.0, ge=0.1, le=500.0)
    max_text_mib: int = Field(default=8, ge=1, le=64)
    cache_days: int = Field(default=30, ge=1, le=365)
    max_concurrent_transfers: int = Field(default=4, ge=1, le=32)
    transfer_timeout: float = Field(default=120.0, ge=5.0, le=600.0)
    trusted_download_origins: List[str] = Field(default_factory=list)
    local_dirs: LocalDirsConfig = Field(default_factory=LocalDirsConfig)


class CommandPermissionConfig(BaseModel):
    allow_users: List[str] = Field(default_factory=list)
    allow_chats: List[str] = Field(default_factory=list)


class PluginUsagePermissionConfig(BaseModel):
    """Per-plugin usage scope matrix (aligned with MaiBot plugin.usage_permissions)."""

    enabled: bool = False
    allow_users: List[str] = Field(default_factory=list)
    allow_chats: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalize_lists(self) -> "PluginUsagePermissionConfig":
        self.allow_users = list(dict.fromkeys(str(x).strip() for x in self.allow_users if str(x).strip()))
        self.allow_chats = list(dict.fromkeys(str(x).strip() for x in self.allow_chats if str(x).strip()))
        return self


class ModulesConfig(BaseModel, extra="allow"):
    reactions_enabled: bool = True
    poke_enabled: bool = True
    poke_blacklist_groups: List[str] = Field(default_factory=list)
    schedule_enabled: bool = True
    clear_context_enabled: bool = True
    clear_context_admin_users: List[str] = Field(default_factory=list)
    command_require_self_mention: bool = True
    silent_permission_denied: bool = True
    command_permissions: Dict[str, CommandPermissionConfig] = Field(default_factory=dict)
    usage_permissions: Dict[str, PluginUsagePermissionConfig] = Field(default_factory=dict)
    disabled_commands: List[str] = Field(default_factory=list)
    recall_message_enabled: bool = True
    recall_allowed_groups: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _load_extensions(self) -> "ModulesConfig":
        # Keep uninstalled plugins' data on disk, without exposing it over the API.
        extra = self.model_extra
        if extra is not None:
            for key, hook in setting_hooks().items():
                if key in type(self).model_fields:
                    raise ValueError(f"Plugin setting shadows a host field: {key}")
                extra[key] = hook.validate(extra.get(key))
        return self

    def extension_keys(self) -> List[str]:
        def visit(value: Any) -> List[str]:
            if isinstance(value, BaseModel):
                return visit(value.model_dump(mode="json"))
            if isinstance(value, dict):
                return [secret for k, v in value.items() for secret in (
                    [v] if k in {"api_key", "token", "client_secret"} and isinstance(v, str) else visit(v)
                )]
            if isinstance(value, list):
                return [secret for item in value for secret in visit(item)]
            return []
        return visit(self.model_extra)


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    onebot: OneBotConfig = Field(default_factory=OneBotConfig)
    focus_groups: List[FocusGroupConfig] = Field(
        default_factory=lambda: [
            FocusGroupConfig(
                id="default",
                name="默认会话组",
                enabled=True,
                targets=[
                    FocusTargetRule(platform="qq", chat_type="group", item_id="*"),
                    FocusTargetRule(platform="qq", chat_type="private", item_id="*"),
                ],
            )
        ]
    )
    sharing_groups: List[SharingGroupConfig] = Field(default_factory=list)
    chat_overrides: Dict[str, ChatOverrideConfig] = Field(default_factory=dict)
    personality: PersonalityConfig = Field(default_factory=PersonalityConfig)
    reply_timing: ReplyTimingConfig = Field(default_factory=ReplyTimingConfig)
    message_filter: MessageFilterConfig = Field(default_factory=MessageFilterConfig)
    post_process: PostProcessConfig = Field(default_factory=PostProcessConfig)
    visual: VisualConfig = Field(default_factory=VisualConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    files: FilesConfig = Field(default_factory=FilesConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    learning: LearningConfig = Field(default_factory=LearningConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    modules: ModulesConfig = Field(default_factory=ModulesConfig)
    bridge: BridgeSettingsConfig = Field(default_factory=BridgeSettingsConfig)

    @model_validator(mode="before")
    @classmethod
    def migrate_adapter_section(cls, raw: Any) -> Any:
        """Read legacy settings without writing on load or combining conflicting permissions."""
        if isinstance(raw, dict) and "snowluma" in raw:
            settings = dict(raw)
            legacy = settings.pop("snowluma")
            if "onebot" in settings and settings["onebot"] != legacy:
                raise ValueError("旧接入配置与 [onebot] 不一致，请先明确保留一份")
            settings["onebot"] = legacy
            return settings
        return raw

    def prompt_version(self) -> str:
        """Stable version hash strictly scoped to persona and prompt-visible rules."""
        payload = {
            "personality": {
                "nickname": self.personality.nickname,
                "alias_names": self.personality.alias_names,
                "personality": self.personality.personality,
                "behavior_style": self.personality.behavior_style,
                "reply_style": self.personality.reply_style,
                "group_chat_prompt": self.personality.group_chat_prompt,
                "private_chat_prompt": self.personality.private_chat_prompt,
                "chat_prompts": self.personality.chat_prompts,
            },
            "chat_custom_prompts": {
                k: v.custom_prompt
                for k, v in self.chat_overrides.items()
                if v.custom_prompt.strip()
            },
            "creative_mode": self.reply_timing.creative_mode,
            "enable_reply_at": self.reply_timing.enable_reply_at,
            "visual": {
                "visual_style": self.visual.visual_style,
                "inline_known_emoji_description": self.visual.inline_known_emoji_description,
            },
            "voice_asr_enabled": self.voice.enable_asr,
            "voice_tts_enabled": self.voice.tts.enabled,
            "voice_tts_agent_switch": self.voice.tts.allow_agent_voice_switch,
            "post_process": {
                "splitter_enable": self.post_process.splitter_enable,
                "max_split_num": self.post_process.max_split_num,
                "typo_enabled": self.post_process.typo.enabled,
                "anti_slop_enabled": self.post_process.anti_slop.enabled,
            },
            **{
                key: hook.prompt_state(getattr(self.modules, key))
                for key, hook in setting_hooks().items()
                if hasattr(hook, "prompt_state")
            },
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return sha256(raw.encode("utf-8")).hexdigest()[:16]


ReloadCallback = Callable[[AppConfig], Awaitable[None]]


class ConfigManager:
    """Thread-safe configuration manager backed by config/config.toml."""

    def __init__(self, root_dir: Path) -> None:
        from maibot_mcp.migration.guard import require_complete

        self.root_dir = root_dir.resolve()
        require_complete(self.root_dir)
        self.config_dir = self.root_dir / "config"
        self.config_path = self.config_dir / "config.toml"
        self.data_dir = self.root_dir / "data"
        self.logs_dir = self.root_dir / "logs"
        self._lock = threading.RLock()
        self._async_update_lock = asyncio.Lock()
        self._version: int = 0
        self._notified_version: int = 0
        self._callbacks: List[ReloadCallback] = []
        self._config: AppConfig = self._load_or_create()

    @property
    def config(self) -> AppConfig:
        with self._lock:
            return self._config

    def register_reload_callback(self, callback: ReloadCallback) -> None:
        with self._lock:
            if callback not in self._callbacks:
                self._callbacks.append(callback)

    def _load_or_create(self) -> AppConfig:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.config_path.exists():
            default = AppConfig()
            self._write_toml(default)
            return default
        raw = tomlkit.loads(self.config_path.read_text(encoding="utf-8"))
        return AppConfig.model_validate(raw.unwrap())

    def _write_toml(self, cfg: AppConfig) -> None:
        self.config_dir.mkdir(parents=True, exist_ok=True)
        payload = cfg.model_dump(mode="json", exclude_none=True)
        rendered = tomlkit.dumps(payload)
        tmp_path = self.config_path.with_suffix(".toml.tmp")
        tmp_path.write_text(rendered, encoding="utf-8")
        os.replace(tmp_path, self.config_path)

    def _validate_runtime_paths(self, cfg: AppConfig) -> None:
        for rule in cfg.files.local_dirs.directories:
            reason = check_forbidden_local_dir_path(rule.path, app_root_dir=self.root_dir)
            if reason is not None:
                raise ValueError(f"目录 {rule.path!r} 不可加入白名单：{reason}")

    def save_sync(self, new_config: AppConfig) -> AppConfig:
        validated = AppConfig.model_validate(new_config.model_dump(mode="json"))
        self._validate_runtime_paths(validated)
        with self._lock:
            self._write_toml(validated)
            self._config = validated
            self._version += 1
        return validated

    def _apply_patch_and_save_sync(self, patch: Dict[str, Any]) -> Tuple[AppConfig, int]:
        with self._lock:
            merged = self._config.model_dump(mode="json")
            _deep_merge(merged, patch)
            updated = AppConfig.model_validate(merged)
            self._validate_runtime_paths(updated)
            self._write_toml(updated)
            self._config = updated
            self._version += 1
            return updated, self._version

    async def _commit_and_notify(self, patch: Dict[str, Any]) -> AppConfig:
        async with self._async_update_lock:
            saved, ver = await asyncio.to_thread(self._apply_patch_and_save_sync, patch)
            if ver > self._notified_version:
                self._notified_version = ver
                with self._lock:
                    callbacks = list(self._callbacks)
                for callback in callbacks:
                    try:
                        await callback(saved)
                    except Exception as exc:
                        logger.exception("配置热重载回调失败: %s", exc)
            return saved

    async def run_serialized_sync(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """Run a synchronous config-mutating operation under the same shielded async update lock."""

        async def _inner() -> Any:
            async with self._async_update_lock:
                res = await asyncio.to_thread(fn, *args, **kwargs)
                saved = self.config
                with self._lock:
                    ver = self._version
                    callbacks = list(self._callbacks)
                if ver > self._notified_version:
                    self._notified_version = ver
                    for callback in callbacks:
                        try:
                            await callback(saved)
                        except Exception as exc:
                            logger.exception("配置热重载回调失败: %s", exc)
                return res

        task = asyncio.create_task(_inner())
        return await asyncio.shield(task)

    def _apply_transform_and_save_sync(
        self,
        transform_fn: Callable[[AppConfig], Tuple[Dict[str, Any], Any]],
    ) -> Tuple[AppConfig, int, Any]:
        with self._lock:
            patch, extra = transform_fn(self._config)
            merged = self._config.model_dump(mode="json")
            _deep_merge(merged, patch)
            updated = AppConfig.model_validate(merged)
            self._validate_runtime_paths(updated)
            self._write_toml(updated)
            self._config = updated
            self._version += 1
            return updated, self._version, extra

    async def apply_transform(
        self,
        transform_fn: Callable[[AppConfig], Tuple[Dict[str, Any], Any]],
    ) -> Tuple[AppConfig, Any]:
        """Atomically compute patch from latest locked config, validate, persist, and notify under shield."""

        async def _inner() -> Tuple[AppConfig, Any]:
            async with self._async_update_lock:
                saved, ver, extra = await asyncio.to_thread(self._apply_transform_and_save_sync, transform_fn)
                if ver > self._notified_version:
                    self._notified_version = ver
                    with self._lock:
                        callbacks = list(self._callbacks)
                    for callback in callbacks:
                        try:
                            await callback(saved)
                        except Exception as exc:
                            logger.exception("配置热重载回调失败: %s", exc)
                return saved, extra

        task = asyncio.create_task(_inner())
        return await asyncio.shield(task)

    async def update(self, patch: Dict[str, Any]) -> AppConfig:
        """Serialize read-merge-validate-persist-notify under shield so client disconnect never drops reload hooks."""
        task = asyncio.create_task(self._commit_and_notify(patch))
        return await asyncio.shield(task)

    def to_public_dict(self) -> Dict[str, Any]:
        """Return config dictionary with secret tokens masked for WebUI display."""
        data = self.config.model_dump(mode="json")
        for key in ("http_token", "ws_token"):
            val = data["onebot"].get(key, "")
            data["onebot"][f"{key}_set"] = bool(val)
            data["onebot"][key] = _mask_secret(val)
        for provider in data["models"].get("providers", []):
            val = provider.get("api_key", "")
            provider["api_key_set"] = bool(val)
            provider["api_key"] = _mask_secret(val)
        for key in data["modules"].keys() - ModulesConfig.model_fields.keys():
            value = data["modules"].pop(key, None)
            hook = setting_hooks().get(key)
            if hook is not None and hasattr(hook, "public"):
                data["modules"][key] = hook.public(value)
        return data

    def collect_secrets(self) -> List[str]:
        """Return non-empty plaintext tokens/keys configured in config.toml for outbound chat DLP blocking."""
        cfg = self.config
        candidates: List[str] = [
            cfg.onebot.http_token,
            cfg.onebot.ws_token,
            *cfg.modules.extension_keys(),
            *(p.api_key for p in cfg.models.providers),
        ]
        seen: set[str] = set()
        secrets_out: List[str] = []
        trivial_placeholders = {
            "empty",
            "password",
            "changeme",
            "onebot",
            "maibotmcp",
            "your_api_key",
            "your-api-key",
            "ollama",
            "local_token",
        }
        for raw in candidates:
            val = raw.strip()
            if len(val) < 10 or "***" in val or val.isdigit() or val.lower() in trivial_placeholders or val in seen:
                continue
            seen.add(val)
            secrets_out.append(val)
        return secrets_out

    def collect_provider_keys(self) -> List[str]:
        """Return all configured provider API keys (including short or numeric keys >= 4 chars) for log/error redaction."""
        cfg = self.config
        candidates: List[str] = [
            *cfg.modules.extension_keys(),
            *(p.api_key for p in cfg.models.providers),
        ]
        seen: set[str] = set()
        out: List[str] = []
        for raw in candidates:
            val = raw.strip()
            if len(val) < 4 or "***" in val or val.lower() in {"empty", "ollama"} or val in seen:
                continue
            seen.add(val)
            out.append(val)
        return out


def _mask_secret(value: str) -> str:
    if not value:
        return ""
    if len(value) <= 6:
        return "***"
    return f"{value[:2]}***{value[-2:]}"


def _canonical_provider_target(backend: str, raw_base_url: str, *, default_empty_kind: str = "") -> Tuple[str, str, str, int]:
    norm_b = (backend or default_empty_kind or "llm").strip().lower()
    raw = raw_base_url.strip()
    if not raw:
        if norm_b == "openai":
            raw = "https://api.openai.com/v1"
        else:
            return (norm_b, "", "", 0)
    parsed = urlsplit(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port or (443 if scheme in {"https", "wss"} else (80 if scheme in {"http", "ws"} else 0))
    except ValueError:
        port = 0
    return (norm_b, scheme, host, port)


def _provider_ids(item: dict[str, Any]) -> list[str]:
    keys = []
    if pid := str(item.get("id") or "").strip():
        keys.append("id:" + pid)
    if name := str(item.get("name") or "").strip():
        keys.append("name:" + name.lower())
    return keys


def _deep_merge(target: Dict[str, Any], patch: Dict[str, Any], *, modules: bool = False) -> None:
    if "ws_token" in target and "http_token" in target:
        for protocol in ("http", "ws"):
            url_key, token_key = f"{protocol}_url", f"{protocol}_token"
            if url_key not in patch or not target[token_key]:
                continue
            prev = _canonical_provider_target(protocol, str(target[url_key]))
            new = _canonical_provider_target(protocol, str(patch[url_key]))
            token = patch.get(token_key)
            if prev != new and (not isinstance(token, str) or "***" in token):
                raise ValueError(f"更改 {protocol.upper()} 协议、主机或端口时需重新填写或清空令牌")
    for key, value in patch.items():
        if modules and key not in ModulesConfig.model_fields:
            hook = setting_hooks().get(key)
            if hook is None:
                continue
            if hasattr(hook, "merge"):
                if not isinstance(value, dict):
                    raise ValueError(f"Expected settings object for {key}")
                hook.merge(target[key], value)
                continue
        if key == "modules" and not isinstance(value, dict):
            raise ValueError("Expected a module settings object")
        if key.endswith("_set"):
            continue
        if isinstance(value, str) and "***" in value:
            # Handled after target comparison below so masked placeholders never overwrite secrets blindly.
            continue
        if key == "providers" and isinstance(value, list) and isinstance(target.get(key), list):
            # Masked credentials only survive an edit to the same endpoint.
            prior: dict[str, tuple[str, tuple[str, str, str, int]]] = {}
            for item in target[key]:
                if not isinstance(item, dict):
                    continue
                endpoint = _canonical_provider_target(str(item.get("backend") or "llm"), str(item.get("base_url") or ""))
                for ident in _provider_ids(item):
                    prior[ident] = (str(item.get("api_key") or ""), endpoint)
            providers = []
            for item in value:
                if not isinstance(item, dict):
                    continue
                cleaned = {k: v for k, v in item.items() if not k.endswith("_set")}
                if "***" in str(cleaned.get("api_key") or ""):
                    old = next((prior[i] for i in _provider_ids(cleaned) if i in prior), None)
                    if old is None:
                        raise ValueError(f"平台 {cleaned.get('name')!r} 提交了掩码占位密钥，请填写完整的 API Key")
                    endpoint = _canonical_provider_target(str(cleaned.get("backend") or "llm"), str(cleaned.get("base_url") or ""))
                    if old[1] != endpoint:
                        raise ValueError(f"供应商/平台 {cleaned.get('name')!r} 的协议、主机或端口已变更，请重新填写完整的 API Key")
                    cleaned["api_key"] = old[0]
                providers.append(cleaned)
            target[key] = providers
            continue
        if key in ("chat_overrides", "chat_prompts", "usage_permissions") and isinstance(value, dict):
            target[key] = dict(value)
            continue
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge(target[key], value, modules=key == "modules")
        else:
            target[key] = value
