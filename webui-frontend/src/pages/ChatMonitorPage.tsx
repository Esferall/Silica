import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Activity,
  ArrowDown,
  ChevronDown,
  ChevronRight,
  ChevronUp,
  Clock,
  MessageSquare,
  RefreshCw,
  Settings,
  Trash2,
} from 'lucide-react'
import { AgentConversation } from './AgentConversation'
import { SessionSimulation } from './SessionSimulation'
import { useApp } from '@/context/AppContext'
import { useAutoScroll } from '@/hooks/useAutoScroll'
import { apiRequest, fmtShortTime, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  FolderTabs,
  SearchInput,
  Select,
  StatusLight,
} from '@/components/ui/Primitives'
import type { MonitorChatItem, MonitorTimelineResponse, MonitorTraceItem } from '@/types/api'

type MonitorViewTab = 'chat' | 'traces' | 'global' | 'simulate' | 'agent'

const STAGE_LABELS: Record<string, { label: string; tone: 'default' | 'ok' | 'warn' | 'danger' | 'accent' }> = {
  wait_events: { label: '派发批次', tone: 'default' },
  plan_reply: { label: '回复决策', tone: 'accent' },
  stage_batch_notes: { label: '局势批注', tone: 'accent' },
  execute_reply: { label: '执行发送', tone: 'ok' },
  send_and_wait: { label: '两阶段发送', tone: 'ok' },
  schedule: { label: '定时日程', tone: 'warn' },
  recall_message: { label: '撤回消息', tone: 'warn' },
  clear_context: { label: '清理边界', tone: 'danger' },
}

function fmtLatency(ms: number | null): string {
  if (ms === null || ms === undefined) return ''
  if (ms < 1000) return `${ms} ms`
  return `${(ms / 1000).toFixed(2)} s`
}

function MediaItemPreview({
  item,
}: {
  item: { is_emoji?: boolean; summary?: string; sha256?: string }
}) {
  const [imgFailed, setImgFailed] = useState(false)
  if (item.is_emoji && item.sha256 && !imgFailed) {
    return (
      <img
        src={`/api/emojis/${encodeURIComponent(item.sha256)}/file`}
        alt={item.summary || '表情包'}
        title={item.summary ? `表情包：${item.summary}` : '表情包'}
        onError={() => setImgFailed(true)}
        className="h-14 w-14 rounded-lg border border-[var(--border)] bg-[var(--surface)] object-contain p-0.5"
      />
    )
  }
  return (
    <Badge tone="default">
      {item.is_emoji ? '表情包' : '图片'}
      {item.summary ? `: ${item.summary}` : ''}
    </Badge>
  )
}

