import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { FileUp, HardDriveDownload, Save, SlidersHorizontal } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { onlineOnly } from '@/lib/offline'
import { apiRequest } from '@/lib/api'
import { Button, FolderTabs, StickySaveBar, Switch } from '@/components/ui/Primitives'
import { BasicTab } from '@/components/bot-config/BasicTab'
import { BotConfigModals } from '@/components/bot-config/BotConfigModals'
import { CapabilitiesTab } from '@/components/bot-config/CapabilitiesTab'
import { ChatTab } from '@/components/bot-config/ChatTab'
import { LearningTab } from '@/components/bot-config/LearningTab'
import { MemoryTab } from '@/components/bot-config/MemoryTab'
import { PostprocessTab } from '@/components/bot-config/PostprocessTab'
import { SystemTab } from '@/components/bot-config/SystemTab'
import {
  EMPTY_BOT_CONFIG_TEXTS,
  VALID_BOT_TABS,
  buildPayloadFromState,
  extractTextsFromConfig,
  validateRegexLines,
  type BotConfigTexts,
  type BotTab,
} from '@/components/bot-config/shared'
import type { AppConfig, SessionSummary } from '@/types/api'
import { MaiBotDataMigrateModal } from './MaiBotDataMigrateModal'
import { MaiBotImportModal } from './MaiBotImportModal'

