import { useCallback, useEffect, useState } from 'react'
import {
  Ban,
  CheckCircle2,
  Edit3,
  Lock,
  RefreshCw,
  Search,
  Trash2,
  Unlock,
  Upload,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime, splitCsv } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Field,
  Input,
  Modal,
  Select,
  StatusLight,
  Textarea,
} from '@/components/ui/Primitives'

interface EmojiItem {
  emoji_hash: string
  format: string
  description: string
  emotion_tags: string[]
  content_tags: string[]
  is_registered: boolean
  is_banned: boolean
  is_locked: boolean
  status: 'adopted' | 'known' | 'unknown' | 'discarded'
  usage_count: number
  last_used_at: number | null
  registered_at: number | null
  created_at: number
}

interface EmojiStats {
  total: number
  adopted: number
  known: number
  unknown: number
  discarded: number
  locked: number
  recent_7d: number
  formats: Record<string, number>
  indexed_vectors: number
}

interface EmojiListResponse {
  items: EmojiItem[]
  total: number
  page: number
  page_size: number
  stats: EmojiStats
}

interface PendingUploadFile {
  file: File
  previewUrl: string
  dataBase64: string
  emotionText: string
  description: string
}

const STATUS_META: Record<
  'all' | 'adopted' | 'known' | 'unknown' | 'discarded',
  { label: string; tone: 'default' | 'ok' | 'warn' | 'danger' }
> = {
  all: { label: '全部表情', tone: 'default' },
  adopted: { label: '已注册 (可用)', tone: 'ok' },
  known: { label: '待审 · 已识别', tone: 'warn' },
  unknown: { label: '待审 · 未识别', tone: 'warn' },
  discarded: { label: '已禁用', tone: 'danger' },
}

