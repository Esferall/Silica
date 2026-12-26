import { useCallback, useEffect, useState } from 'react'
import { Clock, RefreshCw } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card, Select } from '@/components/ui/Primitives'
import type { SessionSummary } from '@/types/api'
import { cleanFactTitle, type MemoryRecordType, type TimelineEventItem } from './types'

const EVENT_TYPE_OPTIONS: Array<{ id: TimelineEventItem['event_type']; label: string; tone: 'accent' | 'warn' | 'ok' | 'danger' | 'default' }> = [
  { id: 'paragraph', label: '段落/摘要', tone: 'accent' },
  { id: 'episode', label: '情景', tone: 'warn' },
  { id: 'fact', label: '事实', tone: 'ok' },
  { id: 'profile', label: '画像', tone: 'default' },
  { id: 'delete', label: '抹除审计', tone: 'danger' },
]

const RANGE_OPTIONS: Array<{ id: 'all' | '24h' | '7d' | '30d'; label: string; seconds: number }> = [
  { id: 'all', label: '全部时间', seconds: 0 },
  { id: '24h', label: '最近 24 小时', seconds: 86400 },
  { id: '7d', label: '最近 7 天', seconds: 7 * 86400 },
  { id: '30d', label: '最近 30 天', seconds: 30 * 86400 },
]

export function MemoryTimelineTab({
  sessions,
  refreshKey,
  onSelectRecord,
}: {
  sessions: SessionSummary[]
  refreshKey: number
  onSelectRecord: (target: { recordType: MemoryRecordType; recordId: string }) => void
}) {
  const { toast } = useApp()
  const [chatId, setChatId] = useState('')
  const [selectedTypes, setSelectedTypes] = useState<Array<TimelineEventItem['event_type']>>([
    'paragraph',
    'episode',
    'fact',
    'profile',
    'delete',
  ])
  const [range, setRange] = useState<'all' | '24h' | '7d' | '30d'>('all')
  const [items, setItems] = useState<TimelineEventItem[]>([])
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const params = new URLSearchParams()
      if (chatId) params.set('chat_id', chatId)
      if (selectedTypes.length > 0) params.set('types', selectedTypes.join(','))
      const rangeCfg = RANGE_OPTIONS.find((r) => r.id === range)
      if (rangeCfg && rangeCfg.seconds > 0) {
        params.set('time_start', String(Math.floor(Date.now() / 1000) - rangeCfg.seconds))
      }
      params.set('limit', '120')
      const res = await apiRequest<{ ok: boolean; items: TimelineEventItem[] }>(
        `/api/memory/timeline?${params.toString()}`
      )
      setItems(res.items || [])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoading(false)
    }
  }, [chatId, selectedTypes, range, toast])

  useEffect(() => {
    load()
  }, [load, refreshKey])

  const toggleType = (id: TimelineEventItem['event_type']) => {
    setSelectedTypes((prev) =>
      prev.includes(id) ? (prev.length > 1 ? prev.filter((x) => x !== id) : prev) : [...prev, id]
    )
  }

  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <Select className="w-56 text-xs" value={chatId} onChange={(e) => setChatId(e.target.value)}>
              <option value="">全部聊天流</option>
              {sessions.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {s.display_name}
                </option>
              ))}
            </Select>
            <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 text-xs">
              {RANGE_OPTIONS.map((r) => (
                <button
                  key={r.id}
                  type="button"
                  onClick={() => setRange(r.id)}
                  className={`rounded-md px-2.5 py-1 cursor-pointer ${
                    range === r.id ? 'bg-[var(--accent)] text-white' : 'text-[var(--muted)] hover:text-[var(--text)]'
                  }`}
                >
                  {r.label}
                </button>
              ))}
            </div>
          </div>
          <Button size="sm" variant="secondary" disabled={loading} onClick={load}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新记忆流
          </Button>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {EVENT_TYPE_OPTIONS.map((opt) => {
            const active = selectedTypes.includes(opt.id)
            return (
              <button
                key={opt.id}
                type="button"
                onClick={() => toggleType(opt.id)}
                className={`rounded-lg border px-2.5 py-1 text-xs font-medium cursor-pointer transition ${
                  active
                    ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                    : 'border-[var(--border)] bg-[var(--bg)] text-[var(--muted)]'
                }`}
              >
                {opt.label}
              </button>
            )
          })}
        </div>
      </Card>

      {items.length === 0 ? (
        <Card className="flex flex-col items-center gap-2 py-14 text-xs text-[var(--muted)]">
          <Clock className="h-7 w-7 opacity-40" />
          <span>{loading ? '正在加载记忆流...' : '当前筛选范围内暂无记忆流事件'}</span>
        </Card>
      ) : (
        <div className="relative flex flex-col gap-2.5 pl-4 before:absolute before:left-1.5 before:top-2 before:bottom-2 before:w-0.5 before:bg-[var(--border)]">
          {items.map((ev) => {
            const meta = EVENT_TYPE_OPTIONS.find((o) => o.id === ev.event_type)
            const clickable = Boolean(ev.record_type && ev.record_id)
            return (
              <div
                key={ev.event_id}
                onClick={() => {
                  if (clickable && ev.record_type) {
                    onSelectRecord({ recordType: ev.record_type, recordId: ev.record_id })
                  }
                }}
                className={`relative rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5 transition ${
                  clickable ? 'hover:border-[var(--accent)] cursor-pointer' : ''
                }`}
              >
                <span className="absolute -left-[14px] top-4 h-2.5 w-2.5 rounded-full border-2 border-[var(--surface)] bg-[var(--accent)]" />
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-1.5">
                    <Badge tone={meta?.tone || 'default'}>{meta?.label || ev.event_type}</Badge>
                    {ev.subtype && ev.subtype !== ev.event_type && <Badge tone="default">{ev.subtype}</Badge>}
                    <Badge tone="default">{ev.chat_name || '全局'}</Badge>
                  </div>
                  <span className="font-mono text-[11px] text-[var(--muted)]">{fmtTime(ev.timestamp)}</span>
                </div>
                {(() => {
                  const displayTitle = cleanFactTitle(ev.title, ev.summary)
                  return (
                    <>
                      <div className="mt-1.5 text-sm font-medium text-[var(--text)]">{displayTitle}</div>
                      {ev.summary && ev.summary !== displayTitle && (
                        <div className="mt-1 line-clamp-2 text-xs text-[var(--text-secondary)]">{ev.summary}</div>
                      )}
                    </>
                  )
                })()}
              </div>
            )
          })}
        </div>
      )}
    </div>
  )
}
