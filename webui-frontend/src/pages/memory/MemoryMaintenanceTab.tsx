import { useCallback, useEffect, useState } from 'react'
import {
  ArchiveRestore,
  BookOpen,
  ExternalLink,
  Flame,
  History,
  Pin,
  Play,
  RefreshCw,
  RotateCcw,
  Search,
  Snowflake,
  Trash2,
  UserCog,
  Wrench,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card, Input, Textarea } from '@/components/ui/Primitives'
import type { MemoryProfileItem, MemoryRecordType } from './types'

type SubTab = 'profiles' | 'v5' | 'episodes' | 'corrections'

interface ProfileEvidenceItem {
  evidence_key: string
  evidence_type: string
  hash: string
  content: string
  source: string
  confidence?: number | null
  deletable?: boolean
  not_deletable_reason?: string
}

interface V5RelationItem {
  hash: string
  subject: string
  predicate: string
  object: string
  state?: string
  is_pinned?: boolean
  confidence?: number
  retention_score?: number
  reinforcement_count?: number
  inactive_reason?: string
  deleted_at?: number
}

interface EpisodeItem {
  episode_id: string
  title?: string
  summary?: string
  source?: string
  event_time_start?: number
  event_time_end?: number
  updated_at?: number
  created_at?: number
}

interface FeedbackCorrectionItem {
  task_id: number
  status?: string
  rollback_status?: string
  query?: string
  summary?: string
  session_id?: string
  created_at?: number
  updated_at?: number
}

interface Props {
  refreshKey: number
  onSelectRecord: (target: { recordType: MemoryRecordType; recordId: string }) => void
  onMutated: () => void
}

