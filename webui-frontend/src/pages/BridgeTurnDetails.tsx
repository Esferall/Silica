import { useState } from 'react'
import { Activity, Square } from 'lucide-react'
import { Badge, Button, Drawer } from '@/components/ui/Primitives'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtShortTime, fmtTime } from '@/lib/api'
import type { BridgeChannelStatus, BridgeTurn } from '@/types/api'

const statusLabels = {
  running: '进行中',
  cancelling: '正在取消',
  cancelled: '已取消',
  success: '已完成',
  error: '失败',
  timeout: '超时',
} satisfies Record<BridgeTurn['status'], string>

const number = new Intl.NumberFormat('zh-CN')
const tokens = (count: number | null) => count == null ? '未上报' : number.format(count)
const limit = (seconds: number | null) => seconds == null ? '未设置' : seconds + ' 秒'

function TurnSummary({ turn }: { turn: BridgeTurn }) {
  const { status, stage, elapsed_seconds, backend, attempt } = turn
  const tone = status === 'success' ? 'ok' : status === 'timeout' || status === 'error' ? 'danger'
    : status === 'running' ? 'accent' : 'default'
  return (
    <div className="flex flex-wrap items-center gap-2 text-xs">
      <Badge tone={tone}>{statusLabels[status]}</Badge>
      {stage !== statusLabels[status] && <span className="font-medium">{stage}</span>}
      {turn.tool && <code className="break-all">{turn.tool}</code>}
      <span className="text-[var(--muted)]">
        {backend === 'codex' ? 'Codex' : 'Antigravity'} · 第 {attempt} 次尝试 · {elapsed_seconds.toFixed(1)} 秒
      </span>
    </div>
  )
}

// The parent keys this component by session, batch and attempt. Pending state
// belongs to this attempt only, even when a retry starts during cancellation.
export function ActiveTurn({ channel, turn, onDetails, onRefresh }: {
  channel: BridgeChannelStatus
  turn: BridgeTurn
  onDetails: () => void
  onRefresh: () => Promise<void>
}) {
  const { toast } = useApp()
  const [pending, setPending] = useState(false)
  const label = channel.display_name || channel.session_id
  const cancel = async () => {
    if (pending || turn.status !== 'running') return
    if (!window.confirm(`取消「${label}」当前回复的第 ${turn.attempt} 次尝试？已经发送的消息不会撤回。`)) return
    setPending(true)
    try {
      const result = await apiRequest<{ ok: boolean }>('/api/bridge/cancel', {
        method: 'POST',
        body: JSON.stringify({ session_id: channel.session_id, batch_id: turn.batch_id, attempt: turn.attempt }),
      })
      if (!result.ok) throw new Error('取消请求未被接受')
      toast(`已请求取消「${label}」的本轮回复`, 'info')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      // A 409 means this attempt has ended. Fetch the next snapshot, never retry the POST.
      await onRefresh()
      setPending(false)
    }
  }

  return (
    <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-[var(--accent-soft)] px-4 py-3">
      <div className="min-w-0 space-y-1.5">
        <div className="flex items-center gap-2">
          <Activity className="h-4 w-4 text-[var(--accent)]" />
          <strong className="truncate text-sm">{label}</strong>
          <span className="text-xs text-[var(--muted)]">最近进展 {fmtShortTime(turn.last_progress_at)}</span>
        </div>
        <TurnSummary turn={turn} />
        <div className="text-xs text-[var(--muted)]">
          整轮超时 {limit(turn.total_timeout_seconds)} · 无进展超时 {turn.idle_timeout_seconds == null ? '当前仅按整轮上限' : limit(turn.idle_timeout_seconds)}
        </div>
      </div>
      <div className="flex gap-2">
        <Button size="sm" onClick={onDetails}>查看详情</Button>
        <Button size="sm" variant="danger" disabled={pending || turn.status !== 'running'} onClick={cancel}>
          <Square className="h-3 w-3" />
          {pending || turn.status === 'cancelling' ? '正在取消' : '取消本轮'}
        </Button>
      </div>
    </div>
  )
}

function TurnDetails({ turn }: { turn: BridgeTurn }) {
  const { usage } = turn
  const counters: [string, number | null][] = [
    ['未命中输入', usage.input_tokens],
    ['缓存读取', usage.cache_read_tokens],
    ['输出', usage.output_tokens],
    ['思考', usage.thinking_tokens],
  ]
  return (
    <article className="space-y-2 rounded-xl border border-[var(--border)] p-3 text-xs">
      <TurnSummary turn={turn} />
      <div className="break-all font-mono text-[var(--muted)]">{turn.batch_id}</div>
      <div>开始 {fmtTime(turn.started_at)} · 最近进展 {fmtShortTime(turn.last_progress_at)}</div>
      <div>整轮超时 {limit(turn.total_timeout_seconds)} · 无进展超时 {turn.idle_timeout_seconds == null ? '仅按整轮上限' : limit(turn.idle_timeout_seconds)}</div>
      <div className="break-words text-[var(--text-secondary)]">
        工具记录　{turn.tools.length ? turn.tools.join(' → ') : '无'}
      </div>
      <dl className="grid grid-cols-2 gap-2 rounded-lg bg-[var(--bg)] p-2 sm:grid-cols-4">
        {counters.map(([name, count]) => (
          <div key={name}>
            <dt className="text-[var(--muted)]">{name}</dt>
            <dd className="mt-1 font-mono text-sm">{tokens(count)}</dd>
          </div>
        ))}
      </dl>
    </article>
  )
}

export function TurnHistory({ channel, onClose }: {
  channel: BridgeChannelStatus
  onClose: () => void
}) {
  return (
    <Drawer
      open
      onClose={onClose}
      title={`轮次明细 · ${channel.display_name || channel.session_id}`}
      subtitle="本频道最近 20 次尝试，未上报的 Token 不计为零"
      widthClass="w-full max-w-xl"
    >
      {channel.active_turn && (
        <section className="mb-5 space-y-2">
          <h4 className="text-sm font-semibold">当前回复</h4>
          <TurnDetails turn={channel.active_turn} />
        </section>
      )}
      <section aria-label="最近轮次" className="space-y-2">
        <h4 className="text-sm font-semibold">最近轮次</h4>
        {channel.recent_turns?.length ? channel.recent_turns.map(turn => (
          <TurnDetails key={JSON.stringify([turn.batch_id, turn.attempt, turn.started_at])} turn={turn} />
        )) : <p className="text-xs text-[var(--muted)]">暂无已结束的轮次。</p>}
      </section>
    </Drawer>
  )
}