function TraceCard({
  trace,
  showChatName,
}: {
  trace: MonitorTraceItem
  showChatName?: boolean
}) {
  const [open, setOpen] = useState(false)
  const meta = STAGE_LABELS[trace.stage] || { label: trace.stage, tone: 'default' as const }
  const actionTone =
    trace.action === 'error'
      ? 'danger'
      : trace.action === 'sent' || trace.action === 'reply'
        ? 'ok'
        : trace.action === 'silence' || trace.action === 'wait'
          ? 'warn'
          : 'default'

  return (
    <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <Badge tone={meta.tone}>{meta.label}</Badge>
          {trace.action && <Badge tone={actionTone}>{trace.action}</Badge>}
          {showChatName && <span className="font-medium text-[var(--text)]">{trace.display_name}</span>}
          {trace.latency_ms !== null && (
            <Badge tone={trace.latency_ms > 15000 ? 'warn' : 'default'}>
              <Clock className="h-3 w-3" /> {fmtLatency(trace.latency_ms)}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-2 text-[11px] text-[var(--muted)]">
          <span title={fmtTime(trace.created_at)}>{fmtShortTime(trace.created_at)}</span>
          <button
            type="button"
            onClick={() => setOpen((v) => !v)}
            className="inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[var(--text-secondary)] hover:bg-[var(--surface-alt)] cursor-pointer"
          >
            {open ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            详情
          </button>
        </div>
      </div>
      <div className="mt-1.5 whitespace-pre-wrap break-words text-[var(--text)]">{trace.summary || '(无摘要)'}</div>
      {open && (
        <pre className="mt-2 max-h-64 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2.5 font-mono text-[11px] text-[var(--text-secondary)]">
          {JSON.stringify(
            {
              batch_id: trace.batch_id || undefined,
              plan_id: trace.plan_id || undefined,
              grant_id: trace.grant_id || undefined,
              ...trace.detail,
            },
            null,
            2
          )}
        </pre>
      )}
    </div>
  )
}

export function ChatMonitorPage() {
  const { config, status, toast } = useApp()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()

  const rawView = searchParams.get('view')
  const viewTab: MonitorViewTab = rawView === 'traces' || rawView === 'global' || rawView === 'simulate' || rawView === 'agent' ? rawView : 'chat'
  const isConversation = viewTab === 'simulate' || viewTab === 'agent'
  const stageFilter = searchParams.get('stage') || ''
  const urlChat = searchParams.get('chat') || ''

  const [chats, setChats] = useState<MonitorChatItem[]>([])
  const [traceEnabled, setTraceEnabled] = useState(true)
  const [selectedSid, setSelectedSid] = useState(urlChat)
  const [msgLimit, setMsgLimit] = useState(80)
  const [loadedTimeline, setTimeline] = useState<MonitorTimelineResponse | null>(null)
  const timeline = loadedTimeline?.chat.session_id === selectedSid ? loadedTimeline : null
  const [globalTraces, setGlobalTraces] = useState<MonitorTraceItem[]>([])
  const [chatSearch, setChatSearch] = useState('')
  const [chatTypeFilter, setChatTypeFilter] = useState<'all' | 'group' | 'private'>('all')
  const [refreshSeconds, setRefreshSeconds] = useState<number>(3)
  const [loading, setLoading] = useState(false)
  const [pollError, setPollError] = useState('')

  const updateQuery = useCallback(
    (patch: Record<string, string>) => {
      const next = new URLSearchParams(searchParams)
      Object.entries(patch).forEach(([k, v]) => {
        if (v) next.set(k, v)
        else next.delete(k)
      })
      setSearchParams(next, { replace: true })
    },
    [searchParams, setSearchParams]
  )

  const setViewTab = (next: MonitorViewTab) => updateQuery({ view: next })
  const setStageFilter = (next: string) => updateQuery({ stage: next })

  const selectChat = (sid: string) => {
    setSelectedSid(sid)
    setMsgLimit(80)
    updateQuery({ chat: sid, ...(viewTab === 'global' ? { view: 'chat' } : {}) })
  }

  useEffect(() => {
    if (urlChat && urlChat !== selectedSid) {
      setSelectedSid(urlChat)
      setMsgLimit(80)
    }
  }, [urlChat, selectedSid])

  const loadChats = useCallback(async () => {
    const res = await apiRequest<{
      ok: boolean
      save_reasoning_trace: boolean
      items: MonitorChatItem[]
    }>('/api/monitor/chats?limit=150')
    setTraceEnabled(Boolean(res.save_reasoning_trace))
    const items = res.items || []
    setChats(items)
    setSelectedSid((prev) => {
      if (isConversation) return prev || urlChat || items[0]?.session_id || ''
      if (prev && items.some((c) => c.session_id === prev)) return prev
      if (urlChat && items.some((c) => c.session_id === urlChat)) return urlChat
      return items[0]?.session_id || ''
    })
  }, [urlChat, isConversation])

  const loadTimeline = useCallback(async (sid: string, limit: number) => {
    if (!sid) {
      setTimeline(null)
      return
    }
    const res = await apiRequest<MonitorTimelineResponse>(
      `/api/monitor/chats/${encodeURIComponent(sid)}/timeline?limit=${limit}&trace_limit=80`
    )
    setTimeline(res)
  }, [])

  const loadGlobalTraces = useCallback(async () => {
    const qs = new URLSearchParams({ limit: '120' })
    if (stageFilter) qs.set('stage', stageFilter)
    const res = await apiRequest<{ ok: boolean; items: MonitorTraceItem[] }>(
      `/api/monitor/traces?${qs.toString()}`
    )
    setGlobalTraces(res.items || [])
  }, [stageFilter])

  const refreshAll = useCallback(
    async (manual = false) => {
      if (manual) setLoading(true)
      try {
        await loadChats()
        if (viewTab === 'global') {
          await loadGlobalTraces()
        } else if (!isConversation && selectedSid) {
          await loadTimeline(selectedSid, msgLimit)
        }
        setPollError('')
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err)
        setPollError(msg)
        if (manual) toast(msg, 'error')
      } finally {
        if (manual) setLoading(false)
      }
    },
    [loadChats, loadGlobalTraces, loadTimeline, msgLimit, selectedSid, toast, viewTab, isConversation]
  )

  useEffect(() => {
    loadChats().catch((err) => setPollError(err instanceof Error ? err.message : String(err)))
  }, [loadChats])

  useEffect(() => {
    if (viewTab === 'global') {
      loadGlobalTraces().catch((err) => setPollError(err instanceof Error ? err.message : String(err)))
    } else if (!isConversation && selectedSid) {
      loadTimeline(selectedSid, msgLimit).catch((err) => setPollError(err instanceof Error ? err.message : String(err)))
    }
  }, [selectedSid, msgLimit, viewTab, loadTimeline, loadGlobalTraces, isConversation])

  useEffect(() => {
    if (refreshSeconds <= 0) return
    const tick = () => {
      if (document.hidden) return
      refreshAll(false)
    }
    const id = window.setInterval(tick, refreshSeconds * 1000)
    const onVis = () => {
      if (!document.hidden) refreshAll(false)
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(id)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [refreshSeconds, refreshAll])

  const filteredChats = useMemo(() => {
    const kw = chatSearch.trim().toLowerCase()
    return chats.filter((c) => {
      if (chatTypeFilter !== 'all' && c.chat_type !== chatTypeFilter) return false
      if (kw && !c.display_name.toLowerCase().includes(kw) && !c.target_id.includes(kw)) return false
      return true
    })
  }, [chats, chatSearch, chatTypeFilter])

  const filteredSessionTraces = useMemo(() => {
    const items = timeline?.traces || []
    if (!stageFilter) return [...items].reverse()
    return [...items].reverse().filter((t) => t.stage === stageFilter)
  }, [timeline, stageFilter])

  const messages = timeline?.messages || []
  const lastMsg = messages[messages.length - 1]
  const {
    containerRef: chatScrollRef,
    isAtBottom,
    unseenCount,
    onScroll: onChatScroll,
    scrollToBottom,
  } = useAutoScroll<HTMLDivElement>({
    itemCount: messages.length,
    lastItemKey: lastMsg ? `${lastMsg.id}|${lastMsg.recalled ? 1 : 0}` : 'empty',
    resetKey: `${selectedSid}|${viewTab === 'chat' ? 'chat' : 'other'}`,
    enabled: viewTab === 'chat',
  })

  const selectedChatMeta = chats.find((c) => c.session_id === selectedSid) || null
  const latestTrace = timeline?.traces?.[timeline.traces.length - 1] || null
  const watchdog = status?.watchdog

  const handleClearTraces = async (sid?: string) => {
    const label = sid ? `会话「${selectedChatMeta?.display_name || sid}」的` : '全部'
    if (!window.confirm(`确认清空${label}决策与耗时追踪记录？`)) return
    try {
      const qs = sid ? `?session_id=${encodeURIComponent(sid)}` : ''
      const res = await apiRequest<{ ok: boolean; deleted: number }>(`/api/monitor/traces${qs}`, {
        method: 'DELETE',
      })
      toast(`已清空 ${res.deleted} 条追踪记录`, 'ok')
      await refreshAll(true)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <Activity className="h-5 w-5 text-[var(--accent)]" />
            <h2 className="m-0 text-xl font-semibold">对话监控与决策追踪</h2>
          </div>
          <p className="mt-1 text-sm text-[var(--muted)]">
            实时查看各聊天流的收发气泡、防抖/动态门控状态，以及零额外 LLM 开销的派发、规划与发送耗时链路。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          {pollError && <Badge tone="danger">同步异常</Badge>}
          <Badge tone={traceEnabled ? 'ok' : 'warn'}>
            <StatusLight state={traceEnabled ? 'ok' : 'off'} />
            {traceEnabled ? '追踪已开启' : '追踪已关闭'}
          </Badge>
          {watchdog && (
            <Badge tone={watchdog.lag_count > 0 ? 'warn' : 'ok'}>
              <StatusLight state={watchdog.enabled ? (watchdog.lag_count > 0 ? 'warn' : 'ok') : 'off'} />
              {watchdog.enabled
                ? watchdog.lag_count > 0
                  ? `循环卡顿 ${watchdog.lag_count} 次 (峰值 ${watchdog.max_lag_seconds}s)`
                  : '事件循环正常'
                : '看门狗已关闭'}
            </Badge>
          )}
          <Select
            className="!w-auto py-1.5 text-xs"
            value={String(refreshSeconds)}
            onChange={(e) => setRefreshSeconds(Number(e.target.value))}
          >
            <option value="2">每 2 秒刷新</option>
            <option value="3">每 3 秒刷新</option>
            <option value="5">每 5 秒刷新</option>
            <option value="0">手动刷新</option>
          </Select>
          <Button size="sm" variant="secondary" disabled={loading} onClick={() => refreshAll(true)}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新
          </Button>
        </div>
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* Left Sidebar: Active Chat List */}
        <Card className="flex h-56 min-w-0 flex-col gap-3 lg:col-span-4 lg:h-[75vh]">
          <div className="flex items-center gap-2">
            <SearchInput
              className="flex-1"
              value={chatSearch}
              onChange={setChatSearch}
              placeholder="搜索群名称或私聊好友..."
            />
            <Select
              className="!w-20 shrink-0 py-1.5 text-xs"
              value={chatTypeFilter}
              onChange={(e) => setChatTypeFilter(e.target.value as 'all' | 'group' | 'private')}
            >
              <option value="all">全部</option>
              <option value="group">群聊</option>
              <option value="private">私聊</option>
            </Select>
          </div>

          <div className="flex-1 overflow-y-auto pr-1 flex flex-col gap-1.5">
            {filteredChats.map((chat) => {
              const active = chat.session_id === selectedSid
              return (
                <button
                  key={chat.session_id}
                  type="button"
                  onClick={() => selectChat(chat.session_id)}
                  className={`flex flex-col gap-1 rounded-xl border p-2.5 text-left transition cursor-pointer ${
                    active
                      ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
                      : 'border-[var(--border)] bg-[var(--bg)] hover:border-[var(--accent)]/50'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="truncate text-sm font-medium text-[var(--text)]">
                      {chat.display_name}
                    </span>
                    <div className="flex shrink-0 items-center gap-1">
                      <Badge tone={chat.chat_type === 'group' ? 'accent' : 'default'}>
                        {chat.chat_type === 'group' ? '群聊' : '私聊'}
                      </Badge>
                      {chat.trace_count > 0 && <Badge tone="default">{chat.trace_count}</Badge>}
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-1">
                    {chat.paused && <Badge tone="danger">已暂停</Badge>}
                    {chat.lightweight_mode && <Badge tone="default">轻量化</Badge>}
                    {chat.debouncing && <Badge tone="warn">防抖中 ({chat.pending_count})</Badge>}
                    {chat.gated_count > 0 && <Badge tone="warn">门控攒批 {chat.gated_count}</Badge>}
                    {chat.backoff_remaining_s > 0 && (
                      <Badge tone="warn">退避 {chat.backoff_remaining_s.toFixed(0)}s</Badge>
                    )}
                    {chat.wait_remaining_s > 0 && (
                      <Badge tone="warn">等待 {chat.wait_remaining_s.toFixed(0)}s</Badge>
                    )}
                  </div>

                  {chat.last_message_preview && (
                    <div className="truncate text-[11px] text-[var(--muted)]">
                      {chat.last_message_preview}
                    </div>
                  )}
                  <div className="flex items-center justify-between text-[10px] text-[var(--muted)]">
                    <span>{chat.focus_group_name || '未绑定 Focus 组'}</span>
                    <span title={fmtTime(chat.last_message_at)}>{fmtShortTime(chat.last_message_at)}</span>
                  </div>
                </button>
              )
            })}
            {filteredChats.length === 0 && (
              <div className="py-12 text-center text-xs text-[var(--muted)]">暂无匹配的聊天会话</div>
            )}
          </div>
        </Card>

        {/* Right Panel: Chat Stream + Reasoning Traces */}
        <Card className="flex h-[75vh] min-h-[540px] min-w-0 flex-col gap-3 lg:col-span-8">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0">
              <div className="flex items-center gap-2">
                <MessageSquare className="h-4 w-4 text-[var(--accent)]" />
                <span className="truncate text-sm font-semibold">
                  {viewTab === 'global'
                    ? '全局决策与耗时追踪'
                    : selectedChatMeta?.display_name || timeline?.chat.display_name || '请选择左侧会话'}
                </span>
                {viewTab !== 'global' && selectedChatMeta?.focus_group_name && (
                  <Badge tone="default">{selectedChatMeta.focus_group_name}</Badge>
                )}
              </div>
              {viewTab !== 'global' && selectedChatMeta?.last_gate_detail && (
                <div className="mt-0.5 truncate text-[11px] text-[var(--muted)]">
                  最近门控：{selectedChatMeta.last_gate_detail}
                </div>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              {viewTab !== 'global' && selectedSid && (
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() =>
                    navigate(`/chat-management?tab=streams&open=${encodeURIComponent(selectedSid)}`)
                  }
                >
                  <Settings className="h-3.5 w-3.5" /> 聊天设置
                </Button>
              )}
              {(viewTab === 'global' || viewTab === 'traces') && (
                <Select
                  className="!w-32 py-1 text-xs"
                  value={stageFilter}
                  onChange={(e) => setStageFilter(e.target.value)}
                >
                  <option value="">全部阶段</option>
                  {Object.entries(STAGE_LABELS).map(([k, v]) => (
                    <option key={k} value={k}>
                      {v.label}
                    </option>
                  ))}
                </Select>
              )}
              {!isConversation && (viewTab === 'global' || selectedSid) && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => handleClearTraces(viewTab === 'global' ? undefined : selectedSid)}
                >
                  <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                  {viewTab === 'global' ? '清空全部追踪' : '清空本聊追踪'}
                </Button>
              )}
            </div>
          </div>

          <FolderTabs
            active={viewTab}
            onChange={setViewTab}
            tabs={[
              { id: 'chat', label: '实时对话流', badge: messages.length },
              { id: 'agent', label: 'Agent 对话' },
              { id: 'simulate', label: '模拟对话' },
              { id: 'traces', label: '本聊决策追踪', badge: timeline?.traces.length },
              { id: 'global', label: '全局追踪流', badge: globalTraces.length || undefined },
            ]}
          />

          {isConversation && !selectedChatMeta && (
            <p className="py-10 text-center text-sm text-[var(--muted)]">请先在左侧选择会话。</p>
          )}
          {viewTab === 'simulate' && selectedChatMeta && (
            <SessionSimulation key={selectedChatMeta.session_id} sessionId={selectedChatMeta.session_id} />
          )}
          {viewTab === 'agent' && selectedChatMeta && (
            <AgentConversation chat={selectedChatMeta} bridge={config?.bridge} />
          )}

          {viewTab === 'chat' && (
            <div className="relative flex min-h-0 flex-1 flex-col gap-2">
              {latestTrace && (
                <button
                  type="button"
                  title="点击查看本聊完整决策与耗时追踪"
                  onClick={() => setViewTab('traces')}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-1.5 text-left text-xs transition hover:border-[var(--accent)] cursor-pointer"
                >
                  <div className="flex min-w-0 flex-1 items-center gap-2">
                    <Badge tone={STAGE_LABELS[latestTrace.stage]?.tone || 'default'}>
                      {STAGE_LABELS[latestTrace.stage]?.label || latestTrace.stage}
                    </Badge>
                    <span className="truncate text-[var(--text-secondary)]">{latestTrace.summary}</span>
                  </div>
                  <div className="flex shrink-0 items-center gap-2 text-[11px] text-[var(--muted)]">
                    {latestTrace.latency_ms !== null && (
                      <Badge tone="accent">{fmtLatency(latestTrace.latency_ms)}</Badge>
                    )}
                    <span title={fmtTime(latestTrace.created_at)}>{fmtShortTime(latestTrace.created_at)}</span>
                  </div>
                </button>
              )}

              <div
                ref={chatScrollRef}
                onScroll={onChatScroll}
                className="flex-1 overflow-y-auto pr-1 flex flex-col gap-2"
              >
                {messages.length >= msgLimit && msgLimit < 200 && (
                  <div className="flex justify-center py-1">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => setMsgLimit((n) => Math.min(200, n + 80))}
                    >
                      <ChevronUp className="h-3.5 w-3.5" /> 加载更早消息（当前显示最近 {msgLimit} 条）
                    </Button>
                  </div>
                )}

                {messages.map((msg) => {
                  if (msg.clear_context_marker) {
                    return (
                      <div key={msg.id} className="my-1 flex items-center gap-2 text-[11px] text-[var(--muted)]">
                        <div className="h-px flex-1 bg-[var(--border)]" />
                        <Badge tone="danger">/clear 上下文截断边界 · {fmtShortTime(msg.timestamp)}</Badge>
                        <div className="h-px flex-1 bg-[var(--border)]" />
                      </div>
                    )
                  }
                  if (msg.is_notify || msg.event_kind === 'recall') {
                    return (
                      <div
                        key={msg.id}
                        className="text-center text-[11px] text-[var(--muted)]"
                        title={fmtTime(msg.timestamp)}
                      >
                        {msg.sender_name}: {msg.text || `[${msg.event_kind}]`} · {fmtShortTime(msg.timestamp)}
                      </div>
                    )
                  }
                  return (
                    <div
                      key={msg.id}
                      className={`flex flex-col ${msg.is_self ? 'items-end' : 'items-start'}`}
                    >
                      <div className="mb-0.5 flex items-center gap-1.5 text-[11px] text-[var(--muted)]">
                        <span className="font-medium text-[var(--text-secondary)]">
                          {msg.is_self ? (config?.personality.nickname || 'Bot') : msg.sender_name}
                        </span>
                        {msg.is_at_bot && <Badge tone="accent">@Bot</Badge>}
                        {msg.recalled && <Badge tone="danger">已撤回</Badge>}
                        {msg.reply_to_msg_id && <Badge tone="default">引用回复</Badge>}
                        <span title={fmtTime(msg.timestamp)}>{fmtShortTime(msg.timestamp)}</span>
                      </div>
                      <div
                        className={`max-w-[82%] rounded-2xl border px-3 py-2 text-sm whitespace-pre-wrap break-words ${
                          msg.is_self
                            ? 'border-[var(--accent)]/40 bg-[var(--accent-soft)] text-[var(--text)]'
                            : 'border-[var(--border)] bg-[var(--bg)] text-[var(--text)]'
                        } ${msg.recalled ? 'opacity-60 line-through' : ''}`}
                      >
                        {msg.text || `[${msg.event_kind}]`}
                        {msg.media && msg.media.length > 0 && (
                          <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                            {msg.media.map((m, idx) => (
                              <MediaItemPreview key={`${msg.id}-m-${idx}`} item={m} />
                            ))}
                          </div>
                        )}
                      </div>
                    </div>
                  )
                })}
                {messages.length === 0 && (
                  <div className="py-12 text-center text-xs text-[var(--muted)]">
                    当前会话暂无消息记录
                  </div>
                )}
              </div>

              {!isAtBottom && messages.length > 0 && (
                <button
                  type="button"
                  onClick={() => scrollToBottom('smooth')}
                  className="absolute right-4 bottom-3 inline-flex items-center gap-1.5 rounded-full border border-[var(--accent)]/50 bg-[var(--surface)]/95 px-3 py-1.5 text-xs font-medium text-[var(--accent)] shadow-md backdrop-blur hover:bg-[var(--accent)] hover:text-white transition cursor-pointer"
                >
                  <ArrowDown className="h-3.5 w-3.5" />
                  {unseenCount > 0 ? `${unseenCount} 条新消息 · 回到底部` : '回到底部'}
                </button>
              )}
            </div>
          )}

          {viewTab === 'traces' && (
            <div className="flex-1 overflow-y-auto pr-1 flex flex-col gap-2">
              {filteredSessionTraces.map((tr) => (
                <TraceCard key={tr.id} trace={tr} />
              ))}
              {filteredSessionTraces.length === 0 && (
                <div className="py-12 text-center text-xs text-[var(--muted)]">
                  该会话暂无决策追踪记录（在「Bot 设置 → 调试与系统」确认已开启追踪）
                </div>
              )}
            </div>
          )}

          {viewTab === 'global' && (
            <div className="flex-1 overflow-y-auto pr-1 flex flex-col gap-2">
              {globalTraces.map((tr) => (
                <TraceCard key={tr.id} trace={tr} showChatName />
              ))}
              {globalTraces.length === 0 && (
                <div className="py-12 text-center text-xs text-[var(--muted)]">
                  暂无全局决策追踪记录
                </div>
              )}
            </div>
          )}
        </Card>
      </div>
    </div>
  )
}