export function MemoryMaintenanceTab({ refreshKey, onSelectRecord, onMutated }: Props) {
  const { toast } = useApp()
  const [subTab, setSubTab] = useState<SubTab>('profiles')
  const [busy, setBusy] = useState(false)

  // --- 1. Profile Maintenance ---
  const [profileQuery, setProfileQuery] = useState('')
  const [profiles, setProfiles] = useState<MemoryProfileItem[]>([])
  const [selectedPersonId, setSelectedPersonId] = useState('')
  const [customPersonId, setCustomPersonId] = useState('')
  const [overrideText, setOverrideText] = useState('')
  const [hasOverride, setHasOverride] = useState(false)
  const [aliasesInput, setAliasesInput] = useState('')
  const [effectiveAliases, setEffectiveAliases] = useState<string[]>([])
  const [evidences, setEvidences] = useState<ProfileEvidenceItem[]>([])
  const [profileLoading, setProfileLoading] = useState(false)

  // --- 2. V5 Relation Lifecycle & Recycle Bin ---
  const [v5Summary, setV5Summary] = useState<Record<string, unknown>>({})
  const [v5Query, setV5Query] = useState('')
  const [v5Items, setV5Items] = useState<V5RelationItem[]>([])
  const [recycleItems, setRecycleItems] = useState<V5RelationItem[]>([])
  const [v5Loading, setV5Loading] = useState(false)

  // --- 3. Episodes ---
  const [episodeStatus, setEpisodeStatus] = useState<Record<string, unknown>>({})
  const [episodeQuery, setEpisodeQuery] = useState('')
  const [episodes, setEpisodes] = useState<EpisodeItem[]>([])
  const [episodesLoading, setEpisodesLoading] = useState(false)

  // --- 4. Feedback Corrections ---
  const [correctionQuery, setCorrectionQuery] = useState('')
  const [corrections, setCorrections] = useState<FeedbackCorrectionItem[]>([])
  const [correctionsLoading, setCorrectionsLoading] = useState(false)

  // === Loaders ===
  const loadProfiles = useCallback(async () => {
    try {
      const res = await apiRequest<{ profiles?: MemoryProfileItem[]; items?: MemoryProfileItem[] }>(
        `/api/memory/profiles?query=${encodeURIComponent(profileQuery)}&limit=80`
      )
      setProfiles(res.profiles || res.items || [])
    } catch (err) {
      toast(`加载人物画像列表失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    }
  }, [profileQuery, toast])

  const loadSelectedProfile = useCallback(
    async (pid: string) => {
      if (!pid.trim()) return
      setProfileLoading(true)
      try {
        const [evRes, aliasRes] = await Promise.all([
          apiRequest<{
            success: boolean
            has_manual_override?: boolean
            manual_override_text?: string
            profile_text?: string
            evidence?: ProfileEvidenceItem[]
          }>(`/api/memory/profiles/${encodeURIComponent(pid)}/evidence?limit=40`),
          apiRequest<{
            success: boolean
            effective_aliases?: string[]
            manual_aliases?: string[]
            derived_aliases?: string[]
          }>(`/api/memory/profiles/${encodeURIComponent(pid)}/aliases`),
        ])
        setHasOverride(Boolean(evRes.has_manual_override))
        setOverrideText(evRes.manual_override_text || evRes.profile_text || '')
        setEvidences(evRes.evidence || [])
        const eff = aliasRes.effective_aliases || aliasRes.derived_aliases || []
        const manual = aliasRes.manual_aliases && aliasRes.manual_aliases.length > 0 ? aliasRes.manual_aliases : eff
        setEffectiveAliases(eff)
        setAliasesInput(manual.join(', '))
      } catch (err) {
        toast(`加载画像详情失败：${err instanceof Error ? err.message : String(err)}`, 'error')
      } finally {
        setProfileLoading(false)
      }
    },
    [toast]
  )

  const loadV5Data = useCallback(
    async (targetOverride?: string) => {
      setV5Loading(true)
      const q = (targetOverride !== undefined ? targetOverride : v5Query).trim()
      try {
        const [stRes, binRes] = await Promise.all([
          apiRequest<Record<string, unknown>>(
            `/api/memory/v5/status?target=${encodeURIComponent(q)}&limit=60`
          ),
          apiRequest<{ items?: V5RelationItem[] }>('/api/memory/v5/recycle-bin?limit=60'),
        ])
        setV5Summary(stRes)
        setRecycleItems(binRes.items || [])
        if (q) {
          setV5Items((stRes.items as V5RelationItem[]) || [])
        } else {
          // Show recent relations so the user has actionable rows immediately
          const recRes = await apiRequest<{
            items?: Array<{
              record_id: string
              extra?: {
                subject?: string
                predicate?: string
                object?: string
                confidence?: number
                is_inactive?: boolean
              }
            }>
          }>('/api/memory/records/search?record_type=relation&page=1&page_size=25')
          setV5Items(
            (recRes.items || []).map((r) => ({
              hash: r.record_id,
              subject: r.extra?.subject || '',
              predicate: r.extra?.predicate || '',
              object: r.extra?.object || '',
              confidence: r.extra?.confidence ?? 0,
              state: r.extra?.is_inactive ? 'inactive' : 'active',
            }))
          )
        }
      } catch (err) {
        toast(`加载关系状态失败：${err instanceof Error ? err.message : String(err)}`, 'error')
      } finally {
        setV5Loading(false)
      }
    },
    [toast, v5Query]
  )

  const loadEpisodes = useCallback(async () => {
    setEpisodesLoading(true)
    try {
      const [stRes, listRes] = await Promise.all([
        apiRequest<Record<string, unknown>>('/api/memory/episodes/status?limit=20'),
        apiRequest<{ items?: EpisodeItem[] }>(
          `/api/memory/episodes?query=${encodeURIComponent(episodeQuery.trim())}&limit=40`
        ),
      ])
      setEpisodeStatus(stRes)
      setEpisodes(listRes.items || [])
    } catch (err) {
      toast(`加载情景记忆失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setEpisodesLoading(false)
    }
  }, [episodeQuery, toast])

  const loadCorrections = useCallback(async () => {
    setCorrectionsLoading(true)
    try {
      const res = await apiRequest<{ items?: FeedbackCorrectionItem[] }>(
        `/api/memory/corrections?query=${encodeURIComponent(correctionQuery.trim())}&limit=50`
      )
      setCorrections(res.items || [])
    } catch (err) {
      toast(`加载纠错历史失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setCorrectionsLoading(false)
    }
  }, [correctionQuery, toast])

  useEffect(() => {
    if (subTab === 'profiles') loadProfiles()
    if (subTab === 'v5') loadV5Data()
    if (subTab === 'episodes') loadEpisodes()
    if (subTab === 'corrections') loadCorrections()
  }, [subTab, refreshKey, loadProfiles, loadV5Data, loadEpisodes, loadCorrections])

  useEffect(() => {
    if (selectedPersonId) loadSelectedProfile(selectedPersonId)
  }, [selectedPersonId, loadSelectedProfile, refreshKey])

  // === Mutations ===
  const handleSaveOverride = async () => {
    if (!selectedPersonId || !overrideText.trim()) return
    setBusy(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>(
        `/api/memory/profiles/${encodeURIComponent(selectedPersonId)}/override`,
        {
          method: 'POST',
          body: JSON.stringify({ profile_text: overrideText.trim() }),
        }
      )
      if (!res.success) throw new Error(res.error || '保存覆盖失败')
      toast('已保存手动画像覆盖', 'ok')
      await loadSelectedProfile(selectedPersonId)
      await loadProfiles()
      onMutated()
    } catch (err) {
      toast(`保存覆盖失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleDeleteOverride = async () => {
    if (!selectedPersonId) return
    setBusy(true)
    try {
      await apiRequest(`/api/memory/profiles/${encodeURIComponent(selectedPersonId)}/override`, {
        method: 'DELETE',
      })
      toast('已移除手动覆盖，恢复自动画像', 'ok')
      await loadSelectedProfile(selectedPersonId)
      await loadProfiles()
      onMutated()
    } catch (err) {
      toast(`移除覆盖失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleSaveAliases = async () => {
    if (!selectedPersonId) return
    const aliases = aliasesInput
      .split(/[,，\n]+/)
      .map((s) => s.trim())
      .filter(Boolean)
    setBusy(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>(
        `/api/memory/profiles/${encodeURIComponent(selectedPersonId)}/aliases`,
        {
          method: 'PUT',
          body: JSON.stringify({ aliases }),
        }
      )
      if (!res.success) throw new Error(res.error || '保存别名失败')
      toast(`已更新别名（${aliases.length} 个）`, 'ok')
      await loadSelectedProfile(selectedPersonId)
    } catch (err) {
      toast(`保存别名失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleClearAliases = async () => {
    if (!selectedPersonId) return
    setBusy(true)
    try {
      await apiRequest(`/api/memory/profiles/${encodeURIComponent(selectedPersonId)}/aliases`, {
        method: 'DELETE',
      })
      toast('已重置手动别名覆盖', 'ok')
      await loadSelectedProfile(selectedPersonId)
    } catch (err) {
      toast(`重置别名失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleCorrectEvidence = async (ev: ProfileEvidenceItem) => {
    if (!selectedPersonId) return
    if (!window.confirm(`确认纠错并移除该条${ev.evidence_type}证据？`)) return
    setBusy(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>(
        `/api/memory/profiles/${encodeURIComponent(selectedPersonId)}/evidence/correct`,
        {
          method: 'POST',
          body: JSON.stringify({
            evidence_type: ev.evidence_type,
            hash: ev.hash,
            reason: 'webui_maintenance_evidence_correct',
          }),
        }
      )
      if (!res.success) throw new Error(res.error || '纠错失败')
      toast('已移除异常画像证据并触发刷新', 'ok')
      await loadSelectedProfile(selectedPersonId)
      onMutated()
    } catch (err) {
      toast(`画像证据纠错失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleV5Action = async (
    action: 'reinforce' | 'weaken' | 'remember_forever' | 'forget' | 'freeze' | 'restore',
    target: string
  ) => {
    setBusy(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>('/api/memory/v5/action', {
        method: 'POST',
        body: JSON.stringify({ action, target, reason: `webui_${action}` }),
      })
      if (!res.success) throw new Error(res.error || '操作失败')
      toast(`关系维护动作 ${action} 已生效`, 'ok')
      await loadV5Data()
      onMutated()
    } catch (err) {
      toast(`执行失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleRunV5Maintenance = async () => {
    setBusy(true)
    try {
      await apiRequest('/api/memory/v5/maintain', { method: 'POST' })
      toast('已完成一次 V5 遗忘与孤立清理周期', 'ok')
      await loadV5Data()
      onMutated()
    } catch (err) {
      toast(`运行维护失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleProcessEpisodes = async () => {
    setBusy(true)
    try {
      await apiRequest('/api/memory/episodes/process-pending?limit=20', { method: 'POST' })
      toast('已执行待重建情景记忆队列处理', 'ok')
      await loadEpisodes()
      onMutated()
    } catch (err) {
      toast(`处理失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleRebuildAllEpisodes = async () => {
    if (!window.confirm('确认触发全量情景记忆重建？')) return
    setBusy(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>('/api/memory/episodes/rebuild', {
        method: 'POST',
        body: JSON.stringify({ rebuild_all: true }),
      })
      if (!res.success && res.error) throw new Error(res.error)
      toast('已触发情景记忆重建', 'ok')
      await loadEpisodes()
      onMutated()
    } catch (err) {
      toast(`重建失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleRollbackCorrection = async (taskId: number) => {
    if (!window.confirm(`确认回滚纠错任务 #${taskId}？`)) return
    setBusy(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>(
        `/api/memory/corrections/${taskId}/rollback`,
        {
          method: 'POST',
          body: JSON.stringify({ reason: 'webui_manual_rollback' }),
        }
      )
      if (!res.success) throw new Error(res.error || '回滚失败')
      toast(`已回滚纠错任务 #${taskId}`, 'ok')
      await loadCorrections()
      onMutated()
    } catch (err) {
      toast(`回滚失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const subTabs: Array<{ id: SubTab; label: string; icon: typeof UserCog }> = [
    { id: 'profiles', label: '画像维护', icon: UserCog },
    { id: 'v5', label: '关系生命周期与回收站', icon: Wrench },
    { id: 'episodes', label: '情景记忆运维', icon: BookOpen },
    { id: 'corrections', label: '纠错历史', icon: History },
  ]

  return (
    <div className="flex flex-col gap-4">
      {/* Sub-tab selector */}
      <div className="flex flex-wrap items-center gap-2">
        {subTabs.map((item) => {
          const Icon = item.icon
          const active = subTab === item.id
          return (
            <button
              key={item.id}
              type="button"
              onClick={() => setSubTab(item.id)}
              className={`inline-flex items-center gap-1.5 rounded-xl border px-3 py-1.5 text-xs font-medium transition cursor-pointer ${
                active
                  ? 'border-[var(--accent)] bg-[var(--accent)]/10 text-[var(--accent)]'
                  : 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)] hover:text-[var(--text)]'
              }`}
            >
              <Icon className="h-3.5 w-3.5" /> {item.label}
            </button>
          )
        })}
      </div>

      {/* ================= SUB-TAB 1: 画像维护 ================= */}
      {subTab === 'profiles' && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          <Card className="flex flex-col gap-3 lg:col-span-4">
            <div className="flex items-center gap-2">
              <Input
                value={profileQuery}
                onChange={(e) => setProfileQuery(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && loadProfiles()}
                placeholder="筛选人物 ID / 昵称..."
              />
              <Button size="sm" variant="secondary" onClick={loadProfiles}>
                <Search className="h-3.5 w-3.5" />
              </Button>
            </div>
            <div className="flex items-center gap-2">
              <Input
                value={customPersonId}
                onChange={(e) => setCustomPersonId(e.target.value)}
                placeholder="或直接指定 person_id (如 qq:12345)"
              />
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  if (customPersonId.trim()) setSelectedPersonId(customPersonId.trim())
                }}
              >
                打开
              </Button>
            </div>
            <div className="flex max-h-[460px] flex-col gap-1.5 overflow-y-auto pr-1">
              {profiles.length === 0 ? (
                <div className="py-8 text-center text-xs text-[var(--muted)]">暂无人物画像快照</div>
              ) : (
                profiles.map((p) => {
                  const active = selectedPersonId === p.person_id
                  return (
                    <button
                      key={p.person_id}
                      type="button"
                      onClick={() => setSelectedPersonId(p.person_id)}
                      className={`flex flex-col gap-1 rounded-xl border p-2.5 text-left text-xs transition cursor-pointer ${
                        active
                          ? 'border-[var(--accent)] bg-[var(--accent)]/8'
                          : 'border-[var(--border)] bg-[var(--bg)] hover:border-[var(--accent)]/50'
                      }`}
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="truncate font-medium">
                          {p.person_name || p.nickname || p.person_id}
                        </span>
                        {p.has_manual_override && <Badge tone="warn">手动覆盖</Badge>}
                      </div>
                      <div className="truncate text-[11px] text-[var(--muted)]">{p.person_id}</div>
                    </button>
                  )
                })
              )}
            </div>
          </Card>

          <Card className="flex flex-col gap-4 lg:col-span-8">
            {!selectedPersonId ? (
              <div className="py-16 text-center text-xs text-[var(--muted)]">
                请在左侧选择人物画像，或输入 person_id 打开覆盖文本、别名与证据溯源。
              </div>
            ) : profileLoading ? (
              <div className="py-16 text-center text-xs text-[var(--muted)]">加载画像检修数据中...</div>
            ) : (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2.5">
                  <div className="flex items-center gap-2">
                    <h3 className="m-0 text-base font-semibold">{selectedPersonId}</h3>
                    {hasOverride ? <Badge tone="warn">已启用手动覆盖</Badge> : <Badge tone="ok">自动快照</Badge>}
                  </div>
                  <Button size="sm" variant="ghost" onClick={() => loadSelectedProfile(selectedPersonId)}>
                    <RefreshCw className="h-3.5 w-3.5" /> 刷新
                  </Button>
                </div>

                {/* Manual override */}
                <div className="flex flex-col gap-2">
                  <div className="text-xs font-medium">手动画像覆盖文本（启用后优先于自动汇总生效）</div>
                  <Textarea
                    rows={4}
                    value={overrideText}
                    onChange={(e) => setOverrideText(e.target.value)}
                    placeholder="填写希望固定展示给主脑的人物画像说明..."
                  />
                  <div className="flex flex-wrap items-center gap-2">
                    <Button size="sm" variant="primary" disabled={busy || !overrideText.trim()} onClick={handleSaveOverride}>
                      保存手动覆盖
                    </Button>
                    {hasOverride && (
                      <Button size="sm" variant="danger" disabled={busy} onClick={handleDeleteOverride}>
                        撤销覆盖（恢复自动）
                      </Button>
                    )}
                  </div>
                </div>

                {/* Aliases */}
                <div className="flex flex-col gap-2 border-t border-[var(--border)] pt-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-medium">人物别名映射（逗号或换行分隔）</span>
                    <div className="flex flex-wrap gap-1">
                      {effectiveAliases.map((a) => (
                        <Badge key={a}>{a}</Badge>
                      ))}
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <Input
                      value={aliasesInput}
                      onChange={(e) => setAliasesInput(e.target.value)}
                      placeholder="例如：阿明, 小明, Ming"
                    />
                    <Button size="sm" variant="secondary" disabled={busy} onClick={handleSaveAliases}>
                      保存别名
                    </Button>
                    <Button size="sm" variant="ghost" disabled={busy} onClick={handleClearAliases}>
                      重置
                    </Button>
                  </div>
                </div>

                {/* Evidence list */}
                <div className="flex flex-col gap-2 border-t border-[var(--border)] pt-3">
                  <div className="text-xs font-medium">
                    画像支撑证据 ({evidences.length})
                  </div>
                  {evidences.length === 0 ? (
                    <div className="text-xs text-[var(--muted)]">暂无可展示的关联证据</div>
                  ) : (
                    <div className="flex max-h-[260px] flex-col gap-1.5 overflow-y-auto pr-1">
                      {evidences.map((ev) => (
                        <div
                          key={ev.evidence_key}
                          className="flex items-start justify-between gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs"
                        >
                          <div className="min-w-0 flex-1">
                            <div className="flex items-center gap-1.5">
                              <Badge tone={ev.evidence_type === 'relation' ? 'ok' : 'accent'}>
                                {ev.evidence_type}
                              </Badge>
                              <span className="truncate text-[11px] text-[var(--muted)]">{ev.source}</span>
                            </div>
                            <div className="mt-1 text-[var(--text)]">{ev.content}</div>
                          </div>
                          <div className="flex shrink-0 items-center gap-1">
                            {ev.hash && (
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() =>
                                  onSelectRecord({
                                    recordType: ev.evidence_type === 'relation' ? 'relation' : 'paragraph',
                                    recordId: ev.hash,
                                  })
                                }
                              >
                                <ExternalLink className="h-3.5 w-3.5" />
                              </Button>
                            )}
                            {ev.deletable && (
                              <Button
                                size="sm"
                                variant="danger"
                                disabled={busy}
                                onClick={() => handleCorrectEvidence(ev)}
                              >
                                纠错移除
                              </Button>
                            )}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </>
            )}
          </Card>
        </div>
      )}

      {/* ================= SUB-TAB 2: V5 关系生命周期与回收站 ================= */}
      {subTab === 'v5' && (
        <div className="flex flex-col gap-4">
          <Card className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <Badge tone="ok">活跃关系 {String(v5Summary.active_relations ?? v5Summary.active ?? 0)}</Badge>
              <Badge tone="warn">休眠/冻结 {String(v5Summary.inactive_relations ?? v5Summary.inactive ?? 0)}</Badge>
              <Badge tone="accent">永久保留 {String(v5Summary.pinned_relations ?? v5Summary.pinned ?? 0)}</Badge>
              <Badge tone="danger">回收站 {recycleItems.length}</Badge>
              {typeof v5Summary.last_maintenance_at === 'number' && v5Summary.last_maintenance_at > 0 && (
                <span className="text-[var(--muted)]">
                  上次维护：{fmtTime(v5Summary.last_maintenance_at)}
                </span>
              )}
            </div>
            <div className="flex items-center gap-2">
              <Button size="sm" variant="primary" disabled={busy} onClick={handleRunV5Maintenance}>
                <Play className="h-3.5 w-3.5" /> 立即运行遗忘维护
              </Button>
              <Button size="sm" variant="ghost" disabled={v5Loading} onClick={() => loadV5Data()}>
                <RefreshCw className={`h-3.5 w-3.5 ${v5Loading ? 'animate-spin' : ''}`} />
              </Button>
            </div>
          </Card>

          <Card className="flex flex-col gap-3">
            <div className="flex flex-wrap items-center gap-2">
              <Input
                className="max-w-md"
                value={v5Query}
                onChange={(e) => setV5Query(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && loadV5Data()}
                placeholder="按实体名、关系关键词或 64 位哈希检索关系生命周期..."
              />
              <Button size="sm" variant="secondary" disabled={v5Loading} onClick={() => loadV5Data()}>
                <Search className="h-3.5 w-3.5" /> 查询状态
              </Button>
              {v5Query && (
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => {
                    setV5Query('')
                    loadV5Data('')
                  }}
                >
                  显示最近关系
                </Button>
              )}
            </div>

            {v5Items.length === 0 ? (
              <div className="py-8 text-center text-xs text-[var(--muted)]">暂无匹配的关系记录</div>
            ) : (
              <div className="flex flex-col gap-2">
                {v5Items.map((rel) => (
                  <div
                    key={rel.hash}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5 font-medium">
                        <span>
                          {rel.subject} <span className="text-[var(--accent)]">[{rel.predicate}]</span> {rel.object}
                        </span>
                        <Badge tone={rel.state === 'inactive' ? 'warn' : rel.state === 'deleted' ? 'danger' : 'ok'}>
                          {rel.state || 'active'}
                        </Badge>
                        {rel.is_pinned && <Badge tone="accent">永久保留</Badge>}
                      </div>
                      <div className="mt-1 flex flex-wrap gap-3 text-[11px] text-[var(--muted)]">
                        {rel.confidence !== undefined && <span>置信度 {rel.confidence.toFixed(2)}</span>}
                        {rel.retention_score !== undefined && <span>留存分 {rel.retention_score.toFixed(3)}</span>}
                        {rel.reinforcement_count !== undefined && <span>强化 ×{rel.reinforcement_count}</span>}
                        <span className="font-mono">{rel.hash.slice(0, 12)}</span>
                      </div>
                    </div>
                    <div className="flex flex-wrap items-center gap-1">
                      <Button
                        size="sm"
                        variant="ghost"
                        title="强化记忆"
                        disabled={busy}
                        onClick={() => handleV5Action('reinforce', rel.hash)}
                      >
                        <Flame className="h-3.5 w-3.5 text-[var(--ok)]" /> 强化
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        title="弱化记忆"
                        disabled={busy}
                        onClick={() => handleV5Action('weaken', rel.hash)}
                      >
                        弱化
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        title="永久保留（免受衰减）"
                        disabled={busy}
                        onClick={() => handleV5Action('remember_forever', rel.hash)}
                      >
                        <Pin className="h-3.5 w-3.5 text-[var(--accent)]" /> 永存
                      </Button>
                      <Button
                        size="sm"
                        variant="ghost"
                        title="冻结休眠"
                        disabled={busy}
                        onClick={() => handleV5Action('freeze', rel.hash)}
                      >
                        <Snowflake className="h-3.5 w-3.5 text-[var(--warn)]" /> 冻结
                      </Button>
                      <Button
                        size="sm"
                        variant="danger"
                        title="遗忘（移入回收站）"
                        disabled={busy}
                        onClick={() => handleV5Action('forget', rel.hash)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </Card>

          {/* Recycle bin */}
          <Card className="flex flex-col gap-3">
            <div className="flex items-center justify-between">
              <div className="text-sm font-medium">关系回收站 ({recycleItems.length})</div>
              <span className="text-xs text-[var(--muted)]">已遗忘或软删除的关系可在此一键恢复</span>
            </div>
            {recycleItems.length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--muted)]">回收站为空</div>
            ) : (
              <div className="flex flex-col gap-1.5">
                {recycleItems.map((item) => (
                  <div
                    key={item.hash}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs"
                  >
                    <div className="min-w-0 flex-1">
                      <span className="font-medium">
                        {item.subject} [{item.predicate}] {item.object}
                      </span>
                      <span className="ml-2 text-[11px] text-[var(--muted)]">
                        {item.deleted_at ? fmtTime(item.deleted_at) : ''}
                      </span>
                    </div>
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={busy}
                      onClick={() => handleV5Action('restore', item.hash)}
                    >
                      <ArchiveRestore className="h-3.5 w-3.5" /> 恢复
                    </Button>
                  </div>
                ))}
              </div>
            )}
          </Card>
        </div>
      )}

      {/* ================= SUB-TAB 3: 情景记忆运维 ================= */}
      {subTab === 'episodes' && (
        <div className="flex flex-col gap-4">
          <Card className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <Badge tone="accent">待重建 {String(episodeStatus.pending ?? episodeStatus.pending_count ?? 0)}</Badge>
              <Badge tone="warn">进行中 {String(episodeStatus.running ?? episodeStatus.running_count ?? 0)}</Badge>
              <Badge tone="danger">失败 {String(episodeStatus.failed ?? episodeStatus.failed_count ?? 0)}</Badge>
              <Badge tone="ok">已索引情景 {episodes.length}</Badge>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm" variant="secondary" disabled={busy} onClick={handleProcessEpisodes}>
                <Play className="h-3.5 w-3.5" /> 处理待重建队列
              </Button>
              <Button size="sm" variant="primary" disabled={busy} onClick={handleRebuildAllEpisodes}>
                <RefreshCw className="h-3.5 w-3.5" /> 全量重建情景
              </Button>
            </div>
          </Card>

          <Card className="flex flex-col gap-3">
            <div className="flex items-center gap-2">
              <Input
                className="max-w-md"
                value={episodeQuery}
                onChange={(e) => setEpisodeQuery(e.target.value)}
                onKeyDown={(e) => e.key === 'Enter' && loadEpisodes()}
                placeholder="搜索情景标题或摘要..."
              />
              <Button size="sm" variant="secondary" disabled={episodesLoading} onClick={loadEpisodes}>
                <Search className="h-3.5 w-3.5" /> 查询
              </Button>
            </div>
            {episodes.length === 0 ? (
              <div className="py-8 text-center text-xs text-[var(--muted)]">暂无情景记忆记录</div>
            ) : (
              <div className="flex flex-col gap-2">
                {episodes.map((ep) => (
                  <button
                    key={ep.episode_id}
                    type="button"
                    onClick={() => onSelectRecord({ recordType: 'episode', recordId: ep.episode_id })}
                    className="flex flex-col gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-left text-xs transition hover:border-[var(--accent)] cursor-pointer"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-medium">{ep.title || ep.episode_id}</span>
                      <span className="text-[11px] text-[var(--muted)]">
                        {fmtTime(ep.event_time_end || ep.updated_at || ep.created_at || 0)}
                      </span>
                    </div>
                    {ep.summary && <div className="line-clamp-2 text-[var(--text-secondary)]">{ep.summary}</div>}
                    <div className="text-[11px] text-[var(--muted)]">来源：{ep.source || '—'}</div>
                  </button>
                ))}
              </div>
            )}
          </Card>
        </div>
      )}

      {/* ================= SUB-TAB 4: 纠错历史 ================= */}
      {subTab === 'corrections' && (
        <Card className="flex flex-col gap-3">
          <div className="flex items-center gap-2">
            <Input
              className="max-w-md"
              value={correctionQuery}
              onChange={(e) => setCorrectionQuery(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && loadCorrections()}
              placeholder="按关键词检索反馈纠错记录..."
            />
            <Button size="sm" variant="secondary" disabled={correctionsLoading} onClick={loadCorrections}>
              <Search className="h-3.5 w-3.5" /> 筛选
            </Button>
          </div>
          {corrections.length === 0 ? (
            <div className="py-10 text-center text-xs text-[var(--muted)]">暂无反馈纠错任务历史</div>
          ) : (
            <div className="flex flex-col gap-2">
              {corrections.map((item) => (
                <div
                  key={item.task_id}
                  className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs"
                >
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-mono font-medium">#{item.task_id}</span>
                      <Badge tone={item.status === 'applied' ? 'ok' : 'default'}>{item.status || 'unknown'}</Badge>
                      {item.rollback_status && item.rollback_status !== 'none' && (
                        <Badge tone="warn">回滚：{item.rollback_status}</Badge>
                      )}
                      <span className="text-[11px] text-[var(--muted)]">
                        {fmtTime(item.updated_at || item.created_at || 0)}
                      </span>
                    </div>
                    <div className="mt-1 text-[var(--text)]">{item.summary || item.query || '反馈纠错任务'}</div>
                  </div>
                  {item.rollback_status !== 'rolled_back' && (
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={busy}
                      onClick={() => handleRollbackCorrection(item.task_id)}
                    >
                      <RotateCcw className="h-3.5 w-3.5" /> 回滚纠错
                    </Button>
                  )}
                </div>
              ))}
            </div>
          )}
        </Card>
      )}
    </div>
  )
}
