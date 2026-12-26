export type DebounceMode = 'off' | 'fast' | 'natural' | 'steady'
export type QuoteFrequency = 'never' | 'occasionally' | 'often'
export type ImageQuality = 'normal' | 'high'
export type VisualStyle = 'enable' | 'only_emoji' | 'disable'
export type TypoMode = 'rule' | 'dictionary'
export type LlmExecutorMode = 'agent' | 'api' | 'hybrid'
export type ModelKind = 'text_embedding' | 'image_embedding' | 'chat' | 'vlm' | 'voice'
export type TriState = 'inherit' | 'on' | 'off'
export type DimensionRequestMode = 'explicit' | 'always' | 'never'
export type DriftLevel = 'subtle' | 'active' | 'scattered' | 'wild'
export type AnchorPolicy = 'strict' | 'balanced' | 'loose'
export type ReactionStyle = 'reserved' | 'natural' | 'lively'
export type FilterMode = 'blacklist' | 'whitelist'
export type VectorPoolsMode = 'single' | 'dual'

export interface TypoConfig {
  enabled: boolean
  mode: TypoMode
  dictionary_probability?: number
  enable_correction_quote?: boolean
  correction_quote_probability?: number
  error_rate: number
  min_freq: number
  tone_error_rate: number
  word_replace_rate: number
}

export interface KeywordReactionRule {
  enabled: boolean
  keywords: string[]
  regex: string[]
  reaction: string
}

export interface KeywordReactionConfig {
  enabled: boolean
  rules: KeywordReactionRule[]
}

export interface AntiSlopConfig {
  enabled: boolean
  radar_enabled: boolean
  radar_inject_enabled: boolean
  window_turns: number
  min_turns_before_inject: number
  cooldown_turns: number
  max_injections_per_window: number
  opener_judge_threshold: number
  intensifier_frame_threshold: number
  tail_hook_threshold: number
  casual_3plus_ratio_threshold: number
  triad_threshold: number
  posture_sampling_rate: number
  expr_exposure_decay_enabled: boolean
  expr_min_similarity: number
  expr_cliche_filter_enabled: boolean
  suppress_expr_on_posture: boolean
}

export type TtsChatFilterMode = 'all' | 'whitelist' | 'blacklist'

export interface TtsConfig {
  enabled: boolean
  base_url: string
  model: string
  voice: string
  default_style: string
  timeout_seconds: number
  max_text_chars: number
  chat_filter_mode: TtsChatFilterMode
  allow_group: boolean
  allow_private: boolean
  allowed_chats: string[]
  blocked_chats: string[]
  cooldown_seconds: number
  max_per_session_per_hour: number
  max_per_day_global: number
  allow_agent_voice_switch?: boolean
  server_python_path?: string
  server_script_path?: string
  server_gsv_root?: string
  server_voices_config?: string
  server_idle_unload_seconds?: number
  auto_start_server?: boolean
}

export interface VoiceConfig {
  enable_asr: boolean
  max_audio_mb: number
  tts?: TtsConfig
}

export interface AttentionDriftConfig {
  enabled: boolean
  drift_level: DriftLevel
  anchor_policy: AnchorPolicy
  reaction_style: ReactionStyle
}

export type SparseMode = 'auto' | 'fallback_only' | 'hybrid'
export type SparseTokenizerMode = 'jieba' | 'mixed' | 'char_2gram'

export interface MemorySubtypeFilterConfig {
  enabled: boolean
  mode: FilterMode
  chats: string[]
}

export interface MemoryRetrievalFilterConfig {
  chat_stream: MemorySubtypeFilterConfig
  chat_summary: MemorySubtypeFilterConfig
  episode: MemorySubtypeFilterConfig
}

export interface MemoryFilterConfig {
  enabled: boolean
  mode: FilterMode
  chats: string[]
  retrieval?: MemoryRetrievalFilterConfig
}

