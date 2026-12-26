import { useEffect, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/Primitives'
import { apiRequest, fmtShortTime } from '@/lib/api'

export type QuotaWindow = { group?: string; minutes: number; remaining: number; reset: number }

type Usage = {
  state: 'ok' | 'disabled' | 'signed_out' | 'pending' | 'error'
  windows?: QuotaWindow[]
  checked?: number
  message?: string
}

function windowName(minutes: number) {
  if (!minutes) return '额度'
  if (minutes % 1440 === 0) return minutes / 1440 + ' 天'
  return minutes % 60 === 0 ? minutes / 60 + ' 小时' : minutes + ' 分钟'
}

export function QuotaWindows({ windows, checked, stale = false }: {
  windows: QuotaWindow[]; checked?: number; stale?: boolean
}) {
  const groups = [...new Set(windows.map(w => w.group))]
  return (
    <div className="space-y-1 text-xs leading-5 text-[var(--muted)]">
      {groups.map((group, i) => (
        <div key={group || 'default'} className="flex flex-wrap items-center gap-x-5 gap-y-1">
          {group && <span className="w-20 font-medium text-[var(--text-secondary)]">{group}</span>}
          {windows.filter(w => w.group === group).sort((a, b) => a.minutes - b.minutes).map((w, idx) => {
            const expired = w.reset > 0 && w.reset * 1000 < Date.now()
            const color = stale || expired ? 'var(--muted)' : w.remaining <= 10 ? 'var(--danger)' :
              w.remaining <= 25 ? 'var(--warn)' : 'var(--ok)'
            return (
              <span className="inline-flex flex-wrap items-center gap-x-1.5 tabular-nums" key={idx}>
                <span>{windowName(w.minutes)}{stale || expired ? '上次剩余' : '剩余'} <b className="text-[var(--text)]">{w.remaining}%</b></span>
                <span aria-hidden className="h-1.5 w-12 overflow-hidden rounded-full bg-[var(--border)]">
                  <span className="block h-full rounded-full" style={{ width: w.remaining + '%', backgroundColor: color }} />
                </span>
                {w.reset > 0 && <span>{expired ? '已过重置时间' : fmtShortTime(w.reset) + ' 重置'}</span>}
              </span>
            )
          })}
          {i === 0 && !!checked && <span>{stale ? '上次成功查询' : '查询于'} {fmtShortTime(checked)}</span>}
        </div>
      ))}
    </div>
  )
}

export function BotQuota({ provider, onExpired }: { provider: 'agy' | 'codex'; onExpired: () => void }) {
  const [usage, setUsage] = useState<Usage | null>(null)
  const [loading, setLoading] = useState(true)
  const [attempt, setAttempt] = useState(0)
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setLoading(true)
    setError('')
    apiRequest<Usage>(`/api/bridge/${provider}/quota`, { signal })
      .then(data => {
        if (signal.aborted) return
        if (data.state === 'signed_out') return onExpired()
        if (data.state === 'ok' && data.windows?.length) setUsage(data)
        else setError(data.message || (data.state === 'pending' ? '请先完成登录' : '未能读取额度'))
      })
      .catch(() => { if (!signal.aborted) setError('额度查询失败，请检查服务后重试。') })
      .finally(() => { if (!signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [provider, attempt, onExpired])

  return (
    <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs">
      {usage?.windows && <QuotaWindows windows={usage.windows} checked={usage.checked} stale={!!error} />}
      {error && <span className="text-[var(--warn)]">{error}</span>}
      <Button variant="ghost" size="sm" disabled={loading} onClick={() => setAttempt(n => n + 1)}
        aria-label={`刷新 ${provider === 'agy' ? 'Antigravity' : 'Codex'} 额度`}>
        <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
        {loading ? '查询额度中…' : '刷新额度'}
      </Button>
    </div>
  )
}
