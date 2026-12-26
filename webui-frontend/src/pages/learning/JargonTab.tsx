import { useCallback, useEffect, useState } from 'react'
import {
  CopyPlus,
  Download,
  Edit3,
  Lock,
  PauseCircle,
  PlayCircle,
  Search,
  Trash2,
  Unlock,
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

export interface JargonPeerScope {
  id: number
  session_id: string
  display_name: string
  is_global: boolean
  meaning: string
  is_jargon: boolean
  auto_update_paused: boolean
}

export interface JargonItem {
  id: number
  session_id: string
  display_name: string
  content: string
  meaning: string
  is_jargon: boolean
  is_complete: boolean
  is_global: boolean
  auto_update_paused: boolean
  created_by: 'AI' | 'MANUAL' | string
  count: number
  clues?: string[]
  peer_count?: number
  peer_scopes?: JargonPeerScope[]
  created_at: number
  updated_at: number
}

interface JargonResponse {
  items: JargonItem[]
  total: number
  page: number
  page_size: number
  summary: {
    total: number
    confirmed_jargon: number
    confirmed_not_jargon: number
    manual_jargon: number
    global_count: number
    complete_count: number
    paused_count?: number
    multi_scope_count?: number
  }
  chat_counts: ChatCountItem[]
}

export function JargonTab({
  sessions,
  reloadSignal,
  openCreateSignal,
}: {
  sessions: SessionSummary[]
  reloadSignal: number
  openCreateSignal: number
}) {
  const { toast } = useApp()
  const [scope, setScope] = useState<ScopeSelection>({ mode: 'all', sessionId: '', sharingGroupId: '' })
  const [classification, setClassification] = useState('total')
  const [sortBy, setSortBy] = useState('time')
  const [search, setSearch] = useState('')
  const [page, setPage] = useState(1)
  const pageSize = 25

  const [data, setData] = useState<JargonResponse>({
    items: [],
    total: 0,
    page: 1,
    page_size: pageSize,
    summary: {
      total: 0,
      confirmed_jargon: 0,
      confirmed_not_jargon: 0,
      manual_jargon: 0,
      global_count: 0,
      complete_count: 0,
    },
    chat_counts: [],
  })
  const [selectedIds, setSelectedIds] = useState<Set<number>>(new Set())

  // Create / Detail-Edit Modal
  const [modalOpen, setModalOpen] = useState(false)
  const [editingItem, setEditingItem] = useState<JargonItem | null>(null)
  const [forkSource, setForkSource] = useState<JargonItem | null>(null)
  const [formContent, setFormContent] = useState('')
  const [formMeaning, setFormMeaning] = useState('')
  const [formGlobal, setFormGlobal] = useState(false)
  const [formIsJargon, setFormIsJargon] = useState(true)
  const [formAutoUpdatePaused, setFormAutoUpdatePaused] = useState(false)
  const [formSessionId, setFormSessionId] = useState('')

  const loadList = useCallback(async () => {
    const params = new URLSearchParams({
      classification,
      sort_by: sortBy,
      search: search.trim(),
      page: String(page),
      page_size: String(pageSize),
    })
    if (classification !== 'global_count') {
      if (scope.mode === 'chat' && scope.sessionId) params.set('session_id', scope.sessionId)
      if (scope.mode === 'group' && scope.sharingGroupId) params.set('sharing_group_id', scope.sharingGroupId)
    }
    try {
      const res = await apiRequest<JargonResponse>(`/api/learning/jargons?${params.toString()}`)
      setData(res)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }, [classification, sortBy, search, page, scope, toast])

  useEffect(() => {
    loadList()
  }, [loadList, reloadSignal])

  useEffect(() => {
    if (openCreateSignal > 0) {
      openCreate()
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openCreateSignal])

  const openCreate = () => {
    setEditingItem(null)
    setForkSource(null)
    setFormContent('')
    setFormMeaning('')
    setFormGlobal(false)
    setFormIsJargon(true)
    setFormAutoUpdatePaused(false)
    setFormSessionId(scope.mode === 'chat' ? scope.sessionId : sessions[0]?.session_id || '')
    setModalOpen(true)
  }

  const openEdit = (item: JargonItem) => {
    setEditingItem(item)
    setForkSource(null)
    setFormContent(item.content)
    setFormMeaning(item.meaning)
    setFormGlobal(item.is_global)
    setFormIsJargon(item.is_jargon)
    setFormAutoUpdatePaused(Boolean(item.auto_update_paused))
    setFormSessionId(item.session_id || sessions[0]?.session_id || '')
    setModalOpen(true)
  }

  const openFork = (item: JargonItem) => {
    setEditingItem(null)
    setForkSource(item)
    setFormContent(item.content)
    setFormMeaning(item.meaning)
    const usedSids = new Set<string>([
      item.session_id,
      ...(item.peer_scopes || []).map((p) => p.session_id),
    ])
    const unusedSession = sessions.find((s) => !usedSids.has(s.session_id))
    const hasGlobal = item.is_global || (item.peer_scopes || []).some((p) => p.is_global)
    if (unusedSession) {
      setFormGlobal(false)
      setFormSessionId(unusedSession.session_id)
    } else if (!hasGlobal) {
      setFormGlobal(true)
      setFormSessionId('')
    } else {
      setFormGlobal(false)
      setFormSessionId(sessions[0]?.session_id || '')
    }
    setFormIsJargon(true)
    setFormAutoUpdatePaused(false)
    setModalOpen(true)
  }

  const saveForm = async () => {
    if (!formContent.trim()) {
      toast('请填写黑话词条', 'error')
      return
    }
    try {
      if (editingItem) {
        await apiRequest(`/api/learning/jargons/${editingItem.id}`, {
          method: 'PATCH',
          body: JSON.stringify({
            content: formContent.trim(),
            meaning: formMeaning.trim(),
            is_jargon: formIsJargon,
            is_global: formGlobal,
            auto_update_paused: formAutoUpdatePaused,
            session_id: formGlobal ? '' : formSessionId,
          }),
        })
        toast('黑话已更新', 'ok')
      } else if (forkSource) {
        await apiRequest(`/api/learning/jargons/${forkSource.id}/fork`, {
          method: 'POST',
          body: JSON.stringify({
            meaning: formMeaning.trim(),
            is_global: formGlobal,
            auto_update_paused: formAutoUpdatePaused,
            session_id: formGlobal ? '' : formSessionId,
          }),
        })
        toast('已为目标聊天流建立分义（匹配时优先使用本群专属释义）', 'ok')
      } else {
        await apiRequest('/api/learning/jargons', {
          method: 'POST',
          body: JSON.stringify({
            content: formContent.trim(),
            meaning: formMeaning.trim(),
            is_global: formGlobal,
            auto_update_paused: formAutoUpdatePaused,
            session_id: formGlobal ? '' : formSessionId,
          }),
        })
        toast('手动黑话已添加（默认已固定含义）', 'ok')
      }
      setModalOpen(false)
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const toggleAutoUpdatePaused = async (item: JargonItem) => {
    const nextPaused = !item.auto_update_paused
    try {
      await apiRequest(`/api/learning/jargons/${item.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ auto_update_paused: nextPaused }),
      })
      toast(
        nextPaused ? `已暂停「${item.content}」的 AI 自动更新` : `已恢复「${item.content}」的 AI 自动更新`,
        'ok'
      )
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchSetPaused = async (paused: boolean) => {
    const ids = [...selectedIds]
    if (!ids.length) return
    try {
      await apiRequest('/api/learning/jargons/batch/set-paused', {
        method: 'POST',
        body: JSON.stringify({ ids, auto_update_paused: paused }),
      })
      toast(paused ? `已暂停 ${ids.length} 条词条的自动更新` : `已恢复 ${ids.length} 条词条的自动更新`, 'ok')
      setSelectedIds(new Set())
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const togglePinMeaning = async () => {
    if (!editingItem) return
    const nextPinned = editingItem.created_by !== 'MANUAL'
    if (nextPinned && !formMeaning.trim()) {
      toast('含义为空时无法固定，请先填写释义', 'error')
      return
    }
    try {
      const res = await apiRequest<{ item: JargonItem }>(`/api/learning/jargons/${editingItem.id}`, {
        method: 'PATCH',
        body: JSON.stringify({
          meaning: formMeaning.trim(),
          created_by: nextPinned ? 'MANUAL' : 'AI',
          is_jargon: nextPinned ? true : formIsJargon,
        }),
      })
      setEditingItem(res.item)
      setFormIsJargon(res.item.is_jargon)
      toast(
        nextPinned ? '已固定含义：后续 AI 学习不会覆盖此释义' : '已取消固定：允许后续 AI 学习更新此释义',
        'ok'
      )
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchSetJargon = async (isJargon: boolean) => {
    const ids = [...selectedIds]
    if (!ids.length) return
    try {
      await apiRequest('/api/learning/jargons/batch/set-jargon', {
        method: 'POST',
        body: JSON.stringify({ ids, is_jargon: isJargon }),
      })
      toast(isJargon ? `已将 ${ids.length} 条标记为黑话` : `已将 ${ids.length} 条标记为无黑话`, 'ok')
      setSelectedIds(new Set())
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchDelete = async () => {
    const ids = [...selectedIds]
    if (!ids.length || !window.confirm(`确定删除选中的 ${ids.length} 条黑话吗？`)) return
    try {
      await apiRequest('/api/learning/jargons/batch/delete', {
        method: 'POST',
        body: JSON.stringify({ ids }),
      })
      toast(`已删除 ${ids.length} 条黑话`, 'ok')
      setSelectedIds(new Set())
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
      const payload = await apiRequest<Record<string, unknown>>('/api/learning/jargons/export', {
        method: 'POST',
        body: JSON.stringify(body),
      })
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `jargons-${Date.now()}.json`
      a.click()
      URL.revokeObjectURL(url)
      toast('黑话 JSON 已导出（兼容 MaiBot 导入格式）', 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const totalPages = Math.max(1, Math.ceil(data.total / pageSize))
  const allOnPageSelected = data.items.length > 0 && data.items.every((it) => selectedIds.has(it.id))

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-[240px_1fr]">
      <ChatScopeSidebar
        kind="jargon"
        chatCounts={data.chat_counts}
        totalCount={data.summary.total}
        selection={scope}
        onChange={(next) => {
          setScope(next)
          if (classification === 'global_count' && next.mode !== 'all') setClassification('total')
          setPage(1)
        }}
      />

      <div className="flex min-w-0 flex-col gap-3">
        {/* Toolbar with MaiBot's 6-way Classification Dropdown */}
        <Card className="flex flex-col gap-3 p-3.5">
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative min-w-[200px] flex-1">
              <Search className="pointer-events-none absolute top-2.5 left-2.5 h-3.5 w-3.5 text-[var(--muted)]" />
              <Input
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value)
                  setPage(1)
                }}
                placeholder="搜索黑话词条或释义..."
                className="pl-8 py-1.5 text-xs"
              />
            </div>

            <Select
              className="w-44 py-1.5 text-xs"
              value={classification}
              onChange={(e) => {
                const v = e.target.value
                setClassification(v)
                if (v === 'global_count') setScope({ mode: 'all', sessionId: '', sharingGroupId: '' })
                setPage(1)
              }}
            >
              <option value="total">总数量 ({data.summary.total})</option>
              <option value="confirmed_jargon">已确认黑话 ({data.summary.confirmed_jargon})</option>
              <option value="confirmed_not_jargon">无黑话 ({data.summary.confirmed_not_jargon})</option>
              <option value="manual_jargon">手动/固定黑话 ({data.summary.manual_jargon})</option>
              <option value="paused">暂停自动更新 ({data.summary.paused_count ?? 0})</option>
              <option value="multi_scope">多群分义 ({data.summary.multi_scope_count ?? 0})</option>
              <option value="global_count">全局黑话 ({data.summary.global_count})</option>
              <option value="complete_count">推断完成 ({data.summary.complete_count})</option>
            </Select>

            <Select className="w-28 py-1.5 text-xs" value={sortBy} onChange={(e) => setSortBy(e.target.value)}>
              <option value="time">最近更新</option>
              <option value="count">出现最多</option>
              <option value="created">最新创建</option>
              <option value="time_asc">最早更新</option>
            </Select>

            <Button size="sm" variant="secondary" onClick={exportJson}>
              <Download className="h-3.5 w-3.5" /> 导出
            </Button>
          </div>

          {selectedIds.size > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3 py-2 text-xs">
              <span className="font-medium text-[var(--accent)]">已选中 {selectedIds.size} 条词条</span>
              <div className="flex flex-wrap items-center gap-1.5">
                <Button size="sm" variant="secondary" onClick={() => batchSetJargon(true)}>
                  标记为黑话
                </Button>
                <Button size="sm" variant="secondary" onClick={() => batchSetJargon(false)}>
                  标记为无黑话
                </Button>
                <Button size="sm" variant="secondary" onClick={() => batchSetPaused(true)}>
                  <PauseCircle className="h-3.5 w-3.5" /> 暂停自动更新
                </Button>
                <Button size="sm" variant="secondary" onClick={() => batchSetPaused(false)}>
                  <PlayCircle className="h-3.5 w-3.5" /> 恢复自动更新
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
                  <th className="py-2 pr-3 font-medium">词条</th>
                  <th className="py-2 pr-3 font-medium">含义释义</th>
                  <th className="py-2 pr-3 font-medium">状态与范围</th>
                  <th className="py-2 pr-3 font-medium">频次 / 更新</th>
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
                    <td className="py-2.5 pr-3 text-xs font-semibold text-[var(--text)]">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span>{item.content}</span>
                        {item.created_by === 'MANUAL' && (
                          <span title="已固定含义，AI 不会覆盖">
                            <Lock className="h-3 w-3 text-[var(--accent)]" />
                          </span>
                        )}
                        {item.auto_update_paused && (
                          <span title="已暂停 AI 自动更新释义">
                            <PauseCircle className="h-3 w-3 text-amber-500" />
                          </span>
                        )}
                        {(item.peer_count ?? 0) > 0 && (
                          <button
                            type="button"
                            onClick={() => {
                              setSearch(item.content)
                              setScope({ mode: 'all', sessionId: '', sharingGroupId: '' })
                              setClassification('total')
                              setPage(1)
                            }}
                            title="点击查看该词条在全部聊天流中的不同释义"
                            className="cursor-pointer rounded bg-[var(--accent-soft)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--accent)] hover:underline"
                          >
                            多群分义 ({(item.peer_count ?? 0) + 1})
                          </button>
                        )}
                      </div>
                    </td>
                    <td className="py-2.5 pr-3 text-xs text-[var(--text-secondary)]">
                      {item.meaning || <span className="text-[var(--muted)]">(暂无释义)</span>}
                    </td>
                    <td className="py-2.5 pr-3">
                      <div className="flex flex-wrap gap-1">
                        <Badge tone={item.is_jargon ? 'ok' : 'default'}>{item.is_jargon ? '黑话' : '无黑话'}</Badge>
                        {item.is_global ? (
                          <Badge tone="accent">全局</Badge>
                        ) : (
                          <Badge>{item.display_name}</Badge>
                        )}
                        {item.auto_update_paused && <Badge tone="warn">已暂停更新</Badge>}
                      </div>
                    </td>
                    <td className="py-2.5 pr-3 text-xs text-[var(--muted)]">
                      ×{item.count} · {fmtTime(item.updated_at)}
                    </td>
                    <td className="py-2.5 text-right">
                      <div className="inline-flex items-center gap-1">
                        <Button
                          size="sm"
                          variant="ghost"
                          title={item.auto_update_paused ? '恢复 AI 自动更新' : '暂停 AI 自动更新'}
                          onClick={() => toggleAutoUpdatePaused(item)}
                        >
                          {item.auto_update_paused ? (
                            <PlayCircle className="h-3.5 w-3.5 text-[var(--ok)]" />
                          ) : (
                            <PauseCircle className="h-3.5 w-3.5 text-[var(--muted)]" />
                          )}
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          title="为其他聊天流添加不同释义（按群分义）"
                          onClick={() => openFork(item)}
                        >
                          <CopyPlus className="h-3.5 w-3.5 text-[var(--accent)]" />
                        </Button>
                        <Button size="sm" variant="ghost" title="编辑词条" onClick={() => openEdit(item)}>
                          <Edit3 className="h-3.5 w-3.5" />
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={async () => {
                            await apiRequest(`/api/learning/jargons/${item.id}`, { method: 'DELETE' })
                            toast('黑话已删除', 'ok')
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
                      当前筛选条件下暂无黑话词条。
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
      </div>

      {/* Create / Fork / Detail-Edit Jargon Modal (with 固定含义 / 暂停自动更新 / 多群分义 / 学习线索) */}
      <Modal
        open={modalOpen}
        onClose={() => setModalOpen(false)}
        title={
          editingItem
            ? `编辑黑话 · ${editingItem.content}`
            : forkSource
              ? `为其他聊天添加分义 · ${forkSource.content}`
              : '手动新建黑话词条'
        }
        footer={
          <div className="flex w-full items-center justify-between gap-2">
            <div>
              {editingItem && (
                <Button size="sm" variant="secondary" onClick={togglePinMeaning}>
                  {editingItem.created_by === 'MANUAL' ? (
                    <>
                      <Unlock className="h-3.5 w-3.5" /> 取消固定
                    </>
                  ) : (
                    <>
                      <Lock className="h-3.5 w-3.5" /> 固定含义
                    </>
                  )}
                </Button>
              )}
            </div>
            <div className="flex items-center gap-2">
              <Button variant="secondary" onClick={() => setModalOpen(false)}>
                取消
              </Button>
              <Button variant="primary" onClick={saveForm}>
                {forkSource ? '创建分义' : '保存'}
              </Button>
            </div>
          </div>
        }
      >
        <div className="flex flex-col gap-4">
          <Field label="词条 (content)">
            <Input
              value={formContent}
              disabled={forkSource !== null}
              onChange={(e) => setFormContent(e.target.value)}
              placeholder="例如：鸽子 / 暴打老板 / 某群专属梗"
            />
          </Field>
          <Field label="含义释义 (meaning)">
            <Textarea
              rows={3}
              value={formMeaning}
              onChange={(e) => setFormMeaning(e.target.value)}
              placeholder="解释这个词条在目标聊天里的专属含义，匹配时将优先使用当前聊天流释义"
            />
          </Field>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <Switch label="确认为黑话" checked={formIsJargon} onChange={setFormIsJargon} />
            <Switch label="全局生效" checked={formGlobal} onChange={setFormGlobal} />
            <Switch
              label="暂停 AI 自动更新"
              checked={formAutoUpdatePaused}
              onChange={setFormAutoUpdatePaused}
            />
          </div>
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
          {editingItem && (
            <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs text-[var(--muted)]">
              当前保护状态：
              {editingItem.created_by === 'MANUAL'
                ? ' 已固定含义（MANUAL），'
                : ' 自动演进（AI），'}
              {formAutoUpdatePaused
                ? '已暂停自动更新（AI 仅累计频次与语境线索，不会覆写释义）。'
                : editingItem.created_by === 'MANUAL'
                  ? 'AI 不会覆盖此释义。'
                  : '后续 AI 学习可根据新语境更新此释义。'}
            </div>
          )}
          {editingItem && (editingItem.peer_scopes?.length ?? 0) > 0 && (
            <div className="flex flex-col gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
              <div className="font-semibold text-[var(--text)]">
                同词条在其他聊天流的分义（匹配优先级：本群 &gt; 互通组 &gt; 全局）
              </div>
              {editingItem.peer_scopes!.map((p) => (
                <div
                  key={p.id}
                  className="flex flex-wrap items-baseline justify-between gap-2 border-t border-[var(--border)] pt-1.5"
                >
                  <Badge tone={p.is_global ? 'accent' : 'default'}>{p.display_name}</Badge>
                  <span className="flex-1 text-[var(--text-secondary)]">{p.meaning || '(暂无释义)'}</span>
                </div>
              ))}
            </div>
          )}
          {editingItem && (editingItem.clues?.length ?? 0) > 0 && (
            <div className="flex flex-col gap-1 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
              <div className="font-semibold text-[var(--text)]">
                最近学习线索（{editingItem.clues!.length} 条语境样本）
              </div>
              <ul className="m-0 flex max-h-32 list-disc flex-col gap-1 overflow-y-auto pl-4 text-[var(--text-secondary)]">
                {editingItem.clues!.map((c, idx) => (
                  <li key={`${idx}-${c.slice(0, 12)}`}>{c}</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      </Modal>
    </div>
  )
}
