import { useCallback, useEffect, useState } from 'react'
import { AlertTriangle, Eye, RefreshCw, RotateCcw, Trash2 } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card, Field, Input } from '@/components/ui/Primitives'
import type { DeleteOperationItem, DeletePrefill, DeletePreviewResponse } from './types'

type EraseMode = 'source' | 'paragraph' | 'entity' | 'relation'

interface SourceItem {
  source: string
  paragraph_count?: number
  count?: number
  chat_name?: string
}

export function MemoryEraseTab({
  prefill,
  onConsumePrefill,
  onMutated,
}: {
  prefill: DeletePrefill | null
  onConsumePrefill: () => void
  onMutated: () => void
}) {
  const { toast } = useApp()
  const [mode, setMode] = useState<EraseMode>('source')
  const [sources, setSources] = useState<SourceItem[]>([])
  const [selectedSources, setSelectedSources] = useState<string[]>([])
  const [targetInput, setTargetInput] = useState('')
  const [reason, setReason] = useState('')
  const [preview, setPreview] = useState<DeletePreviewResponse | null>(null)
  const [previewing, setPreviewing] = useState(false)
  const [executing, setExecuting] = useState(false)
  const [operations, setOperations] = useState<DeleteOperationItem[]>([])
  const [loadingOps, setLoadingOps] = useState(false)

  const loadSourcesAndOps = useCallback(async () => {
    setLoadingOps(true)
    try {
      const [srcRes, opsRes] = await Promise.all([
        apiRequest<{ items?: SourceItem[]; sources?: SourceItem[] }>('/api/memory/sources?limit=100'),
        apiRequest<{ items?: DeleteOperationItem[] }>('/api/memory/delete/operations?limit=50'),
      ])
      setSources(srcRes.items || srcRes.sources || [])
      setOperations(opsRes.items || [])
    } catch {
      // ignore if kernel disabled
    } finally {
      setLoadingOps(false)
    }
  }, [])

  useEffect(() => {
    loadSourcesAndOps()
  }, [loadSourcesAndOps])

  const buildSelector = useCallback(
    (m: EraseMode, val: string, srcList: string[]): Record<string, unknown> => {
      if (m === 'source') {
        const picked = srcList.length > 0 ? srcList : val.trim() ? [val.trim()] : []
        return { sources: picked }
      }
      const trimmed = val.trim()
      if (!trimmed) return {}
      // Support both direct hash (hex-like >=12 chars) and keyword query
      if (/^[0-9a-f]{12,}$/i.test(trimmed)) {
        return { hashes: [trimmed] }
      }
      return { query: trimmed }
    },
    []
  )

  const runPreview = useCallback(
    async (overrideMode?: EraseMode, overrideVal?: string, overrideSources?: string[]) => {
      const m = overrideMode ?? mode
      const val = overrideVal ?? targetInput
      const srcList = overrideSources ?? selectedSources
      const selector = buildSelector(m, val, srcList)
      if (Object.keys(selector).length === 0 || (m === 'source' && (selector.sources as string[]).length === 0)) {
        return toast('请先选择来源或输入目标 Hash / 关键词', 'error')
      }
      setPreviewing(true)
      try {
        const res = await apiRequest<DeletePreviewResponse>('/api/memory/delete/preview', {
          method: 'POST',
          body: JSON.stringify({ mode: m, selector }),
        })
        setPreview(res)
        if (!res.success) {
          toast(res.error || '未命中可抹除记忆', 'info')
        }
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error')
      } finally {
        setPreviewing(false)
      }
    },
    [mode, targetInput, selectedSources, buildSelector, toast]
  )

  useEffect(() => {
    if (prefill) {
      setMode(prefill.mode)
      if (prefill.mode === 'source') {
        setSelectedSources([prefill.value])
        setTargetInput('')
        runPreview('source', '', [prefill.value])
      } else {
        setSelectedSources([])
        setTargetInput(prefill.value)
        runPreview(prefill.mode, prefill.value, [])
      }
      onConsumePrefill()
    }
  }, [prefill, onConsumePrefill, runPreview])

  const handleExecute = async () => {
    if (!preview || !preview.success) return
    const selector = buildSelector(mode, targetInput, selectedSources)
    setExecuting(true)
    try {
      const res = await apiRequest<{ success?: boolean; operation_id?: string; error?: string }>(
        '/api/memory/delete/execute',
        {
          method: 'POST',
          body: JSON.stringify({
            mode,
            selector,
            reason: reason.trim() || 'WebUI 两阶段安全抹除',
          }),
        }
      )
      if (!res.success) {
        toast(res.error || '抹除失败', 'error')
        return
      }
      toast(`已安全抹除目标记忆（审计单号 ${res.operation_id || '-'}，支持下方一键恢复）`, 'ok')
      setPreview(null)
      setSelectedSources([])
      setTargetInput('')
      setReason('')
      await loadSourcesAndOps()
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setExecuting(false)
    }
  }

  const handleRestore = async (operationId: string) => {
    if (!window.confirm(`确认从审计记录 ${operationId} 恢复被抹除的记忆？`)) return
    try {
      const res = await apiRequest<{ success?: boolean; error?: string }>('/api/memory/delete/restore', {
        method: 'POST',
        body: JSON.stringify({ operation_id: operationId, reason: 'WebUI 审计记录一键恢复' }),
      })
      if (res.success === false) {
        toast(res.error || '恢复失败', 'error')
        return
      }
      toast('已从删除快照恢复记忆', 'ok')
      await loadSourcesAndOps()
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const toggleSource = (src: string) => {
    setPreview(null)
    setSelectedSources((prev) => (prev.includes(src) ? prev.filter((x) => x !== src) : [...prev, src]))
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* Step 1: Select targets */}
        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 className="m-0 text-sm font-semibold">第一步：选择抹除范围</h3>
            <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 text-xs">
              {(
                [
                  { id: 'source', label: '按来源' },
                  { id: 'paragraph', label: '按段落' },
                  { id: 'entity', label: '按实体' },
                  { id: 'relation', label: '按关系' },
                ] as Array<{ id: EraseMode; label: string }>
              ).map((m) => (
                <button
                  key={m.id}
                  type="button"
                  onClick={() => {
                    setMode(m.id)
                    setPreview(null)
                  }}
                  className={`rounded-md px-2.5 py-1 cursor-pointer ${
                    mode === m.id ? 'bg-[var(--accent)] text-white' : 'text-[var(--muted)] hover:text-[var(--text)]'
                  }`}
                >
                  {m.label}
                </button>
              ))}
            </div>
          </div>

          {mode === 'source' ? (
            <div className="flex flex-col gap-2">
              <div className="text-xs text-[var(--muted)]">
                勾选要整批抹除的来源（已选 {selectedSources.length} 项）：
              </div>
              <div className="flex max-h-60 flex-col gap-1.5 overflow-y-auto rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2">
                {sources.map((s) => {
                  const checked = selectedSources.includes(s.source)
                  return (
                    <label
                      key={s.source}
                      className={`flex items-center justify-between gap-2 rounded-lg border px-2.5 py-2 text-xs cursor-pointer ${
                        checked
                          ? 'border-[var(--danger)] bg-[var(--danger)]/10'
                          : 'border-transparent hover:border-[var(--border)]'
                      }`}
                    >
                      <div className="flex min-w-0 items-center gap-2">
                        <input type="checkbox" checked={checked} onChange={() => toggleSource(s.source)} />
                        <div className="min-w-0">
                          <div className="truncate font-mono">{s.source}</div>
                          {s.chat_name && <div className="text-[10px] text-[var(--muted)]">{s.chat_name}</div>}
                        </div>
                      </div>
                      <Badge tone="default">{s.paragraph_count ?? s.count ?? 0} 段</Badge>
                    </label>
                  )
                })}
                {sources.length === 0 && (
                  <div className="py-6 text-center text-xs text-[var(--muted)]">暂无来源列表</div>
                )}
              </div>
            </div>
          ) : (
            <Field
              label={
                mode === 'paragraph'
                  ? '段落 Hash 或正文关键词'
                  : mode === 'entity'
                    ? '实体 Hash 或实体名称'
                    : '关系 Hash 或主/谓/宾关键词'
              }
              hint="支持直接填记录 ID（从「记忆查询」详情抽屉一键带入）或模糊关键词"
            >
              <Input
                value={targetInput}
                onChange={(e) => {
                  setTargetInput(e.target.value)
                  setPreview(null)
                }}
                placeholder="输入 Hash 或关键词..."
              />
            </Field>
          )}

          <div className="flex justify-end">
            <Button variant="primary" disabled={previewing} onClick={() => runPreview()}>
              <Eye className="h-4 w-4" /> {previewing ? '计算影响范围...' : '预览影响范围'}
            </Button>
          </div>
        </Card>

        {/* Step 2: Impact preview & confirm */}
        <Card className="flex flex-col gap-3.5">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">第二步：核对预览并确认抹除</h3>
          {!preview ? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 py-12 text-xs text-[var(--muted)]">
              <AlertTriangle className="h-7 w-7 opacity-40" />
              <span>所有抹除均采用两阶段机制：必须先在左侧预览影响范围，再确认执行</span>
            </div>
          ) : !preview.success ? (
            <div className="rounded-xl border border-[var(--warn)]/40 bg-[var(--warn)]/10 p-4 text-xs text-[var(--warn)]">
              {preview.error || '未命中任何可删除的活跃记录'}
            </div>
          ) : (
            <>
              <div className="grid grid-cols-4 gap-2 text-center">
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2">
                  <div className="text-[10px] text-[var(--muted)]">段落</div>
                  <div className="text-base font-bold text-[var(--danger)]">{preview.counts?.paragraphs ?? 0}</div>
                </div>
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2">
                  <div className="text-[10px] text-[var(--muted)]">级联关系</div>
                  <div className="text-base font-bold text-[var(--warn)]">{preview.counts?.relations ?? 0}</div>
                </div>
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2">
                  <div className="text-[10px] text-[var(--muted)]">实体</div>
                  <div className="text-base font-bold">{preview.counts?.entities ?? 0}</div>
                </div>
                <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2">
                  <div className="text-[10px] text-[var(--muted)]">来源</div>
                  <div className="text-base font-bold">{preview.counts?.sources ?? 0}</div>
                </div>
              </div>

              {preview.items && preview.items.length > 0 && (
                <div className="max-h-44 overflow-y-auto rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2 flex flex-col gap-1.5">
                  {preview.items.slice(0, 20).map((it, idx) => (
                    <div key={`${it.item_hash || idx}`} className="text-xs">
                      <Badge tone="default">{it.item_type || 'item'}</Badge>{' '}
                      <span className="text-[var(--text-secondary)]">
                        {it.preview || it.title || it.item_hash}
                      </span>
                    </div>
                  ))}
                </div>
              )}

              <Field label="抹除原因（写入审计日志）">
                <Input
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="例如：清理测试导入数据 / 纠正错误记忆"
                />
              </Field>

              <div className="flex justify-end gap-2">
                <Button variant="ghost" onClick={() => setPreview(null)}>
                  取消预览
                </Button>
                <Button variant="danger" disabled={executing} onClick={handleExecute}>
                  <Trash2 className="h-4 w-4" /> {executing ? '执行中...' : '确认执行安全抹除'}
                </Button>
              </div>
            </>
          )}
        </Card>
      </div>

      {/* Audit log & Restore */}
      <Card className="flex flex-col gap-3">
        <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
          <h3 className="m-0 text-sm font-semibold">抹除审计日志与一键恢复（{operations.length}）</h3>
          <Button size="sm" variant="secondary" disabled={loadingOps} onClick={loadSourcesAndOps}>
            <RefreshCw className={`h-3.5 w-3.5 ${loadingOps ? 'animate-spin' : ''}`} /> 刷新
          </Button>
        </div>
        {operations.length === 0 ? (
          <div className="py-6 text-center text-xs text-[var(--muted)]">暂无抹除操作记录</div>
        ) : (
          <div className="flex flex-col gap-2">
            {operations.map((op) => {
              const restored = op.status === 'restored' || Boolean(op.restored_at)
              return (
                <div
                  key={op.operation_id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
                >
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono font-medium">{op.operation_id}</span>
                      <Badge tone="default">{op.mode}</Badge>
                      <Badge tone={restored ? 'ok' : 'warn'}>{op.status}</Badge>
                    </div>
                    <div className="mt-0.5 text-[11px] text-[var(--muted)]">
                      {fmtTime(op.created_at)} · {op.reason || '无备注'}
                    </div>
                  </div>
                  {!restored && (
                    <Button size="sm" variant="secondary" onClick={() => handleRestore(op.operation_id)}>
                      <RotateCcw className="h-3.5 w-3.5" /> 一键恢复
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