export interface CommandPermissionConfig {
  allow_users: string[]
  allow_chats: string[]
}

export interface PluginUsagePermissionConfig {
  enabled: boolean
  allow_users: string[]
  allow_chats: string[]
}

export interface FocusTargetRule {
  platform: string
  chat_type: 'group' | 'private'
  item_id: string
}

export interface FocusGroupConfig {
  id: string
  name: string
  enabled: boolean
  targets: FocusTargetRule[]
}

export interface SharingGroupConfig {
  id: string
  name: string
  enabled: boolean
  color: string
  notes: string
  targets: FocusTargetRule[]
  share_memory: boolean
  share_expression: boolean
  share_jargon: boolean
}

export interface PersonalityProfileConfig {
  id: string
  name: string
  personality: string
  behavior_style: string
  reply_style: string
  group_chat_prompt: string
  private_chat_prompt: string
}

export interface TalkRuleItem {
  enabled: boolean
  platform: string
  chat_type: 'group' | 'private'
  item_id: string
  time: string
  value: number
}

export interface TalkRuleGroup {
  name: string
  rules: TalkRuleItem[]
}

export interface TalkRuleGroups {
  active_group: string
  groups: TalkRuleGroup[]
}

export interface ChatOverrideConfig {
  paused: TriState
  learn_expression: TriState
  use_expression: TriState
  learn_jargon: TriState
  use_jargon: TriState
  custom_prompt: string
}

export interface ModelProviderConfig {
  name: string
  base_url: string
  api_key: string
  api_key_set?: boolean
  timeout_seconds: number
}

export interface ModelEntryConfig {
  name: string
  model_identifier: string
  provider: string
  model_type: ModelKind
  dimension: number
}

export interface ModelTaskConfig {
  provider: string
  model: string
  temperature: number
  max_tokens: number
  dimension: number
  reasoning_effort?: string
}

export interface BridgeSettingsConfig {
  backend: 'agy' | 'codex'
  codex_model: string
  codex_effort: string
  enabled: boolean
  model: string
  effort: string
  agy_executable: string
  sessions: string[]
  auto_discover: boolean
  wait_timeout_seconds: number
  turn_timeout_seconds: number
  turn_idle_timeout_seconds: number
  max_turns_per_session: number
  soft_rotate_context_tokens: number
  soft_rotate_idle_seconds: number
  max_context_tokens: number
  max_idle_rotate_seconds: number
  dangerously_skip_permissions: boolean
}

export interface AgyModelOption {
  id: string
  name: string
}

export interface LearningApiFallbackStatus {
  enabled: boolean
  model: string
  cooldown_minutes: number
  active: boolean
  remaining_seconds: number
  since: number | null
  reason: string
  fallback_completed_count: number
  active_providers?: string[]
}

export interface BridgeTurn {
  batch_id: string
  attempt: number
  backend: 'agy' | 'codex'
  stage: string
  tool: string
  tools: string[]
  started_at: number
  elapsed_seconds: number
  last_progress_at: number
  total_timeout_seconds: number | null
  idle_timeout_seconds: number | null
  status: 'running' | 'cancelling' | 'cancelled' | 'success' | 'error' | 'timeout'
  usage: {
    input_tokens: number | null
    cache_read_tokens: number | null
    output_tokens: number | null
    thinking_tokens: number | null
  }
}

export interface BridgeChannelStatus {
  active_turn: BridgeTurn | null
  recent_turns: BridgeTurn[]
  session_id: string
  display_name: string
  chat_type: 'group' | 'private' | string
  state: string
  agy_running: boolean
  conversation_id: string
  turns_in_session: number
  last_context_tokens: number
  soft_rotate_pending?: boolean
  known_prompt_version: string
  idle_polls: number
  batches_handled: number
  turns_total: number
  rotations: number
  retries: number
  errors: number
  cum_input_tokens: number
  cum_cache_read_tokens: number
  cum_output_tokens: number
  cum_thinking_tokens: number
  cache_hit_rate: number
  last_turn_at: number
  last_error: string
}

