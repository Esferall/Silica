import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  Cpu,
  LogIn,
  UserRound,
  Play,
  RefreshCw,
  RotateCw,
  Save,
  ShieldAlert,
  Square,
} from 'lucide-react'
import { LearningCodexPool } from './LearningCodexPool'
import { ActiveTurn, TurnHistory } from './BridgeTurnDetails'
import { BotQuota } from './AccountQuota'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Field,
  Input,
  Select,
  StatusLight,
  Switch,
} from '@/components/ui/Primitives'
import type {
  AgyModelOption,
  BridgeSettingsConfig,
  BridgeStatus,
  LearningApiFallbackStatus,
} from '@/types/api'

const DEFAULT_BRIDGE_CFG: BridgeSettingsConfig = {
  backend: 'agy',
  codex_model: '',
  codex_effort: '',
  enabled: false,
  model: 'gemini-4-carbon-medium',
  effort: '',
  agy_executable: '',
  sessions: [],
  auto_discover: true,
  wait_timeout_seconds: 180,
  turn_timeout_seconds: 150,
  turn_idle_timeout_seconds: 0,
  max_turns_per_session: 0,
  soft_rotate_context_tokens: 220000,
  soft_rotate_idle_seconds: 1200,
  max_context_tokens: 350000,
  max_idle_rotate_seconds: 21600,
  dangerously_skip_permissions: false,
}

function numOr(val: unknown, fallback: number): number {
  return typeof val === 'number' && Number.isFinite(val) ? val : fallback
}