export function BotConfigPage() {
  const { config, offline, saveConfigPatch, toast } = useApp()
  const [searchParams, setSearchParams] = useSearchParams()
  const rawTab = searchParams.get('tab') as BotTab | null
  const tab: BotTab = rawTab && VALID_BOT_TABS.includes(rawTab) ? rawTab : 'basic'
  const rawSub = searchParams.get('sub') || ''

  const chatSubTab: 'group' | 'private' =
    tab === 'chat' && rawSub === 'private' ? 'private' : 'group'
  const learningSubTab: 'expression' | 'jargon' | 'emoji' =
    tab === 'learning' && (rawSub === 'jargon' || rawSub === 'emoji') ? rawSub : 'expression'
  const memorySubTab: 'integration' | 'vector_filter' | 'retrieval_evolution' =
    tab === 'memory' && (rawSub === 'vector_filter' || rawSub === 'retrieval_evolution')
      ? rawSub
      : 'integration'

  const setTab = (next: BotTab) => {
    const nextParams = new URLSearchParams(searchParams)
    nextParams.set('tab', next)
    nextParams.delete('sub')
    setSearchParams(nextParams, { replace: true })
  }
  const setSubTab = (sub: string) => {
    const nextParams = new URLSearchParams(searchParams)
    nextParams.set('tab', tab)
    nextParams.set('sub', sub)
    setSearchParams(nextParams, { replace: true })
  }
  const setChatSubTab = (next: 'group' | 'private') => setSubTab(next)
  const setLearningSubTab = (next: 'expression' | 'jargon' | 'emoji') => setSubTab(next)
  const setMemorySubTab = (next: 'integration' | 'vector_filter' | 'retrieval_evolution') => setSubTab(next)

  const [advancedVisible, setAdvancedVisible] = useState(false)

  const [draft, setDraft] = useState<AppConfig | null>(null)
  const [texts, setTexts] = useState<BotConfigTexts>(EMPTY_BOT_CONFIG_TEXTS)
  const [baselineJson, setBaselineJson] = useState('')
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [saving, setSaving] = useState(false)
  const [cleaningCache, setCleaningCache] = useState(false)

  // Modals
  const [maibotImportOpen, setMaibotImportOpen] = useState(false)
  const [maibotMigrateOpen, setMaibotMigrateOpen] = useState(false)
  const [profileModalOpen, setProfileModalOpen] = useState(false)
  const [altStyleModalOpen, setAltStyleModalOpen] = useState(false)
  const [talkRulesModalOpen, setTalkRulesModalOpen] = useState(false)

  // Chat tab transient form inputs (kept at page level so switching tabs preserves unfinished entries)
  const [newLwPrivateId, setNewLwPrivateId] = useState('')
  const [newPromptSid, setNewPromptSid] = useState('')
  const [newPromptText, setNewPromptText] = useState('')

  const isDirtyRef = useRef(false)

  const hydrateFromConfig = useCallback((cfg: AppConfig) => {
    const cloned = structuredClone(cfg)
    const nextTexts = extractTextsFromConfig(cfg)
    setDraft(cloned)
    setTexts(nextTexts)
    setBaselineJson(JSON.stringify(buildPayloadFromState(cloned, nextTexts)))
  }, [])

  useEffect(() => {
    if (config && !isDirtyRef.current) {
      hydrateFromConfig(config)
    }
  }, [config, hydrateFromConfig])

  useEffect(() => {
    if (offline) return
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [offline])

  const setTextField = useCallback(<K extends keyof BotConfigTexts>(key: K, value: string) => {
    setTexts((prev) => ({ ...prev, [key]: value }))
  }, [])

  const regexErrors = useMemo(() => validateRegexLines(texts.banRegexText), [texts.banRegexText])

  const currentPayload = useMemo(() => {
    if (!draft) return null
    return buildPayloadFromState(draft, texts)
  }, [draft, texts])

  const isDirty = useMemo(() => {
    if (!currentPayload || !baselineJson) return false
    return JSON.stringify(currentPayload) !== baselineJson
  }, [currentPayload, baselineJson])

  isDirtyRef.current = isDirty

  const handleSave = useCallback(async () => {
    if (!currentPayload) return
    if (regexErrors.length > 0) {
      toast(`屏蔽正则存在语法错误：${regexErrors[0]}`, 'error')
      return
    }
    setSaving(true)
    try {
      const updated = await saveConfigPatch(currentPayload, 'Bot 设置已保存')
      hydrateFromConfig(updated)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSaving(false)
    }
  }, [currentPayload, hydrateFromConfig, regexErrors, saveConfigPatch, toast])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault()
        if (isDirty && !saving) handleSave()
      }
    }
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (isDirty) {
        e.preventDefault()
        e.returnValue = ''
      }
    }
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('beforeunload', onBeforeUnload)
    }
  }, [isDirty, saving, handleSave])

  if (!draft) {
    return <div className="py-12 text-center text-sm text-[var(--muted)]">正在加载Bot 设置...</div>
  }

  const updateDraft = <K extends keyof AppConfig>(section: K, patch: Partial<AppConfig[K]>) => {
    setDraft((prev) => (prev ? { ...prev, [section]: { ...prev[section], ...patch } } : prev))
  }

  const handleManualCacheCleanup = async () => {
    setCleaningCache(true)
    try {
      const res = await apiRequest<{ ok: boolean; images_removed: number; emojis_removed: number }>(
        '/api/maintenance/cleanup-cache',
        { method: 'POST' }
      )
      toast(
        `缓存清理完成：删除 ${res.images_removed} 个过期图片缓存，${res.emojis_removed} 个未注册过期表情缓存`,
        'ok'
      )
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setCleaningCache(false)
    }
  }

  const setChatCustomPrompt = (sessionId: string, promptText: string) => {
    const trimmed = promptText.trim()
    const nextPrompts = { ...(draft.personality.chat_prompts || {}) }
    const nextOverrides = { ...(draft.chat_overrides || {}) }
    const existing = nextOverrides[sessionId] || {
      paused: 'inherit' as const,
      learn_expression: 'inherit' as const,
      use_expression: 'inherit' as const,
      learn_jargon: 'inherit' as const,
      use_jargon: 'inherit' as const,
      custom_prompt: '',
    }
    if (trimmed) {
      nextPrompts[sessionId] = trimmed
      nextOverrides[sessionId] = { ...existing, custom_prompt: trimmed }
    } else {
      delete nextPrompts[sessionId]
      const updated = { ...existing, custom_prompt: '' }
      if (
        updated.paused === 'inherit' &&
        updated.learn_expression === 'inherit' &&
        updated.use_expression === 'inherit' &&
        updated.learn_jargon === 'inherit' &&
        updated.use_jargon === 'inherit'
      ) {
        delete nextOverrides[sessionId]
      } else {
        nextOverrides[sessionId] = updated
      }
    }
    setDraft((prev) =>
      prev
        ? {
            ...prev,
            personality: { ...prev.personality, chat_prompts: nextPrompts },
            chat_overrides: nextOverrides,
          }
        : prev
    )
  }

  const switchProfile = (profileId: string) => {
    const found = draft.personality.profiles.find((p) => p.id === profileId)
    if (!found) {
      updateDraft('personality', { active_profile_id: '' })
      return
    }
    updateDraft('personality', {
      active_profile_id: found.id,
      personality: found.personality,
      behavior_style: found.behavior_style,
      reply_style: found.reply_style,
      group_chat_prompt: found.group_chat_prompt,
      private_chat_prompt: found.private_chat_prompt,
    })
    toast(`已载入人设方案「${found.name}」，点击右上角保存生效`, 'info')
  }

  const privateSessions = sessions.filter((s) => s.chat_type === 'private')
  const groupSessions = sessions.filter((s) => s.chat_type === 'group')

  const setPrivatePauseOverride = (sessionId: string, paused: 'inherit' | 'on' | 'off') => {
    const next = { ...draft.chat_overrides }
    const existing = next[sessionId] || {
      paused: 'inherit',
      learn_expression: 'inherit',
      use_expression: 'inherit',
      learn_jargon: 'inherit',
      use_jargon: 'inherit',
      custom_prompt: '',
    }
    const updated = { ...existing, paused }
    if (
      updated.paused === 'inherit' &&
      updated.learn_expression === 'inherit' &&
      updated.use_expression === 'inherit' &&
      updated.learn_jargon === 'inherit' &&
      updated.use_jargon === 'inherit' &&
      !updated.custom_prompt
    ) {
      delete next[sessionId]
    } else {
      next[sessionId] = updated
    }
    setDraft((prev) => (prev ? { ...prev, chat_overrides: next } : prev))
  }

  const resolveSessionName = (sid: string) =>
    sessions.find((s) => s.session_id === sid)?.display_name || sid

  const tabs: Array<{ id: BotTab; label: string }> = [
    { id: 'basic', label: '基础' },
    { id: 'chat', label: '聊天' },
    { id: 'capabilities', label: '能力' },
    { id: 'learning', label: '学习' },
    { id: 'memory', label: '记忆' },
    { id: 'postprocess', label: '消息处理' },
    { id: 'system', label: '调试与系统' },
  ]

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">Bot 设置</h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            {offline ? '保存后将在下次联机时使用。会话列表、缓存清理和外部数据导入暂不可用。'
              : '配置机器人的人设、回复习惯与各项能力。保存后会刷新提示词版本。'}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <Button size="sm" variant="secondary" disabled={offline} title={offline ? onlineOnly : undefined} onClick={() => setMaibotImportOpen(true)}>
            <FileUp className="h-3.5 w-3.5" /> 导入 MaiBot 配置
          </Button>
          <Button size="sm" variant="secondary" disabled={offline} title={offline ? onlineOnly : undefined} onClick={() => setMaibotMigrateOpen(true)}>
            <HardDriveDownload className="h-3.5 w-3.5" /> 迁移 MaiBot 数据
          </Button>
          <div className="flex items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5">
            <SlidersHorizontal className="h-3.5 w-3.5 text-[var(--muted)]" />
            <Switch label="高级设置" checked={advancedVisible} onChange={setAdvancedVisible} />
          </div>
          <Button variant="primary" disabled={saving} onClick={handleSave}>
            <Save className="h-4 w-4" /> {saving ? '保存中...' : '保存设置'}
          </Button>
        </div>
      </div>

      <FolderTabs active={tab} onChange={setTab} tabs={tabs} />

      {tab === 'basic' && (
        <BasicTab
          draft={draft}
          updateDraft={updateDraft}
          aliasText={texts.aliasText}
          setAliasText={(v) => setTextField('aliasText', v)}
          onNavigateTab={setTab}
          onSwitchProfile={switchProfile}
          onOpenProfileModal={() => setProfileModalOpen(true)}
          onOpenAltStyleModal={() => setAltStyleModalOpen(true)}
        />
      )}

      {tab === 'chat' && (
        <ChatTab
          draft={draft}
          updateDraft={updateDraft}
          chatSubTab={chatSubTab}
          setChatSubTab={setChatSubTab}
          groupSessions={groupSessions}
          privateSessions={privateSessions}
          resolveSessionName={resolveSessionName}
          setChatCustomPrompt={setChatCustomPrompt}
          setPrivatePauseOverride={setPrivatePauseOverride}
          onOpenTalkRulesModal={() => setTalkRulesModalOpen(true)}
          newLwPrivateId={newLwPrivateId}
          setNewLwPrivateId={setNewLwPrivateId}
          newPromptSid={newPromptSid}
          setNewPromptSid={setNewPromptSid}
          newPromptText={newPromptText}
          setNewPromptText={setNewPromptText}
        />
      )}

      {tab === 'capabilities' && (
        <CapabilitiesTab
          draft={draft}
          updateDraft={updateDraft}
          sessions={sessions}
          texts={texts}
          setTextField={setTextField}
          cleaningCache={cleaningCache}
          onManualCacheCleanup={handleManualCacheCleanup}
        />
      )}

      {tab === 'learning' && (
        <LearningTab
          draft={draft}
          updateDraft={updateDraft}
          advancedVisible={advancedVisible}
          learningSubTab={learningSubTab}
          setLearningSubTab={setLearningSubTab}
          texts={texts}
          setTextField={setTextField}
          cleaningCache={cleaningCache}
          onManualCacheCleanup={handleManualCacheCleanup}
        />
      )}

      {tab === 'memory' && (
        <MemoryTab
          draft={draft}
          updateDraft={updateDraft}
          sessions={sessions}
          memorySubTab={memorySubTab}
          setMemorySubTab={setMemorySubTab}
          texts={texts}
          setTextField={setTextField}
        />
      )}

      {tab === 'postprocess' && (
        <PostprocessTab
          draft={draft}
          updateDraft={updateDraft}
          advancedVisible={advancedVisible}
          banWordsText={texts.banWordsText}
          setBanWordsText={(v) => setTextField('banWordsText', v)}
          banRegexText={texts.banRegexText}
          setBanRegexText={(v) => setTextField('banRegexText', v)}
          regexErrors={regexErrors}
        />
      )}

      {tab === 'system' && (
        <SystemTab
          draft={draft}
          updateDraft={updateDraft}
          suppressLibrariesText={texts.suppressLibrariesText}
          setSuppressLibrariesText={(v) => setTextField('suppressLibrariesText', v)}
        />
      )}

      <BotConfigModals
        draft={draft}
        updateDraft={updateDraft}
        groupSessions={groupSessions}
        profileModalOpen={profileModalOpen}
        onCloseProfileModal={() => setProfileModalOpen(false)}
        altStyleModalOpen={altStyleModalOpen}
        onCloseAltStyleModal={() => setAltStyleModalOpen(false)}
        talkRulesModalOpen={talkRulesModalOpen}
        onCloseTalkRulesModal={() => setTalkRulesModalOpen(false)}
        onSwitchProfile={switchProfile}
      />

      <StickySaveBar
        dirty={isDirty}
        saving={saving}
        onSave={handleSave}
        onReset={() => {
          if (config) {
            hydrateFromConfig(config)
            toast('已放弃未保存的Bot 设置修改', 'info')
          }
        }}
        label="Bot 设置有未保存的修改"
        saveLabel="保存设置 (Ctrl+S)"
      />

      <MaiBotImportModal open={maibotImportOpen} onClose={() => setMaibotImportOpen(false)} />
      <MaiBotDataMigrateModal open={maibotMigrateOpen} onClose={() => setMaibotMigrateOpen(false)} />
    </div>
  )
}