export interface BridgeStatus {
  backend?: 'agy' | 'codex'
  enabled: boolean
  running: boolean
  model: string
  effort: string
  agy_executable: string
  started_at: number | null
  last_error: string
  max_turns_per_session: number
  soft_rotate_context_tokens?: number
  soft_rotate_idle_seconds?: number
  max_context_tokens: number
  max_idle_rotate_seconds: number
  totals?: {
    turns: number
    input_tokens: number
    cache_read_tokens: number
    output_tokens: number
    thinking_tokens: number
    cache_hit_rate: number
  }
  channels: BridgeChannelStatus[]
}

export interface LocalDirRule {
  id: string
  name: string
  path: string
  enabled: boolean
  writable: boolean
  note: string
}

export interface LocalDirsConfig {
  enabled: boolean
  allow_sessions: string[]
  directories: LocalDirRule[]
  max_list_entries: number
  max_search_results: number
  max_write_mib: number
}

export interface AppConfig {
  server: {
    host: string
    webui_port: number
    mcp_port: number
    mcp_enabled: boolean
    default_wait_timeout_seconds: number
    max_wait_timeout_seconds: number
    plan_ttl_seconds: number
    batch_ttl_seconds: number
    log_level: string
    log_file_max_bytes: number
    max_log_files: number
    log_cleanup_days: number
    suppress_libraries: string[]
    event_loop_watchdog_enabled: boolean
    event_loop_watchdog_warn_seconds: number
    save_reasoning_trace: boolean
    reasoning_trace_limit: number
  }
  onebot: {
    enabled: boolean
    http_url: string
    ws_url: string
    http_token: string
    http_token_set?: boolean
    ws_token: string
    ws_token_set?: boolean
    bot_qq: string
    allow_groups: string[]
    allow_users: string[]
    ban_user_ids?: string[]
    allow_all_groups: boolean
    allow_all_users: boolean
  }
  focus_groups: FocusGroupConfig[]
  sharing_groups: SharingGroupConfig[]
  chat_overrides: Record<string, ChatOverrideConfig>
  personality: {
    nickname: string
    alias_names: string[]
    personality: string
    behavior_style: string
    reply_style: string
    multiple_reply_style: string[]
    multiple_probability: number
    group_chat_prompt: string
    private_chat_prompt: string
    chat_prompts: Record<string, string>
    active_profile_id: string
    profiles: PersonalityProfileConfig[]
  }
  reply_timing: {
    max_context_size: number
    max_private_context_size: number
    talk_value: number
    mentioned_bot_reply: boolean
    inevitable_at_reply: boolean
    private_reply_paused: boolean
    group_debounce_mode: DebounceMode
    private_debounce_mode: DebounceMode
    group_quote_frequency: QuoteFrequency
    private_quote_frequency: QuoteFrequency
    enable_reply_at: boolean
    creative_mode: boolean
    no_action_backoff_enabled: boolean
    no_action_backoff_base_seconds: number
    no_action_backoff_cap_seconds: number
    no_action_backoff_start_count: number
    no_action_backoff_bypass_pending_count: number
    group_attention_drift: AttentionDriftConfig
    private_attention_drift: AttentionDriftConfig
    talk_rule_groups: TalkRuleGroups
    lightweight_private_chats: FocusTargetRule[]
  }
  message_filter: {
    ban_words: string[]
    ban_msgs_regex: string[]
  }
  post_process: {
    enable_post_process: boolean
    enable_draft_guard: boolean
    enable_gemini_guard: boolean
    remove_bracket_content: boolean
    typing_speed: number
    splitter_enable: boolean
    max_length: number
    max_sentence_num: number
    max_split_num: number
    enable_kaomoji_protection: boolean
    enable_overflow_return_all: boolean
    typo: TypoConfig
    keyword_reaction: KeywordReactionConfig
    anti_slop?: AntiSlopConfig
  }
  visual: {
    pass_images_to_mcp: boolean
    visual_style: VisualStyle
    inline_known_emoji_description: boolean
    image_quality: ImageQuality
    max_image_num: number
    wait_image_recognize_max_time: number
    max_image_size_mb: number
    handle_oversized_images: boolean
    oversized_image_handle_method: 'compress' | 'discard'
    image_cache_cleanup_enabled: boolean
    image_cache_cleanup_interval_hours: number
    image_cache_retention_days: number
    no_file_result_retention_days: number
  }
  voice: VoiceConfig
  files: {
    enabled: boolean
    allow_outbound_send?: boolean
    max_file_mib: number
    max_storage_gib: number
    max_text_mib: number
    cache_days: number
    transfer_timeout: number
    max_concurrent_transfers: number
    trusted_download_origins: string[]
    local_dirs?: LocalDirsConfig
  }
  memory: {
    enabled: boolean
    llm_executor: LlmExecutorMode
    enable_memory_query_tool: boolean
    memory_query_default_limit: number
    enable_person_profile_query_tool: boolean
    auto_pre_inject: boolean
    pre_inject_limit: number
    topic_index_snapshot: boolean
    topic_graph_input: 'window' | 'filtered'
    topic_build_scratch_dir: string
    heuristic_recall_window_size: number
    heuristic_recall_max_chars: number
    heuristic_recall_min_interval_seconds: number
    heuristic_recall_min_new_messages: number
    heuristic_recall_cache_ttl_seconds: number
    cross_chat_recall_enabled: boolean
    group_to_private_recall_enabled: boolean
    private_to_group_recall_enabled: boolean
    person_profile_enabled: boolean
    person_profile_injection_enabled: boolean
    person_profile_injection_max_profiles: number
    person_fact_writeback_enabled: boolean
    person_fact_retry_enabled: boolean
    background_ingest_enabled: boolean
    ingest_message_threshold: number
    ingest_context_length: number
    ingest_interval_seconds: number
    embedding_dimension: number
    embedding_dimension_request_mode: DimensionRequestMode
    embedding_batch_size: number
    embedding_max_concurrent: number
    embedding_enable_cache: boolean
    embedding_runtime_train_threshold: number
    paragraph_index_cache_mib: number
    graph_index_cache_mib: number
    sparse_only_when_no_embedding: boolean
    image_memory_enabled: boolean
    image_memory_pre_inject_enabled: boolean
    image_memory_similarity_threshold: number
    image_memory_candidate_limit: number
    image_memory_max_bytes: number
    image_memory_max_pixels: number
    retrieval_similarity_threshold: number
    retrieval_max_threshold: number
    retrieval_percentile: number
    retrieval_min_results: number
    retrieval_vector_weight: number
    retrieval_bm25_weight: number
    retrieval_rrf_k: number
    retrieval_top_k_paragraphs: number
    retrieval_top_k_relations: number
    retrieval_top_k_final: number
    retrieval_enable_ppr: boolean
    retrieval_ppr_alpha: number
    retrieval_sparse_mode: SparseMode
    retrieval_sparse_tokenizer_mode: SparseTokenizerMode
    vector_pools_mode: VectorPoolsMode
    relation_vectorization_enabled: boolean
    chat_filter: MemoryFilterConfig
    episode_enabled: boolean
    episode_generation_enabled: boolean
    episode_disabled_source_types: string[]
    person_profile_refresh_interval_minutes: number
    person_profile_refresh_debounce_seconds: number
    person_profile_max_refresh_per_cycle: number
    person_profile_active_window_hours: number
    person_profile_top_k_evidence: number
    evolution_enabled: boolean
    evolution_half_life_hours: number
    evolution_prune_threshold: number
    evolution_freeze_duration_hours: number
    evolution_revive_threshold: number
    evolution_access_reinforcement_alpha: number
    evolution_access_reinforcement_cooldown_minutes: number
    fuzzy_modify_enabled: boolean
    fuzzy_modify_auto_execute_enabled: boolean
    fuzzy_modify_confirm_threshold: number
    fuzzy_modify_candidate_limit: number
    fuzzy_modify_max_targets: number
    fuzzy_modify_allow_global_scope: boolean
    feedback_correction_enabled: boolean
    feedback_correction_window_hours: number
    feedback_correction_check_interval_minutes: number
    feedback_correction_batch_size: number
    feedback_correction_auto_apply_threshold: number
    feedback_correction_max_feedback_messages: number
    feedback_correction_prefilter_enabled: boolean
    feedback_correction_paragraph_mark_enabled: boolean
    feedback_correction_paragraph_hard_filter_enabled: boolean
    feedback_correction_profile_refresh_enabled: boolean
    feedback_correction_profile_force_refresh_on_read: boolean
    feedback_correction_episode_rebuild_enabled: boolean
    feedback_correction_episode_query_block_enabled: boolean
    feedback_correction_reconcile_interval_minutes: number
    feedback_correction_reconcile_batch_size: number
  }
  learning: {
    enabled: boolean
    llm_executor: LlmExecutorMode
    use_expression: boolean
    learn_expression: boolean
    expression_checked_only: boolean
    expression_self_reflect: boolean
    use_vector_expression: boolean
    expression_blacklist_users: string[]
    use_jargon: boolean
    learn_jargon: boolean
    jargon_blacklist_users: string[]
    chat_learn_message_threshold: number
    chat_learn_interval_seconds: number
    claim_lease_seconds: number
    emoji_steal_enabled: boolean
    emoji_max_count: number
    emoji_do_replace: boolean
    max_emoji_size_mb: number
    emoji_content_filtration: boolean
    emoji_cache_cleanup_enabled: boolean
    emoji_cache_cleanup_interval_hours: number
    emoji_retention_days: number
    emoji_no_file_record_retention_days: number
    emoji_semantic_top_k: number
    jargon_pre_inject_limit: number
    expression_plan_limit: number
    api_quota_fallback_to_agy?: boolean
    api_quota_fallback_model?: string
    api_quota_cooldown_minutes?: number
  }
  models: {
    providers: ModelProviderConfig[]
    catalog: ModelEntryConfig[]
    memory: ModelTaskConfig
    embedding: ModelTaskConfig
    image_embedding: ModelTaskConfig
    vlm: ModelTaskConfig
    emoji: ModelTaskConfig
    learner: ModelTaskConfig
    fast_model: ModelTaskConfig
    voice: ModelTaskConfig
  }
  modules: {
    reactions_enabled: boolean
    poke_enabled: boolean
    poke_blacklist_groups: string[]
    schedule_enabled: boolean
    clear_context_enabled: boolean
    clear_context_admin_users: string[]
    command_require_self_mention: boolean
    silent_permission_denied: boolean
    disabled_commands: string[]
    command_permissions: Record<string, CommandPermissionConfig>
    usage_permissions?: Record<string, PluginUsagePermissionConfig>
    recall_message_enabled: boolean
    recall_allowed_groups: string[]
  }
  bridge?: BridgeSettingsConfig
}

