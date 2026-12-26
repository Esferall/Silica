import { splitCsv } from '@/lib/api'
import type {
  AnchorPolicy,
  AppConfig,
  DebounceMode,
  DriftLevel,
  MemorySubtypeFilterConfig,
  QuoteFrequency,
  ReactionStyle,
} from '@/types/api'

export type BotTab = 'basic' | 'chat' | 'capabilities' | 'learning' | 'memory' | 'postprocess' | 'system'

export type UpdateDraftFn = <K extends keyof AppConfig>(section: K, patch: Partial<AppConfig[K]>) => void

export interface BotConfigTexts {
  aliasText: string
  pokeBlacklistText: string
  clearAdminUsersText: string
  disabledCommandsText: string
  clearRuleUsersText: string
  clearRuleChatsText: string
  suppressLibrariesText: string
  recallAllowedGroupsText: string
  exprBlacklistText: string
  jargonBlacklistText: string
  banWordsText: string
  banRegexText: string
  memFilterChatsText: string
  retStreamChatsText: string
  retSummaryChatsText: string
  retEpisodeChatsText: string
  episodeSkipSourcesText: string
}

export const EMPTY_BOT_CONFIG_TEXTS: BotConfigTexts = {
  aliasText: '',
  pokeBlacklistText: '',
  clearAdminUsersText: '',
  disabledCommandsText: '',
  clearRuleUsersText: '',
  clearRuleChatsText: '',
  suppressLibrariesText: '',
  recallAllowedGroupsText: '',
  exprBlacklistText: '',
  jargonBlacklistText: '',
  banWordsText: '',
  banRegexText: '',
  memFilterChatsText: '',
  retStreamChatsText: '',
  retSummaryChatsText: '',
  retEpisodeChatsText: '',
  episodeSkipSourcesText: '',
}

export const VALID_BOT_TABS: readonly BotTab[] = [
  'basic',
  'chat',
  'capabilities',
  'learning',
  'memory',
  'postprocess',
  'system',
]

export const DRIFT_LEVEL_OPTIONS: Array<{ value: DriftLevel; label: string }> = [
  { value: 'subtle', label: '轻微' },
  { value: 'active', label: '活跃' },
  { value: 'scattered', label: '发散' },
  { value: 'wild', label: '跳脱' },
]

export const ANCHOR_POLICY_OPTIONS: Array<{ value: AnchorPolicy; label: string }> = [
  { value: 'strict', label: '强回钩' },
  { value: 'balanced', label: '平衡' },
  { value: 'loose', label: '宽松' },
]

export const REACTION_STYLE_OPTIONS: Array<{ value: ReactionStyle; label: string }> = [
  { value: 'reserved', label: '克制' },
  { value: 'natural', label: '自然' },
  { value: 'lively', label: '活泼' },
]

export const DEBOUNCE_OPTIONS: Array<{ value: DebounceMode; label: string; desc: string }> = [
  { value: 'off', label: '关闭', desc: '不等待，新消息立刻进入判断' },
  { value: 'fast', label: '快速', desc: '安静 1s / 活跃 3s / 同人续发 1s / 换人 0.5s' },
  { value: 'natural', label: '自然', desc: '默认：安静 2s / 活跃 5s / 同人续发 2s / 换人 0.5s' },
  { value: 'steady', label: '沉稳', desc: '安静 4s / 活跃 7s / 同人续发 4s / 换人 2s' },
]

export const QUOTE_OPTIONS: Array<{ value: QuoteFrequency; label: string }> = [
  { value: 'never', label: '不引用' },
  { value: 'occasionally', label: '偶尔引用' },
  { value: 'often', label: '经常引用' },
]

export function splitLines(raw: string): string[] {
  return raw
    .split(/\r?\n/)
    .map((s) => s.trim())
    .filter(Boolean)
}

export function validateRegexLines(raw: string): string[] {
  const errors: string[] = []
  splitLines(raw).forEach((pat, idx) => {
    try {
      new RegExp(pat)
    } catch (err) {
      errors.push(`第 ${idx + 1} 行「${pat}」无效: ${err instanceof Error ? err.message : String(err)}`)
    }
  })
  return errors
}