function fmtTokens(n: number): string {
  if (!n || !Number.isFinite(n)) return '0'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}K`
  return String(n)
}

function parseClampedNumber(raw: string, fallback: number, min: number, max: number): number {
  const n = Number(raw.trim())
  if (!Number.isFinite(n) || raw.trim() === '') return fallback
  return Math.max(min, Math.min(max, n))
}

function parseClampedInt(raw: string, fallback: number, min: number, max: number): number {
  return Math.round(parseClampedNumber(raw, fallback, min, max))
}

function channelStateBadge(state: string): { label: string; tone: 'ok' | 'warn' | 'danger' | 'accent' | 'default' } {
  switch (state) {
    case 'waiting':
      return { label: '零 Token 等待中', tone: 'ok' }
    case 'thinking':
      return { label: '思考回复中', tone: 'accent' }
    case 'connecting':
      return { label: '连接中', tone: 'warn' }
    case 'reconnecting':
      return { label: '断线重连中', tone: 'danger' }
    case 'stopped':
      return { label: '已停止', tone: 'default' }
    default:
      return { label: state || '初始化', tone: 'default' }
  }
}

type BotAccount = {
  plan?: string
  models?: (AgyModelOption & { efforts?: string[]; default_effort?: string; audio?: boolean })[]
  state: 'signed_in' | 'signed_out' | 'pending' | 'disabled' | 'error'
  account?: string
  message?: string
}

function BotAccountRow({ provider, onLogin, onInfo }: {
  provider: 'agy' | 'codex'
  onLogin?: () => void
  onInfo?: (data: BotAccount) => void
}) {
  const [info, setInfo] = useState<BotAccount | null>(null)
  const isCodex = provider === 'codex'
  const brand = isCodex ? 'Codex' : 'Antigravity'
  const auth = isCodex ? 'ChatGPT' : 'Google'
  const [busy, setBusy] = useState<'read' | 'login' | null>(null)
  const inFlight = useRef(false)
  const expired = useCallback(() => {
    const next: BotAccount = { state: 'signed_out', message: '授权已失效，请重新登录。' }
    setInfo(next)
    onInfo?.(next)
  }, [onInfo])
  const check = useCallback(async (login = false) => {
    if (inFlight.current) return
    inFlight.current = true
    setBusy(login ? 'login' : 'read')
    try {
      const result = login
        ? await apiRequest<BotAccount>(`/api/bridge/${provider}/login`, { method: 'POST' })
        : await apiRequest<BotAccount>(`/api/bridge/${provider}/account`)
      setInfo(result)
      onInfo?.(result)
      if (login && result.state === 'signed_in') onLogin?.()
    } catch (err) {
      onInfo?.({ state: 'error' })
      setInfo({ state: 'error', message: err instanceof Error ? err.message : '无法读取账号状态' })
    } finally {
      inFlight.current = false
      setBusy(null)
    }
  }, [onLogin, onInfo, provider])

  useEffect(() => { void check() }, [check])
  useEffect(() => {
    if (info?.state !== 'pending') return
    const timer = window.setTimeout(() => void check(), 3000)
    return () => window.clearTimeout(timer)
  }, [info, check])

  const waiting = busy === 'login' || info?.state === 'pending'
  const signedIn = info?.state === 'signed_in'
  const disabled = info?.state === 'disabled'
  const label = waiting ? '等待授权' : signedIn ? '已登录' : disabled ? '独立目录不可用'
    : info?.state === 'signed_out' ? '未登录' : info ? '查询失败' : '正在查询'
  const hint = waiting ? `请在本机浏览器完成 ${auth} 授权，完成后自动核对账号。`
    : info?.message || (disabled ? '请检查 Bot 独立登录目录。为避免影响桌面端，已停用登录按钮。'
    : isCodex ? '用 Bot 专用的 ChatGPT 账号登录。登录后仍需手动选择聊天后端。'
    : '使用 Bot 独立登录目录。授权不会自动重启值守或切换模型。')

  return (
    <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-3">
      <div className="flex min-w-0 flex-1 items-start gap-2.5">
        <UserRound className="mt-0.5 h-4 w-4 shrink-0 text-[var(--accent)]" />
        <div aria-live="polite">
          <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
            {brand} · Bot 账号
            <Badge tone={waiting ? 'accent' : signedIn ? 'ok' : info ? 'warn' : 'default'}>{label}</Badge>
            {signedIn && !waiting && <span className="font-mono text-xs">{info?.account}</span>}
            {signedIn && info?.plan && !waiting && <Badge tone="accent">{info.plan.toUpperCase()}</Badge>}
          </div>
          <p className="mt-1 text-xs leading-5 text-[var(--muted)]">{hint}</p>
          {signedIn && !busy && <BotQuota provider={provider} onExpired={expired} />}
        </div>
      </div>
      <div className="flex items-center gap-2">
        <Button variant="ghost" size="sm" aria-label={`查询 ${brand} 账号`} disabled={!!busy || waiting} onClick={() => void check()}>
          <RefreshCw className={busy === 'read' ? 'h-3.5 w-3.5 animate-spin' : 'h-3.5 w-3.5'} /> {busy === 'read' ? '查询中…' : '查账号'}
        </Button>
        <Button variant={signedIn ? 'secondary' : 'primary'} size="sm"
          aria-label={`${signedIn ? '重新登录' : '登录'} ${brand} Bot 账号`} disabled={!!busy || !info || disabled || waiting} onClick={() => void check(true)}>
          <LogIn className="h-3.5 w-3.5" />
          {waiting ? `等待 ${auth} 授权` : signedIn ? '重新登录' : '登录 Bot 账号'}
        </Button>
      </div>
    </div>
  )
}

export function BridgePanel() {
  const { config, status, saveConfigPatch, refreshStatus, toast } = useApp()
  const [bridge, setBridge] = useState<BridgeStatus | null>(status?.bridge || null)
  const [fallback, setFallback] = useState<LearningApiFallbackStatus | null>(status?.learning.api_fallback || null)
  const [agyModels, setAgyModels] = useState<AgyModelOption[]>([])
  const [modelsLoading, setModelsLoading] = useState(false)
  const [modelsError, setModelsError] = useState('')
  const [pollError, setPollError] = useState('')
  const [busyAction, setBusyAction] = useState<string | null>(null)
  const [isDirty, setIsDirty] = useState(false)
  const [draftReady, setDraftReady] = useState(false)
  const pollInFlightRef = useRef<AbortController | null>(null)
  const [detailSession, setDetailSession] = useState('')

  // Editable config draft (strings for numeric fields so users can clear & retype cleanly)
  const [enabled, setEnabled] = useState(false)
  const [model, setModel] = useState(DEFAULT_BRIDGE_CFG.model)
  const [backend, setBackend] = useState<BridgeSettingsConfig['backend']>('agy')
  const [codexModel, setCodexModel] = useState('')
  const [codexEffort, setCodexEffort] = useState('')
  const [codexInfo, setCodexInfo] = useState<BotAccount | null>(null)
  const codexModels = codexInfo?.models ?? []
  const selectedCodex = codexModels.find(m => m.id === codexModel)
  const efforts = selectedCodex?.efforts ?? []
  const codexReady = codexInfo?.state === 'signed_in' && codexModels.some(m => m.id === codexModel)
  const [maxTurns, setMaxTurns] = useState(String(DEFAULT_BRIDGE_CFG.max_turns_per_session))
  const [softRotateCtx, setSoftRotateCtx] = useState(String(DEFAULT_BRIDGE_CFG.soft_rotate_context_tokens))
  const [softRotateIdle, setSoftRotateIdle] = useState(String(DEFAULT_BRIDGE_CFG.soft_rotate_idle_seconds))
  const [maxContextTokens, setMaxContextTokens] = useState(String(DEFAULT_BRIDGE_CFG.max_context_tokens))
  const [maxIdleRotate, setMaxIdleRotate] = useState(String(DEFAULT_BRIDGE_CFG.max_idle_rotate_seconds))
  const [idleTimeout, setIdleTimeout] = useState('0')
  const [waitTimeout, setWaitTimeout] = useState(String(DEFAULT_BRIDGE_CFG.wait_timeout_seconds))

  // Learning quota fallback draft
  const [fallbackEnabled, setFallbackEnabled] = useState(false)
  const [fallbackModel, setFallbackModel] = useState('gemini-4-neon-high')
  const [fallbackCooldownMin, setFallbackCooldownMin] = useState('30')

  useEffect(() => {
    if (!config || isDirty) return
    const b = config.bridge || DEFAULT_BRIDGE_CFG
    setEnabled(Boolean(b.enabled))
    setModel(b.model || DEFAULT_BRIDGE_CFG.model)
    setBackend(b.backend || 'agy')
    setCodexModel(b.codex_model || '')
    setCodexEffort(b.codex_effort || '')
    setMaxTurns(String(numOr(b.max_turns_per_session, DEFAULT_BRIDGE_CFG.max_turns_per_session)))
    setSoftRotateCtx(
      String(numOr(b.soft_rotate_context_tokens, DEFAULT_BRIDGE_CFG.soft_rotate_context_tokens))
    )
    setSoftRotateIdle(
      String(numOr(b.soft_rotate_idle_seconds, DEFAULT_BRIDGE_CFG.soft_rotate_idle_seconds))
    )
    setMaxContextTokens(String(numOr(b.max_context_tokens, DEFAULT_BRIDGE_CFG.max_context_tokens)))
    setMaxIdleRotate(String(numOr(b.max_idle_rotate_seconds, DEFAULT_BRIDGE_CFG.max_idle_rotate_seconds)))
    setIdleTimeout(String(numOr(b.turn_idle_timeout_seconds, DEFAULT_BRIDGE_CFG.turn_idle_timeout_seconds)))
    setWaitTimeout(String(numOr(b.wait_timeout_seconds, DEFAULT_BRIDGE_CFG.wait_timeout_seconds)))
    setFallbackEnabled(Boolean(config.learning.api_quota_fallback_to_agy))
    setFallbackModel(config.learning.api_quota_fallback_model || 'gemini-4-neon-high')
    setFallbackCooldownMin(String(numOr(config.learning.api_quota_cooldown_minutes, 30)))
    setDraftReady(true)
  }, [config, isDirty])

  const loadBridgeStatus = useCallback(
    async (silent = false, force = false) => {
      if (pollInFlightRef.current && !force) return
      pollInFlightRef.current?.abort()
      const request = new AbortController()
      pollInFlightRef.current = request
      try {
        const res = await apiRequest<{
          ok: boolean
          bridge: BridgeStatus
          learning_fallback: LearningApiFallbackStatus
        }>('/api/bridge/status', { signal: request.signal })
        if (request.signal.aborted) return
        setBridge(res.bridge)
        setFallback(res.learning_fallback)
        setPollError('')
      } catch (err) {
        if (request.signal.aborted) return
        const msg = err instanceof Error ? err.message : String(err)
        setPollError(msg)
        if (!silent) {
          toast(msg, 'error')
        }
      } finally {
        if (pollInFlightRef.current === request) pollInFlightRef.current = null
      }
    },
    [toast]
  )

  const loadAgyModels = useCallback(
    async (force = false) => {
      setModelsLoading(true)
      setModelsError('')
      try {
        const res = await apiRequest<{
          ok: boolean
          models: AgyModelOption[]
          error?: string
        }>(`/api/bridge/models?force=${force ? 'true' : 'false'}`)
        setAgyModels(res.models || [])
        if (!res.ok && res.error) {
          setModelsError(res.error)
        } else if (force) {
          toast(`已拉取 ${res.models?.length || 0} 个 agy 可用模型`, 'ok')
        }
      } catch (err) {
        setModelsError(err instanceof Error ? err.message : String(err))
      } finally {
        setModelsLoading(false)
      }
    },
    [toast]
  )

  useEffect(() => {
    if (!document.hidden) void loadBridgeStatus(true)
    void loadAgyModels(false)
    return () => {
      pollInFlightRef.current?.abort()
      pollInFlightRef.current = null
    }
  }, [loadBridgeStatus, loadAgyModels])

  const hasActiveTurn = bridge?.channels.some(channel => channel.active_turn != null)
  useEffect(() => {
    const refresh = () => {
      if (!document.hidden) void loadBridgeStatus(true)
    }
    const timer = window.setInterval(refresh, hasActiveTurn ? 2000 : 5000)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [loadBridgeStatus, hasActiveTurn])

  const refreshAfterLogin = useCallback(() => { void loadAgyModels(true) }, [loadAgyModels])

  const modelSelectOptions = useMemo(() => {
    const list = [...agyModels]
    for (const extra of [model, fallbackModel]) {
      const trimmed = extra.trim()
      if (trimmed && !list.some((m) => m.id === trimmed)) {
        list.unshift({ id: trimmed, name: `${trimmed} (当前配置)` })
      }
    }
    return list
  }, [agyModels, model, fallbackModel])

  const runBridgeAction = async (action: 'start' | 'stop' | 'reload', label: string) => {
    setBusyAction(action)
    try {
      const res = await apiRequest<{ ok: boolean; bridge: BridgeStatus }>(`/api/bridge/${action}`, {
        method: 'POST',
      })
      setBridge(res.bridge)
      await refreshStatus()
      toast(`已${label}`, 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  const rotateChannel = async (sessionId: string, displayName: string) => {
    setBusyAction(`rotate:${sessionId}`)
    try {
      const res = await apiRequest<{ ok: boolean; deferred?: boolean; bridge: BridgeStatus }>(
        `/api/bridge/channels/${encodeURIComponent(sessionId)}/rotate`,
        { method: 'POST' }
      )
      setBridge(res.bridge)
      await refreshStatus()
      toast(
        res.deferred
          ? `已为「${displayName}」预约换新上下文（将在当前回复结束后生效）`
          : `已为「${displayName}」换新上下文`,
        'ok'
      )
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  const resetFallback = async () => {
    setBusyAction('reset_fallback')
    try {
      const res = await apiRequest<{ ok: boolean; learning_fallback: LearningApiFallbackStatus }>(
        '/api/learning/fallback/reset',
        { method: 'POST' }
      )
      setFallback(res.learning_fallback)
      await refreshStatus()
      toast('已重置退化冷却，下一条后台任务将重新探测主 API', 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  const saveSettings = async () => {
    if (backend === 'codex' && codexReady && codexEffort && !efforts.includes(codexEffort)) {
      toast('当前模型不支持该思考强度，请重新选择', 'error')
      return
    }
    if (backend === 'codex' && !codexReady) {
      toast('请先登录 Codex 并选择当前账号可用的模型', 'error')
      return
    }
    setBusyAction('save')
    try {
      const nextTurns = parseClampedInt(maxTurns, 0, 0, 500)
      const nextSoftCtx = parseClampedInt(softRotateCtx, 220000, 0, 800000)
      const nextSoftIdle = parseClampedNumber(softRotateIdle, 1200, 60, 86400)
      const nextCtx = parseClampedInt(maxContextTokens, 350000, 20000, 800000)
      const nextIdle = parseClampedNumber(maxIdleRotate, 21600, 300, 86400)
      const nextIdleTimeout = Number(idleTimeout)
      if (!Number.isFinite(nextIdleTimeout) || nextIdleTimeout < 0 || nextIdleTimeout > 3600) {
        toast('无进展超时须在 0 到 3600 秒之间', 'error')
        return
      }
      const nextWait = parseClampedNumber(waitTimeout, 180, 15, 280)
      const nextCooldown = parseClampedInt(fallbackCooldownMin, 30, 1, 1440)
      if (nextSoftCtx > nextCtx) {
        toast(`软换新阈值 (${nextSoftCtx}) 不能大于硬上限 (${nextCtx})`, 'error')
        return
      }
      await saveConfigPatch(
        {
          bridge: {
            enabled,
            backend,
            codex_model: codexModel,
            codex_effort: codexEffort,
            model: model.trim() || 'gemini-4-carbon-medium',
            max_turns_per_session: nextTurns,
            soft_rotate_context_tokens: nextSoftCtx,
            soft_rotate_idle_seconds: nextSoftIdle,
            max_context_tokens: nextCtx,
            max_idle_rotate_seconds: nextIdle,
            wait_timeout_seconds: nextWait,
            turn_idle_timeout_seconds: nextIdleTimeout,
          },
          learning: {
            api_quota_fallback_to_agy: fallbackEnabled,
            api_quota_fallback_model: fallbackModel.trim() || 'gemini-4-neon-high',
            api_quota_cooldown_minutes: nextCooldown,
          },
        },
        '无头值守与退化配置已保存并热生效'
      )
      setMaxTurns(String(nextTurns))
      setSoftRotateCtx(String(nextSoftCtx))
      setSoftRotateIdle(String(nextSoftIdle))
      setMaxContextTokens(String(nextCtx))
      setMaxIdleRotate(String(nextIdle))
      setIdleTimeout(String(nextIdleTimeout))
      setWaitTimeout(String(nextWait))
      setFallbackCooldownMin(String(nextCooldown))
      setIsDirty(false)
      await loadBridgeStatus(true)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyAction(null)
    }
  }

  const totals = bridge?.totals
  const totalCacheHitPct = ((totals?.cache_hit_rate ?? 0) * 100).toFixed(1)
  const channels = bridge?.channels || []
  const detailChannel = channels.find(channel => channel.session_id === detailSession)
  if (!draftReady || !config) return <p>正在读取值守配置…</p>
  const primarySlot = config.models.learner?.model ? config.models.learner : config.models.memory
  const primaryApiModel = primarySlot?.model || '未配置'
  const primaryApiEffort = primarySlot?.reasoning_effort || ''
  const learningExec = config?.learning.llm_executor || 'agent'

  return (
    <div className="flex flex-col gap-5">
      {/* Live Runtime Bar */}
      <Card className="flex flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <StatusLight state={bridge?.running ? 'ok' : bridge?.last_error ? 'danger' : 'off'} />
            <h3 className="m-0 text-sm font-semibold">内置无头值守桥接器</h3>
            <Badge tone={bridge?.running ? 'ok' : 'default'}>
              {bridge?.running ? '运行中（托管于 Silica）' : '未运行'}
            </Badge>
            {bridge?.model && <Badge tone="accent">{bridge.backend === 'codex' ? 'Codex' : 'Antigravity'} · {bridge.model}</Badge>}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {!bridge?.running ? (
              <Button
                variant="primary"
                size="sm"
                disabled={busyAction !== null}
                onClick={() => runBridgeAction('start', '启动内置无头桥接器')}
              >
                <Play className="h-3.5 w-3.5" /> 启动值守
              </Button>
            ) : (
              <>
                <Button
                  variant="secondary"
                  size="sm"
                  disabled={busyAction !== null}
                  onClick={() => runBridgeAction('reload', '重载无头桥接器')}
                >
                  <RotateCw className="h-3.5 w-3.5" /> 应用重载
                </Button>
                <Button
                  variant="danger"
                  size="sm"
                  disabled={busyAction !== null}
                  onClick={() => runBridgeAction('stop', '停止内置无头桥接器')}
                >
                  <Square className="h-3.5 w-3.5" /> 停止值守
                </Button>
              </>
            )}
            <Button variant="secondary" size="sm" onClick={() => loadBridgeStatus(false)}>
              <RefreshCw className="h-3.5 w-3.5" /> 刷新
            </Button>
          </div>
        </div>

        {channels.map(ch => ch.active_turn && (
          <ActiveTurn
            key={JSON.stringify([ch.session_id, ch.active_turn.batch_id, ch.active_turn.attempt])}
            channel={ch}
            turn={ch.active_turn}
            onDetails={() => setDetailSession(ch.session_id)}
            onRefresh={() => loadBridgeStatus(true, true)}
          />
        ))}

        <div className="grid gap-2">
          <BotAccountRow provider="agy" onLogin={refreshAfterLogin} />
          <BotAccountRow provider="codex" onInfo={setCodexInfo} />
          <LearningCodexPool />
        </div>

        <div className="grid grid-cols-2 gap-3 text-xs sm:grid-cols-5">
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2">
            <div className="text-[var(--muted)]">值守频道</div>
            <div className="mt-0.5 text-base font-semibold">{channels.length}</div>
          </div>
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2">
            <div className="text-[var(--muted)]">累计回复轮次</div>
            <div className="mt-0.5 text-base font-semibold">{totals?.turns ?? 0}</div>
          </div>
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2">
            <div className="text-[var(--muted)]">累计未命中输入</div>
            <div className="mt-0.5 font-mono text-base font-semibold">{fmtTokens(totals?.input_tokens ?? 0)}</div>
          </div>
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2">
            <div className="text-[var(--muted)]">累计缓存读取</div>
            <div className="mt-0.5 font-mono text-base font-semibold text-[var(--ok)]">
              {fmtTokens(totals?.cache_read_tokens ?? 0)}
            </div>
          </div>
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2">
            <div className="text-[var(--muted)]">总缓存命中率</div>
            <div className="mt-0.5 font-mono text-base font-semibold">{totalCacheHitPct}%</div>
          </div>
        </div>

        {(bridge?.last_error || pollError) && (
          <div className="flex items-start gap-2 rounded-lg border border-[var(--danger)]/40 bg-[var(--danger-soft)] px-3 py-2 text-xs text-[var(--danger)]">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
            <span className="break-all">{bridge?.last_error || pollError}</span>
          </div>
        )}
      </Card>

      {/* Configuration: Foreground Model + Background Quota Fallback */}
      <Card className="flex flex-col gap-5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Cpu className="h-4 w-4 text-[var(--accent)]" />
            <h3 className="m-0 text-sm font-semibold">全局模型、上下文轮换与后台配额退化</h3>
            {isDirty && <Badge tone="warn">有未保存修改</Badge>}
          </div>
          <div className="flex items-center gap-2">
            <Button
              variant="secondary"
              size="sm"
              disabled={modelsLoading}
              onClick={() => loadAgyModels(true)}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${modelsLoading ? 'animate-spin' : ''}`} /> 拉取 agy 模型
            </Button>
            <Button variant="primary" size="sm" disabled={busyAction !== null} onClick={saveSettings}>
              <Save className="h-3.5 w-3.5" /> 保存并应用
            </Button>
          </div>
        </div>

        {modelsError && (
          <div className="rounded-lg border border-[var(--warn)]/40 bg-[var(--warn-soft)] px-3 py-2 text-xs text-[var(--warn)]">
            拉取 `agy models` 提示：{modelsError}（仍可保留当前模型标识或检查 agy 登录态）
          </div>
        )}

        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
          {/* Foreground Bridge Config */}
          <div className="flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)]/40 p-3.5">
            <div className="text-xs font-semibold text-[var(--text-secondary)]">一、前台无头聊天值守（[bridge]）</div>
            <Switch
              label="随 Silica 联机启动无头值守"
              description="开启后运行 silica --online 即可。请勿同时运行独立的 silica-bridge 或其他值守进程。"
              checked={enabled}
              onChange={(v) => {
                setEnabled(v)
                setIsDirty(true)
              }}
            />
            <Field label="聊天后端" hint="保存后对所有频道生效。切换时私聊会带上近期记录和可用的交接简记。后台学习配置不变。">
              <Select aria-label="聊天后端" value={backend} onChange={e => {
                setBackend(e.target.value === 'codex' ? 'codex' : 'agy')
                setIsDirty(true)
              }}>
                <option value="agy">Antigravity</option>
                <option value="codex">Codex</option>
              </Select>
            </Field>
            <Field label="聊天模型" hint={backend === 'codex' && !codexModels.length
              ? '请先登录上方 Codex 账号，再点查账号刷新模型列表。' : '手动切换，不会因额度不足自动更换聊天后端。'}>
              <Select
                aria-label="聊天模型"
                value={backend === 'codex' ? codexModel : model}
                onChange={(e) => {
                  if (backend === 'codex') {
                    setCodexModel(e.target.value)
                    setCodexEffort('')
                  }
                  else setModel(e.target.value)
                  setIsDirty(true)
                }}
              >
                {backend === 'codex' && !codexReady && <option value={codexModel}>
                  {codexModel ? `${codexModel}（当前不可用）` : '请选择 Codex 模型'}
                </option>}
                {(backend === 'codex' ? codexModels : modelSelectOptions).map((opt) => (
                  <option key={opt.id} value={opt.id}>
                    {opt.name} ({opt.id})
                  </option>
                ))}
              </Select>
            </Field>
            {backend === 'codex' && (
              <Field label="Codex 思考强度" hint={selectedCodex
                ? (selectedCodex.audio ? '支持按需听原声。' : '仅接收语音转写。') + '只改强度从下一轮生效，保留对话。'
                : '请先选择可用的 Codex 模型。'}>
                <Select aria-label="Codex 思考强度" value={codexEffort} disabled={!codexReady}
                  onChange={e => { setCodexEffort(e.target.value); setIsDirty(true) }}>
                  <option value="">模型默认{selectedCodex?.default_effort && ' · ' + selectedCodex.default_effort}</option>
                  {codexEffort && !efforts.includes(codexEffort) && <option value={codexEffort} disabled>{codexEffort}（当前不可用）</option>}
                  {efforts.map(level => <option key={level} value={level}>{level}</option>)}
                </Select>
              </Field>
            )}
            <div className="grid grid-cols-2 gap-3">
              <Field label="软换新上下文（Tokens）" hint="超限后等自然冷场才换新；0 为禁用">
                <Input
                  type="number"
                  min={0}
                  max={800000}
                  step={10000}
                  value={softRotateCtx}
                  onChange={(e) => {
                    setSoftRotateCtx(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
              <Field label="软换新冷场等待（秒）" hint="触发软阈值后连续静默多久换新">
                <Input
                  type="number"
                  min={60}
                  max={86400}
                  step={60}
                  value={softRotateIdle}
                  onChange={(e) => {
                    setSoftRotateIdle(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
              <Field label="硬上限上下文（Tokens）" hint="达到后本轮结束强制换新">
                <Input
                  type="number"
                  min={20000}
                  max={800000}
                  step={10000}
                  value={maxContextTokens}
                  onChange={(e) => {
                    setMaxContextTokens(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
              <Field label="长静默换新（秒）" hint="有活动后长时间无消息自动换新">
                <Input
                  type="number"
                  min={300}
                  max={86400}
                  step={300}
                  value={maxIdleRotate}
                  onChange={(e) => {
                    setMaxIdleRotate(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
              <Field label="单进程软轮次上限" hint="0 为不限轮次（优先按上下文控制）">
                <Input
                  type="number"
                  min={0}
                  max={500}
                  value={maxTurns}
                  onChange={(e) => {
                    setMaxTurns(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
              <Field label="wait_events 超时（秒）">
                <Input
                  type="number"
                  min={15}
                  max={280}
                  step="any"
                  value={waitTimeout}
                  onChange={(e) => {
                    setWaitTimeout(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
              <Field
                label="无进展超时（秒，可选）"
                hint={`0 或留空关闭。可填小数，最多 3600 秒。耗时工具阶段仍按整轮上限 ${config.bridge?.turn_timeout_seconds ?? DEFAULT_BRIDGE_CFG.turn_timeout_seconds} 秒执行。`}
              >
                <Input
                  aria-label="无进展超时（秒，可选）"
                  type="number"
                  min={0}
                  max={3600}
                  step="any"
                  value={idleTimeout}
                  onChange={e => {
                    setIdleTimeout(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
            </div>
          </div>

          {/* Background Learning Quota Fallback Config */}
          <div className="flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)]/40 p-3.5">
            <div className="flex items-center justify-between gap-2">
              <span className="text-xs font-semibold text-[var(--text-secondary)]">
                二、后台学习 / 记忆 / 识图配额退化（[learning]）
              </span>
              <Badge tone={learningExec === 'agent' ? 'default' : fallback?.active ? 'warn' : 'ok'}>
                {learningExec === 'agent'
                  ? 'agent 模式（外部代理消费）'
                  : fallback?.active
                    ? `退化中：${fallback.model}`
                    : '主 API 正常'}
              </Badge>
            </div>
            <div className="text-xs text-[var(--muted)]">
              当前主 API 模型：<span className="font-mono text-[var(--text)]">{primaryApiModel}</span>
              {primaryApiEffort && <Badge className="ml-1.5">effort={primaryApiEffort}</Badge>}
              <span className="ml-2">（在「模型配置」页可调整主 API 模型与思考强度）</span>
            </div>
            <Switch
              label="主 API 额度耗尽 / 429 时自动退化至 agy"
              description="当本地代理返回 429 / 402 / usage limit 时自动退化至短驻无头 agy（硬禁 MCP 与命令，统一覆盖后台学习、识图与 A_Memorix 记忆提取），冷却到期后自动切回主 API"
              checked={fallbackEnabled}
              onChange={(v) => {
                setFallbackEnabled(v)
                setIsDirty(true)
              }}
            />
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Field label="后台退化模型（agy）">
                <Select
                  value={fallbackModel}
                  onChange={(e) => {
                    setFallbackModel(e.target.value)
                    setIsDirty(true)
                  }}
                >
                  {modelSelectOptions.map((opt) => (
                    <option key={`fb-${opt.id}`} value={opt.id}>
                      {opt.name} ({opt.id})
                    </option>
                  ))}
                </Select>
              </Field>
              <Field label="退化冷却时长（分钟）" hint="到期后自动重新探测主 API">
                <Input
                  type="number"
                  min={1}
                  max={1440}
                  value={fallbackCooldownMin}
                  onChange={(e) => {
                    setFallbackCooldownMin(e.target.value)
                    setIsDirty(true)
                  }}
                />
              </Field>
            </div>

            {fallback?.active ? (
              <div className="flex flex-col gap-2 rounded-lg border border-[var(--warn)]/40 bg-[var(--warn-soft)] p-3 text-xs">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="flex items-center gap-1.5 font-medium text-[var(--warn)]">
                    <ShieldAlert className="h-4 w-4" />
                    当前处于配额退化期（剩余约 {Math.ceil((fallback.remaining_seconds || 0) / 60)} 分钟，已退化完成{' '}
                    {fallback.fallback_completed_count} 条任务）
                  </span>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={busyAction !== null}
                    onClick={resetFallback}
                  >
                    立即尝试恢复主 API
                  </Button>
                </div>
                {fallback.active_providers && fallback.active_providers.length > 0 && (
                  <div className="text-[var(--muted)]">冷却供应商：{fallback.active_providers.join('、')}</div>
                )}
                {fallback.reason && <div className="break-all text-[var(--muted)]">触发原因：{fallback.reason}</div>}
              </div>
            ) : (
              <div className="text-xs text-[var(--muted)]">
                历史退化完成任务数：<span className="font-mono">{fallback?.fallback_completed_count ?? 0}</span>
              </div>
            )}
          </div>
        </div>
      </Card>

      {/* Per-Channel Live Table */}
      <Card className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="m-0 text-sm font-semibold">各频道无头值守实时状态</h3>
          <span className="text-xs text-[var(--muted)]">
            静默期间不启动聊天子进程，收到首条真实消息才按需拉起
          </span>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                <th className="py-2 pr-3 font-medium">聊天会话</th>
                <th className="py-2 pr-3 font-medium">运行状态</th>
                <th className="py-2 pr-3 font-medium">进程轮次</th>
                <th className="py-2 pr-3 font-medium">当前上下文</th>
                <th className="py-2 pr-3 font-medium">累计 Token / 缓存命中</th>
                <th className="py-2 pr-3 font-medium">最近回复</th>
                <th className="py-2 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border)]">
              {channels.map((ch) => {
                const stBadge = channelStateBadge(ch.state)
                return (
                  <tr key={ch.session_id}>
                    <td className="py-2.5 pr-3">
                      <div className="font-medium text-[var(--text)]">{ch.display_name}</div>
                      <div className="text-[11px] text-[var(--muted)]">
                        {ch.chat_type === 'private' ? '私聊' : '群聊'} · 空闲轮询 {ch.idle_polls} 次
                      </div>
                    </td>
                    <td className="py-2.5 pr-3">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone={stBadge.tone}>{stBadge.label}</Badge>
                        {ch.agy_running && <Badge tone="default">进程常驻</Badge>}
                        {ch.soft_rotate_pending && <Badge tone="warn">待冷场换新</Badge>}
                      </div>
                      {ch.last_error && (
                        <div className="mt-1 max-w-xs truncate text-[11px] text-[var(--danger)]" title={ch.last_error}>
                          {ch.last_error}
                        </div>
                      )}
                    </td>
                    <td className="py-2.5 pr-3 font-mono">
                      {ch.turns_in_session} /{' '}
                      {(bridge?.max_turns_per_session ?? 0) > 0 ? bridge?.max_turns_per_session : '不限'}
                      <div className="text-[11px] text-[var(--muted)]">
                        总 {ch.turns_total} · 换新 {ch.rotations}
                      </div>
                    </td>
                    <td className="py-2.5 pr-3 font-mono">
                      <div>
                        {fmtTokens(ch.last_context_tokens)} / {fmtTokens(bridge?.max_context_tokens ?? 350000)}
                      </div>
                      {(bridge?.soft_rotate_context_tokens ?? 0) > 0 && (
                        <div className="text-[11px] text-[var(--muted)]">
                          软阈值 {fmtTokens(bridge?.soft_rotate_context_tokens ?? 220000)}
                        </div>
                      )}
                    </td>
                    <td className="py-2.5 pr-3 font-mono">
                      <div>
                        新 {fmtTokens(ch.cum_input_tokens)} · 缓 {fmtTokens(ch.cum_cache_read_tokens)}
                      </div>
                      <div className="text-[11px] text-[var(--ok)]">
                        命中 {((ch.cache_hit_rate ?? 0) * 100).toFixed(1)}% · 输出 {fmtTokens(ch.cum_output_tokens)}
                      </div>
                    </td>
                    <td className="py-2.5 pr-3 text-[var(--muted)]">
                      {ch.last_turn_at ? fmtTime(ch.last_turn_at) : '尚未触发'}
                    </td>
                    <td className="space-x-1 whitespace-nowrap py-2.5 text-right">
                      <Button size="sm" variant="ghost" onClick={() => setDetailSession(ch.session_id)}>
                        轮次明细
                      </Button>
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={!bridge?.running || busyAction !== null}
                        onClick={() => rotateChannel(ch.session_id, ch.display_name)}
                      >
                        <RotateCw className="h-3.5 w-3.5" /> 换新
                      </Button>
                    </td>
                  </tr>
                )
              })}
              {channels.length === 0 && (
                <tr>
                  <td colSpan={7} className="py-6 text-center text-[var(--muted)]">
                    {bridge?.running
                      ? '正在连接 Silica 并自动发现活跃 Focus 频道...'
                      : '内置无头桥接器尚未启动；开启上方开关保存或点击「启动值守」即可自动发现并接管频道。'}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </Card>
      {detailChannel && <TurnHistory channel={detailChannel} onClose={() => setDetailSession('')} />}
    </div>
  )
}
