import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Activity,
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Cpu,
  Headphones,
  Lock,
  Mic,
  Play,
  Plus,
  PowerOff,
  RefreshCw,
  RotateCcw,
  Send,
  Shield,
  Square,
  Terminal,
  Volume2,
  Zap,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtShortTime, formatSessionLabel } from '@/lib/api'
import { Badge, Button, Card, Field, Input, Select, Switch, Textarea } from '@/components/ui/Primitives'
import type { SessionSummary, TtsChatFilterMode, TtsConfig } from '@/types/api'

interface ModelModeOption {
  id: string
  label: string
}

interface LocalVoiceRefItem {
  id: string
  emotion: string
  bucket?: string
  macro_group?: string
  breath_level?: number
  contour?: string
  duration?: number
  priority?: number
  zh_note?: string
}

interface LocalVoiceBucketItem {
  bucket: string
  macro_group: string
  label: string
  breath_level: number
  refs: Array<{
    id: string
    duration: number
    contour: string
    priority: number
    breath_level: number
    zh_note?: string
  }>
}

interface LocalVoiceItem {
  id: string
  display_name: string
  version: string
  catalog_mode?: string
  aliases?: string[]
  default_ref: string
  buckets?: LocalVoiceBucketItem[]
  refs: LocalVoiceRefItem[]
}

interface SessionRoutingPolicyState {
  mode: 'auto' | 'lock_scene' | 'lock_bucket' | 'lock_ref'
  locked_scene: string
  locked_bucket: string
  locked_ref_id: string
  lock_expires_at: number | null
  max_heat: string
  allow_L4: boolean
}

interface SessionRoutingItem {
  session_id: string
  display_name?: string
  chat_type: 'group' | 'private'
  policy: SessionRoutingPolicyState
  runtime: {
    sticky_scene: string
    current_heat: string
    sticky_remaining_seconds: number
    tone_counts: Record<string, number>
  }
}

interface RoutingTraceItem {
  timestamp: number
  session_id: string
  display_name: string
  voice: string
  text: string
  raw_tone: string
  raw_intensity: string
  raw_scene: string
  raw_heat: string
  effective_scene: string
  scene_source: string
  heat_eff: string
  clamp_reason: string
  bucket: string
  ref_id: string
  breath_level: number
  rule_note: string
}

interface RoutingGroupedBuckets {
  group: string
  buckets: LocalVoiceBucketItem[]
}

interface TtsRoutingSnapshot {
  ok: boolean
  voice?: string
  catalog_mode?: string
  sessions: Record<string, SessionRoutingItem>
  global_tone_counts: Record<string, number>
  recent_traces: RoutingTraceItem[]
  grouped_buckets: RoutingGroupedBuckets[]
}

interface LocalServerHealth {
  online: boolean
  error?: string
  gpu?: string
  device?: string
  default_voice?: string
  loaded_voice?: string | null
  loading_voice?: string | null
  idle_unload_seconds?: number
  vram_allocated_mb?: number
  vram_reserved_mb?: number
  voices: LocalVoiceItem[]
}

interface LocalServerProcessStatus {
  managed: boolean
  pid: number | null
  state: 'stopped' | 'starting' | 'running' | 'external' | 'error'
  started_at?: number | null
  last_error?: string
  recent_logs: string[]
}

interface TtsStatsBucket {
  date?: string
  count: number
  duration_seconds: number
}

interface TtsEventRecord {
  timestamp: number
  session_id: string
  display_name: string
  source: string
  model: string
  voice: string
  ref_id?: string
  text: string
  style: string
  duration_seconds: number
  sample_rate?: number
  latency_ms: number
  message_id: string
}

interface TtsStatusResponse {
  ok: boolean
  enabled: boolean
  base_url: string
  model: string
  voice: string
  allow_agent_voice_switch: boolean
  max_text_chars: number
  cooldown_seconds: number
  max_per_session_per_hour: number
  max_per_day_global: number
  today: TtsStatsBucket
  total: TtsStatsBucket
  recent_events: TtsEventRecord[]
  model_modes: ModelModeOption[]
  server: LocalServerHealth
  process?: LocalServerProcessStatus
}

interface PreviewAudioState {
  id: number
  previewId: string
  fingerprint: string
  dataUrl: string
  voice: string
  model: string
  refId: string
  bucket?: string
  breathLevel: number
  sampleRate: number
  durationSeconds: number
  latencyMs: number
}

interface Props {
  tts: TtsConfig
  sessions: SessionSummary[]
  patchTts: (patch: Partial<TtsConfig>) => void
  onQuickSaveTts?: (patch: Partial<TtsConfig>, successMsg: string) => Promise<void>
}

export const DEFAULT_TTS: TtsConfig = {
  enabled: false,
  base_url: 'http://127.0.0.1:9880/v1',
  model: 'gpt-sovits-local',
  voice: '',
  default_style: '',
  timeout_seconds: 60,
  max_text_chars: 120,
  chat_filter_mode: 'all',
  allow_group: true,
  allow_private: true,
  allowed_chats: [],
  blocked_chats: [],
  cooldown_seconds: 60,
  max_per_session_per_hour: 6,
  max_per_day_global: 60,
  allow_agent_voice_switch: false,
  server_python_path: '',
  server_script_path: '',
  server_gsv_root: '',
  server_voices_config: '',
  server_idle_unload_seconds: 600,
  auto_start_server: false,
}

const DEFAULT_MODEL_MODES: ModelModeOption[] = [
  { id: 'gpt-sovits-local', label: '标准质量（默认步数 · 推荐）' },
  { id: 'gpt-sovits-fast', label: '提速模式（16 步 + DiT 缓存）' },
]

const SCENE_LABEL_MAP: Record<string, string> = {
  daily: '日常对话',
  bedtime: '睡前轻语',
  intimate: '亲密氛围',
}

const HEAT_LABEL_MAP: Record<string, string> = {
  L0: 'L0 零喘',
  L1: 'L1 微气感',
  L2: 'L2 轻喘',
  L3: 'L3 中重喘',
  L4: 'L4 高潮急喘',
}