export interface FocusSessionRuntime {
  session_id: string
  display_name: string
  considered_seq: number
  latest_seq: number
  pending_count: number
  last_debounce_reason: string
}

export interface FocusGroupRuntime {
  group_id: string
  name: string
  paused: boolean
  active_waiters: number
  ready_count: number
  debouncing_count: number
  last_agent_poll_at: number | null
  sessions: FocusSessionRuntime[]
}

export interface WatchdogStatus {
  loop_name: string
  enabled: boolean
  interval_seconds: number
  warn_threshold_seconds: number
  lag_count: number
  max_lag_seconds: number
  last_lag_seconds: number
  last_lag_at: number | null
  started_at: number | null
  recent_lags: Array<{ timestamp: number; lag_seconds: number; threshold_seconds: number }>
}

export interface MonitorChatItem {
  session_id: string
  display_name: string
  platform: string
  chat_type: 'group' | 'private'
  target_id: string
  last_active_at: number
  last_message_preview: string
  last_message_at: number
  trace_count: number
  paused: boolean
  lightweight_mode: boolean
  focus_group_id: string
  focus_group_name: string
  pending_count: number
  gated_count: number
  debouncing: boolean
  wait_remaining_s: number
  backoff_remaining_s: number
  last_debounce_reason: string
  last_gate_detail: string
}

