import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import {
  Activity,
  Clock,
  Download,
  GitBranch,
  HardDriveDownload,
  Image as ImageIcon,
  RefreshCw,
  Search,
  Trash2,
  Wrench,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'
import { Badge, Button, Card } from '@/components/ui/Primitives'
import type { SessionSummary } from '@/types/api'
import { MaiBotDataMigrateModal } from '@/pages/MaiBotDataMigrateModal'
import { ImageMemoryTab } from './ImageMemoryTab'
import { MemoryEraseTab } from './MemoryEraseTab'
import { MemoryGraphTab } from './MemoryGraphTab'
import { MemoryImportExportTab } from './MemoryImportExportTab'
import { MemoryMaintenanceTab } from './MemoryMaintenanceTab'
import { MemoryQueryTab } from './MemoryQueryTab'
import { MemoryStatusModal } from './MemoryStatusModal'
import { MemoryTimelineTab } from './MemoryTimelineTab'
import { RecordDetailDrawer } from './RecordDetailDrawer'
import type { DeletePrefill, MemoryRecordType } from './types'

type MemoryTabId = 'query' | 'images' | 'timeline' | 'import_export' | 'erase' | 'graph' | 'maintenance'

const VALID_MEMORY_TABS: readonly MemoryTabId[] = [
  'query',
  'images',
  'timeline',
  'import_export',
  'erase',
  'graph',
  'maintenance',
]

export function MemoryPage() {
  const { status, refreshStatus } = useApp()
  const [searchParams, setSearchParams] = useSearchParams()
  const rawTab = searchParams.get('tab') as MemoryTabId | null
  const tab: MemoryTabId = rawTab && VALID_MEMORY_TABS.includes(rawTab) ? rawTab : 'query'
  const setTab = (next: MemoryTabId) => {
    const nextParams = new URLSearchParams(searchParams)
    nextParams.set('tab', next)
    setSearchParams(nextParams, { replace: true })
  }
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [refreshKey, setRefreshKey] = useState(0)
  const [statusModalOpen, setStatusModalOpen] = useState(false)
  const [migrateModalOpen, setMigrateModalOpen] = useState(false)
  const [drawerTarget, setDrawerTarget] = useState<{ recordType: MemoryRecordType; recordId: string } | null>(null)
  const [erasePrefill, setErasePrefill] = useState<DeletePrefill | null>(null)

  const loadSessions = useCallback(() => {
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [])

  useEffect(() => {
    loadSessions()
  }, [loadSessions])

  const triggerRefresh = () => {
    setRefreshKey((k) => k + 1)
    refreshStatus().catch(() => {})
    loadSessions()
  }

  const mem = status?.memory
  const stats = mem?.stats || {}
  const ready = mem?.state === 'ready'

  const group1: Array<{ id: MemoryTabId; label: string; icon: typeof Search }> = [
    { id: 'query', label: '记忆查询', icon: Search },
    { id: 'images', label: '图片记忆', icon: ImageIcon },
    { id: 'timeline', label: '记忆流', icon: Clock },
  ]
  const group2: Array<{ id: MemoryTabId; label: string; icon: typeof Download }> = [
    { id: 'import_export', label: '导入导出', icon: Download },
    { id: 'erase', label: '记忆抹除', icon: Trash2 },
  ]
  const group3: Array<{ id: MemoryTabId; label: string; icon: typeof GitBranch }> = [
    { id: 'graph', label: '实体关系图', icon: GitBranch },
    { id: 'maintenance', label: '记忆检修', icon: Wrench },
  ]

  return (
    <div className="flex flex-col gap-4">
      {/* Header */}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="m-0 text-xl font-semibold">长期记忆</h2>
            <Badge tone={ready ? 'ok' : 'warn'}>{mem?.state || 'loading'}</Badge>
            {mem?.retrieval_mode && <Badge tone="accent">{mem.retrieval_mode}</Badge>}
          </div>
          <p className="mt-1 mb-0 text-xs text-[var(--muted)]">
            A_Memorix (schema v26) 独立长期记忆库 · 段落 {stats.paragraphs ?? 0} · 关系 {stats.relations ?? 0} · 情景{' '}
            {stats.episodes ?? 0} · 画像 {stats.profiles ?? 0}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="secondary" onClick={() => setMigrateModalOpen(true)}>
            <HardDriveDownload className="h-3.5 w-3.5" /> 从 MaiBot 迁移
          </Button>
          <Button size="sm" variant="secondary" onClick={() => setStatusModalOpen(true)}>
            <Activity className="h-3.5 w-3.5" /> 记忆状态
          </Button>
          <Button size="sm" variant="secondary" onClick={triggerRefresh}>
            <RefreshCw className="h-3.5 w-3.5" /> 刷新
          </Button>
        </div>
      </div>

      {/* Two-group MaiBot navigation bar */}
      <div className="flex flex-wrap items-center gap-3 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-2">
        <div className="flex items-center gap-1">
          <span className="px-2 text-[11px] font-medium text-[var(--muted)]">日常管理</span>
          {group1.map((item) => {
            const Icon = item.icon
            const active = tab === item.id
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setTab(item.id)}
                className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium transition cursor-pointer ${
                  active
                    ? 'bg-[var(--accent)] text-white shadow-xs'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--bg)] hover:text-[var(--text)]'
                }`}
              >
                <Icon className="h-3.5 w-3.5" /> {item.label}
              </button>
            )
          })}
        </div>

        <div className="hidden h-5 w-px bg-[var(--border)] sm:block" />

        <div className="flex items-center gap-1">
          <span className="px-2 text-[11px] font-medium text-[var(--muted)]">数据操作</span>
          {group2.map((item) => {
            const Icon = item.icon
            const active = tab === item.id
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setTab(item.id)}
                className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium transition cursor-pointer ${
                  active
                    ? 'bg-[var(--accent)] text-white shadow-xs'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--bg)] hover:text-[var(--text)]'
                }`}
              >
                <Icon className="h-3.5 w-3.5" /> {item.label}
              </button>
            )
          })}
        </div>

        <div className="hidden h-5 w-px bg-[var(--border)] sm:block" />

        <div className="flex items-center gap-1">
          <span className="px-2 text-[11px] font-medium text-[var(--muted)]">高阶检修</span>
          {group3.map((item) => {
            const Icon = item.icon
            const active = tab === item.id
            return (
              <button
                key={item.id}
                type="button"
                onClick={() => setTab(item.id)}
                className={`inline-flex items-center gap-1.5 rounded-xl px-3 py-1.5 text-xs font-medium transition cursor-pointer ${
                  active
                    ? 'bg-[var(--accent)] text-white shadow-xs'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--bg)] hover:text-[var(--text)]'
                }`}
              >
                <Icon className="h-3.5 w-3.5" /> {item.label}
              </button>
            )
          })}
        </div>
      </div>

      {!ready && (
        <Card className="border-[var(--warn)]/40 bg-[var(--warn)]/10 py-3 text-xs text-[var(--warn)]">
          A_Memorix 长期记忆当前状态为 <strong>{mem?.state || '未就绪'}</strong>
          ；请在「Bot 设置 → 记忆」确认已开启长期记忆，并在「模型管理」核对文本/图片向量模型设置。
        </Card>
      )}

      {tab === 'query' && (
        <MemoryQueryTab
          sessions={sessions}
          refreshKey={refreshKey}
          onSelectRecord={setDrawerTarget}
        />
      )}

      {tab === 'images' && (
        <ImageMemoryTab refreshKey={refreshKey} onSelectRecord={setDrawerTarget} />
      )}

      {tab === 'timeline' && (
        <MemoryTimelineTab
          sessions={sessions}
          refreshKey={refreshKey}
          onSelectRecord={setDrawerTarget}
        />
      )}

      {tab === 'import_export' && (
        <MemoryImportExportTab sessions={sessions} onMutated={triggerRefresh} />
      )}

      {tab === 'erase' && (
        <MemoryEraseTab
          prefill={erasePrefill}
          onConsumePrefill={() => setErasePrefill(null)}
          onMutated={triggerRefresh}
        />
      )}

      {tab === 'graph' && (
        <MemoryGraphTab
          refreshKey={refreshKey}
          onSelectRecord={setDrawerTarget}
          onMutated={triggerRefresh}
        />
      )}

      {tab === 'maintenance' && (
        <MemoryMaintenanceTab
          refreshKey={refreshKey}
          onSelectRecord={setDrawerTarget}
          onMutated={triggerRefresh}
        />
      )}

      <RecordDetailDrawer
        target={drawerTarget}
        onClose={() => setDrawerTarget(null)}
        onNavigate={setDrawerTarget}
        onJumpToErase={(prefill) => {
          setErasePrefill(prefill)
          setTab('erase')
        }}
        onMutated={triggerRefresh}
      />

      <MemoryStatusModal open={statusModalOpen} onClose={() => setStatusModalOpen(false)} />
      <MaiBotDataMigrateModal
        open={migrateModalOpen}
        onClose={() => setMigrateModalOpen(false)}
        onMigrated={triggerRefresh}
      />
    </div>
  )
}
