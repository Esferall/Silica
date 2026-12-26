import { useCallback, useEffect, useState } from 'react'
import {
  Check,
  Download,
  Edit3,
  Layers,
  Plus,
  Search,
  Star,
  Trash2,
  X,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Field,
  Input,
  Modal,
  Select,
  Switch,
  Textarea,
} from '@/components/ui/Primitives'
import { ChatScopeSidebar, type ChatCountItem, type ScopeSelection } from './ChatScopeSidebar'
import type { SessionSummary } from '@/types/api'

export interface ExpressionItem {
  id: number
  session_id: string
  display_name: string
  is_global: boolean
  situation: string
  style: string
  count: number
  checked: boolean
  modified_by: string
  is_curated: boolean
  created_at: number
  last_active_time: number
}

interface ExprResponse {
  items: ExpressionItem[]
  total: number
  page: number
  page_size: number
  summary: { total: number; curated: number; unchecked: number; global_count: number }
  chat_counts: ChatCountItem[]
}

export function ExpressionTab({
  sessions,
  reloadSignal,
  openCreateSignal,
}: {
  sessions: SessionSummary[]
  reloadSignal: number
  openCreateSignal: number
}) {
  const { toast } = useApp()
  const [viewMode, setViewMode] = useState<'list' | 'quick'>('list')
  const [scope, setScope] = useState<ScopeSelection>({ mode: 'all', sessionId: '', sharingGroupId: '' })
  const [reviewFilter, setReviewFilter] = useState<'all' | 'user_checked' | 'unchecked'>('all')
  const [sortBy, setSortBy] = useState('time')
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const pageSize = 25

  const [data, setData] = useState<ExprResponse>({
    items: [],
    total: 0,
    page: 1,
    page_size: pageSize,
    summary: { total: 0, curated: 0, unchecked: 0, global_count: 0 },
    chat_counts: [],
  })
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set())

  // Quick Card Reviewer State
  const [quickCards, setQuickCards] = useState<ExpressionItem[]>([])
  const [quickIdx, setQuickIdx] = useState(0)

  // Create / Edit Modal
  const [modalOpen, setModalOpen] = useState(false)
  const [editingItem, setEditingItem] = useState<ExpressionItem | null>(null)
  const [formSit, setFormSit] = useState('')
  const [formStyle, setFormStyle] = useState('')
  const [formGlobal, setFormGlobal] = useState(false)
  const [formSessionId, setFormSessionId] = useState('')

  const loadList = useCallback(async () => {
    const params = new URLSearchParams({
      review_filter: reviewFilter,
      sort_by: sortBy,
      search: search.trim(),
      page: String(page),
      page_size: String(pageSize),
    })
    if (scope.mode === 'chat' && scope.sessionId) params.set('session_id', scope.sessionId)
    if (scope.mode === 'group' && scope.sharingGroupId) params.set('sharing_group_id', scope.sharingGroupId)
    if (scope.mode === 'global') params.set('only_global', 'true')
    try {
      const res = await apiRequest<ExprResponse>(`/api/learning/expressions?${params.toString()}`)
      setData(res)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }, [reviewFilter, sortBy, search, page, scope, toast])

  useEffect(() => {
    loadList()
    setSelectedIds(new Set())
  }, [loadList, reloadSignal])

  useEffect(() => {
    if (openCreateSignal > 0) {
      openCreate()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openCreateSignal])

  const loadQuickCards = useCallback(async () => {
    try {
      const res = await apiRequest<ExprResponse>(
        '/api/learning/expressions?review_filter=unchecked&sort_by=time&page=1&page_size=40'
      )
      setQuickCards(res.items || [])
      setQuickIdx(0)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }, [toast])

  useEffect(() => {
    if (viewMode === 'quick') {
      loadQuickCards()
    }
  }, [viewMode, loadQuickCards])

  const handleQuickDecision = useCallback(
    async (approved: boolean) => {
      const card = quickCards[quickIdx]
      if (!card) return
      try {
        await apiRequest('/api/learning/expressions/review/batch', {
          method: 'POST',
          body: JSON.stringify({ items: [{ id: card.id, approved }] }),
        })
        toast(approved ? '已精选通过' : '已拒绝并移除', approved ? 'ok' : 'info')
        setQuickCards((prev) => prev.filter((c) => c.id !== card.id))
        setQuickIdx((prev) => Math.min(prev, Math.max(0, quickCards.length - 2)))
        loadList()
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error')
      }
    },
    [quickCards, quickIdx, toast, loadList]
  )

  useEffect(() => {
    if (viewMode !== 'quick') return
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'ArrowRight') {
        ev.preventDefault()
        handleQuickDecision(true)
      } else if (ev.key === 'ArrowLeft') {
        ev.preventDefault()
        handleQuickDecision(false)
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [viewMode, handleQuickDecision])

  const openCreate = () => {
    setEditingItem(null)
    setFormSit('')
    setFormStyle('')
    setFormGlobal(scope.mode === 'global')
    setFormSessionId(scope.mode === 'chat' ? scope.sessionId : sessions[0]?.session_id || '')
    setModalOpen(true)
  }

  const openEdit = (item: ExpressionItem) => {
    setEditingItem(item)
    setFormSit(item.situation)
    setFormStyle(item.style)
    setFormGlobal(item.is_global)
    setFormSessionId(item.session_id || sessions[0]?.session_id || '')
    setModalOpen(true)
  }

  const saveForm = async () => {
    if (!formSit.trim() || !formStyle.trim()) {
      toast('请填写语境与说话风格', 'error')
      return
    }
    try {
      if (editingItem) {
        await apiRequest(`/api/learning/expressions/${editingItem.id}`, {
          method: 'PATCH',
          body: JSON.stringify({
            situation: formSit.trim(),
            style: formStyle.trim(),
            is_global: formGlobal,
            session_id: formGlobal ? '' : formSessionId,
          }),
        })
        toast('表达已更新', 'ok')
      } else {
        await apiRequest('/api/learning/expressions', {
          method: 'POST',
          body: JSON.stringify({
            situation: formSit.trim(),
            style: formStyle.trim(),
            is_global: formGlobal,
            session_id: formGlobal ? '' : formSessionId,
          }),
        })
        toast('表达已添加', 'ok')
      }
      setModalOpen(false)
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const toggleCurate = async (item: ExpressionItem) => {
    try {
      await apiRequest(`/api/learning/expressions/${item.id}/review-status`, {
        method: 'PATCH',
        body: JSON.stringify({ approved: !item.is_curated }),
      })
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchCurate = async (approved: boolean) => {
    const ids = [...selectedIds]
    if (!ids.length) return
    try {
      await Promise.all(
        ids.map((id) =>
          apiRequest(`/api/learning/expressions/${id}/review-status`, {
            method: 'PATCH',
            body: JSON.stringify({ approved }),
          })
        )
      )
      toast(approved ? `已批量精选 ${ids.length} 条` : `已取消精选 ${ids.length} 条`, 'ok')
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchDelete = async () => {
    const ids = [...selectedIds]
    if (!ids.length || !window.confirm(`确定删除选中的 ${ids.length} 条表达吗？`)) return
    try {
      await apiRequest('/api/learning/expressions/batch/delete', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
      toast(`已删除 ${ids.length} 条表达`, 'ok')
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const clearCurrentChat = async () => {
    if (scope.mode !== 'chat' || !scope.sessionId) return
    if (!window.confirm('确定清空当前选中聊天的全部表达记录吗？')) return
    try {
      const res = await apiRequest<{ deleted: number }>('/api/learning/expressions/clear', {
        method: 'POST',
        body: JSON.stringify({ session_id: scope.sessionId }),
      })
      toast(`已清空 ${res.deleted} 条表达`, 'ok')
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const exportJson = async () => {
    try {
      const body: Record<string, unknown> = {}
      if (selectedIds.size > 0) body.ids = [...selectedIds]
      else if (scope.mode === 'chat') body.session_id = scope.sessionId
      else if (scope.mode === 'group') body.sharing_group_id = scope.sharingGroupId
      const payload = await apiRequest<Record<string, unknown>>('/api/learning/expressions/export', {
        method: 'POST',
        body: JSON.stringify(body),
      })
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `expressions-${Date.now()}.json`
      a.click()
      URL.revokeObjectURL(url)
      toast('表达 JSON 已导出（兼容 MaiBot 导入格式）', 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const totalPages = Math.max(1, Math.ceil(data.total / pageSize))
  const allOnPageSelected = data.items.length > 0 && data.items.every((it) => selectedIds.has(it.id))

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-[240px_1fr]">
      <ChatScopeSidebar
        kind="expression"
        chatCounts={data.chat_counts}
        totalCount={data.summary.total}
        globalCount={data.summary.global_count}
        selection={scope}
        onChange={(next) => {
          setScope(next)
          setPage(1)
        }}
      />

      <div className="flex min-w-0 flex-col gap-3">
        {/* Toolbar */}
        <Card className="flex flex-col gap-3 p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="relative min-w-[200px] flex-1">
              <Search className="pointer-events-none absolute top-2.5 left-2.5 h-3.5 w-3.5 text-[var(--muted)]" />
              <Input
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value)
                  setPage(1)
                }}
                placeholder="搜索语境 (situation) 或说话风格 (style)..."
                className="pl-8 py-1.5 text-xs"
              />
            </div>

            <Select
              className="w-28 py-1.5 text-xs"
              value={reviewFilter}
              onChange={(e) => {
                setReviewFilter(e.target.value as 'all' | 'user_checked' | 'unchecked')
                setPage(1)
              }}
            >
              <option value="all">全部 ({data.summary.total})</option>
              <option value="user_checked">仅精选 ({data.summary.curated})</option>
              <option value="unchecked">未精选 ({data.summary.unchecked})</option>
            </Select>

            <Select className="w-28 py-1.5 text-xs" value={sortBy} onChange={(e) => setSortBy(e.target.value)}>
              <option value="time">最近活跃</option>
              <option value="count">权重最高</option>
              <option value="created">最新创建</option>
              <option value="time_asc">最早活跃</option>
            </Select>

            <Button
              size="sm"
              variant={viewMode === 'quick' ? 'primary' : 'secondary'}
              onClick={() => setViewMode((v) => (v === 'quick' ? 'list' : 'quick'))}
            >
              <Layers className="h-3.5 w-3.5" />
              {viewMode === 'quick' ? '返回列表' : `卡片审核 (${data.summary.unchecked})`}
            </Button>

            <Button size="sm" variant="secondary" onClick={exportJson}>
              <Download className="h-3.5 w-3.5" /> 导出
            </Button>

            {scope.mode === 'chat' && (
              <Button size="sm" variant="danger" onClick={clearCurrentChat}>
                清空此聊
              </Button>
            )}
          </div>

          {/* Inline Bulk Action Bar */}
          {selectedIds.size > 0 && viewMode === 'list' && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3 py-2 text-xs">
              <span className="font-medium text-[var(--accent)]">已选中 {selectedIds.size} 条表达</span>
              <div className="flex items-center gap-1.5">
                <Button size="sm" variant="secondary" onClick={() => batchCurate(true)}>
                  <Star className="h-3.5 w-3.5" /> 批量精选
                </Button>
                <Button size="sm" variant="secondary" onClick={() => batchCurate(false)}>
                  取消精选
                </Button>
                <Button size="sm" variant="danger" onClick={batchDelete}>
                  <Trash2 className="h-3.5 w-3.5" /> 批量删除
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setSelectedIds(new Set())}>
                  取消选择
                </Button>
              </div>
            </div>
          )}
        </Card>

        {/* Quick Card Reviewer Mode (← Delete / → Curate) */}
        {viewMode === 'quick' ? (
          <Card className="flex flex-col items-center gap-4 py-8">
            {quickCards[quickIdx] ? (
              <>
                <div className="text-xs text-[var(--muted)]">
                  待审核卡片 {quickIdx + 1} / {quickCards.length}（支持键盘 ← 删除 / → 精选通过）
                </div>
                <div className="w-full max-w-lg rounded-2xl border border-[var(--border)] bg-[var(--bg)] p-6 shadow-sm">
                  <div className="mb-3 flex items-center justify-between text-xs">
                    <Badge tone="accent">{quickCards[quickIdx].display_name}</Badge>
                    <span className="text-[var(--muted)]">权重 {quickCards[quickIdx].count}</span>
                  </div>
                  <div className="text-xs text-[var(--muted)]">当语境为：</div>
                  <div className="mt-1 text-base font-semibold text-[var(--text)]">
                    {quickCards[quickIdx].situation}
                  </div>
                  <div className="mt-4 text-xs text-[var(--muted)]">说话风格为：</div>
                  <div className="mt-1 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3 text-sm text-[var(--text)]">
                    {quickCards[quickIdx].style}
                  </div>
                </div>
                <div className="flex items-center gap-4">
                  <Button variant="danger" onClick={() => handleQuickDecision(false)}>
                    <X className="h-4 w-4" /> ← 拒绝并删除
                  </Button>
                  <Button variant="primary" onClick={() => handleQuickDecision(true)}>
                    <Check className="h-4 w-4" /> → 精选通过
                  </Button>
                </div>
              </>
            ) : (
              <div className="py-6 text-center">
                <div className="text-sm font-medium text-[var(--ok)]">当前没有待审核的表达卡片</div>
                <Button size="sm" variant="secondary" className="mt-3" onClick={() => setViewMode('list')}>
                  返回表达列表
                </Button>
              </div>
            )}
          </Card>
        ) : (
          /* List Table View */
          <Card className="flex flex-col gap-3">
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-sm">
                <thead>
                  <tr className="border-b border-[var(--border)] text-xs text-[var(--muted)]">
                    <th className="w-8 py-2 pr-2">
                      <input
                        type="checkbox"
                        checked={allOnPageSelected}
                        onChange={(e) => {
                          if (e.target.checked) setSelectedIds(new Set(data.items.map((it) => it.id)))
                          else setSelectedIds(new Set())
                        }}
                      />
                    </th>
                    <th className="py-2 pr-3 font-medium">适用语境 (situation)</th>
                    <th className="py-2 pr-3 font-medium">说话风格 (style)</th>
                    <th className="py-2 pr-3 font-medium">来源聊天</th>
                    <th className="py-2 pr-3 font-medium">权重 / 时间</th>
                    <th className="py-2 text-right font-medium">操作</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border)]">
                  {data.items.map((item) => (
                    <tr key={item.id} className="hover:bg-[var(--surface-alt)]/40">
                      <td className="py-2.5 pr-2">
                        <input
                          type="checkbox"
                          checked={selectedIds.has(item.id)}
                          onChange={(e) => {
                            setSelectedIds((prev) => {
                              const next = new Set(prev)
                              if (e.target.checked) next.add(item.id)
                              else next.delete(item.id)
                              return next
                            })
                          }}
                        />
                      </td>
                      <td className="py-2.5 pr-3 text-xs font-medium text-[var(--text)]">{item.situation}</td>
                      <td className="py-2.5 pr-3 text-xs text-[var(--text-secondary)]">{item.style}</td>
                      <td className="py-2.5 pr-3">
                        <Badge tone={item.is_global ? 'accent' : 'default'}>{item.display_name}</Badge>
                      </td>
                      <td className="py-2.5 pr-3 text-xs text-[var(--muted)]">
                        <span className="font-mono">×{item.count}</span> · {fmtTime(item.last_active_time)}
                      </td>
                      <td className="py-2.5 text-right">
                        <div className="inline-flex items-center gap-1">
                          <Button
                            size="sm"
                            variant="ghost"
                            title={item.is_curated ? '取消精选' : '标记精选'}
                            onClick={() => toggleCurate(item)}
                          >
                            <Star
                              className={`h-3.5 w-3.5 ${
                                item.is_curated ? 'fill-[var(--warn)] text-[var(--warn)]' : 'text-[var(--muted)]'
                              }`}
                            />
                          </Button>
                          <Button size="sm" variant="ghost" onClick={() => openEdit(item)}>
                            <Edit3 className="h-3.5 w-3.5" />
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            onClick={async () => {
                              await apiRequest(`/api/learning/expressions/${item.id}`, { method: 'DELETE' })
                              toast('表达已删除', 'ok')
                              await loadList()
                            }}
                          >
                            <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {data.items.length === 0 && (
                    <tr>
                      <td colSpan={6} className="py-10 text-center text-xs text-[var(--muted)]">
                        当前筛选条件下暂无表达记录。
                        <button
                          type="button"
                          onClick={openCreate}
                          className="ml-1 font-medium text-[var(--accent)] underline cursor-pointer"
                        >
                          手动添加一条 →
                        </button>
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>

            {/* Pagination */}
            <div className="flex items-center justify-between border-t border-[var(--border)] pt-2.5 text-xs text-[var(--muted)]">
              <span>
                共 {data.total} 条 · 第 {page} / {totalPages} 页
              </span>
              <div className="flex items-center gap-1.5">
                <Button size="sm" variant="secondary" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
                  上一页
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => p + 1)}
                >
                  下一页
                </Button>
              </div>
            </div>
          </Card>
        )}
      </div>

      {/* Create / Edit Expression Modal */}
      <Modal
        open={modalOpen}
        onClose={() => setModalOpen(false)}
        title={editingItem ? '编辑表达方式' : '手动新建表达方式'}
        footer={
          <>
            <Button variant="secondary" onClick={() => setModalOpen(false)}>
              取消
            </Button>
            <Button variant="primary" onClick={saveForm}>
              <Plus className="h-3.5 w-3.5" /> 保存
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <Switch
            label="全局（所有聊天通用）"
            description="开启后该表达在所有群聊与私聊生效，并自动标记为精选"
            checked={formGlobal}
            onChange={setFormGlobal}
          />
          {!formGlobal && (
            <Field label="所属聊天">
              <Select value={formSessionId} onChange={(e) => setFormSessionId(e.target.value)}>
                <option value="">-- 请选择聊天流 --</option>
                {sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.display_name} ({s.chat_type === 'group' ? '群聊' : '私聊'})
                  </option>
                ))}
              </Select>
            </Field>
          )}
          <Field label="适用语境 (situation)">
            <Textarea
              rows={2}
              value={formSit}
              onChange={(e) => setFormSit(e.target.value)}
              placeholder="例如：群友分享搞笑截图或离谱经历时"
            />
          </Field>
          <Field label="说话风格 (style)">
            <Textarea
              rows={3}
              value={formStyle}
              onChange={(e) => setFormStyle(e.target.value)}
              placeholder="例如：简短调侃一句，带点轻松吐槽感"
            />
          </Field>
        </div>
      </Modal>
    </div>
  )
}