export interface MonitorMessageItem {
  id: number
  msg_id: string
  sender_id: string
  sender_name: string
  is_self: boolean
  is_at_bot: boolean
  is_notify: boolean
  is_command: boolean
  clear_context_marker: boolean
  recalled: boolean
  event_kind: string
  reply_to_msg_id: string
  text: string
  media: Array<{
    index?: number
    is_emoji?: boolean
    summary?: string
    sha256?: string
    url?: string
  }>
  timestamp: number
}

export interface MonitorTraceItem {
  id: number
  session_id: string
  display_name: string
  batch_id: string
  plan_id: string
  grant_id: string
  stage: string
  action: string
  summary: string
  detail: Record<string, unknown>
  latency_ms: number | null
  created_at: number
}

export interface MonitorTimelineResponse {
  ok: boolean
  chat: {
    session_id: string
    display_name: string
    chat_type: 'group' | 'private'
    target_id: string
    last_active_at: number
    focus_group_id?: string
    focus_group_name?: string
    pending_count?: number
    gated_count?: number
    debouncing?: boolean
    wait_remaining_s?: number
    backoff_remaining_s?: number
    last_debounce_reason?: string
    last_gate_detail?: string
  }
  messages: MonitorMessageItem[]
  traces: MonitorTraceItem[]
}