export function SegmentedChoice<T extends string>({
  options,
  value,
  onChange,
}: {
  options: Array<{ value: T; label: string }>
  value: T
  onChange: (next: T) => void
}) {
  return (
    <div className="grid auto-cols-fr grid-flow-col rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 text-xs font-medium">
      {options.map((opt) => {
        const active = opt.value === value
        return (
          <button
            key={opt.value}
            type="button"
            onClick={() => onChange(opt.value)}
            className={`rounded-md px-2.5 py-1.5 transition cursor-pointer ${
              active
                ? 'bg-[var(--accent)] text-white shadow-xs'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            {opt.label}
          </button>
        )
      })}
    </div>
  )
}

export function extractTextsFromConfig(cfg: AppConfig): BotConfigTexts {
  const clearRule = cfg.modules.command_permissions?.['core.clear']
  return {
    aliasText: (cfg.personality.alias_names || []).join(', '),
    pokeBlacklistText: (cfg.modules.poke_blacklist_groups || []).join(', '),
    clearAdminUsersText: (cfg.modules.clear_context_admin_users || []).join(', '),
    disabledCommandsText: (cfg.modules.disabled_commands || []).join(', '),
    clearRuleUsersText: (clearRule?.allow_users || []).join(', '),
    clearRuleChatsText: (clearRule?.allow_chats || []).join('\n'),
    suppressLibrariesText: (cfg.server.suppress_libraries || []).join(', '),
    recallAllowedGroupsText: (cfg.modules.recall_allowed_groups || []).join(', '),
    exprBlacklistText: (cfg.learning.expression_blacklist_users || []).join(', '),
    jargonBlacklistText: (cfg.learning.jargon_blacklist_users || []).join(', '),
    banWordsText: (cfg.message_filter?.ban_words || []).join('\n'),
    banRegexText: (cfg.message_filter?.ban_msgs_regex || []).join('\n'),
    memFilterChatsText: (cfg.memory.chat_filter?.chats || []).join('\n'),
    retStreamChatsText: (cfg.memory.chat_filter?.retrieval?.chat_stream?.chats || []).join('\n'),
    retSummaryChatsText: (cfg.memory.chat_filter?.retrieval?.chat_summary?.chats || []).join('\n'),
    retEpisodeChatsText: (cfg.memory.chat_filter?.retrieval?.episode?.chats || []).join('\n'),
    episodeSkipSourcesText: (cfg.memory.episode_disabled_source_types || []).join(', '),
  }
}

export function buildPayloadFromState(draft: AppConfig, texts: BotConfigTexts) {
  const nextCmdPerms = { ...(draft.modules.command_permissions || {}) }
  const clearUsers = splitCsv(texts.clearRuleUsersText)
  const clearChats = splitLines(texts.clearRuleChatsText)
  if (clearUsers.length > 0 || clearChats.length > 0) {
    nextCmdPerms['core.clear'] = { allow_users: clearUsers, allow_chats: clearChats }
  } else {
    delete nextCmdPerms['core.clear']
  }
  const defaultSub = (): MemorySubtypeFilterConfig => ({ enabled: false, mode: 'blacklist', chats: [] })
  const curRet = draft.memory.chat_filter.retrieval || {
    chat_stream: defaultSub(),
    chat_summary: defaultSub(),
    episode: defaultSub(),
  }
  return {
    server: {
      ...draft.server,
      suppress_libraries: splitCsv(texts.suppressLibrariesText),
    },
    personality: {
      ...draft.personality,
      alias_names: splitCsv(texts.aliasText),
    },
    reply_timing: draft.reply_timing,
    message_filter: {
      ban_words: splitLines(texts.banWordsText),
      ban_msgs_regex: splitLines(texts.banRegexText),
    },
    chat_overrides: draft.chat_overrides,
    visual: draft.visual,
    voice: {
      enable_asr: draft.voice?.enable_asr ?? false,
      max_audio_mb: draft.voice?.max_audio_mb ?? 10,
    },
    files: draft.files,
    modules: {
      ...draft.modules,
      poke_blacklist_groups: splitCsv(texts.pokeBlacklistText),
      clear_context_admin_users: splitCsv(texts.clearAdminUsersText),
      disabled_commands: splitCsv(texts.disabledCommandsText),
      command_permissions: nextCmdPerms,
      recall_allowed_groups: splitCsv(texts.recallAllowedGroupsText),
    },
    learning: {
      ...draft.learning,
      // The execution mode selector updates both sections explicitly. Preserve independent settings on unrelated edits.
      expression_blacklist_users: splitCsv(texts.exprBlacklistText),
      jargon_blacklist_users: splitCsv(texts.jargonBlacklistText),
    },
    memory: {
      ...draft.memory,
      chat_filter: {
        ...draft.memory.chat_filter,
        chats: splitLines(texts.memFilterChatsText),
        retrieval: {
          chat_stream: { ...curRet.chat_stream, chats: splitLines(texts.retStreamChatsText) },
          chat_summary: { ...curRet.chat_summary, chats: splitLines(texts.retSummaryChatsText) },
          episode: { ...curRet.episode, chats: splitLines(texts.retEpisodeChatsText) },
        },
      },
      episode_disabled_source_types: splitCsv(texts.episodeSkipSourcesText),
    },
    post_process: draft.post_process,
  }
}
