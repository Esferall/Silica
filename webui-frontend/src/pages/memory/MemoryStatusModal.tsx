import { useCallback, useEffect, useState } from 'react'
import { Activity, Database, RefreshCw, Save, Trash2 } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'
import { Badge, Button, Card, Modal } from '@/components/ui/Primitives'

interface RuntimeStatusPayload {
  ok: boolean
  ready: boolean
  base: {
    enabled: boolean
    state: string
    data_dir?: string
    retrieval_mode?: string
    available_channels?: string[]
    last_error?: string
    stats?: Record<string, unknown>
  }
  runtime: Record<string, unknown>
  vector_spaces: Array<Record<string, unknown>>
  image_status: Record<string, unknown>
}

export function MemoryStatusModal({
  open,
  onClose,
}: {
  open: boolean
  onClose: () => void
}) {
  const { toast } = useApp()
  const [data, setData] = useState<RuntimeStatusPayload | null>(null)
  const [loading, setLoading] = useState(false)
  const [busyAction, setBusyAction] = useState('')
  const [selfCheckReport, setSelfCheckReport] = useState<Record<string, unknown> | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const res = await apiRequest<RuntimeStatusPayload>('/api/memory/runtime/status')
      setData(res)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoading(false)
    }
  }, [toast])

  useEffect(() => {
    if (open) {
      load()
    }
  }, [open, load])

  const runAction = async (key: string, url: string, successText: string) => {
    setBusyAction(key)
    try {
      const res = await apiRequest<Record<string, unknown>>(url, { method: 'POST' })
      if (key === 'self_check' && res.report && typeof res.report === 'object') {
        setSelfCheckReport(res.report as Record<string, unknown>)
      }
      toast(successText, 'ok')
      await load()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyAction('')
    }
  }

  const deleteSpace = async (spaceId: string) => {
    if (!window.confirm(`确认删除旧向量空间「${spaceId}」？`)) return
    setBusyAction(`del:${spaceId}`)
    try {
      await apiRequest(`/api/memory/runtime/vector-spaces/${encodeURIComponent(spaceId)}`, {
        method: 'DELETE',
      })
      toast(`向量空间 ${spaceId} 已删除`, 'ok')
      await load()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyAction('')
    }
  }

  const rt = data?.runtime || {}
  const base = data?.base

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="A_Memorix 记忆状态与向量空间"
      subtitle="查看内核运行状态、检索通道、嵌入自检结果并管理向量空间"
      maxWidth="max-w-3xl"
      footer={
        <div className="flex w-full items-center justify-between">
          <Button size="sm" variant="secondary" disabled={loading} onClick={load}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新状态
          </Button>
          <Button variant="primary" onClick={onClose}>
            关闭
          </Button>
        </div>
      }
    >
      <div className="flex flex-col gap-4 text-xs">
        {loading && !data && <div className="py-8 text-center text-[var(--muted)]">正在读取 A_Memorix 状态...</div>}
        {data && (
          <>
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
              <Card className="bg-[var(--bg)] p-3">
                <div className="text-[11px] text-[var(--muted)]">内核状态 / 检索模式</div>
                <div className="mt-1.5 flex items-center gap-2">
                  <Badge tone={data.ready ? 'ok' : 'danger'}>{base?.state || 'unknown'}</Badge>
                  <Badge tone="accent">{base?.retrieval_mode || 'unavailable'}</Badge>
                </div>
              </Card>
              <Card className="bg-[var(--bg)] p-3">
                <div className="text-[11px] text-[var(--muted)]">配置维度 / 已存储维度</div>
                <div className="mt-1.5 font-mono text-sm font-semibold">
                  {String(rt.embedding_dimension ?? '-')} / {String(rt.stored_vector_dimension ?? '-')}
                </div>
                {Boolean(rt.vector_rebuild_required) && (
                  <div className="mt-1 text-[11px] text-[var(--warn)]">建议执行向量重建</div>
                )}
              </Card>
              <Card className="bg-[var(--bg)] p-3">
                <div className="text-[11px] text-[var(--muted)]">向量池模式 / 段落回填</div>
                <div className="mt-1.5 flex items-center gap-2">
                  <Badge tone="default">{String(rt.vector_pools_effective_mode || 'single')}</Badge>
                  <span className="text-[var(--muted)]">
                    待回填 {Number(rt.paragraph_vector_backfill_pending || 0)}
                  </span>
                </div>
              </Card>
            </div>

            {base?.data_dir && (
              <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 font-mono text-[11px] text-[var(--muted)]">
                数据目录：{base.data_dir}
              </div>
            )}

            {/* Quick maintenance actions */}
            <div className="flex flex-wrap gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={Boolean(busyAction)}
                onClick={() => runAction('self_check', '/api/memory/runtime/self-check', '嵌入与检索自检完成')}
              >
                <Activity className="h-3.5 w-3.5" /> {busyAction === 'self_check' ? '自检中...' : '运行嵌入自检'}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                disabled={Boolean(busyAction)}
                onClick={() => runAction('save', '/api/memory/runtime/save', '运行时内存状态已落盘保存')}
              >
                <Save className="h-3.5 w-3.5" /> {busyAction === 'save' ? '保存中...' : '保存运行时'}
              </Button>
              <Button
                size="sm"
                variant="secondary"
                disabled={Boolean(busyAction)}
                onClick={() => runAction('backfill', '/api/memory/runtime/backfill-once', '已执行一轮段落向量回填')}
              >
                <Database className="h-3.5 w-3.5" /> {busyAction === 'backfill' ? '回填中...' : '回填段落向量'}
              </Button>
              <Button
                size="sm"
                variant="danger"
                disabled={Boolean(busyAction)}
                onClick={() => {
                  if (window.confirm('重建全部向量将重新调用 Embedding API 处理全部段落，确认开始？')) {
                    runAction('rebuild', '/api/memory/runtime/rebuild-vectors', '向量索引重建完成')
                  }
                }}
              >
                {busyAction === 'rebuild' ? '重建中...' : '重建全部向量'}
              </Button>
            </div>

            {selfCheckReport && (
              <Card className="bg-[var(--bg)] p-3">
                <div className="mb-1 font-semibold">最近一次自检报告</div>
                <pre className="m-0 max-h-40 overflow-auto font-mono text-[11px] text-[var(--muted)]">
                  {JSON.stringify(selfCheckReport, null, 2)}
                </pre>
              </Card>
            )}

            {/* Vector Spaces */}
            <div className="flex flex-col gap-2">
              <div className="font-semibold text-[var(--text-secondary)]">
                向量空间列表（{data.vector_spaces.length}）
              </div>
              {data.vector_spaces.length === 0 ? (
                <div className="rounded-xl border border-dashed border-[var(--border)] py-4 text-center text-[var(--muted)]">
                  暂无独立向量空间记录
                </div>
              ) : (
                <div className="flex flex-col gap-1.5">
                  {data.vector_spaces.map((sp, idx) => {
                    const sid = String(sp.space_id || sp.id || idx)
                    const isActive = Boolean(sp.active || sp.is_active)
                    return (
                      <div
                        key={sid}
                        className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2"
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-2 font-mono text-xs">
                            <span className="truncate">{sid}</span>
                            {isActive && <Badge tone="ok">当前活跃</Badge>}
                          </div>
                          <div className="mt-0.5 text-[11px] text-[var(--muted)]">
                            维度 {String(sp.dimension ?? '-')} · 模型 {String(sp.model_name || sp.model || '-')}
                          </div>
                        </div>
                        {!isActive && (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={busyAction === `del:${sid}`}
                            onClick={() => deleteSpace(sid)}
                          >
                            <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                          </Button>
                        )}
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </Modal>
  )
}