export interface SystemStatus {
  plugin_workspaces?: string[]
  offline: boolean
  version: string
  prompt_version: string
  onebot: {
    enabled: boolean
    ws_connected: boolean
    bot_qq: string
    bot_nickname: string
    cached_groups?: number
    cached_friends?: number
    last_error?: string
  }
  mcp: {
    running: boolean
    port: number
    url: string
    in_flight_calls: number
  }
  anti_slop?: {
    enabled: boolean
    radar_enabled: boolean
    sessions: Record<
      string,
      {
        window_turns: number
        opener_hits: number
        tail_hook_hits: number
        triad_hits: number
        cooldown_remaining: number
        pending_move: string
        last_injected_move: string
      }
    >
  }
  memory: {
    enabled: boolean
    state: string
    retrieval_mode?: string
    available_channels?: string[]
    stats?: { paragraphs?: number; relations?: number; episodes?: number; profiles?: number }
    image_queue_size?: number
    data_dir?: string
  }
  learning: {
    enabled: boolean
    llm_executor?: string
    queue?: Record<string, number>
    pending_by_type?: Record<string, number>
    expressions_count?: number
    jargons_count?: number
    emojis?: { total?: number; registered?: number; indexed_vectors?: number }
    api_fallback?: LearningApiFallbackStatus
  }
  bridge?: BridgeStatus
  focus_groups: FocusGroupRuntime[]
  watchdog?: WatchdogStatus
  stats: {
    messages: number
    sessions: number
    operations: number
    grants: number
    traces?: number
  }
}

export interface SessionSummary {
  session_id: string
  platform: string
  chat_type: 'group' | 'private'
  target_id: string
  display_name: string
  last_active_at: number
  message_count: number
  focus_groups: Array<{ id: string; name: string; enabled: boolean }>
  sharing_groups: Array<{
    id: string
    name: string
    color: string
    enabled: boolean
    share_expression: boolean
    share_jargon: boolean
    share_memory: boolean
  }>
  override: ChatOverrideConfig
}