export function EmojiTab({
  reloadSignal,
  openUploadSignal,
}: {
  reloadSignal: number
  openUploadSignal: number
}) {
  const { toast, refreshStatus } = useApp()
  const [statusFilter, setStatusFilter] = useState<'all' | 'adopted' | 'known' | 'unknown' | 'discarded'>('all')
  const [lockedFilter, setLockedFilter] = useState<'all' | 'locked' | 'unlocked'>('all')
  const [fmtFilter, setFmtFilter] = useState('all')
  const [sortBy, setSortBy] = useState('created')
  const [search, setSearch] = useState('')
  const [cardSize, setCardSize] = useState<'sm' | 'md' | 'lg'>('md')
  const [page, setPage] = useState(1)
  const pageSize = 36

  const [data, setData] = useState<EmojiListResponse>({
    items: [],
    total: 0,
    page: 1,
    page_size: pageSize,
    stats: {
      total: 0,
      adopted: 0,
      known: 0,
      unknown: 0,
      discarded: 0,
      locked: 0,
      recent_7d: 0,
      formats: {},
      indexed_vectors: 0,
    },
  })
  const [selectedHashes, setSelectedHashes] = useState<Set<string>>(new Set())

  // Semantic search test
  const [semQuery, setSemQuery] = useState('')
  const [semHits, setSemHits] = useState<Array<{ emoji_hash: string; description: string; score: number }> | null>(
    null
  )

  // Detail & Edit Modals
  const [detailItem, setDetailItem] = useState<EmojiItem | null>(null)
  const [editItem, setEditItem] = useState<EmojiItem | null>(null)
  const [editDesc, setEditDesc] = useState('')
  const [editEmotions, setEditEmotions] = useState('')
  const [editContents, setEditContents] = useState('')
  const [editStatus, setEditStatus] = useState<'adopted' | 'known' | 'unknown' | 'discarded'>('adopted')
  const [editLocked, setEditLocked] = useState(false)

  // Upload Modal
  const [uploadModalOpen, setUploadModalOpen] = useState(false)
  const [uploadQueue, setUploadQueue] = useState<PendingUploadFile[]>([])
  const [uploading, setUploading] = useState(false)

  const loadList = useCallback(async () => {
    const params = new URLSearchParams({
      status: statusFilter,
      fmt: fmtFilter,
      locked: lockedFilter,
      search: search.trim(),
      sort_by: sortBy,
      page: String(page),
      page_size: String(pageSize),
    })
    try {
      const res = await apiRequest<EmojiListResponse>(`/api/emojis?${params.toString()}`)
      setData(res)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }, [statusFilter, fmtFilter, lockedFilter, search, sortBy, page, toast])

  useEffect(() => {
    loadList()
  }, [loadList, reloadSignal])

  useEffect(() => {
    if (openUploadSignal > 0) {
      setUploadQueue([])
      setUploadModalOpen(true)
    }
  }, [openUploadSignal])

  const openEdit = (em: EmojiItem) => {
    setEditItem(em)
    setEditDesc(em.description)
    setEditEmotions((em.emotion_tags || []).join(', '))
    setEditContents((em.content_tags || []).join(', '))
    setEditStatus(em.status)
    setEditLocked(Boolean(em.is_locked))
  }

  const saveEdit = async () => {
    if (!editItem) return
    try {
      await apiRequest(`/api/emojis/${editItem.emoji_hash}`, {
        method: 'PATCH',
        body: JSON.stringify({
          description: editDesc,
          emotion_tags: splitCsv(editEmotions),
          content_tags: splitCsv(editContents),
          status: editStatus,
          is_locked: editLocked,
        }),
      })
      toast('表情包信息已更新', 'ok')
      setEditItem(null)
      await Promise.all([loadList(), refreshStatus()])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const toggleLock = async (em: EmojiItem) => {
    const nextLocked = !em.is_locked
    try {
      const res = await apiRequest<{ ok: boolean; emoji: EmojiItem }>(`/api/emojis/${em.emoji_hash}/lock`, {
        method: 'POST',
        body: JSON.stringify({ is_locked: nextLocked }),
      })
      toast(nextLocked ? '已启用锁定保护（不会被自动淘汰或误删）' : '已取消锁定保护', 'ok')
      if (detailItem?.emoji_hash === em.emoji_hash && res.emoji) {
        setDetailItem(res.emoji)
      }
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchSetLock = async (isLocked: boolean) => {
    const hashes = [...selectedHashes]
    if (!hashes.length) return
    try {
      const res = await apiRequest<{ ok: boolean; updated: number; skipped_banned: number }>(
        '/api/emojis/batch/lock',
        {
          method: 'POST',
          body: JSON.stringify({ emoji_hashes: hashes, is_locked: isLocked }),
        }
      )
      const skipNote = res.skipped_banned > 0 ? `（跳过 ${res.skipped_banned} 个已禁用表情）` : ''
      toast(`${isLocked ? '已锁定' : '已解锁'} ${res.updated} 个表情包${skipNote}`, 'ok')
      setSelectedHashes(new Set())
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const registerEmoji = async (hash: string) => {
    try {
      await apiRequest(`/api/emojis/${hash}/register`, { method: 'POST' })
      toast('已注册为可用表情包', 'ok')
      await Promise.all([loadList(), refreshStatus()])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const banEmoji = async (hash: string) => {
    try {
      await apiRequest(`/api/emojis/${hash}/ban`, { method: 'POST' })
      toast('已禁用该表情包', 'info')
      await Promise.all([loadList(), refreshStatus()])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const deleteEmoji = async (hash: string) => {
    try {
      await apiRequest(`/api/emojis/${hash}`, { method: 'DELETE' })
      toast('表情包已删除', 'ok')
      if (detailItem?.emoji_hash === hash) setDetailItem(null)
      await Promise.all([loadList(), refreshStatus()])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const batchDelete = async () => {
    const hashes = [...selectedHashes]
    if (!hashes.length || !window.confirm(`确定删除选中的 ${hashes.length} 个表情包吗？（已锁定的表情将自动跳过）`))
      return
    try {
      const res = await apiRequest<{ ok: boolean; deleted: number; skipped_locked?: number }>(
        '/api/emojis/batch/delete',
        {
          method: 'POST',
          body: JSON.stringify({ emoji_hashes: hashes }),
        }
      )
      const skipNote = res.skipped_locked ? `，跳过 ${res.skipped_locked} 个锁定保护表情` : ''
      toast(`已删除 ${res.deleted} 个表情包${skipNote}`, res.skipped_locked ? 'info' : 'ok')
      setSelectedHashes(new Set())
      await Promise.all([loadList(), refreshStatus()])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const handlePickFiles = async (files: FileList | null) => {
    if (!files || !files.length) return
    const items: PendingUploadFile[] = []
    for (const file of Array.from(files).slice(0, 20)) {
      const dataUrl = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader()
        reader.onload = () => resolve(String(reader.result || ''))
        reader.onerror = () => reject(new Error('读取文件失败'))
        reader.readAsDataURL(file)
      })
      items.push({
        file,
        previewUrl: dataUrl,
        dataBase64: dataUrl,
        emotionText: '',
        description: '',
      })
    }
    setUploadQueue((prev) => [...prev, ...items])
  }

  const submitUploads = async () => {
    if (!uploadQueue.length) return
    setUploading(true)
    let okCount = 0
    try {
      for (const item of uploadQueue) {
        const tags = splitCsv(item.emotionText)
        await apiRequest('/api/emojis/upload', {
          method: 'POST',
          body: JSON.stringify({
            data_base64: item.dataBase64,
            description: item.description.trim() || tags.join('、'),
            emotion_tags: tags,
          }),
        })
        okCount += 1
      }
      toast(`已成功上传并注册 ${okCount} 个表情包`, 'ok')
      setUploadModalOpen(false)
      setUploadQueue([])
      await Promise.all([loadList(), refreshStatus()])
    } catch (err) {
      toast(`上传中断（已成功 ${okCount} 个）：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setUploading(false)
    }
  }

  const gridClass =
    cardSize === 'sm'
      ? 'grid-cols-3 sm:grid-cols-4 md:grid-cols-6'
      : cardSize === 'lg'
        ? 'grid-cols-1 sm:grid-cols-2 md:grid-cols-3'
        : 'grid-cols-2 sm:grid-cols-3 md:grid-cols-4'

  const totalPages = Math.max(1, Math.ceil(data.total / pageSize))

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-[240px_1fr]">
      {/* Left Filter Sidebar (MaiBot EmojiBrowser SectionPanel) */}
      <Card className="flex flex-col gap-3 self-start p-3">
        <div>
          <div className="mb-1.5 text-xs font-semibold text-[var(--muted)]">按状态筛选</div>
          <div className="flex flex-col gap-1">
            {(
              [
                ['all', data.stats.total],
                ['adopted', data.stats.adopted],
                ['known', data.stats.known],
                ['unknown', data.stats.unknown],
                ['discarded', data.stats.discarded],
              ] as const
            ).map(([st, cnt]) => (
              <button
                key={st}
                type="button"
                onClick={() => {
                  setStatusFilter(st)
                  setPage(1)
                }}
                className={`flex items-center justify-between rounded-lg px-2.5 py-1.5 text-xs transition cursor-pointer ${
                  statusFilter === st
                    ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
                }`}
              >
                <span>{STATUS_META[st].label}</span>
                <span className="text-[11px] text-[var(--muted)]">{cnt}</span>
              </button>
            ))}
          </div>
        </div>

        <div className="border-t border-[var(--border)] pt-3">
          <div className="mb-1.5 text-xs font-semibold text-[var(--muted)]">锁定保护</div>
          <div className="flex flex-col gap-1">
            {(
              [
                ['all', '全部', data.stats.total],
                ['locked', '已锁定保护', data.stats.locked ?? 0],
                ['unlocked', '未锁定', Math.max(0, data.stats.total - (data.stats.locked ?? 0))],
              ] as const
            ).map(([lk, label, cnt]) => (
              <button
                key={lk}
                type="button"
                onClick={() => {
                  setLockedFilter(lk)
                  setPage(1)
                }}
                className={`flex items-center justify-between rounded-lg px-2.5 py-1.5 text-xs transition cursor-pointer ${
                  lockedFilter === lk
                    ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
                }`}
              >
                <span className="flex items-center gap-1.5">
                  {lk === 'locked' && <Lock className="h-3 w-3" />}
                  {label}
                </span>
                <span className="text-[11px] text-[var(--muted)]">{cnt}</span>
              </button>
            ))}
          </div>
        </div>

        <div className="border-t border-[var(--border)] pt-3">
          <Field label="文件格式">
            <Select
              className="py-1.5 text-xs"
              value={fmtFilter}
              onChange={(e) => {
                setFmtFilter(e.target.value)
                setPage(1)
              }}
            >
              <option value="all">全部格式</option>
              {Object.entries(data.stats.formats || {}).map(([fmt, cnt]) => (
                <option key={fmt} value={fmt}>
                  .{fmt} ({cnt})
                </option>
              ))}
            </Select>
          </Field>
        </div>

        <div>
          <Field label="排序方式">
            <Select className="py-1.5 text-xs" value={sortBy} onChange={(e) => setSortBy(e.target.value)}>
              <option value="created">最新入库</option>
              <option value="usage">使用次数最多</option>
              <option value="last_used">最近使用</option>
              <option value="registered">最新注册</option>
            </Select>
          </Field>
        </div>

        <div className="border-t border-[var(--border)] pt-3 text-xs text-[var(--muted)]">
          <div>近 7 天新增：{data.stats.recent_7d}</div>
          <div className="mt-1">已建 FAISS 向量：{data.stats.indexed_vectors}</div>
          <Button
            size="sm"
            variant="secondary"
            className="mt-2 w-full"
            onClick={async () => {
              const res = await apiRequest<{ ok: boolean; indexed_count?: number; error?: string }>(
                '/api/emojis/rebuild-index',
                { method: 'POST' }
              )
              await Promise.all([loadList(), refreshStatus()])
              toast(res.ok ? `已重建 ${res.indexed_count} 个表情向量` : res.error || '重建失败', res.ok ? 'ok' : 'error')
            }}
          >
            <RefreshCw className="h-3.5 w-3.5" /> 重建语义索引
          </Button>
        </div>
      </Card>

      {/* Right Main Area */}
      <div className="flex min-w-0 flex-col gap-3">
        {/* Toolbar */}
        <Card className="flex flex-col gap-3 p-3.5">
          <div className="flex flex-wrap items-center gap-2">
            <div className="relative min-w-[180px] flex-1">
              <Search className="pointer-events-none absolute top-2.5 left-2.5 h-3.5 w-3.5 text-[var(--muted)]" />
              <Input
                value={search}
                onChange={(e) => {
                  setSearch(e.target.value)
                  setPage(1)
                }}
                placeholder="按描述、情绪标签或哈希过滤..."
                className="pl-8 py-1.5 text-xs"
              />
            </div>

            <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 text-xs">
              {(['sm', 'md', 'lg'] as const).map((sz) => (
                <button
                  key={sz}
                  type="button"
                  onClick={() => setCardSize(sz)}
                  className={`rounded-md px-2 py-1 cursor-pointer ${
                    cardSize === sz ? 'bg-[var(--surface)] text-[var(--text)]' : 'text-[var(--muted)]'
                  }`}
                >
                  {sz === 'sm' ? '小' : sz === 'md' ? '中' : '大'}
                </button>
              ))}
            </div>

            <Button
              size="sm"
              variant="primary"
              onClick={() => {
                setUploadQueue([])
                setUploadModalOpen(true)
              }}
            >
              <Upload className="h-3.5 w-3.5" /> 上传表情包
            </Button>
          </div>

          {/* Semantic Search Bar */}
          <div className="flex flex-wrap items-center gap-2 border-t border-[var(--border)] pt-2.5">
            <Input
              className="flex-1 py-1.5 text-xs"
              value={semQuery}
              onChange={(e) => setSemQuery(e.target.value)}
              onKeyDown={async (e) => {
                if (e.key === 'Enter' && semQuery.trim()) {
                  const res = await apiRequest<{
                    hits: Array<{ emoji_hash: string; description: string; score: number }>
                  }>('/api/emojis/search', {
                    method: 'POST',
                    body: JSON.stringify({ query: semQuery.trim(), limit: 6 }),
                  })
                  setSemHits(res.hits || [])
                }
              }}
              placeholder="语义搜图测试（如：开心大笑 / 委屈巴巴 / 无语）..."
            />
            <Button
              size="sm"
              variant="secondary"
              onClick={async () => {
                if (!semQuery.trim()) return
                const res = await apiRequest<{
                  hits: Array<{ emoji_hash: string; description: string; score: number }>
                }>('/api/emojis/search', {
                  method: 'POST',
                  body: JSON.stringify({ query: semQuery.trim(), limit: 6 }),
                })
                setSemHits(res.hits || [])
              }}
            >
              语义测试
            </Button>
            {semHits !== null && (
              <Button size="sm" variant="ghost" onClick={() => setSemHits(null)}>
                清除结果
              </Button>
            )}
          </div>

          {semHits !== null && (
            <div className="flex flex-wrap gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5">
              {semHits.map((h) => (
                <div
                  key={h.emoji_hash}
                  className="flex items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2 py-1.5 text-xs"
                >
                  <img
                    src={`/api/emojis/${h.emoji_hash}/file`}
                    alt=""
                    className="h-9 w-9 rounded object-contain bg-[var(--bg)]"
                  />
                  <div>
                    <div className="max-w-[140px] truncate font-medium">{h.description || '(无描述)'}</div>
                    <div className="font-mono text-[11px] text-[var(--accent)]">得分 {h.score}</div>
                  </div>
                </div>
              ))}
              {semHits.length === 0 && <span className="text-xs text-[var(--muted)]">未命中匹配表情</span>}
            </div>
          )}

          {selectedHashes.size > 0 && (
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3 py-2 text-xs">
              <span className="font-medium text-[var(--accent)]">已选中 {selectedHashes.size} 个表情包</span>
              <div className="flex flex-wrap items-center gap-1.5">
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => setSelectedHashes(new Set(data.items.map((x) => x.emoji_hash)))}
                >
                  全选本页
                </Button>
                <Button size="sm" variant="secondary" onClick={() => batchSetLock(true)}>
                  <Lock className="h-3.5 w-3.5" /> 批量锁定
                </Button>
                <Button size="sm" variant="secondary" onClick={() => batchSetLock(false)}>
                  <Unlock className="h-3.5 w-3.5" /> 批量解锁
                </Button>
                <Button size="sm" variant="danger" onClick={batchDelete}>
                  <Trash2 className="h-3.5 w-3.5" /> 批量删除
                </Button>
                <Button size="sm" variant="ghost" onClick={() => setSelectedHashes(new Set())}>
                  取消选择
                </Button>
              </div>
            </div>
          )}
        </Card>

        {/* Responsive Emoji Card Grid */}
        <div className={`grid gap-3 ${gridClass}`}>
          {data.items.map((em) => {
            const checked = selectedHashes.has(em.emoji_hash)
            return (
              <Card
                key={em.emoji_hash}
                className={`flex flex-col gap-2 p-2.5 transition ${checked ? 'border-[var(--accent)]' : ''}`}
              >
                <div className="relative aspect-square overflow-hidden rounded-lg bg-[var(--bg)]">
                  <img
                    src={`/api/emojis/${em.emoji_hash}/file`}
                    alt={em.description || 'emoji'}
                    onClick={() => setDetailItem(em)}
                    className="h-full w-full cursor-pointer object-contain transition hover:scale-105"
                  />
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={(e) => {
                      setSelectedHashes((prev) => {
                        const next = new Set(prev)
                        if (e.target.checked) next.add(em.emoji_hash)
                        else next.delete(em.emoji_hash)
                        return next
                      })
                    }}
                    className="absolute top-1.5 left-1.5 h-4 w-4 cursor-pointer"
                  />
                  <span className="absolute top-1.5 right-1.5 rounded bg-black/60 px-1.5 py-0.5 font-mono text-[10px] text-white uppercase">
                    {em.format}
                  </span>
                  {em.is_locked && (
                    <span
                      title="已锁定保护，不会被自动替换或缓存清理"
                      className="absolute bottom-1.5 left-1.5 inline-flex items-center gap-0.5 rounded bg-amber-600/90 px-1.5 py-0.5 text-[10px] font-medium text-white"
                    >
                      <Lock className="h-2.5 w-2.5" /> 已锁定
                    </span>
                  )}
                </div>

                <div className="flex items-center justify-between gap-1 text-[11px] text-[var(--muted)]">
                  <span className="flex items-center gap-1">
                    <StatusLight
                      state={
                        em.status === 'adopted' ? 'ok' : em.status === 'discarded' ? 'danger' : 'warn'
                      }
                    />
                    {STATUS_META[em.status].label.split(' ')[0]}
                  </span>
                  <span className="font-mono">×{em.usage_count}</span>
                </div>

                <div className="line-clamp-2 min-h-[32px] text-xs text-[var(--text)]">
                  {em.description || em.emotion_tags.join('、') || (
                    <span className="text-[var(--muted)]">(待识别打标)</span>
                  )}
                </div>

                <div className="mt-auto flex items-center justify-between gap-1 border-t border-[var(--border)] pt-2">
                  <Button size="sm" variant="ghost" title="编辑标签与状态" onClick={() => openEdit(em)}>
                    <Edit3 className="h-3.5 w-3.5" />
                  </Button>
                  {em.status !== 'discarded' && (
                    <Button
                      size="sm"
                      variant="ghost"
                      title={em.is_locked ? '取消锁定保护' : '锁定保护（防止达到上限时被自动淘汰）'}
                      onClick={() => toggleLock(em)}
                    >
                      {em.is_locked ? (
                        <Lock className="h-3.5 w-3.5 text-amber-500" />
                      ) : (
                        <Unlock className="h-3.5 w-3.5 text-[var(--muted)]" />
                      )}
                    </Button>
                  )}
                  {em.status !== 'adopted' && (
                    <Button
                      size="sm"
                      variant="ghost"
                      title={em.status === 'discarded' ? '解封并注册' : '注册通过'}
                      onClick={() => registerEmoji(em.emoji_hash)}
                    >
                      <CheckCircle2 className="h-3.5 w-3.5 text-[var(--ok)]" />
                    </Button>
                  )}
                  {em.status !== 'discarded' && (
                    <Button
                      size="sm"
                      variant="ghost"
                      title={em.is_locked ? '已锁定，请先解锁后再禁用' : '禁用'}
                      disabled={em.is_locked}
                      onClick={() => banEmoji(em.emoji_hash)}
                    >
                      <Ban className="h-3.5 w-3.5 text-[var(--warn)]" />
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    title={em.is_locked ? '已锁定，请先解锁后再删除' : '删除'}
                    disabled={em.is_locked}
                    onClick={() => deleteEmoji(em.emoji_hash)}
                  >
                    <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                  </Button>
                </div>
              </Card>
            )
          })}
          {data.items.length === 0 && (
            <div className="col-span-full rounded-xl border border-dashed border-[var(--border)] py-12 text-center text-xs text-[var(--muted)]">
              当前筛选下暂无表情包，可点击「上传表情包」手动添加，或等收到 QQ 表情时自动偷取。
            </div>
          )}
        </div>

        <div className="flex items-center justify-between text-xs text-[var(--muted)]">
          <span>
            共 {data.total} 个 · 第 {page} / {totalPages} 页
          </span>
          <div className="flex items-center gap-1.5">
            <Button size="sm" variant="secondary" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
              上一页
            </Button>
            <Button size="sm" variant="secondary" disabled={page >= totalPages} onClick={() => setPage((p) => p + 1)}>
              下一页
            </Button>
          </div>
        </div>
      </div>

      {/* Modal: Emoji Detail */}
      <Modal
        open={detailItem !== null}
        onClose={() => setDetailItem(null)}
        title="表情包详情"
        subtitle={detailItem ? `SHA256: ${detailItem.emoji_hash.slice(0, 16)}...` : ''}
        footer={
          detailItem && (
            <div className="flex w-full items-center justify-between">
              <Button
                size="sm"
                variant="danger"
                disabled={detailItem.is_locked}
                title={detailItem.is_locked ? '请先解锁后再删除' : '删除表情包'}
                onClick={() => deleteEmoji(detailItem.emoji_hash)}
              >
                删除
              </Button>
              <div className="flex items-center gap-2">
                {detailItem.status !== 'discarded' && (
                  <Button size="sm" variant="secondary" onClick={() => toggleLock(detailItem)}>
                    {detailItem.is_locked ? (
                      <>
                        <Unlock className="h-3.5 w-3.5" /> 解除锁定
                      </>
                    ) : (
                      <>
                        <Lock className="h-3.5 w-3.5" /> 锁定保护
                      </>
                    )}
                  </Button>
                )}
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => {
                    const cur = detailItem
                    setDetailItem(null)
                    openEdit(cur)
                  }}
                >
                  编辑标签
                </Button>
                {detailItem.status !== 'adopted' ? (
                  <Button size="sm" variant="primary" onClick={() => registerEmoji(detailItem.emoji_hash)}>
                    注册为可用
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={detailItem.is_locked}
                    onClick={() => banEmoji(detailItem.emoji_hash)}
                  >
                    禁用
                  </Button>
                )}
              </div>
            </div>
          )
        }
      >
        {detailItem && (
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-[180px_1fr]">
            <div className="grid aspect-square place-items-center overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg)]">
              <img
                src={`/api/emojis/${detailItem.emoji_hash}/file`}
                alt=""
                className="h-full w-full object-contain"
              />
            </div>
            <div className="flex flex-col gap-2 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={STATUS_META[detailItem.status].tone}>{STATUS_META[detailItem.status].label}</Badge>
                {detailItem.is_locked && (
                  <Badge tone="warn">
                    <Lock className="mr-0.5 h-3 w-3" /> 已锁定保护
                  </Badge>
                )}
                <Badge>.{detailItem.format}</Badge>
                <span className="text-[var(--muted)]">使用 {detailItem.usage_count} 次</span>
              </div>
              <div>
                <div className="text-[var(--muted)]">描述</div>
                <div className="mt-0.5 text-sm text-[var(--text)]">{detailItem.description || '(空)'}</div>
              </div>
              <div>
                <div className="text-[var(--muted)]">情绪标签</div>
                <div className="mt-1 flex flex-wrap gap-1">
                  {detailItem.emotion_tags.map((t) => (
                    <Badge key={t} tone="accent">
                      {t}
                    </Badge>
                  ))}
                  {detailItem.emotion_tags.length === 0 && <span className="text-[var(--muted)]">无</span>}
                </div>
              </div>
              <div>
                <div className="text-[var(--muted)]">画面元素标签</div>
                <div className="mt-1 flex flex-wrap gap-1">
                  {detailItem.content_tags.map((t) => (
                    <Badge key={t}>{t}</Badge>
                  ))}
                  {detailItem.content_tags.length === 0 && <span className="text-[var(--muted)]">无</span>}
                </div>
              </div>
              <div className="mt-auto text-[var(--muted)]">
                入库：{fmtTime(detailItem.created_at)} · 最近使用：{fmtTime(detailItem.last_used_at)}
              </div>
            </div>
          </div>
        )}
      </Modal>

      {/* Modal: Edit Emoji */}
      <Modal
        open={editItem !== null}
        onClose={() => setEditItem(null)}
        title="编辑表情包标签与状态"
        footer={
          <>
            <Button variant="secondary" onClick={() => setEditItem(null)}>
              取消
            </Button>
            <Button variant="primary" onClick={saveEdit}>
              保存并更新索引
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-3">
          <Field label="状态">
            <Select
              value={editStatus}
              onChange={(e) => setEditStatus(e.target.value as 'adopted' | 'known' | 'unknown' | 'discarded')}
            >
              <option value="adopted">已注册 (adopted · 允许发图与语义检索)</option>
              <option value="known">待审 · 已识别 (known)</option>
              <option value="unknown">待审 · 未识别 (unknown · 清空描述)</option>
              <option value="discarded" disabled={editLocked}>
                {editLocked ? '已禁用（需先取消下方锁定保护）' : '已禁用 (discarded · 不再使用)'}
              </option>
            </Select>
          </Field>
          <Field label="情绪标签（逗号分隔）">
            <Input
              value={editEmotions}
              onChange={(e) => setEditEmotions(e.target.value)}
              placeholder="开心, 大笑, 调侃"
            />
          </Field>
          <Field label="描述 (description)">
            <Textarea rows={2} value={editDesc} onChange={(e) => setEditDesc(e.target.value)} />
          </Field>
          <Field label="画面元素标签（逗号分隔，可选）">
            <Input
              value={editContents}
              onChange={(e) => setEditContents(e.target.value)}
              placeholder="猫咪, 捂脸"
            />
          </Field>
          <label className="flex cursor-pointer items-center gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs text-[var(--text)]">
            <input
              type="checkbox"
              checked={editLocked}
              disabled={editStatus === 'discarded'}
              onChange={(e) => setEditLocked(e.target.checked)}
              className="h-4 w-4 cursor-pointer"
            />
            <Lock className="h-3.5 w-3.5 text-amber-500" />
            <span>
              {editStatus === 'discarded'
                ? '已禁用状态不可启用锁定保护（请先切回已注册/待审状态）'
                : '启用锁定保护（注册达上限时跳过自动淘汰，且防止缓存清理、禁用与误删）'}
            </span>
          </label>
        </div>
      </Modal>

      {/* Modal: Multi-File Upload */}
      <Modal
        open={uploadModalOpen}
        onClose={() => setUploadModalOpen(false)}
        title="手动上传表情包"
        subtitle="支持 jpg / png / gif / webp（单图 <= 10MB），自动按 SHA-256 去重并建立语义向量"
        maxWidth="max-w-2xl"
        footer={
          <>
            <Button variant="secondary" onClick={() => setUploadModalOpen(false)}>
              取消
            </Button>
            <Button variant="primary" disabled={uploading || uploadQueue.length === 0} onClick={submitUploads}>
              {uploading ? '上传中...' : `上传并注册 (${uploadQueue.length})`}
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <label className="flex cursor-pointer flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed border-[var(--border-strong)] bg-[var(--bg)] py-6 text-xs text-[var(--muted)] hover:border-[var(--accent)]">
            <Upload className="h-6 w-6 text-[var(--accent)]" />
            <span>点击选择一张或多张图片文件（jpg / png / gif / webp）</span>
            <input
              type="file"
              accept="image/png,image/jpeg,image/gif,image/webp"
              multiple
              className="hidden"
              onChange={(e) => handlePickFiles(e.target.files)}
            />
          </label>

          {uploadQueue.length > 0 && (
            <div className="flex max-h-72 flex-col gap-2 overflow-y-auto">
              {uploadQueue.map((item, idx) => (
                <div
                  key={`${item.file.name}-${idx}`}
                  className="flex items-center gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5"
                >
                  <img src={item.previewUrl} alt="" className="h-14 w-14 shrink-0 rounded-lg object-contain" />
                  <div className="grid flex-1 grid-cols-1 gap-2 sm:grid-cols-2">
                    <Input
                      className="py-1.5 text-xs"
                      value={item.emotionText}
                      onChange={(e) =>
                        setUploadQueue((prev) =>
                          prev.map((x, i) => (i === idx ? { ...x, emotionText: e.target.value } : x))
                        )
                      }
                      placeholder="情绪标签（逗号分隔，如：开心, 卖萌）"
                    />
                    <Input
                      className="py-1.5 text-xs"
                      value={item.description}
                      onChange={(e) =>
                        setUploadQueue((prev) =>
                          prev.map((x, i) => (i === idx ? { ...x, description: e.target.value } : x))
                        )
                      }
                      placeholder="简短画面描述（可选）"
                    />
                  </div>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => setUploadQueue((prev) => prev.filter((_, i) => i !== idx))}
                  >
                    <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                  </Button>
                </div>
              ))}
            </div>
          )}
        </div>
      </Modal>
    </div>
  )
}
