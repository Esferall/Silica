import { useEffect, useState } from 'react'
import { RotateCcw, Trash2, X } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card } from '@/components/ui/Primitives'
import {
  RECORD_TYPE_META,
  cleanFactTitle,
  type DeletePrefill,
  type MemoryRecordDetailResponse,
  type MemoryRecordType,
} from './types'

export function RecordDetailDrawer({
  target,
  onClose,
  onNavigate,
  onJumpToErase,
  onMutated,
}: {
  target: { recordType: MemoryRecordType; recordId: string } | null
  onClose: () => void
  onNavigate: (next: { recordType: MemoryRecordType; recordId: string }) => void
  onJumpToErase: (prefill: DeletePrefill) => void
  onMutated: () => void
}) {
  const { toast } = useApp()
  const [loading, setLoading] = useState(false)
  const [detail, setDetail] = useState<MemoryRecordDetailResponse | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    if (!target) {
      setDetail(null)
      return
    }
    let cancelled = false
    setLoading(true)
    apiRequest<MemoryRecordDetailResponse>(
      `/api/memory/records/${encodeURIComponent(target.recordType)}/${encodeURIComponent(target.recordId)}`
    )
      .then((res) => {
        if (!cancelled) setDetail(res)
      })
      .catch((err) => {
        if (!cancelled) {
          toast(err instanceof Error ? err.message : String(err), 'error')
          setDetail(null)
        }
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [target, toast])

  if (!target) return null

  const rec = detail?.record
  const meta = RECORD_TYPE_META[target.recordType]

  const toggleFactStatus = async () => {
    if (!rec || rec.record_type !== 'fact') return
    setBusy(true)
    try {
      const action = rec.is_deleted ? 'restore' : 'retract'
      await apiRequest(`/api/memory/facts/${encodeURIComponent(rec.record_id)}/${action}`, {
        method: 'POST',
        body: JSON.stringify({ reason: action === 'retract' ? 'WebUI 详情抽屉撤回' : 'WebUI 详情抽屉恢复' }),
      })
      toast(action === 'retract' ? '该事实已撤回' : '该事实已恢复为生效状态', 'ok')
      onMutated()
      const refreshed = await apiRequest<MemoryRecordDetailResponse>(
        `/api/memory/records/fact/${encodeURIComponent(rec.record_id)}`
      )
      setDetail(refreshed)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/45 backdrop-blur-[1px]"
      onClick={onClose}
    >
      <div
        className="flex h-full w-full max-w-xl flex-col border-l border-[var(--border)] bg-[var(--surface)] shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] px-5 py-4">
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={meta.tone}>{meta.label}</Badge>
              {rec?.is_deleted && <Badge tone="danger">已失效/已删除</Badge>}
              {rec?.chat_name && <Badge tone="default">{rec.chat_name}</Badge>}
            </div>
            <h3 className="mt-1.5 mb-0 truncate text-sm font-semibold">
              {cleanFactTitle(rec?.title, rec?.content) || target.recordId}
            </h3>
            <div className="mt-0.5 font-mono text-[11px] text-[var(--muted)]">ID: {target.recordId}</div>
          </div>
          <Button size="sm" variant="ghost" onClick={onClose}>
            <X className="h-4 w-4" />
          </Button>
        </div>

        <div className="flex-1 overflow-y-auto px-5 py-4 flex flex-col gap-4">
          {loading && <div className="py-10 text-center text-xs text-[var(--muted)]">正在加载记录详情...</div>}
          {!loading && rec && (
            <>
              <Card className="flex flex-col gap-2 bg-[var(--bg)]">
                <div className="flex items-center justify-between text-xs text-[var(--muted)]">
                  <span>正文内容</span>
                  <span>{fmtTime(rec.updated_at || rec.created_at)}</span>
                </div>
                <div className="whitespace-pre-wrap break-words text-sm leading-relaxed text-[var(--text)]">
                  {rec.content || '(空内容)'}
                </div>
                {rec.source && (
                  <div className="mt-1 border-t border-[var(--border)] pt-2 font-mono text-[11px] text-[var(--muted)]">
                    来源：{rec.source}
                  </div>
                )}
              </Card>

              {/* Quick actions */}
              <div className="flex flex-wrap items-center gap-2">
                {rec.record_type === 'fact' ? (
                  <Button size="sm" variant="secondary" disabled={busy} onClick={toggleFactStatus}>
                    {rec.is_deleted ? (
                      <>
                        <RotateCcw className="h-3.5 w-3.5" /> 恢复该事实
                      </>
                    ) : (
                      <>
                        <Trash2 className="h-3.5 w-3.5" /> 撤回该事实
                      </>
                    )}
                  </Button>
                ) : (
                  (rec.record_type === 'paragraph' ||
                    rec.record_type === 'entity' ||
                    rec.record_type === 'relation') && (
                    <Button
                      size="sm"
                      variant="danger"
                      onClick={() => {
                        onJumpToErase({
                          mode: rec.record_type as 'paragraph' | 'entity' | 'relation',
                          value: rec.record_id,
                          label: rec.title,
                        })
                        onClose()
                      }}
                    >
                      <Trash2 className="h-3.5 w-3.5" /> 前往两阶段安全抹除
                    </Button>
                  )
                )}
                {rec.source && (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      onJumpToErase({
                        mode: 'source',
                        value: rec.source,
                        label: `来源 ${rec.source}`,
                      })
                      onClose()
                    }}
                  >
                    按同来源抹除
                  </Button>
                )}
              </div>

              {/* Linked Entities */}
              {detail.related.entities.length > 0 && (
                <div className="flex flex-col gap-2">
                  <div className="text-xs font-semibold text-[var(--text-secondary)]">
                    关联实体（{detail.related.entities.length}）
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {detail.related.entities.map((ent) => (
                      <button
                        key={ent.record_id}
                        type="button"
                        onClick={() => onNavigate({ recordType: 'entity', recordId: ent.record_id })}
                        className="rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2.5 py-1 text-xs hover:border-[var(--accent)] cursor-pointer"
                      >
                        {ent.name}{' '}
                        <span className="text-[10px] text-[var(--muted)]">×{ent.appearance_count}</span>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Linked Relations */}
              {detail.related.relations.length > 0 && (
                <div className="flex flex-col gap-2">
                  <div className="text-xs font-semibold text-[var(--text-secondary)]">
                    关联关系（{detail.related.relations.length}）
                  </div>
                  <div className="flex flex-col gap-1.5">
                    {detail.related.relations.map((rel) => (
                      <button
                        key={rel.record_id}
                        type="button"
                        onClick={() => onNavigate({ recordType: 'relation', recordId: rel.record_id })}
                        className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-left text-xs hover:border-[var(--accent)] cursor-pointer"
                      >
                        <span className="truncate">
                          <strong>{rel.subject}</strong> — {rel.predicate} → <strong>{rel.object}</strong>
                        </span>
                        <Badge tone={rel.is_inactive ? 'danger' : 'ok'}>
                          {rel.confidence.toFixed(2)}
                        </Badge>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Linked Paragraphs */}
              {detail.related.paragraphs.length > 0 && rec.record_type !== 'paragraph' && (
                <div className="flex flex-col gap-2">
                  <div className="text-xs font-semibold text-[var(--text-secondary)]">
                    支撑证据段落（{detail.related.paragraphs.length}）
                  </div>
                  <div className="flex flex-col gap-2">
                    {detail.related.paragraphs.map((p) => (
                      <button
                        key={p.record_id}
                        type="button"
                        onClick={() => onNavigate({ recordType: 'paragraph', recordId: p.record_id })}
                        className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 text-left text-xs hover:border-[var(--accent)] cursor-pointer"
                      >
                        <div className="line-clamp-3 text-[var(--text)]">{p.content}</div>
                        <div className="mt-1 font-mono text-[10px] text-[var(--muted)]">
                          {p.knowledge_type} · {fmtTime(p.created_at)}
                        </div>
                      </button>
                    ))}
                  </div>
                </div>
              )}

              {/* Metadata */}
              {rec.metadata && Object.keys(rec.metadata).length > 0 && (
                <div className="flex flex-col gap-1.5">
                  <div className="text-xs font-semibold text-[var(--text-secondary)]">元数据</div>
                  <pre className="m-0 overflow-x-auto rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 font-mono text-[11px] text-[var(--muted)]">
                    {JSON.stringify(rec.metadata, null, 2)}
                  </pre>
                </div>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
