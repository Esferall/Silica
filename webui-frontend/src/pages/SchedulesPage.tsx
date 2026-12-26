import { useCallback, useEffect, useMemo, useState } from 'react'
import { Clock, RefreshCw, Trash2 } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime, formatSessionLabel } from '@/lib/api'
import { Badge, Button, Card, Select, Switch } from '@/components/ui/Primitives'
import type { SessionSummary } from '@/types/api'

interface ScheduleItem {
  todo_id: string
  session_id: string
  session_name: string
  creator_user_id?: string
  creator_name?: string
  text: string
  due_at: number
  due_at_local?: string | null
  status: 'pending' | 'triggered' | 'done' | 'cancelled' | 'failed'
  revision: number
  error_message: string
  created_at: number
  updated_at: number
}

type StatusFilter = 'all' | ScheduleItem['status']

const STATUS_META: Record<
  ScheduleItem['status'],
  { label: string; tone: 'accent' | 'ok' | 'danger' | 'default' }
> = {
  pending: { label: '待触发', tone: 'accent' },
  triggered: { label: '已触发', tone: 'ok' },
  done: { label: '已完成', tone: 'ok' },
  cancelled: { label: '已取消', tone: 'default' },
  failed: { label: '失败', tone: 'danger' },
}

export function SchedulesPage() {
  const { config, saveConfigPatch, toast } = useApp()
  const [schedules, setSchedules] = useState<ScheduleItem[]>([])
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [sessionFilter, setSessionFilter] = useState('')
  const [loading, setLoading] = useState(false)
  const [busyId, setBusyId] = useState('')
  const [toggling, setToggling] = useState(false)

  const enabled = config?.modules?.schedule_enabled ?? true

  const loadSchedules = useCallback(async () => {
    setLoading(true)
    try {
      const qs = sessionFilter ? `?session_id=${encodeURIComponent(sessionFilter)}` : ''
      const res = await apiRequest<{ schedules: ScheduleItem[] }>(`/api/modules/schedules${qs}`)
      setSchedules(res.schedules || [])
    } catch (err) {
      toast(`加载定时日程失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setLoading(false)
    }
  }, [sessionFilter, toast])

  useEffect(() => {
    void loadSchedules()
  }, [loadSchedules])

  useEffect(() => {
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [])

  const realSessions = useMemo(
    () => sessions.filter((s) => !s.session_id.startsWith('internal:')),
    [sessions],
  )

  const resolveChatName = useCallback(
    (sid: string) => {
      const found = sessions.find((s) => s.session_id === sid)
      return found ? formatSessionLabel(found, sessions) : sid
    },
    [sessions],
  )

  const handleToggleEnabled = async (next: boolean) => {
    setToggling(true)
    try {
      await saveConfigPatch(
        { modules: { schedule_enabled: next } },
        next ? '已启用定时日程提醒' : '已关闭定时日程提醒',
      )
    } catch (err) {
      toast(`切换状态失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setToggling(false)
    }
  }

  const handleCancel = async (todoId: string) => {
    if (!window.confirm('确认取消该定时提醒？')) return
    setBusyId(todoId)
    try {
      await apiRequest(`/api/modules/schedules/${encodeURIComponent(todoId)}`, { method: 'DELETE' })
      toast('已取消定时提醒', 'ok')
      await loadSchedules()
    } catch (err) {
      toast(`取消失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyId('')
    }
  }

  const counts = useMemo(() => {
    let pending = 0
    let done = 0
    let failed = 0
    for (const s of schedules) {
      if (s.status === 'pending') pending += 1
      else if (s.status === 'triggered' || s.status === 'done') done += 1
      else if (s.status === 'failed') failed += 1
    }
    return { total: schedules.length, pending, done, failed }
  }, [schedules])

  const filtered = useMemo(() => {
    if (statusFilter === 'all') return schedules
    return schedules.filter((item) => item.status === statusFilter)
  }, [schedules, statusFilter])

  const filterTabs: Array<{ id: StatusFilter; label: string }> = [
    { id: 'all', label: `全部 (${schedules.length})` },
    { id: 'pending', label: `待触发 (${counts.pending})` },
    { id: 'triggered', label: '已触发' },
    { id: 'done', label: '已完成' },
    { id: 'cancelled', label: '已取消' },
    { id: 'failed', label: '失败' },
  ]

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="m-0 flex items-center gap-2 text-xl font-semibold">
              <Clock className="h-5 w-5 text-[var(--accent)]" /> 定时日程
            </h2>
            <Badge tone={enabled ? 'ok' : 'default'}>{enabled ? '已启用' : '未启用'}</Badge>
          </div>
          <p className="mt-1 text-sm text-[var(--muted)]">
            管理主脑通过 MCP <code className="font-mono">schedule</code> 工具创建的持久化提醒任务，到期自动唤醒对应聊天流。
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-3">
          <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-1.5">
            <Switch
              label="启用定时日程"
              checked={enabled}
              disabled={toggling}
              onChange={(v) => void handleToggleEnabled(v)}
            />
          </div>
          <Button size="sm" variant="secondary" disabled={loading} onClick={() => void loadSchedules()}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新
          </Button>
        </div>
      </div>

      {/* Filter Toolbar */}
      <Card className="flex flex-wrap items-center justify-between gap-3 py-3">
        <div className="flex flex-wrap items-center gap-1.5">
          {filterTabs.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setStatusFilter(t.id)}
              className={`rounded-full border px-3 py-1 text-xs transition cursor-pointer ${
                statusFilter === t.id
                  ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)] font-medium'
                  : 'border-[var(--border)] bg-[var(--bg)] text-[var(--text-secondary)] hover:border-[var(--accent)]'
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>

        <Select
          className="max-w-[240px] py-1.5 text-xs"
          value={sessionFilter}
          onChange={(e) => setSessionFilter(e.target.value)}
        >
          <option value="">全部聊天会话</option>
          {realSessions.map((s) => (
            <option key={s.session_id} value={s.session_id}>
              {formatSessionLabel(s, sessions)}
            </option>
          ))}
        </Select>
      </Card>

      {/* Schedule List */}
      <Card className="flex flex-col gap-3">
        <div className="flex items-center justify-between border-b border-[var(--border)] pb-2 text-sm font-semibold">
          <span>定时提醒任务队列 ({filtered.length})</span>
          <span className="text-xs font-normal text-[var(--muted)]">
            待触发 {counts.pending} · 已完成/触发 {counts.done}
            {counts.failed > 0 ? ` · 失败 ${counts.failed}` : ''}
          </span>
        </div>

        {filtered.length === 0 ? (
          <div className="py-12 text-center text-xs text-[var(--muted)]">
            {schedules.length === 0
              ? '暂无定时提醒记录。启用后，主脑可在聊天中按需创建、修改或取消定时提醒。'
              : '当前筛选条件下暂无匹配任务。'}
          </div>
        ) : (
          <div className="flex flex-col gap-2">
            {filtered.map((item) => {
              const meta = STATUS_META[item.status] ?? { label: item.status, tone: 'default' as const }
              const chatName =
                item.session_name && item.session_name !== item.session_id
                  ? item.session_name
                  : resolveChatName(item.session_id)
              return (
                <div
                  key={item.todo_id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3.5 py-2.5 text-xs"
                >
                  <div className="flex min-w-0 flex-1 flex-col gap-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="font-semibold text-[var(--text)]">{chatName}</span>
                      <Badge tone={meta.tone}>{meta.label}</Badge>
                      {(item.creator_name || item.creator_user_id) && (
                        <Badge tone="default">
                          发起人：{item.creator_name || item.creator_user_id}
                          {item.creator_name && item.creator_user_id ? ` (${item.creator_user_id})` : ''}
                        </Badge>
                      )}
                      <span className="font-mono text-[11px] text-[var(--muted)]">
                        到期：{fmtTime(item.due_at)} · #{item.todo_id}
                      </span>
                    </div>
                    <div className="text-[var(--text-secondary)]">{item.text}</div>
                    {item.error_message && (
                      <div className="text-[11px] text-[var(--danger)]">{item.error_message}</div>
                    )}
                  </div>
                  {item.status === 'pending' && (
                    <Button
                      size="sm"
                      variant="ghost"
                      disabled={busyId === item.todo_id}
                      onClick={() => void handleCancel(item.todo_id)}
                    >
                      <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" /> 取消
                    </Button>
                  )}
                </div>
              )
            })}
          </div>
        )}
      </Card>
    </div>
  )
}
