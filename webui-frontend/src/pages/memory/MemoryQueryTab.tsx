import { useCallback, useEffect, useState } from 'react'
import { RefreshCw, Search, Sparkles, User } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card, Input, Select, Switch } from '@/components/ui/Primitives'
import type { SessionSummary } from '@/types/api'
import {
  RECORD_TYPE_META,
  cleanFactTitle,
  readableFactKey,
  type MemoryFactClaim,
  type MemoryProfileItem,
  type MemoryRecordItem,
  type MemoryRecordType,
} from './types'

const ALL_TYPES: MemoryRecordType[] = ['paragraph', 'entity', 'relation', 'episode', 'fact']

export function MemoryQueryTab({
  sessions,
  refreshKey,
  onSelectRecord,
}: {
  sessions: SessionSummary[]
  refreshKey: number
  onSelectRecord: (target: { recordType: MemoryRecordType; recordId: string }) => void
}) {
  const { toast } = useApp()
  const [subMode, setSubMode] = useState<'records' | 'profiles'>('records')

  // Records query state
  const [queryMode, setQueryMode] = useState<'filter' | 'semantic'>('filter')
  const [query, setQuery] = useState('')
  const [selectedTypes, setSelectedTypes] = useState<MemoryRecordType[]>([
    'paragraph',
    'relation',
    'episode',
    'fact',
  ])
  const [chatId, setChatId] = useState('')
  const [includeInactive, setIncludeInactive] = useState(false)
  const [records, setRecords] = useState<MemoryRecordItem[]>([])
  const [semanticHits, setSemanticHits] = useState<
    Array<{ id: string; text: string; score: number; source: string; kind: string; timestamp?: number }>
  >([])
  const [semanticModeLabel, setSemanticModeLabel] = useState('')
  const [loadingRecords, setLoadingRecords] = useState(false)

  // Profiles state
  const [profileQuery, setProfileQuery] = useState('')
  const [profiles, setProfiles] = useState<MemoryProfileItem[]>([])
  const [loadingProfiles, setLoadingProfiles] = useState(false)
  const [selectedProfileId, setSelectedProfileId] = useState('')
  const [profileDetail, setProfileDetail] = useState<{
    profile: {
      person_id: string
      person_name?: string
      nickname: string
      cardname: string
      summary: string
      traits: string[]
      evidence: Array<{ hash?: string; content?: string; type?: string }>
    }
    facts: MemoryFactClaim[]
  } | null>(null)
  const [loadingProfileDetail, setLoadingProfileDetail] = useState(false)

  const loadRecords = useCallback(async () => {
    setLoadingRecords(true)
    try {
      if (queryMode === 'semantic') {
        if (!query.trim()) {
          setSemanticHits([])
          setLoadingRecords(false)
          return
        }
        const res = await apiRequest<{
          ok: boolean
          error?: string
          retrieval_mode?: string
          hits?: Array<{ id: string; text: string; score: number; source: string; kind: string; timestamp?: number }>
        }>('/api/memory/search', {
          method: 'POST',
          body: JSON.stringify({
            query: query.trim(),
            session_id: chatId,
            mode: 'search',
            limit: 15,
          }),
        })
        if (!res.ok) {
          toast(res.error || '语义检索失败', 'error')
        }
        setSemanticHits(res.hits || [])
        setSemanticModeLabel(res.retrieval_mode || '')
      } else {
        const params = new URLSearchParams()
        if (query.trim()) params.set('query', query.trim())
        if (selectedTypes.length > 0) params.set('types', selectedTypes.join(','))
        if (chatId) params.set('chat_id', chatId)
        if (includeInactive) params.set('include_inactive', 'true')
        params.set('limit', '60')
        const res = await apiRequest<{ ok: boolean; items: MemoryRecordItem[] }>(
          `/api/memory/records/search?${params.toString()}`
        )
        setRecords(res.items || [])
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoadingRecords(false)
    }
  }, [queryMode, query, selectedTypes, chatId, includeInactive, toast])

  const loadProfiles = useCallback(async () => {
    setLoadingProfiles(true)
    try {
      const params = new URLSearchParams()
      if (profileQuery.trim()) params.set('query', profileQuery.trim())
      params.set('limit', '80')
      const res = await apiRequest<{ ok: boolean; items: MemoryProfileItem[] }>(
        `/api/memory/profiles?${params.toString()}`
      )
      setProfiles(res.items || [])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoadingProfiles(false)
    }
  }, [profileQuery, toast])

  const loadProfileDetail = useCallback(
    async (pid: string, forceRefresh = false) => {
      setSelectedProfileId(pid)
      setLoadingProfileDetail(true)
      try {
        const res = await apiRequest<{
          ok: boolean
          profile: {
            person_id: string
            nickname: string
            cardname: string
            summary: string
            traits: string[]
            evidence: Array<{ hash?: string; content?: string; type?: string }>
          }
          facts: MemoryFactClaim[]
        }>(`/api/memory/profiles/${encodeURIComponent(pid)}?force_refresh=${forceRefresh ? 'true' : 'false'}`)
        setProfileDetail({ profile: res.profile, facts: res.facts || [] })
        if (forceRefresh) {
          toast('人物画像已刷新', 'ok')
          loadProfiles()
        }
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error')
      } finally {
        setLoadingProfileDetail(false)
      }
    },
    [toast, loadProfiles]
  )

  useEffect(() => {
    if (subMode === 'records' && queryMode === 'filter') {
      loadRecords()
    }
  }, [subMode, queryMode, selectedTypes, chatId, includeInactive, refreshKey, loadRecords])

  useEffect(() => {
    if (subMode === 'profiles') {
      loadProfiles()
    }
  }, [subMode, refreshKey, loadProfiles])

  const toggleType = (t: MemoryRecordType) => {
    setSelectedTypes((prev) =>
      prev.includes(t) ? (prev.length > 1 ? prev.filter((x) => x !== t) : prev) : [...prev, t]
    )
  }

  return (
    <div className="flex flex-col gap-4">
      {/* Sub-mode switch: 文字记录 vs 人物画像 */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="inline-flex rounded-xl border border-[var(--border)] bg-[var(--surface)] p-1 text-xs font-medium">
          <button
            type="button"
            onClick={() => setSubMode('records')}
            className={`rounded-lg px-3.5 py-1.5 transition cursor-pointer ${
              subMode === 'records'
                ? 'bg-[var(--accent)] text-white'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            文字记录
          </button>
          <button
            type="button"
            onClick={() => setSubMode('profiles')}
            className={`rounded-lg px-3.5 py-1.5 transition cursor-pointer ${
              subMode === 'profiles'
                ? 'bg-[var(--accent)] text-white'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            人物画像
          </button>
        </div>

        {subMode === 'records' && (
          <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--surface)] p-0.5 text-xs">
            <button
              type="button"
              onClick={() => setQueryMode('filter')}
              className={`rounded-md px-2.5 py-1 cursor-pointer ${
                queryMode === 'filter' ? 'bg-[var(--bg)] font-medium text-[var(--text)]' : 'text-[var(--muted)]'
              }`}
            >
              库内筛选
            </button>
            <button
              type="button"
              onClick={() => setQueryMode('semantic')}
              className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 cursor-pointer ${
                queryMode === 'semantic' ? 'bg-[var(--bg)] font-medium text-[var(--accent)]' : 'text-[var(--muted)]'
              }`}
            >
              <Sparkles className="h-3 w-3" /> 语义召回
            </button>
          </div>
        )}
      </div>

      {subMode === 'records' ? (
        <div className="flex flex-col gap-3">
          {/* Search & filter bar */}
          <Card className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative flex-1 min-w-[220px]">
                <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[var(--muted)]" />
                <Input
                  className="pl-9"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter') loadRecords()
                  }}
                  placeholder={
                    queryMode === 'semantic'
                      ? '输入自然语言问题，测试 A_Memorix 向量+稀疏混合召回...'
                      : '按正文、实体名、三元组、来源或 Hash 关键词搜索...'
                  }
                />
              </div>
              <Select
                className="w-52 text-xs"
                value={chatId}
                onChange={(e) => setChatId(e.target.value)}
              >
                <option value="">全部聊天流</option>
                {sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.display_name}
                  </option>
                ))}
              </Select>
              <Button variant="primary" disabled={loadingRecords} onClick={loadRecords}>
                {loadingRecords ? '查询中...' : '查询'}
              </Button>
            </div>

            {queryMode === 'filter' && (
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-1.5">
                  {ALL_TYPES.map((t) => {
                    const active = selectedTypes.includes(t)
                    return (
                      <button
                        key={t}
                        type="button"
                        onClick={() => toggleType(t)}
                        className={`rounded-lg border px-2.5 py-1 text-xs font-medium transition cursor-pointer ${
                          active
                            ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                            : 'border-[var(--border)] bg-[var(--bg)] text-[var(--muted)]'
                        }`}
                      >
                        {RECORD_TYPE_META[t].label}
                      </button>
                    )
                  })}
                </div>
                <Switch
                  label="包含已删除 / 已撤回"
                  checked={includeInactive}
                  onChange={setIncludeInactive}
                />
              </div>
            )}
          </Card>

          {/* Results list */}
          {queryMode === 'semantic' ? (
            <div className="flex flex-col gap-2">
              {semanticModeLabel && (
                <div className="text-xs text-[var(--muted)]">
                  召回模式：<Badge tone="accent">{semanticModeLabel}</Badge> · 命中 {semanticHits.length} 条
                </div>
              )}
              {semanticHits.map((hit, idx) => (
                <Card
                  key={`${hit.id}-${idx}`}
                  className="flex flex-col gap-1.5 hover:border-[var(--accent)] transition cursor-pointer"
                >
                  <div
                    onClick={() => {
                      if (hit.id) {
                        const rtype: MemoryRecordType =
                          hit.kind === 'relation' || hit.kind === 'episode' || hit.kind === 'entity'
                            ? (hit.kind as MemoryRecordType)
                            : 'paragraph'
                        onSelectRecord({ recordType: rtype, recordId: hit.id })
                      }
                    }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Badge tone="accent">相关度 {hit.score.toFixed(3)}</Badge>
                        <Badge tone="default">{hit.kind}</Badge>
                      </div>
                      <span className="font-mono text-[11px] text-[var(--muted)]">{hit.source || hit.id.slice(0, 12)}</span>
                    </div>
                    <div className="mt-1.5 text-sm leading-relaxed text-[var(--text)]">{hit.text}</div>
                  </div>
                </Card>
              ))}
              {!loadingRecords && semanticHits.length === 0 && (
                <div className="rounded-xl border border-dashed border-[var(--border)] py-10 text-center text-xs text-[var(--muted)]">
                  输入查询词并点击「查询」查看语义混合召回结果
                </div>
              )}
            </div>
          ) : (
            <div className="flex flex-col gap-2">
              {records.map((rec) => {
                const meta = RECORD_TYPE_META[rec.record_type]
                return (
                  <button
                    key={`${rec.record_type}:${rec.record_id}`}
                    type="button"
                    onClick={() => onSelectRecord({ recordType: rec.record_type, recordId: rec.record_id })}
                    className="flex flex-col gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-3.5 text-left transition hover:border-[var(--accent)] cursor-pointer"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <Badge tone={meta.tone}>{meta.label}</Badge>
                        {rec.knowledge_type && rec.knowledge_type !== rec.record_type && (
                          <Badge tone="default">{rec.knowledge_type}</Badge>
                        )}
                        <Badge tone="default">{rec.chat_name || '全局'}</Badge>
                        {rec.is_deleted && <Badge tone="danger">已失效</Badge>}
                      </div>
                      <span className="text-[11px] text-[var(--muted)]">
                        {fmtTime(rec.updated_at || rec.created_at)}
                      </span>
                    </div>
                    <div className="text-sm font-medium text-[var(--text)] line-clamp-2">
                      {rec.summary || cleanFactTitle(rec.title, rec.content)}
                    </div>
                    {rec.source && (
                      <div className="truncate font-mono text-[11px] text-[var(--muted)]">来源：{rec.source}</div>
                    )}
                  </button>
                )
              })}
              {!loadingRecords && records.length === 0 && (
                <div className="rounded-xl border border-dashed border-[var(--border)] py-12 text-center text-xs text-[var(--muted)]">
                  当前条件下暂无长期记忆记录，可在「导入导出」写入一条事实或等待聊天摘要入库
                </div>
              )}
            </div>
          )}
        </div>
      ) : (
        /* Person Profiles Dual Pane */
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[320px_1fr]">
          <Card className="min-w-0 flex flex-col gap-3">
            <div className="flex gap-2">
              <Input
                value={profileQuery}
                onChange={(e) => setProfileQuery(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') loadProfiles()
                }}
                placeholder="搜索昵称 / QQ号 / 摘要..."
              />
              <Button size="sm" variant="secondary" disabled={loadingProfiles} onClick={loadProfiles}>
                搜索
              </Button>
            </div>
            <div className="flex max-h-[540px] flex-col gap-1.5 overflow-y-auto">
              {profiles.map((p) => {
                const active = p.person_id === selectedProfileId
                return (
                  <button
                    key={p.person_id}
                    type="button"
                    onClick={() => loadProfileDetail(p.person_id, false)}
                    className={`flex flex-col gap-1 rounded-xl border p-2.5 text-left transition cursor-pointer ${
                      active
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
                        : 'border-[var(--border)] bg-[var(--bg)] hover:border-[var(--accent)]/60'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate text-xs font-semibold">{p.person_name}</span>
                      {p.has_manual_override && <Badge tone="warn">手动覆写</Badge>}
                    </div>
                    <div className="font-mono text-[10px] text-[var(--muted)]">{p.person_id}</div>
                    {p.summary && (
                      <div className="line-clamp-2 text-[11px] text-[var(--text-secondary)]">{p.summary}</div>
                    )}
                  </button>
                )
              })}
              {!loadingProfiles && profiles.length === 0 && (
                <div className="py-8 text-center text-xs text-[var(--muted)]">暂无人物画像记录</div>
              )}
            </div>
          </Card>

          <Card className="min-w-0 flex flex-col gap-4">
            {!selectedProfileId ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-2 py-16 text-xs text-[var(--muted)]">
                <User className="h-8 w-8 opacity-40" />
                <span>从左侧选择一位人物查看完整画像、证据链与结构化事实</span>
              </div>
            ) : loadingProfileDetail ? (
              <div className="py-12 text-center text-xs text-[var(--muted)]">正在加载人物画像...</div>
            ) : (
              profileDetail && (
                <>
                  <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--border)] pb-3">
                    <div className="min-w-0 flex-1">
                      <h3 className="m-0 truncate text-base font-semibold">
                        {profileDetail.profile.person_name ||
                          profileDetail.profile.cardname ||
                          profileDetail.profile.nickname ||
                          profileDetail.profile.person_id}
                      </h3>
                      <div className="mt-0.5 truncate font-mono text-xs text-[var(--muted)]">
                        {profileDetail.profile.person_id}
                      </div>
                    </div>
                    <Button
                      className="shrink-0"
                      size="sm"
                      variant="secondary"
                      onClick={() => loadProfileDetail(selectedProfileId, true)}
                    >
                      <RefreshCw className="h-3.5 w-3.5" /> 刷新画像
                    </Button>
                  </div>

                  <div className="min-w-0 break-words rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3.5 text-sm leading-relaxed whitespace-pre-wrap">
                    {profileDetail.profile.summary || '暂未生成综合画像文本。'}
                  </div>

                  {profileDetail.facts.length > 0 && (
                    <div className="min-w-0 flex flex-col gap-2">
                      <div className="text-xs font-semibold text-[var(--text-secondary)]">
                        结构化事实账本（{profileDetail.facts.length}）
                      </div>
                      <div className="min-w-0 flex flex-col gap-1.5">
                        {profileDetail.facts.map((f) => {
                          const label = readableFactKey(f.fact_key)
                          return (
                            <button
                              key={f.claim_id}
                              type="button"
                              title={label ? `${label}：${f.value_text}` : f.value_text}
                              onClick={() => onSelectRecord({ recordType: 'fact', recordId: f.claim_id })}
                              className="flex min-w-0 items-center justify-between gap-2 overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-left text-xs hover:border-[var(--accent)] cursor-pointer"
                            >
                              <span className="min-w-0 flex-1 truncate">
                                {label ? (
                                  <>
                                    <strong>{label}</strong>：{f.value_text}
                                  </>
                                ) : (
                                  f.value_text
                                )}
                              </span>
                              <span className="shrink-0">
                                <Badge tone={f.status === 'active' ? 'ok' : 'danger'}>{f.status}</Badge>
                              </span>
                            </button>
                          )
                        })}
                      </div>
                    </div>
                  )}

                  {profileDetail.profile.evidence && profileDetail.profile.evidence.length > 0 && (
                    <div className="min-w-0 flex flex-col gap-2">
                      <div className="text-xs font-semibold text-[var(--text-secondary)]">
                        支撑记忆证据（{profileDetail.profile.evidence.length}）
                      </div>
                      <div className="min-w-0 flex flex-col gap-1.5">
                        {profileDetail.profile.evidence.map((ev, idx) => (
                          <button
                            key={`${ev.hash || idx}`}
                            type="button"
                            onClick={() => {
                              if (ev.hash) {
                                onSelectRecord({
                                  recordType: ev.type === 'relation' ? 'relation' : 'paragraph',
                                  recordId: ev.hash,
                                })
                              }
                            }}
                            className="min-w-0 overflow-hidden break-words rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-left text-xs hover:border-[var(--accent)] cursor-pointer"
                          >
                            <div className="line-clamp-2 break-words">{ev.content}</div>
                          </button>
                        ))}
                      </div>
                    </div>
                  )}
                </>
              )
            )}
          </Card>
        </div>
      )}
    </div>
  )
}
