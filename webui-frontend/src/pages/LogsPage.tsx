import { useCallback, useEffect, useMemo, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { ArrowDown, Copy, RefreshCw } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { useAutoScroll } from '@/hooks/useAutoScroll'
import { apiRequest, fmtShortTime, fmtTime } from '@/lib/api'
import { Badge, Button, Card, FolderTabs, SearchInput, Select } from '@/components/ui/Primitives'
import type { LogItem, OperationRecord } from '@/types/api'

type LogsTab = 'logs' | 'operations'

function levelRowStyle(level: string): { row: string; badge: string } {
  const up = level.toUpperCase()
  if (up === 'ERROR' || up === 'CRITICAL') {
    return {
      row: 'bg-[var(--danger-soft)]/50 text-[var(--danger)]',
      badge: 'text-[var(--danger)] font-semibold',
    }
  }
  if (up === 'WARNING') {
    return {
      row: 'bg-[var(--warn-soft)]/35 text-[var(--warn)]',
      badge: 'text-[var(--warn)] font-semibold',
    }
  }
  if (up === 'DEBUG') {
    return {
      row: 'text-[var(--muted)]',
      badge: 'text-[var(--muted)]',
    }
  }
  return {
    row: 'text-[var(--text)]',
    badge: 'text-[var(--accent)]',
  }
}

export function LogsPage() {
  const { toast } = useApp()
  const [searchParams, setSearchParams] = useSearchParams()
  const rawTab = searchParams.get('tab')
  const tab: LogsTab = rawTab === 'operations' ? 'operations' : 'logs'

  const [logs, setLogs] = useState<LogItem[]>([])
  const [ops, setOps] = useState<OperationRecord[]>([])
  const [levelFilter, setLevelFilter] = useState('ALL')
  const [keyword, setKeyword] = useState('')
  const [autoRefresh, setAutoRefresh] = useState(true)
  const [autoFollow, setAutoFollow] = useState(true)
  const [pollError, setPollError] = useState('')
  const [loading, setLoading] = useState(false)

  const setTab = (next: LogsTab) => {
    const nextParams = new URLSearchParams(searchParams)
    nextParams.set('tab', next)
    setSearchParams(nextParams, { replace: true })
  }

  const loadMonitor = useCallback(async (manual = false) => {
    if (manual) setLoading(true)
    try {
      const [oRes, lRes] = await Promise.all([
        apiRequest<{ operations: OperationRecord[] }>('/api/operations?limit=80'),
        apiRequest<{ logs: LogItem[] }>('/api/logs/recent?limit=300'),
      ])
      setOps(oRes.operations || [])
      setLogs(lRes.logs || [])
      setPollError('')
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setPollError(msg)
      if (manual) toast(msg, 'error')
    } finally {
      if (manual) setLoading(false)
    }
  }, [toast])

  useEffect(() => {
    loadMonitor(false)
  }, [loadMonitor])

  useEffect(() => {
    if (!autoRefresh) return
    const timer = window.setInterval(() => {
      if (!document.hidden) loadMonitor(false)
    }, 4000)
    const onVis = () => {
      if (!document.hidden) loadMonitor(false)
    }
    document.addEventListener('visibilitychange', onVis)
    return () => {
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVis)
    }
  }, [autoRefresh, loadMonitor])

  const filteredLogs = useMemo(() => {
    const kw = keyword.trim().toLowerCase()
    return logs.filter((l) => {
      if (levelFilter !== 'ALL' && l.level.toUpperCase() !== levelFilter) return false
      if (kw && !`${l.timestamp} ${l.logger} ${l.message}`.toLowerCase().includes(kw)) return false
      return true
    })
  }, [logs, levelFilter, keyword])

  const lastLog = filteredLogs[filteredLogs.length - 1]
  const lastLogKey = lastLog ? `${lastLog.timestamp}|${lastLog.logger}|${lastLog.message}|${filteredLogs.length}` : 'empty'

  const { containerRef, isAtBottom, unseenCount, onScroll, scrollToBottom } = useAutoScroll<HTMLDivElement>({
    itemCount: filteredLogs.length,
    lastItemKey: lastLogKey,
    resetKey: `${tab}|${levelFilter}|${keyword}`,
    enabled: tab === 'logs' && autoFollow,
  })

  const handleCopyLogs = async () => {
    const text = filteredLogs
      .map((l) => `${l.timestamp} [${l.level}] ${l.logger}: ${l.message}`)
      .join('\n')
    if (!text) {
      toast('当前没有可复制的日志', 'info')
      return
    }
    try {
      await navigator.clipboard.writeText(text)
      toast(`已复制 ${filteredLogs.length} 条日志`, 'ok')
    } catch {
      toast('复制失败，请检查浏览器剪贴板权限', 'error')
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">日志与发送回执</h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            默认滚动至最新日志，可查看脱敏日志与每次 execute_reply 或 send_and_wait 的发送回执。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          {pollError && <Badge tone="danger">连接中断：{pollError}</Badge>}
          {tab === 'logs' && (
            <label className="flex cursor-pointer items-center gap-1.5 text-xs text-[var(--text-secondary)]">
              <input
                type="checkbox"
                checked={autoFollow}
                onChange={(e) => {
                  const next = e.target.checked
                  setAutoFollow(next)
                  if (next) scrollToBottom('smooth')
                }}
              />
              自动跟底
            </label>
          )}
          <label className="flex cursor-pointer items-center gap-1.5 text-xs text-[var(--text-secondary)]">
            <input type="checkbox" checked={autoRefresh} onChange={(e) => setAutoRefresh(e.target.checked)} />
            自动刷新 (4s)
          </label>
          <Button size="sm" variant="secondary" disabled={loading} onClick={() => loadMonitor(true)}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} /> 立即刷新
          </Button>
        </div>
      </div>

      <FolderTabs
        active={tab}
        onChange={setTab}
        tabs={[
          { id: 'logs', label: '实时日志', badge: filteredLogs.length },
          { id: 'operations', label: '发送回执审计', badge: ops.length },
        ]}
      />

      {tab === 'logs' && (
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <Select
              className="w-32 py-1.5 text-xs"
              value={levelFilter}
              onChange={(e) => setLevelFilter(e.target.value)}
            >
              <option value="ALL">全部级别</option>
              <option value="INFO">INFO</option>
              <option value="WARNING">WARNING</option>
              <option value="ERROR">ERROR</option>
              <option value="DEBUG">DEBUG</option>
            </Select>
            <SearchInput
              className="flex-1 min-w-[200px]"
              value={keyword}
              onChange={setKeyword}
              placeholder="筛选 logger 名称或日志内容..."
            />
            <Button size="sm" variant="secondary" onClick={handleCopyLogs}>
              <Copy className="h-3.5 w-3.5" /> 复制
            </Button>
            <Button size="sm" variant="secondary" onClick={() => scrollToBottom('smooth')}>
              <ArrowDown className="h-3.5 w-3.5" /> 滚到底部
            </Button>
          </div>

          <div className="relative">
            <div
              ref={containerRef}
              onScroll={onScroll}
              className="h-[64vh] overflow-auto rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2 font-mono text-xs leading-5"
            >
              {filteredLogs.length > 0 ? (
                <div className="flex flex-col gap-0.5">
                  {filteredLogs.map((l, idx) => {
                    const st = levelRowStyle(l.level)
                    return (
                      <div
                        key={`${l.timestamp}-${idx}`}
                        className={`rounded px-2 py-0.5 whitespace-pre-wrap break-all ${st.row}`}
                      >
                        <span className="mr-2 select-none text-[11px] text-[var(--muted)]">{l.timestamp}</span>
                        <span className={`mr-2 ${st.badge}`}>[{l.level}]</span>
                        <span className="mr-1.5 text-[var(--muted)]">{l.logger}:</span>
                        <span>{l.message}</span>
                      </div>
                    )
                  })}
                </div>
              ) : (
                <div className="py-16 text-center font-sans text-xs text-[var(--muted)]">暂无匹配的日志</div>
              )}
            </div>

            {!isAtBottom && filteredLogs.length > 0 && (
              <button
                type="button"
                onClick={() => scrollToBottom('smooth')}
                className="absolute right-4 bottom-4 inline-flex items-center gap-1.5 rounded-full border border-[var(--accent)]/50 bg-[var(--surface)]/95 px-3 py-1.5 text-xs font-medium text-[var(--accent)] shadow-md backdrop-blur hover:bg-[var(--accent)] hover:text-white transition cursor-pointer"
              >
                <ArrowDown className="h-3.5 w-3.5" />
                {unseenCount > 0 ? `${unseenCount} 条新日志 · 回到底部` : '回到底部'}
              </button>
            )}
          </div>
        </Card>
      )}

      {tab === 'operations' && (
        <Card>
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                  <th className="py-2 pr-3 font-medium">时间</th>
                  <th className="py-2 pr-3 font-medium">会话名称</th>
                  <th className="py-2 pr-3 font-medium">状态</th>
                  <th className="py-2 pr-3 font-medium">气泡数</th>
                  <th className="py-2 pr-3 font-medium">幂等键</th>
                  <th className="py-2 font-medium">备注</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border)]">
                {ops.map((op) => (
                  <tr key={op.id}>
                    <td className="py-2.5 pr-3 text-[var(--muted)]" title={fmtTime(op.created_at)}>
                      {fmtShortTime(op.created_at)}
                    </td>
                    <td className="py-2.5 pr-3 font-medium text-[var(--text)]">{op.display_name}</td>
                    <td className="py-2.5 pr-3">
                      <Badge tone={op.status === 'SUCCEEDED' ? 'ok' : op.status === 'FAILED' ? 'danger' : 'warn'}>
                        {op.status}
                      </Badge>
                    </td>
                    <td className="py-2.5 pr-3 font-mono">
                      {op.sent_count} / {op.total_bubbles}
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-[var(--muted)]">{op.idempotency_key}</td>
                    <td className="py-2.5 text-[var(--muted)]">
                      {op.error_message || (op.aborted_stale ? '气泡间新消息中断' : '-')}
                    </td>
                  </tr>
                ))}
                {ops.length === 0 && (
                  <tr>
                    <td colSpan={6} className="py-8 text-center text-[var(--muted)]">
                      暂无发送回执记录
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          </div>
        </Card>
      )}
    </div>
  )
}