export interface GrantRecord {
  grant_id: string
  name: string
  token_prefix: string
  focus_group_id: string
  allowed_chat_type: '' | 'group' | 'private'
  allowed_session_ids: string[]
  enabled: boolean
  allow_send: boolean
  allow_images: boolean
  allow_reactions: boolean
  allow_poke: boolean
  allow_files: boolean
  allow_background_tasks: boolean
  created_at: number
  last_used_at: number | null
}

export interface AgentSnippets {
  mcp_url: string
  antigravity_mcp_json: string
  codex_toml: string
  worker_prompt: string
  background_worker_prompt: string
}

export interface OperationRecord {
  id: number
  grant_id: string
  idempotency_key: string
  plan_id: string
  operation_type: string
  session_id: string
  display_name: string
  status: string
  sent_count: number
  total_bubbles: number
  aborted_stale: boolean
  error_message: string
  created_at: number
}

export interface LogItem {
  timestamp: string
  level: string
  logger: string
  message: string
}

export interface BackgroundTaskItem {
  task_id: string
  task_type: string
  session_id: string
  display_name: string
  status: string
  claimed_by: string
  error_message: string
  created_at: number
  updated_at: number
}

export type PluginMarketSourceId = 'cnb' | 'github'
export type PluginCompatStatus = 'incompatible' | 'uncertain' | 'verified'
export type PluginCompatFilter = 'all' | PluginCompatStatus
export type PluginMarketSort =
  | 'name'
  | 'downloads'
  | 'likes'
  | 'rating'
  | 'downloads_growth_7d'
  | 'likes_growth_7d'
  | 'downloads_growth_30d'
  | 'likes_growth_30d'

export interface PluginCompatReason {
  code: string
  message: string
}

export interface PluginAstDetail {
  plugin_id?: string
  target_ref?: string
  download_source?: PluginMarketSourceId
  archive_url?: string
  scanned_at?: number
  scanned_file_count: number
  scanned_files: string[]
  syntax_errors: string[]
  decorators: string[]
  hooks: string[]
  called_capabilities: string[]
  src_imports: string[]
  sdk_imports: string[]
  reasons: PluginCompatReason[]
  tags: string[]
}

export interface PluginCompatOverride {
  plugin_id: string
  status: 'verified' | 'incompatible'
  tested_version: string
  note: string
  updated_at: number
}

export interface PluginCompatibilityReport {
  status: PluginCompatStatus
  decision_source: 'override' | 'manifest' | 'ast' | 'unscanned'
  reasons: PluginCompatReason[]
  tags: string[]
  ast_scanned: boolean
  ast_detail: PluginAstDetail | null
  override: PluginCompatOverride | null
}

export interface PluginMarketStats {
  plugin_id: string
  downloads: number
  likes: number
  dislikes: number
  rating: number
  rating_count: number
  comment_count: number
  downloads_growth_rank_7d?: number | null
  likes_growth_rank_7d?: number | null
  downloads_growth_rank_30d?: number | null
  likes_growth_rank_30d?: number | null
}

export interface PluginMarketItem {
  id: string
  marketplace_id: string
  manifest_version: number
  name: string
  version: string
  description: string
  author: {
    name: string
    url: string
  }
  license: string
  repository_url: string
  homepage_url: string
  documentation_url: string
  issues_url: string
  keywords: string[]
  categories: string[]
  capabilities: string[]
  dependencies: unknown[]
  host_application: Record<string, unknown>
  sdk: Record<string, unknown>
  default_locale: string
  assets: { icon_64: string } | null
  published_at?: string | null
  updated_at?: string | null
  release_summary?: {
    mode: 'releases' | 'branch'
    recommended_version: string | null
    target_ref: string
  }
  releases?: {
    mode: 'releases' | 'branch'
    has_usable_release: boolean
    release_error: string
    recommended_version: string | null
    target_ref: string
    sync_error: string | null
    versions: Array<{
      version: string
      tag: string
      commit: string
      prerelease: boolean
      yanked: boolean
      published_at?: string | null
      release_url?: string | null
      release_notes: string
      usable: boolean
    }>
  }
  manifest?: Record<string, unknown>
  stats: PluginMarketStats | null
  compatibility: PluginCompatibilityReport
}