export function VoiceTtsPanel({ tts: rawTts, sessions, patchTts, onQuickSaveTts }: Props) {
  const { config, saveConfigPatch, toast } = useApp()

  const tts: TtsConfig = useMemo(
    () => ({
      ...DEFAULT_TTS,
      ...rawTts,
      allowed_chats: rawTts.allowed_chats || [],
      blocked_chats: rawTts.blocked_chats || [],
    }),
    [rawTts],
  )

  const savedTts: TtsConfig = useMemo(
    () => ({
      ...DEFAULT_TTS,
      ...(config?.voice?.tts || {}),
      allowed_chats: config?.voice?.tts?.allowed_chats || [],
      blocked_chats: config?.voice?.tts?.blocked_chats || [],
    }),
    [config?.voice?.tts],
  )

  const [status, setStatus] = useState<TtsStatusResponse | null>(null)
  const [loadingStatus, setLoadingStatus] = useState(false)
  const [switchingVoiceId, setSwitchingVoiceId] = useState('')
  const [switchingModelId, setSwitchingModelId] = useState('')
  const [unloadingVram, setUnloadingVram] = useState(false)
  const [serverAction, setServerAction] = useState<'' | 'starting' | 'stopping'>('')
  const [showProcessPaths, setShowProcessPaths] = useState(false)
  const [showServerLogs, setShowServerLogs] = useState(false)
  const [manualChatInput, setManualChatInput] = useState('')

  // --- Preview & QQ Test Send (empty string = follow current saved default) ---
  const [previewVoiceOverride, setPreviewVoiceOverride] = useState('')
  const [previewModelOverride, setPreviewModelOverride] = useState('')
  const [testText, setTestText] = useState('你好，这是一段试听。现在的音量和语速合适吗？')
  const [testStyle, setTestStyle] = useState('')
  const [selectedBucket, setSelectedBucket] = useState('')
  const [selectedRefId, setSelectedRefId] = useState('')
  const [activeAuditionGroup, setActiveAuditionGroup] = useState('睡前轻语')
  const [rawRefAudioUrl, setRawRefAudioUrl] = useState('')
  const [testSid, setTestSid] = useState('')
  const [previewBusy, setPreviewBusy] = useState(false)
  const [sendBusy, setSendBusy] = useState(false)
  const [previewAudio, setPreviewAudio] = useState<PreviewAudioState | null>(null)
  const [historyTab, setHistoryTab] = useState<'events' | 'traces'>('events')
  const previewSeqRef = useRef(0)
  const waitingForBootRef = useRef(false)

  // --- Per-session routing lock & heat policy ---
  const [routingSnap, setRoutingSnap] = useState<TtsRoutingSnapshot | null>(null)
  const [policySid, setPolicySid] = useState('')
  const [policyMode, setPolicyMode] = useState<'auto' | 'lock_scene' | 'lock_bucket' | 'lock_ref'>('auto')
  const [policyLockedScene, setPolicyLockedScene] = useState('bedtime')
  const [policyLockedBucket, setPolicyLockedBucket] = useState('')
  const [policyLockedRef, setPolicyLockedRef] = useState('')
  const [policyExpirePreset, setPolicyExpirePreset] = useState('tonight')
  const [policyMaxHeat, setPolicyMaxHeat] = useState('L1')
  const [policyAllowL4, setPolicyAllowL4] = useState(false)
  const [policyDirty, setPolicyDirty] = useState(false)
  const previewVoiceOverrideRef = useRef(previewVoiceOverride)
  previewVoiceOverrideRef.current = previewVoiceOverride
  const [savingPolicy, setSavingPolicy] = useState(false)

  const loadRouting = useCallback(async (voiceOverride = '') => {
    try {
      const q = voiceOverride ? `?voice=${encodeURIComponent(voiceOverride)}` : ''
      const res = await apiRequest<TtsRoutingSnapshot>(`/api/modules/tts/routing${q}`)
      setRoutingSnap(res)
    } catch {
      // Non-fatal: routing snapshot refreshes alongside status
    }
  }, [])

  const loadStatus = useCallback(
    async (showError = false) => {
      setLoadingStatus(true)
      try {
        const res = await apiRequest<TtsStatusResponse>('/api/modules/tts/status')
        setStatus(res)
        void loadRouting(previewVoiceOverrideRef.current || res.voice || '')
        if (waitingForBootRef.current && res.server?.online) {
          waitingForBootRef.current = false
          toast('本地 GPT-SoVITS 服务已启动就绪', 'ok')
        } else if (waitingForBootRef.current && res.process?.state === 'error') {
          waitingForBootRef.current = false
          setShowServerLogs(true)
          toast(`本地服务启动异常：${res.process.last_error || '请展开日志查看'}`, 'error')
        }
      } catch (err) {
        if (showError) {
          toast(`刷新本地语音状态失败：${err instanceof Error ? err.message : String(err)}`, 'error')
        }
      } finally {
        setLoadingStatus(false)
      }
    },
    [toast, loadRouting],
  )

  useEffect(() => {
    void loadStatus(false)
  }, [loadStatus])

  const procState = status?.process?.state || (status?.server?.online ? 'external' : 'stopped')

  // Poll every 2s only while a managed server subprocess is booting
  useEffect(() => {
    if (procState !== 'starting') return
    const timer = window.setInterval(() => {
      void loadStatus(false)
    }, 2000)
    return () => window.clearInterval(timer)
  }, [procState, loadStatus])

  const realSessions = useMemo(
    () => sessions.filter((s) => !s.session_id.startsWith('internal:')),
    [sessions],
  )

  const findMatchingSession = useCallback(
    (rule: string): SessionSummary | undefined => {
      const cleaned = rule.trim()
      if (!cleaned) return undefined
      return sessions.find(
        (s) =>
          s.session_id === cleaned ||
          s.target_id === cleaned ||
          `${s.chat_type}:${s.target_id}` === cleaned,
      )
    },
    [sessions],
  )

  const resolveChatName = useCallback(
    (sidOrRule: string) => {
      const found = findMatchingSession(sidOrRule)
      return found ? formatSessionLabel(found, sessions) : sidOrRule
    },
    [findMatchingSession, sessions],
  )

  // Some servers return a list of usable IDs without reference clips.
  const localVoices = useMemo(() => (status?.server?.voices || [])
    .filter((v) => v && typeof v.id === 'string' && v.id.trim())
    .map((v) => ({
      ...v,
      display_name: v.display_name || v.id,
      refs: Array.isArray(v.refs) ? v.refs : [],
      buckets: v.buckets?.map((b) => ({ ...b, refs: Array.isArray(b.refs) ? b.refs : [] })),
    })), [status?.server?.voices])
  const modelModes = status?.model_modes?.length ? status.model_modes : DEFAULT_MODEL_MODES

  // Authoritative saved values for live server actions and "当前默认" display
  const activeSavedVoice = savedTts.voice || status?.voice || status?.server?.default_voice || ''
  const activeSavedModel = savedTts.model || status?.model || 'gpt-sovits-local'
  const activeSavedBaseUrl = (savedTts.base_url || status?.base_url || '').trim()

  const serverConfigUnsaved =
    tts.base_url.trim() !== activeSavedBaseUrl ||
    (tts.server_python_path || '').trim() !== (savedTts.server_python_path || '').trim() ||
    (tts.server_script_path || '').trim() !== (savedTts.server_script_path || '').trim() ||
    (tts.server_gsv_root || '').trim() !== (savedTts.server_gsv_root || '').trim() ||
    (tts.server_voices_config || '').trim() !== (savedTts.server_voices_config || '').trim() ||
    (tts.server_idle_unload_seconds ?? 600) !== (savedTts.server_idle_unload_seconds ?? 600)

  const effectivePreviewVoice = previewVoiceOverride || activeSavedVoice
  const effectivePreviewModel = previewModelOverride || activeSavedModel

  useEffect(() => {
    setSelectedBucket('')
    setSelectedRefId('')
    setRawRefAudioUrl('')
    if (effectivePreviewVoice) {
      void loadRouting(effectivePreviewVoice)
    }
  }, [effectivePreviewVoice, loadRouting])

  const activePreviewVoiceObj = useMemo(
    () => localVoices.find((v) => v.id === effectivePreviewVoice) || null,
    [localVoices, effectivePreviewVoice],
  )

  const groupedBuckets: RoutingGroupedBuckets[] = useMemo(() => {
    if (activePreviewVoiceObj?.buckets && activePreviewVoiceObj.buckets.length > 0) {
      const order = ['日常对话', '轻快玩闹', '锋芒冲突', '睡前轻语', '脆弱哭腔', '亲密梯度']
      const map = new Map<string, LocalVoiceBucketItem[]>()
      for (const b of activePreviewVoiceObj.buckets) {
        const g = b.macro_group || '默认'
        const arr = map.get(g) || []
        arr.push(b)
        map.set(g, arr)
      }
      const keys = [...order.filter((g) => map.has(g)), ...[...map.keys()].filter((g) => !order.includes(g))]
      return keys.map((g) => ({ group: g, buckets: map.get(g) || [] }))
    }
    return routingSnap?.grouped_buckets || []
  }, [activePreviewVoiceObj, routingSnap])

  const isV3BucketCatalog =
    activePreviewVoiceObj?.catalog_mode === 'v3_buckets' ||
    (groupedBuckets.length > 1 && groupedBuckets.some((g) => g.buckets.length > 1))

  const allBucketsFlat = useMemo(
    () => groupedBuckets.flatMap((g) => g.buckets),
    [groupedBuckets],
  )

  const selectedBucketObj = useMemo(
    () => allBucketsFlat.find((b) => b.bucket === selectedBucket) || null,
    [allBucketsFlat, selectedBucket],
  )

  useEffect(() => {
    if (groupedBuckets.length > 0 && !groupedBuckets.some((g) => g.group === activeAuditionGroup)) {
      setActiveAuditionGroup(groupedBuckets[0].group)
    }
  }, [groupedBuckets, activeAuditionGroup])

  const selectedPolicySessionObj = useMemo(
    () => realSessions.find((s) => s.session_id === policySid) || null,
    [realSessions, policySid],
  )
  const selectedPolicyIsGroup = selectedPolicySessionObj?.chat_type === 'group'
  const selectedPolicySnap = policySid ? routingSnap?.sessions?.[policySid] || null : null

  useEffect(() => {
    if (!policySid && realSessions.length > 0) {
      const firstPriv = realSessions.find((s) => s.chat_type === 'private') || realSessions[0]
      setPolicySid(firstPriv.session_id)
    }
  }, [policySid, realSessions])

  useEffect(() => {
    if (!policySid || policyDirty) return
    const existing = routingSnap?.sessions?.[policySid]
    if (existing) {
      setPolicyMode(existing.policy.mode || 'auto')
      setPolicyLockedScene(existing.policy.locked_scene || 'bedtime')
      setPolicyLockedBucket(existing.policy.locked_bucket || allBucketsFlat[0]?.bucket || '')
      setPolicyLockedRef(existing.policy.locked_ref_id || '')
      setPolicyMaxHeat(existing.policy.max_heat || (selectedPolicyIsGroup ? 'L0' : 'L1'))
      setPolicyAllowL4(Boolean(existing.policy.allow_L4))
      setPolicyExpirePreset(existing.policy.lock_expires_at ? 'tonight' : 'none')
    } else {
      setPolicyMode('auto')
      setPolicyLockedScene('bedtime')
      setPolicyLockedBucket(allBucketsFlat[0]?.bucket || '')
      setPolicyLockedRef('')
      setPolicyMaxHeat(selectedPolicyIsGroup ? 'L0' : 'L1')
      setPolicyAllowL4(false)
      setPolicyExpirePreset('tonight')
    }
  }, [policySid, policyDirty, routingSnap, selectedPolicyIsGroup, allBucketsFlat])

  const handleSaveSessionPolicy = async () => {
    if (!policySid) {
      toast('请先选择目标会话', 'error')
      return
    }
    setSavingPolicy(true)
    try {
      await apiRequest(`/api/modules/tts/routing/sessions/${encodeURIComponent(policySid)}`, {
        method: 'PUT',
        body: JSON.stringify({
          mode: policyMode,
          locked_scene: policyMode === 'lock_scene' ? policyLockedScene : '',
          locked_bucket: policyMode === 'lock_bucket' ? policyLockedBucket : '',
          locked_ref_id: policyMode === 'lock_ref' ? policyLockedRef : '',
          expire_preset: policyMode === 'auto' ? 'none' : policyExpirePreset,
          max_heat: selectedPolicyIsGroup ? 'L0' : policyMaxHeat,
          allow_L4: !selectedPolicyIsGroup && policyMaxHeat === 'L4' ? policyAllowL4 : false,
        }),
      })
      toast(`已更新「${resolveChatName(policySid)}」的语音氛围与亲密策略`, 'ok')
      setPolicyDirty(false)
      await loadRouting(effectivePreviewVoice)
    } catch (err) {
      toast(`保存会话策略失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setSavingPolicy(false)
    }
  }

  const handleResetSessionPolicy = async () => {
    if (!policySid) return
    setSavingPolicy(true)
    try {
      await apiRequest(`/api/modules/tts/routing/sessions/${encodeURIComponent(policySid)}`, {
        method: 'DELETE',
      })
      toast(`已重置「${resolveChatName(policySid)}」为自动路由`, 'ok')
      setPolicyDirty(false)
      await loadRouting(effectivePreviewVoice)
    } catch (err) {
      toast(`重置会话策略失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setSavingPolicy(false)
    }
  }

  const activeFilterList = tts.chat_filter_mode === 'whitelist' ? tts.allowed_chats : tts.blocked_chats
  const activeFilterField: 'allowed_chats' | 'blocked_chats' =
    tts.chat_filter_mode === 'whitelist' ? 'allowed_chats' : 'blocked_chats'

  const isSessionInFilter = useCallback(
    (s: SessionSummary) =>
      activeFilterList.some(
        (rule) =>
          rule === s.session_id || rule === s.target_id || rule === `${s.chat_type}:${s.target_id}`,
      ),
    [activeFilterList],
  )

  const toggleChatInFilter = (s: SessionSummary) => {
    const selected = isSessionInFilter(s)
    const next = selected
      ? activeFilterList.filter(
          (rule) =>
            rule !== s.session_id && rule !== s.target_id && rule !== `${s.chat_type}:${s.target_id}`,
        )
      : [...activeFilterList, s.session_id]
    patchTts({ [activeFilterField]: next })
  }

  const removeRawFilterRule = (rule: string) => {
    patchTts({ [activeFilterField]: activeFilterList.filter((x) => x !== rule) })
  }

  const addManualChatFilter = () => {
    const cleaned = manualChatInput.trim()
    if (!cleaned) return
    const matched = findMatchingSession(cleaned)
    const canonical = matched ? matched.session_id : cleaned
    if (!activeFilterList.includes(canonical)) {
      patchTts({ [activeFilterField]: [...activeFilterList, canonical] })
    }
    setManualChatInput('')
  }

  const commitQuickTts = useCallback(
    async (patch: Partial<TtsConfig>, successMsg: string) => {
      if (onQuickSaveTts) {
        await onQuickSaveTts(patch, successMsg)
      } else {
        await saveConfigPatch({ voice: { tts: patch } }, successMsg)
      }
    },
    [onQuickSaveTts, saveConfigPatch],
  )

  const handleApplyVoiceNow = async (voiceItem: LocalVoiceItem) => {
    if (switchingVoiceId || switchingModelId) return
    setSwitchingVoiceId(voiceItem.id)
    try {
      await commitQuickTts({ voice: voiceItem.id }, `已切换默认音色为「${voiceItem.display_name}」`)
      setPreviewVoiceOverride('')
      await loadStatus(false)
    } catch (err) {
      toast(`切换音色失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setSwitchingVoiceId('')
    }
  }

  const handleApplyModelModeNow = async (modeId: string) => {
    if (switchingModelId || switchingVoiceId) return
    setSwitchingModelId(modeId)
    try {
      const label = modelModes.find((m) => m.id === modeId)?.label || modeId
      await commitQuickTts({ model: modeId }, `已切换推理档位：${label}`)
      setPreviewModelOverride('')
      await loadStatus(false)
    } catch (err) {
      toast(`切换推理档位失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setSwitchingModelId('')
    }
  }

  const handleStartServer = async () => {
    if (serverAction) return
    setServerAction('starting')
    try {
      const res = await apiRequest<{
        ok: boolean
        already_running?: boolean
        process: LocalServerProcessStatus
        server: LocalServerHealth
      }>('/api/modules/tts/server/start', { method: 'POST' })
      setStatus((prev) =>
        prev
          ? { ...prev, server: res.server, process: res.process }
          : prev,
      )
      if (res.server?.online) {
        waitingForBootRef.current = false
        toast(res.already_running ? '本地 GPT-SoVITS 服务已在运行中' : '本地 GPT-SoVITS 服务已启动就绪', 'ok')
      } else {
        waitingForBootRef.current = true
        toast('正在后台启动本地 GPT-SoVITS 并载入音色（约 15–30 秒），状态将自动刷新', 'info')
      }
      await loadStatus(false)
    } catch (err) {
      waitingForBootRef.current = false
      setShowServerLogs(true)
      toast(`启动本地服务失败：${err instanceof Error ? err.message : String(err)}`, 'error')
      await loadStatus(false)
    } finally {
      setServerAction('')
    }
  }

  const handleStopServer = async () => {
    if (serverAction) return
    setServerAction('stopping')
    waitingForBootRef.current = false
    try {
      const res = await apiRequest<{
        ok: boolean
        stopped?: boolean
        process: LocalServerProcessStatus
        server: LocalServerHealth
      }>('/api/modules/tts/server/stop', { method: 'POST' })
      setStatus((prev) =>
        prev
          ? { ...prev, server: res.server, process: res.process }
          : prev,
      )
      toast('已关闭本地 GPT-SoVITS 服务并释放显存', 'ok')
      await loadStatus(false)
    } catch (err) {
      toast(`关闭本地服务失败：${err instanceof Error ? err.message : String(err)}`, 'error')
      await loadStatus(false)
    } finally {
      setServerAction('')
    }
  }

  const handleUnloadVram = async () => {
    setUnloadingVram(true)
    try {
      const res = await apiRequest<{
        ok: boolean
        server: LocalServerHealth
        process?: LocalServerProcessStatus
      }>('/api/modules/tts/unload', {
        method: 'POST',
      })
      setStatus((prev) =>
        prev
          ? { ...prev, server: res.server, process: res.process ?? prev.process }
          : prev,
      )
      toast('已释放本地 GPU 显存，下次发语音时将自动重载', 'ok')
    } catch (err) {
      toast(`释放显存失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setUnloadingVram(false)
    }
  }

  const effectivePreviewStyle = selectedRefId || selectedBucket ? '' : testStyle.trim() || savedTts.default_style.trim()
  const effectivePreviewBucket = selectedRefId ? '' : selectedBucket
  const currentPreviewFingerprint = useMemo(
    () =>
      JSON.stringify([
        testText.trim(),
        effectivePreviewVoice,
        effectivePreviewModel,
        effectivePreviewStyle,
        effectivePreviewBucket,
        selectedRefId,
      ]),
    [testText, effectivePreviewVoice, effectivePreviewModel, effectivePreviewStyle, effectivePreviewBucket, selectedRefId],
  )
  const canReusePreview = Boolean(previewAudio?.previewId && previewAudio.fingerprint === currentPreviewFingerprint)

  const handlePreview = async () => {
    if (!testText.trim()) {
      toast('请输入试听台词', 'error')
      return
    }
    setPreviewBusy(true)
    const reqFingerprint = currentPreviewFingerprint
    try {
      const res = await apiRequest<{
        ok: boolean
        preview_id?: string
        audio_base64: string
        mime_type: string
        model: string
        voice: string
        ref_id?: string
        bucket?: string
        breath_level?: number
        duration_seconds: number
        sample_rate?: number
        latency_ms: number
      }>('/api/modules/tts/preview', {
        method: 'POST',
        body: JSON.stringify({
          text: testText.trim(),
          style: effectivePreviewStyle,
          voice: effectivePreviewVoice,
          model: effectivePreviewModel,
          ref_id: selectedRefId,
          bucket: effectivePreviewBucket,
          allow_intimate_preview: true,
        }),
      })
      previewSeqRef.current += 1
      setPreviewAudio({
        id: previewSeqRef.current,
        previewId: res.preview_id || '',
        fingerprint: reqFingerprint,
        dataUrl: `data:${res.mime_type || 'audio/wav'};base64,${res.audio_base64}`,
        voice: res.voice,
        model: res.model,
        refId: res.ref_id || '',
        bucket: res.bucket || '',
        breathLevel: res.breath_level ?? 0,
        sampleRate: res.sample_rate || 0,
        durationSeconds: res.duration_seconds,
        latencyMs: res.latency_ms,
      })
      toast(`试听合成完成（${res.duration_seconds.toFixed(1)}s，${res.latency_ms}ms）`, 'ok')
      void loadStatus(false)
    } catch (err) {
      toast(`合成失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setPreviewBusy(false)
    }
  }

  const handleTestSend = async () => {
    if (!testSid) {
      toast('请先选择目标聊天会话', 'error')
      return
    }
    if (!testText.trim()) {
      toast('请输入待发送的台词', 'error')
      return
    }
    setSendBusy(true)
    const reuseId = canReusePreview && previewAudio ? previewAudio.previewId : ''
    try {
      const res = await apiRequest<{
        ok: boolean
        reused_preview?: boolean
        display_name: string
        voice: string
        duration_seconds: number
        latency_ms: number
      }>('/api/modules/tts/test-send', {
        method: 'POST',
        body: JSON.stringify({
          session_id: testSid,
          text: testText.trim(),
          style: effectivePreviewStyle,
          voice: effectivePreviewVoice,
          model: effectivePreviewModel,
          ref_id: selectedRefId,
          bucket: effectivePreviewBucket,
          preview_id: reuseId,
        }),
      })
      toast(
        res.reused_preview
          ? `已直接复用试听音频向「${res.display_name}」发送（${res.duration_seconds.toFixed(1)}s）`
          : `已用 ${res.voice} 向「${res.display_name}」发送测试语音（${res.duration_seconds.toFixed(1)}s）`,
        'ok',
      )
      await loadStatus(false)
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      if (reuseId && (msg.includes('过期') || msg.includes('已变更'))) {
        setPreviewAudio((prev) => (prev ? { ...prev, previewId: '' } : prev))
      }
      toast(`发送失败：${msg}`, 'error')
    } finally {
      setSendBusy(false)
    }
  }

  const serverOnline = Boolean(status?.server?.online)
  const proc = status?.process
  const vramMb = status?.server?.vram_allocated_mb ?? 0
  const loadingVoice = status?.server?.loading_voice || null
  const loadedVoice = status?.server?.loaded_voice || null
  const anyQuickSwitchBusy = Boolean(switchingVoiceId || switchingModelId)
  const recentLogs = proc?.recent_logs || []

  const processBadge = useMemo((): { tone: 'ok' | 'warn' | 'danger' | 'default'; label: string } => {
    if (serverOnline) {
      if (proc?.managed && proc.pid) {
        return { tone: 'ok', label: `运行中 · PID ${proc.pid}` }
      }
      return { tone: 'ok', label: '在线 · 外部进程' }
    }
    if (procState === 'starting') {
      return { tone: 'warn', label: proc?.pid ? `启动中 · PID ${proc.pid}` : '启动中...' }
    }
    if (procState === 'error') {
      return { tone: 'danger', label: '启动异常' }
    }
    return { tone: 'default', label: '已停止' }
  }, [serverOnline, proc?.managed, proc?.pid, procState])

  const unmatchedFilterRules = useMemo(
    () =>
      activeFilterList.filter(
        (rule) =>
          !realSessions.some(
            (s) => s.session_id === rule || s.target_id === rule || `${s.chat_type}:${s.target_id}` === rule,
          ),
      ),
    [activeFilterList, realSessions],
  )

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
      {/* ================= 左侧：GPT-SoVITS 连接配置 + 权限与频率护栏 ================= */}
      <div className="flex flex-col gap-4 lg:col-span-5">
        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Volume2 className="h-4 w-4 text-[var(--accent)]" /> 本地 GPT-SoVITS 语音服务
            </div>
            <Badge tone={tts.enabled ? 'ok' : 'default'}>{tts.enabled ? '已启用' : '未启用'}</Badge>
          </div>

          <Switch
            label="启用出站 QQ 语音合成 (send_voice)"
            description="开启后向主脑暴露 send_voice 工具，经本地 GPT-SoVITS 合成并通过 OneBot 发出"
            checked={tts.enabled}
            onChange={(v) => patchTts({ enabled: v })}
          />

          <Switch
            label="随 Silica 联机启动本地语音服务"
            description="仅在联机且启用语音合成时，自动启动本地 GPT-SoVITS"
            checked={Boolean(tts.auto_start_server)}
            onChange={(v) => patchTts({ auto_start_server: v })}
          />

          <Field
            label="本地服务地址 (base_url)"
            hint="默认 http://127.0.0.1:9880/v1（仅环回地址支持 WebUI 启停进程）"
          >
            <Input
              value={tts.base_url}
              onChange={(e) => patchTts({ base_url: e.target.value })}
              placeholder="http://127.0.0.1:9880/v1"
            />
          </Field>

          {serverConfigUnsaved && (
            <div className="flex items-start gap-2 rounded-xl border border-[var(--warn)]/40 bg-[var(--warn-soft)] px-3 py-2 text-[11px] text-[var(--text)]">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0 text-[var(--warn)]" />
              <span>
                服务地址或进程启动参数尚未保存。右侧启停、刷新与试听当前仍使用已保存配置（
                <code className="font-mono">{activeSavedBaseUrl || '(空)'}</code>），请点击右上角「保存设置」后生效。
              </span>
            </div>
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="默认音色草稿 (voice)" hint="右侧卡片可一键保存切换">
              {localVoices.length > 0 ? (
                <Select value={tts.voice} onChange={(e) => patchTts({ voice: e.target.value })}>
                  <option value="">跟随服务端默认音色</option>
                  {localVoices.map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.display_name}
                    </option>
                  ))}
                  {!localVoices.some((v) => v.id === tts.voice) && tts.voice && (
                    <option value={tts.voice}>{tts.voice}</option>
                  )}
                </Select>
              ) : (
                <Input
                  value={tts.voice}
                  onChange={(e) => patchTts({ voice: e.target.value })}
                  placeholder="留空跟随服务端默认音色"
                />
              )}
            </Field>

            <Field label="推理档位草稿 (model)">
              <Select value={tts.model} onChange={(e) => patchTts({ model: e.target.value })}>
                {modelModes.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.label}
                  </option>
                ))}
                {!modelModes.some((m) => m.id === tts.model) && tts.model && (
                  <option value={tts.model}>{tts.model}</option>
                )}
              </Select>
            </Field>
          </div>

          <Field
            label="默认兜底风格标签 (default_style，可选)"
            hint="仅用于未走结构化参考路由（legacy/试听）时的默认风格说明；留空走各角色日常参考音"
          >
            <Input
              value={tts.default_style}
              onChange={(e) => patchTts({ default_style: e.target.value })}
              placeholder="留空走日常参考音，例如：轻快调侃吐槽 / 贴耳轻语"
            />
          </Field>

          <div className="grid grid-cols-2 gap-3">
            <Field label="单条台词字数上限">
              <Input
                type="number"
                min={10}
                max={500}
                value={tts.max_text_chars}
                onChange={(e) => patchTts({ max_text_chars: Math.max(10, Number(e.target.value) || 120) })}
              />
            </Field>
            <Field label="合成超时 (秒)" hint="建议 ≥60s 兼容冷启动重载">
              <Input
                type="number"
                min={5}
                max={180}
                value={tts.timeout_seconds}
                onChange={(e) => patchTts({ timeout_seconds: Math.max(5, Number(e.target.value) || 60) })}
              />
            </Field>
          </div>

          {/* Collapsible local process launch paths */}
          <div className="border-t border-[var(--border)] pt-2.5">
            <button
              type="button"
              onClick={() => setShowProcessPaths((v) => !v)}
              className="flex w-full items-center justify-between text-left text-xs font-medium text-[var(--text-secondary)] hover:text-[var(--text)] cursor-pointer"
            >
              <span className="flex items-center gap-1.5">
                {showProcessPaths ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
                本地进程路径与显存休眠设置
              </span>
              <span className="text-[11px] text-[var(--muted)]">
                空闲休眠 {tts.server_idle_unload_seconds ?? 600}s
              </span>
            </button>
            {showProcessPaths && (
              <div className="mt-3 flex flex-col gap-2.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
                <Field label="Python 解释器 (server_python_path)">
                  <Input
                    className="font-mono text-xs"
                    value={tts.server_python_path ?? ''}
                    onChange={(e) => patchTts({ server_python_path: e.target.value })}
                    placeholder="本机语音服务所用的 Python 解释器路径"
                  />
                </Field>
                <Field label="服务入口脚本 (server_script_path)">
                  <Input
                    className="font-mono text-xs"
                    value={tts.server_script_path ?? ''}
                    onChange={(e) => patchTts({ server_script_path: e.target.value })}
                    placeholder="本机服务入口 server.py 的完整路径"
                  />
                </Field>
                <Field label="GPT-SoVITS 根目录 (server_gsv_root)">
                  <Input
                    className="font-mono text-xs"
                    value={tts.server_gsv_root ?? ''}
                    onChange={(e) => patchTts({ server_gsv_root: e.target.value })}
                    placeholder="本机 GPT-SoVITS 所在目录"
                  />
                </Field>
                <Field label="音色表路径 (server_voices_config)">
                  <Input
                    className="font-mono text-xs"
                    value={tts.server_voices_config ?? ''}
                    onChange={(e) => patchTts({ server_voices_config: e.target.value })}
                    placeholder="本机音色表 voices.json 的完整路径"
                  />
                </Field>
                <Field label="空闲自动释放显存 (秒)" hint="0 = 常驻不自动卸载；默认 600 秒（10 分钟）">
                  <Input
                    type="number"
                    min={0}
                    max={86400}
                    value={tts.server_idle_unload_seconds ?? 600}
                    onChange={(e) =>
                      patchTts({
                        server_idle_unload_seconds: Math.max(0, Math.min(86400, Number(e.target.value) || 0)),
                      })
                    }
                  />
                </Field>
              </div>
            )}
          </div>
        </Card>

        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center gap-2 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            <Shield className="h-4 w-4 text-[var(--accent)]" /> 聊天权限与频率防刷屏
          </div>

          <Switch
            label="允许主脑临时切换音色 (allow_agent_voice_switch)"
            description="默认关闭：完全由本页 WebUI 控制音色，主脑仅通过 tone/intensity/scene/heat 调节情绪语气"
            checked={Boolean(tts.allow_agent_voice_switch)}
            onChange={(v) => patchTts({ allow_agent_voice_switch: v })}
          />

          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <Switch
              label="允许群聊发语音"
              checked={tts.allow_group}
              onChange={(v) => patchTts({ allow_group: v })}
            />
            <Switch
              label="允许私聊发语音"
              checked={tts.allow_private}
              onChange={(v) => patchTts({ allow_private: v })}
            />
          </div>

          <Field label="聊天黑白名单策略">
            <Select
              value={tts.chat_filter_mode}
              onChange={(e) => patchTts({ chat_filter_mode: e.target.value as TtsChatFilterMode })}
            >
              <option value="all">全部聊天允许（受上方群/私聊开关约束）</option>
              <option value="whitelist">仅白名单聊天允许发语音</option>
              <option value="blacklist">黑名单聊天禁止发语音</option>
            </Select>
          </Field>

          {tts.chat_filter_mode !== 'all' && (
            <div className="flex flex-col gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
              <div className="text-xs font-medium">
                {tts.chat_filter_mode === 'whitelist' ? '白名单聊天' : '黑名单聊天'}（点击切换）
              </div>
              {realSessions.length > 0 && (
                <div className="flex flex-wrap gap-1.5">
                  {realSessions.map((s) => {
                    const selected = isSessionInFilter(s)
                    return (
                      <button
                        key={s.session_id}
                        type="button"
                        onClick={() => toggleChatInFilter(s)}
                        className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] transition cursor-pointer ${
                          selected
                            ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)] font-medium'
                            : 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)] hover:border-[var(--accent)]'
                        }`}
                      >
                        {selected && <Check className="h-3 w-3" />}
                        {formatSessionLabel(s, sessions)}
                      </button>
                    )
                  })}
                </div>
              )}
              {unmatchedFilterRules.length > 0 && (
                <div className="flex flex-wrap gap-1.5 pt-1">
                  {unmatchedFilterRules.map((id) => (
                    <button
                      key={id}
                      type="button"
                      onClick={() => removeRawFilterRule(id)}
                      className="inline-flex items-center gap-1 rounded-full border border-[var(--accent)] bg-[var(--accent-soft)] px-2.5 py-0.5 text-[11px] text-[var(--accent)] cursor-pointer"
                      title="点击移除"
                    >
                      {resolveChatName(id)} ×
                    </button>
                  ))}
                </div>
              )}
              <div className="flex items-center gap-2 pt-1">
                <Input
                  value={manualChatInput}
                  onChange={(e) => setManualChatInput(e.target.value)}
                  placeholder="手动添加群号或 QQ 号（回车加入）"
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') {
                      e.preventDefault()
                      addManualChatFilter()
                    }
                  }}
                />
                <Button size="sm" variant="secondary" onClick={addManualChatFilter}>
                  <Plus className="h-3.5 w-3.5" /> 添加
                </Button>
              </div>
            </div>
          )}

          <div className="grid grid-cols-3 gap-2.5">
            <Field label="冷却 (秒)" hint="0=关闭">
              <Input
                type="number"
                min={0}
                max={86400}
                value={tts.cooldown_seconds}
                onChange={(e) => patchTts({ cooldown_seconds: Math.max(0, Number(e.target.value) || 0) })}
              />
            </Field>
            <Field label="单会话/时" hint="0=不限">
              <Input
                type="number"
                min={0}
                max={200}
                value={tts.max_per_session_per_hour}
                onChange={(e) => patchTts({ max_per_session_per_hour: Math.max(0, Number(e.target.value) || 0) })}
              />
            </Field>
            <Field label="全局/天" hint="0=不限">
              <Input
                type="number"
                min={0}
                max={2000}
                value={tts.max_per_day_global}
                onChange={(e) => patchTts({ max_per_day_global: Math.max(0, Number(e.target.value) || 0) })}
              />
            </Field>
          </div>
          <p className="m-0 text-[11px] text-[var(--muted)]">
            右侧一键切换音色与推理档位会立即保存生效且保留其他未保存修改；修改上方其余表单项后请点击右上角「保存设置」。
          </p>
        </Card>

        {/* 会话氛围锁与亲密梯度上限控制 */}
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Lock className="h-4 w-4 text-[var(--accent)]" /> 会话氛围与亲密梯度控制
            </div>
            {selectedPolicySnap && (
              <div className="flex items-center gap-1.5">
                <Badge tone="accent">
                  当前：{SCENE_LABEL_MAP[selectedPolicySnap.runtime.sticky_scene] || selectedPolicySnap.runtime.sticky_scene}
                </Badge>
                {selectedPolicySnap.chat_type === 'private' && (
                  <Badge tone="default">
                    {selectedPolicySnap.runtime.current_heat} / 上限 {selectedPolicySnap.policy.max_heat}
                  </Badge>
                )}
              </div>
            )}
          </div>

          <Field label="目标聊天会话" hint="按真实群名或私聊对象独立保存；群聊硬性禁入亲密梯度">
            <Select
              value={policySid}
              onChange={(e) => {
                setPolicyDirty(false)
                setPolicySid(e.target.value)
              }}
            >
              <option value="">-- 选择聊天会话 --</option>
              {realSessions.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {formatSessionLabel(s, sessions)}
                </option>
              ))}
            </Select>
          </Field>

          {policySid && (
            <>
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                <Field label="路由模式">
                  <Select
                    value={policyMode}
                    onChange={(e) => {
                      setPolicyDirty(true)
                      setPolicyMode(e.target.value as 'auto' | 'lock_scene' | 'lock_bucket' | 'lock_ref')
                    }}
                  >
                    <option value="auto">自动（随对话粘滞切换）</option>
                    <option value="lock_scene">锁定场景（组内仍自由起伏）</option>
                    <option value="lock_bucket">锁定细分情绪桶</option>
                    <option value="lock_ref">锁定单条参考音频</option>
                  </Select>
                </Field>

                {policyMode !== 'auto' && (
                  <Field label="锁定时效">
                    <Select
                      value={policyExpirePreset}
                      onChange={(e) => {
                        setPolicyDirty(true)
                        setPolicyExpirePreset(e.target.value)
                      }}
                    >
                      <option value="tonight">今晚有效（次日 08:00 解除）</option>
                      <option value="2h">2 小时后自动解除</option>
                      <option value="4h">4 小时后自动解除</option>
                      <option value="none">直到手动解除</option>
                    </Select>
                  </Field>
                )}
              </div>

              {policyMode === 'lock_scene' && (
                <Field label="锁定声学场景">
                  <Select
                    value={policyLockedScene}
                    onChange={(e) => {
                      setPolicyDirty(true)
                      setPolicyLockedScene(e.target.value)
                    }}
                  >
                    <option value="daily">日常对话（daily）</option>
                    <option value="bedtime">睡前轻语（bedtime · 零 H 喘，组内自动起伏）</option>
                    <option value="intimate" disabled={selectedPolicyIsGroup}>
                      亲密氛围（intimate{selectedPolicyIsGroup ? ' · 群聊禁用' : ''}）
                    </option>
                  </Select>
                </Field>
              )}

              {policyMode === 'lock_bucket' && (
                <Field label="锁定细分桶">
                  <Select
                    value={policyLockedBucket}
                    onChange={(e) => {
                      setPolicyDirty(true)
                      setPolicyLockedBucket(e.target.value)
                    }}
                  >
                    {groupedBuckets.map((g) => (
                      <optgroup key={g.group} label={g.group}>
                        {g.buckets.map((b) => (
                          <option key={b.bucket} value={b.bucket}>
                            {b.label} ({b.bucket})
                          </option>
                        ))}
                      </optgroup>
                    ))}
                  </Select>
                </Field>
              )}

              {policyMode === 'lock_ref' && (
                <Field label="锁定单条参考">
                  <Select
                    value={policyLockedRef}
                    onChange={(e) => {
                      setPolicyDirty(true)
                      setPolicyLockedRef(e.target.value)
                    }}
                  >
                    <option value="">-- 选择参考音频 --</option>
                    {allBucketsFlat.map((b) => (
                      <optgroup key={b.bucket} label={`${b.macro_group} · ${b.label}`}>
                        {b.refs.map((r) => (
                          <option key={r.id} value={r.id}>
                            {r.id} ({r.duration.toFixed(1)}s{r.zh_note ? ` · ${r.zh_note}` : ''})
                          </option>
                        ))}
                      </optgroup>
                    ))}
                  </Select>
                </Field>
              )}

              <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 flex flex-col gap-2.5">
                <Field
                  label="亲密呼吸上限 (max_heat)"
                  hint={
                    selectedPolicyIsGroup
                      ? '群聊会话硬性限制为 L0（零喘），不可进入亲密模式'
                      : '默认 L1（极微气感非喘）；L2–L4 仅在私聊 intimate 内逐级爬升触发'
                  }
                >
                  <Select
                    value={selectedPolicyIsGroup ? 'L0' : policyMaxHeat}
                    disabled={selectedPolicyIsGroup}
                    onChange={(e) => {
                      const next = e.target.value
                      setPolicyDirty(true)
                      setPolicyMaxHeat(next)
                      if (next !== 'L4') setPolicyAllowL4(false)
                    }}
                  >
                    <option value="L0">L0 零喘（仅纯净贴耳柔声）</option>
                    <option value="L1">L1 微气感非喘（默认推荐）</option>
                    <option value="L2">L2 允许贴耳轻喘</option>
                    <option value="L3">L3 允许情动中重喘</option>
                    <option value="L4">L4 允许高潮急喘（需下方开关）</option>
                  </Select>
                </Field>

                {!selectedPolicyIsGroup && policyMaxHeat === 'L4' && (
                  <Switch
                    label="显式允许 L4 高潮急喘 (allow_L4)"
                    description="开启后仍需在 intimate 内逐级升至 L3 后才可触发 L4"
                    checked={policyAllowL4}
                    onChange={(v) => {
                      setPolicyDirty(true)
                      setPolicyAllowL4(v)
                    }}
                  />
                )}
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <Button size="sm" disabled={savingPolicy} onClick={() => void handleSaveSessionPolicy()}>
                  <Check className="h-3.5 w-3.5" /> {savingPolicy ? '保存中...' : '应用会话策略'}
                </Button>
                <Button size="sm" variant="secondary" disabled={savingPolicy} onClick={() => void handleResetSessionPolicy()}>
                  <RotateCcw className="h-3.5 w-3.5" /> 重置回自动
                </Button>
              </div>
            </>
          )}
        </Card>
      </div>

      {/* ================= 右侧：服务进程控制与状态 + 本地角色一键切换 + 试听实测 + 历史 ================= */}
      <div className="flex flex-col gap-4 lg:col-span-7">
        {/* 服务状态、进程启停与用量 */}
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
            <div className="flex flex-wrap items-center gap-2 text-sm font-semibold">
              <Cpu className="h-4 w-4 text-[var(--accent)]" /> 本地服务控制与用量
              <Badge tone={processBadge.tone}>{processBadge.label}</Badge>
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {!serverOnline && procState !== 'starting' ? (
                <Button
                  size="sm"
                  variant="primary"
                  disabled={Boolean(serverAction)}
                  onClick={() => void handleStartServer()}
                >
                  <Play className="h-3.5 w-3.5" />
                  {serverAction === 'starting' ? '启动中...' : '启动服务'}
                </Button>
              ) : (
                <Button
                  size="sm"
                  variant="danger"
                  disabled={Boolean(serverAction)}
                  onClick={() => void handleStopServer()}
                >
                  <Square className="h-3.5 w-3.5" />
                  {serverAction === 'stopping' ? '关闭中...' : '关闭服务'}
                </Button>
              )}
              {serverOnline && loadedVoice && !loadingVoice && (
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={unloadingVram || Boolean(serverAction)}
                  onClick={() => void handleUnloadVram()}
                >
                  <PowerOff className="h-3.5 w-3.5" /> {unloadingVram ? '释放中...' : '释放显存'}
                </Button>
              )}
              <Button size="sm" variant="secondary" disabled={loadingStatus} onClick={() => void loadStatus(true)}>
                <RefreshCw className={`h-3.5 w-3.5 ${loadingStatus ? 'animate-spin' : ''}`} /> 刷新
              </Button>
            </div>
          </div>

          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-4">
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2">
              <div className="text-[11px] text-[var(--muted)]">GPU 常驻显存</div>
              <div className="mt-0.5 text-sm font-semibold">
                {serverOnline
                  ? loadingVoice
                    ? '加载中...'
                    : loadedVoice
                      ? `${Math.round(vramMb)} MB`
                      : '已休眠 (0 MB)'
                  : procState === 'starting'
                    ? '初始化中...'
                    : '--'}
              </div>
              {serverOnline && (
                <div className="truncate text-[10px] text-[var(--muted)]">
                  {loadingVoice
                    ? `正在载入 ${loadingVoice}`
                    : loadedVoice
                      ? `已载入 ${loadedVoice}`
                      : '下次合成自动重载'}
                </div>
              )}
            </div>
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2">
              <div className="text-[11px] text-[var(--muted)]">今日发送</div>
              <div className="mt-0.5 text-base font-semibold">
                {status?.today?.count ?? 0}
                <span className="ml-1 text-xs font-normal text-[var(--muted)]">
                  / {savedTts.max_per_day_global > 0 ? savedTts.max_per_day_global : '∞'}
                </span>
              </div>
            </div>
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2">
              <div className="text-[11px] text-[var(--muted)]">今日音频时长</div>
              <div className="mt-0.5 text-base font-semibold">
                {(status?.today?.duration_seconds ?? 0).toFixed(1)}s
              </div>
            </div>
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2">
              <div className="text-[11px] text-[var(--muted)]">累计发送 / 时长</div>
              <div className="mt-0.5 text-sm font-semibold">
                {status?.total?.count ?? 0} 条 · {(status?.total?.duration_seconds ?? 0).toFixed(0)}s
              </div>
            </div>
          </div>

          {procState === 'error' && proc?.last_error && (
            <div className="flex items-start gap-2 rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] px-3 py-2 text-xs text-[var(--danger)]">
              <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
              <span className="break-all">{proc.last_error}</span>
            </div>
          )}

          {!serverOnline && procState === 'starting' && (
            <div className="rounded-xl border border-[var(--warn)]/40 bg-[var(--warn-soft)] px-3 py-2 text-xs text-[var(--text)]">
              本地 GPT-SoVITS 进程已启动（PID {proc?.pid ?? '-'}），正在加载 PyTorch 与默认角色模型，就绪后会自动显示可用音色。
            </div>
          )}

          {!serverOnline && procState === 'stopped' && (
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs text-[var(--muted)]">
              本地 GPT-SoVITS 服务当前未运行，点击右上角「启动服务」即可一键后台拉起；不使用时点「关闭服务」可彻底退出并释放全部显存。
            </div>
          )}

          {(recentLogs.length > 0 || procState === 'starting' || procState === 'error') && (
            <div className="border-t border-[var(--border)] pt-2">
              <button
                type="button"
                onClick={() => setShowServerLogs((v) => !v)}
                className="flex w-full items-center justify-between text-left text-xs text-[var(--text-secondary)] hover:text-[var(--text)] cursor-pointer"
              >
                <span className="flex items-center gap-1.5">
                  <Terminal className="h-3.5 w-3.5 text-[var(--muted)]" />
                  {showServerLogs ? '收起服务运行日志' : `查看托管进程日志（最近 ${recentLogs.length} 行）`}
                </span>
                {showServerLogs ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
              </button>
              {showServerLogs && (
                <pre className="mt-2 max-h-44 overflow-auto whitespace-pre-wrap break-all rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5 font-mono text-[11px] leading-relaxed text-[var(--text-secondary)]">
                  {recentLogs.length > 0 ? recentLogs.join('\n') : '等待进程输出日志...'}
                </pre>
              )}
            </div>
          )}
        </Card>

        {/* 本地角色音色与档位一键切换 */}
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Mic className="h-4 w-4 text-[var(--accent)]" /> 本地角色音色与推理档位
            </div>
            <div className="flex flex-wrap items-center gap-1.5">
              {modelModes.map((m) => {
                const isActive = activeSavedModel === m.id
                return (
                  <Button
                    key={m.id}
                    size="sm"
                    variant={isActive ? 'primary' : 'secondary'}
                    disabled={isActive || anyQuickSwitchBusy}
                    onClick={() => void handleApplyModelModeNow(m.id)}
                  >
                    <Zap className="h-3.5 w-3.5" />
                    {m.id === 'gpt-sovits-fast' ? '16 步提速 (v5dev)' : '标准质量'}
                  </Button>
                )
              })}
            </div>
          </div>

          {localVoices.length === 0 ? (
            <div className="py-4 text-center text-xs text-[var(--muted)]">
              {serverOnline
                ? '本地服务未返回可用角色，请检查 voices.json。'
                : procState === 'starting'
                  ? '本地服务正在加载角色列表，请稍候...'
                  : '本地服务离线。启动服务后可在此切换可用音色。'}
            </div>
          ) : (
            <div className="flex flex-col gap-2.5">
              {localVoices.map((v) => {
                const isDefault = activeSavedVoice === v.id
                const isLoaded = loadedVoice === v.id
                const isPreviewSelected = effectivePreviewVoice === v.id
                return (
                  <div
                    key={v.id}
                    className={`flex flex-col gap-2 rounded-xl border px-3.5 py-2.5 text-xs transition ${
                      isDefault
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)]/30'
                        : 'border-[var(--border)] bg-[var(--bg)]'
                    }`}
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span className="text-sm font-semibold">{v.display_name}</span>
                        <Badge tone="default">{v.id}</Badge>
                        {v.version && <Badge tone="accent">{v.version}</Badge>}
                        {isDefault && <Badge tone="ok">当前默认</Badge>}
                        {isLoaded && <Badge tone="default">显存常驻</Badge>}
                      </div>
                      <div className="flex items-center gap-1.5">
                        <Button
                          size="sm"
                          variant={isPreviewSelected ? 'secondary' : 'ghost'}
                          onClick={() => {
                            setPreviewVoiceOverride(v.id === activeSavedVoice ? '' : v.id)
                            toast(`试听区已切换到「${v.display_name}」`, 'info')
                          }}
                        >
                          <Play className="h-3.5 w-3.5" /> {isPreviewSelected ? '试听中' : '用于试听'}
                        </Button>
                        <Button
                          size="sm"
                          variant={isDefault ? 'secondary' : 'primary'}
                          disabled={isDefault || anyQuickSwitchBusy}
                          onClick={() => void handleApplyVoiceNow(v)}
                        >
                          <Check className="h-3.5 w-3.5" />
                          {switchingVoiceId === v.id ? '切换中...' : isDefault ? '当前默认' : '设为默认'}
                        </Button>
                      </div>
                    </div>

                    {v.catalog_mode === 'v3_buckets' && v.buckets && v.buckets.length > 0 ? (
                      <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--muted)]">
                        <span>细粒度素材池：</span>
                        <Badge tone="accent">{v.buckets.length} 细分情绪桶</Badge>
                        <Badge tone="default">{v.refs.length} 条实测参考</Badge>
                        <span>（含 L0–L4 亲密梯度 · 下方试音区按 6 大场景展开）</span>
                      </div>
                    ) : (
                      v.refs.length > 0 && (
                        <div className="flex flex-wrap items-center gap-1">
                          <span className="mr-1 text-[11px] text-[var(--muted)]">情绪参考：</span>
                          {v.refs.map((r) => (
                            <button
                              key={r.id}
                              type="button"
                              onClick={() => {
                                setPreviewVoiceOverride(v.id === activeSavedVoice ? '' : v.id)
                                setSelectedBucket('')
                                setSelectedRefId('')
                                setTestStyle(r.emotion || r.id)
                              }}
                              title={`点击将「${r.emotion || r.id}」填入试听区`}
                              className="rounded-full border border-[var(--border)] bg-[var(--surface)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)] transition hover:border-[var(--accent)] hover:text-[var(--accent)] cursor-pointer"
                            >
                              {r.emotion || r.id}
                            </button>
                          ))}
                        </div>
                      )
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </Card>

        {/* 浏览器试听与发送到 QQ 测试 */}
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
            <div className="flex items-center gap-2 text-sm font-semibold">
              <Play className="h-4 w-4 text-[var(--accent)]" /> 浏览器试听与 QQ 实测发送
            </div>
            <span className="text-[11px] text-[var(--muted)]">
              试听音色：<strong className="text-[var(--text)]">{effectivePreviewVoice}</strong>
              {' · '}
              {effectivePreviewModel === 'gpt-sovits-fast' ? '16 步提速' : '标准质量'}
            </span>
          </div>

          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            <Field label="试听角色">
              {localVoices.length > 0 ? (
                <Select value={previewVoiceOverride} onChange={(e) => setPreviewVoiceOverride(e.target.value)}>
                  <option value="">跟随当前默认（{activeSavedVoice}）</option>
                  {localVoices.map((v) => (
                    <option key={v.id} value={v.id}>
                      {v.display_name}
                    </option>
                  ))}
                  {previewVoiceOverride && !localVoices.some((v) => v.id === previewVoiceOverride) && (
                    <option value={previewVoiceOverride}>{previewVoiceOverride}</option>
                  )}
                </Select>
              ) : (
                <Input
                  value={previewVoiceOverride}
                  onChange={(e) => setPreviewVoiceOverride(e.target.value)}
                  placeholder={`留空跟随默认 (${activeSavedVoice})`}
                />
              )}
            </Field>
            <Field label="试听档位">
              <Select value={previewModelOverride} onChange={(e) => setPreviewModelOverride(e.target.value)}>
                <option value="">
                  跟随当前默认（{activeSavedModel === 'gpt-sovits-fast' ? '16 步提速' : '标准质量'}）
                </option>
                {modelModes.map((m) => (
                  <option key={m.id} value={m.id}>
                    {m.label}
                  </option>
                ))}
                {previewModelOverride && !modelModes.some((m) => m.id === previewModelOverride) && (
                  <option value={previewModelOverride}>{previewModelOverride}</option>
                )}
              </Select>
            </Field>
          </div>

          <Field label={`测试台词 (${testText.trim().length} / ${savedTts.max_text_chars} 字)`}>
            <Textarea
              rows={2}
              value={testText}
              onChange={(e) => setTestText(e.target.value)}
              placeholder="输入一句纯中文口语台词（不要带括号旁白或英文标签）"
            />
          </Field>

          {isV3BucketCatalog && groupedBuckets.length > 0 ? (
            <div className="flex flex-col gap-2.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  {groupedBuckets.map((g) => (
                    <button
                      key={g.group}
                      type="button"
                      onClick={() => setActiveAuditionGroup(g.group)}
                      className={`rounded-lg border px-2.5 py-1 text-[11px] font-medium transition cursor-pointer ${
                        activeAuditionGroup === g.group
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                          : 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)] hover:border-[var(--accent)]'
                      }`}
                    >
                      {g.group} ({g.buckets.length})
                    </button>
                  ))}
                </div>
                {(selectedBucket || selectedRefId) && (
                  <button
                    type="button"
                    onClick={() => {
                      setSelectedBucket('')
                      setSelectedRefId('')
                      setRawRefAudioUrl('')
                    }}
                    className="text-[11px] text-[var(--muted)] hover:text-[var(--accent)] cursor-pointer"
                  >
                    清除指定（恢复默认日常）
                  </button>
                )}
              </div>

              <div className="flex flex-wrap items-center gap-1.5">
                {(groupedBuckets.find((g) => g.group === activeAuditionGroup)?.buckets || []).map((b) => {
                  const active = selectedBucket === b.bucket
                  return (
                    <button
                      key={b.bucket}
                      type="button"
                      onClick={() => {
                        setSelectedBucket(b.bucket)
                        setSelectedRefId('')
                        setRawRefAudioUrl('')
                      }}
                      className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-[11px] transition cursor-pointer ${
                        active
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)] font-medium'
                          : 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)] hover:border-[var(--accent)]'
                      }`}
                    >
                      <span>{b.label}</span>
                      <span className="text-[10px] opacity-70">({b.refs.length})</span>
                    </button>
                  )
                })}
              </div>

              {selectedBucketObj && (
                <div className="flex flex-col gap-1.5 border-t border-[var(--border)] pt-2">
                  <div className="flex flex-wrap items-center justify-between gap-1 text-[11px] text-[var(--muted)]">
                    <span>
                      当前选中桶：<strong className="text-[var(--text)]">{selectedBucketObj.label}</strong> (
                      <code className="font-mono">{selectedBucketObj.bucket}</code>)
                    </span>
                    {selectedBucketObj.breath_level > 0 && (
                      <Badge tone={selectedBucketObj.breath_level >= 3 ? 'warn' : 'accent'}>
                        {HEAT_LABEL_MAP[`L${selectedBucketObj.breath_level}`] || `L${selectedBucketObj.breath_level}`}
                      </Badge>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {selectedBucketObj.refs.map((r) => {
                      const activeRef = selectedRefId === r.id
                      return (
                        <div
                          key={r.id}
                          className={`inline-flex items-center gap-1 rounded-lg border px-2 py-1 text-[11px] ${
                            activeRef
                              ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                              : 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)]'
                          }`}
                        >
                          <button
                            type="button"
                            onClick={() => setSelectedRefId(activeRef ? '' : r.id)}
                            className="cursor-pointer font-mono hover:underline"
                            title={r.zh_note || r.id}
                          >
                            {r.id} · {r.duration.toFixed(1)}s{r.contour === 'question' ? ' · 问句' : ''}
                          </button>
                          {serverOnline && (
                            <button
                              type="button"
                              onClick={() =>
                                setRawRefAudioUrl(
                                  `/api/modules/tts/ref-audio/${encodeURIComponent(effectivePreviewVoice)}/${encodeURIComponent(r.id)}`,
                                )
                              }
                              className="ml-0.5 text-[var(--muted)] hover:text-[var(--accent)] cursor-pointer"
                              title="试听该条原始日语参考干声"
                            >
                              <Headphones className="h-3.5 w-3.5" />
                            </button>
                          )}
                        </div>
                      )
                    })}
                  </div>
                  {rawRefAudioUrl && (
                    <audio key={rawRefAudioUrl} controls autoPlay src={rawRefAudioUrl} className="mt-1 h-8 w-full" />
                  )}
                </div>
              )}
            </div>
          ) : (
            <>
              <Field label="情绪指令 (style，可选)">
                <Input
                  value={testStyle}
                  onChange={(e) => setTestStyle(e.target.value)}
                  placeholder="留空走日常参考音，或点选下方情绪标签"
                />
              </Field>
              {activePreviewVoiceObj && activePreviewVoiceObj.refs.length > 0 && (
                <div className="flex flex-wrap items-center gap-1.5">
                  <button
                    type="button"
                    onClick={() => setTestStyle('')}
                    className={`rounded-full border px-2.5 py-0.5 text-[11px] transition cursor-pointer ${
                      !testStyle
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)] font-medium'
                        : 'border-[var(--border)] bg-[var(--bg)] text-[var(--text-secondary)] hover:border-[var(--accent)]'
                    }`}
                  >
                    默认日常
                  </button>
                  {activePreviewVoiceObj.refs.map((r) => {
                    const val = r.emotion || r.id
                    const active = testStyle === val
                    return (
                      <button
                        key={r.id}
                        type="button"
                        onClick={() => setTestStyle(val)}
                        className={`rounded-full border px-2.5 py-0.5 text-[11px] transition cursor-pointer ${
                          active
                            ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)] font-medium'
                            : 'border-[var(--border)] bg-[var(--bg)] text-[var(--text-secondary)] hover:border-[var(--accent)]'
                        }`}
                      >
                        {val}
                      </button>
                    )
                  })}
                </div>
              )}
            </>
          )}

          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" disabled={previewBusy || !serverOnline} onClick={() => void handlePreview()}>
              <Volume2 className="h-3.5 w-3.5" /> {previewBusy ? '合成中...' : '浏览器试听'}
            </Button>
            <div className="flex flex-1 min-w-[200px] items-center gap-2">
              <Select value={testSid} onChange={(e) => setTestSid(e.target.value)}>
                <option value="">-- 选择测试发送目标聊天 --</option>
                {realSessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {formatSessionLabel(s, sessions)}
                  </option>
                ))}
              </Select>
              <Button
                size="sm"
                variant="secondary"
                className="whitespace-nowrap shrink-0"
                disabled={sendBusy || !testSid || (!canReusePreview && !serverOnline)}
                onClick={() => void handleTestSend()}
                title={canReusePreview ? '直接发送当前试听音频，不重新合成' : '按当前参数合成并发送到 QQ'}
              >
                <Send className="h-3.5 w-3.5" />{' '}
                {sendBusy ? '发送中...' : canReusePreview ? '直接发到 QQ' : '合成并发 QQ'}
              </Button>
            </div>
          </div>

          {previewAudio && (
            <div className="flex flex-col gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
              <audio key={previewAudio.id} controls src={previewAudio.dataUrl} className="w-full h-9" />
              <div className="flex flex-wrap items-center gap-2 text-[11px] text-[var(--muted)]">
                <Badge tone="accent">{previewAudio.voice}</Badge>
                {previewAudio.bucket && <Badge tone="default">{previewAudio.bucket}</Badge>}
                {previewAudio.refId && <Badge tone="default">ref: {previewAudio.refId}</Badge>}
                {canReusePreview ? (
                  <Badge tone="ok">可直接复用发送</Badge>
                ) : (
                  <Badge tone="warn">参数已变 · 需重听或重合成</Badge>
                )}
                <span>时长 {previewAudio.durationSeconds.toFixed(2)}s</span>
                {previewAudio.sampleRate > 0 && <span>{(previewAudio.sampleRate / 1000).toFixed(0)} kHz</span>}
                <span>耗时 {previewAudio.latencyMs}ms</span>
              </div>
            </div>
          )}
        </Card>

        {/* 最近发送记录 + 路由决策 Trace & Tone 分布 */}
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => setHistoryTab('events')}
                className={`rounded-lg px-2.5 py-1 text-xs font-semibold transition cursor-pointer ${
                  historyTab === 'events'
                    ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:text-[var(--text)]'
                }`}
              >
                最近语音发送 ({status?.recent_events?.length ?? 0})
              </button>
              <button
                type="button"
                onClick={() => setHistoryTab('traces')}
                className={`inline-flex items-center gap-1 rounded-lg px-2.5 py-1 text-xs font-semibold transition cursor-pointer ${
                  historyTab === 'traces'
                    ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:text-[var(--text)]'
                }`}
              >
                <Activity className="h-3.5 w-3.5" />
                路由决策 Trace ({routingSnap?.recent_traces?.length ?? 0})
              </button>
            </div>
          </div>

          {historyTab === 'events' ? (
            !status || status.recent_events.length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--muted)]">暂无出站语音记录。</div>
            ) : (
              <div className="flex max-h-64 flex-col gap-2 overflow-y-auto pr-1">
                {status.recent_events.map((ev, idx) => {
                  const label =
                    ev.display_name && ev.display_name !== ev.session_id
                      ? ev.display_name
                      : resolveChatName(ev.session_id)
                  return (
                    <div
                      key={`${ev.timestamp}-${idx}`}
                      className="flex flex-col gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-1.5">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <span className="font-semibold">{label}</span>
                          <Badge tone={ev.source === 'mcp' ? 'accent' : 'default'}>
                            {ev.source === 'mcp' ? '主脑发声' : '控制台测试'}
                          </Badge>
                          <Badge tone="default">{ev.voice}</Badge>
                          {ev.ref_id && <Badge tone="default">{ev.ref_id}</Badge>}
                          <span className="text-[11px] text-[var(--muted)]">
                            {ev.duration_seconds.toFixed(1)}s · {ev.latency_ms}ms
                          </span>
                        </div>
                        <span className="font-mono text-[11px] text-[var(--muted)]">{fmtShortTime(ev.timestamp)}</span>
                      </div>
                      <div className="text-[var(--text-secondary)]">{ev.text}</div>
                      {ev.style && <div className="text-[11px] text-[var(--muted)]">路由：{ev.style}</div>}
                    </div>
                  )
                })}
              </div>
            )
          ) : (
            <div className="flex flex-col gap-3">
              {routingSnap && Object.keys(routingSnap.global_tone_counts || {}).length > 0 && (() => {
                const entries = Object.entries(routingSnap.global_tone_counts).sort((a, b) => b[1] - a[1])
                const total = entries.reduce((acc, [, c]) => acc + c, 0)
                const plainCare =
                  (routingSnap.global_tone_counts.plain || 0) + (routingSnap.global_tone_counts.care || 0)
                const collapseWarn = total >= 6 && plainCare / total > 0.5
                return (
                  <div className="flex flex-col gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5 text-[11px]">
                    <div className="flex items-center justify-between">
                      <span className="font-medium text-[var(--text-secondary)]">
                        Tone 分布监控（累计 {total} 次）
                      </span>
                      {collapseWarn && (
                        <Badge tone="warn">plain+care 占比 {Math.round((plainCare / total) * 100)}% · 注意坍缩</Badge>
                      )}
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {entries.slice(0, 10).map(([tName, cnt]) => (
                        <Badge key={tName} tone="default">
                          {tName}: {cnt} ({Math.round((cnt / total) * 100)}%)
                        </Badge>
                      ))}
                    </div>
                  </div>
                )
              })()}

              {!routingSnap || routingSnap.recent_traces.length === 0 ? (
                <div className="py-6 text-center text-xs text-[var(--muted)]">暂无路由决策记录。</div>
              ) : (
                <div className="flex max-h-64 flex-col gap-2 overflow-y-auto pr-1">
                  {routingSnap.recent_traces.map((tr, idx) => {
                    const label =
                      tr.display_name && tr.display_name !== tr.session_id
                        ? tr.display_name
                        : resolveChatName(tr.session_id)
                    return (
                      <div
                        key={`${tr.timestamp}-${idx}`}
                        className="flex flex-col gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
                      >
                        <div className="flex flex-wrap items-center justify-between gap-1.5">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="font-semibold">{label}</span>
                            <Badge tone="accent">
                              {SCENE_LABEL_MAP[tr.effective_scene] || tr.effective_scene} ({tr.scene_source})
                            </Badge>
                            <Badge tone="default">{tr.bucket}</Badge>
                            {tr.ref_id && <Badge tone="default">{tr.ref_id}</Badge>}
                            {tr.breath_level > 0 && <Badge tone="warn">{tr.heat_eff}</Badge>}
                          </div>
                          <span className="font-mono text-[11px] text-[var(--muted)]">{fmtShortTime(tr.timestamp)}</span>
                        </div>
                        <div className="text-[var(--text-secondary)]">{tr.text}</div>
                        <div className="text-[11px] text-[var(--muted)]">
                          入参：tone={tr.raw_tone}
                          {tr.raw_intensity !== 'normal' ? ` · intensity=${tr.raw_intensity}` : ''}
                          {tr.raw_scene ? ` · scene=${tr.raw_scene}` : ''}
                          {tr.raw_heat ? ` · heat=${tr.raw_heat}` : ''}
                          {tr.clamp_reason ? ` · 夹紧=${tr.clamp_reason}` : ''}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )}
        </Card>
      </div>
    </div>
  )
}