export interface PluginMarketSearchResponse {
  ok: boolean
  information_source: PluginMarketSourceId
  download_source: PluginMarketSourceId
  source_url: string
  cache: string
  stats_error: string | null
  query: string
  category: string
  compat_status: PluginCompatFilter
  sort_by: PluginMarketSort
  total_catalog: number
  matched: number
  page: number
  limit: number
  pagination: {
    total_pages: number
    has_next: boolean
    has_previous: boolean
  }
  status_counts: {
    all: number
    uncertain: number
    incompatible: number
    verified: number
  }
  ast_cached_count: number
  overrides_count: number
  available_categories: string[]
  plugins: PluginMarketItem[]
}

export interface PluginMarketSettingsResponse {
  ok: boolean
  information_source: PluginMarketSourceId
  download_source: PluginMarketSourceId
  sources: Array<{ id: PluginMarketSourceId; name: string }>
}

export type PluginTriggerMode = 'prefix_or_at' | 'prefix_only' | 'bare_allowed'
export type PluginChatFilterMode = 'all' | 'whitelist' | 'blacklist'

export interface PluginHostPolicy {
  trigger_mode: PluginTriggerMode
  chat_filter_mode: PluginChatFilterMode
  allowed_groups: string[]
  allowed_users: string[]
  allow_send: boolean
  allow_tool_calls: boolean
  command_timeout_seconds: number
  tool_timeout_seconds: number
}

export interface PluginInstallHistoryEntry {
  action: 'install' | 'upgrade' | 'rollback' | string
  version: string
  from_version?: string
  source?: string
  repository_url?: string
  target_ref?: string
  resolved_commit?: string
  archive_sha256?: string
  timestamp: number
}

export interface PluginPreviousSnapshot {
  version: string
  source?: string
  target_ref?: string
  resolved_commit?: string
  archive_sha256?: string
  updated_at?: number
}

export interface SessionEditor {
  module: string
  title: string
  switch_label: string
  fields: {
    key: string
    label: string
    default?: string
    placeholder?: string
    rows?: number
    options?: Record<string, string>
  }[]
}

export interface InstalledPluginItem {
  workspace?: string
  session_editor?: SessionEditor | null
  plugin_id: string
  kind: 'native' | 'sdk_v2'
  name: string
  version: string
  description: string
  author: string
  enabled: boolean
  status: 'running' | 'disabled' | 'error' | 'stopped'
  last_error: string
  source: string
  source_ref: string
  repository_url?: string
  target_ref?: string
  resolved_commit?: string
  archive_url?: string
  archive_sha256?: string
  can_rollback?: boolean
  previous_snapshot?: PluginPreviousSnapshot | null
  install_history?: PluginInstallHistoryEntry[]
  capabilities: string[]
  policy: PluginHostPolicy
  usage_permission?: PluginUsagePermissionConfig
  commands: Array<{
    name: string
    pattern: string
    description: string
    usage: string
    examples: string[]
  }>
  tools: Array<{
    tool_id: string
    name: string
    top_level_name?: string
    expose_via_proxy?: boolean
    description: string
    chat_scope: string
  }>
  recent_logs: string[]
}

export interface InstalledPluginsListResponse {
  ok: boolean
  catalog_version: string
  plugins: InstalledPluginItem[]
}

export interface InstalledPluginConfigResponse {
  ok: boolean
  plugin_id: string
  kind: 'native' | 'sdk_v2'
  config_data: Record<string, unknown>
  config_schema: Record<string, unknown>
  raw_toml: string
  policy: PluginHostPolicy
  usage_permission?: PluginUsagePermissionConfig
}
