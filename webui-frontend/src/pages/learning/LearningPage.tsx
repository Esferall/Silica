import { useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Play, Plus } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'
import { Button, FolderTabs } from '@/components/ui/Primitives'
import { ExpressionTab } from './ExpressionTab'
import { JargonTab } from './JargonTab'
import { EmojiTab } from './EmojiTab'
import { LearningImportModal } from './LearningImportModal'
import type { SessionSummary } from '@/types/api'

type LearningSubTab = 'expression' | 'jargon' | 'emoji'

export function LearningPage() {
  const { status, refreshStatus, toast } = useApp()
  const [searchParams, setSearchParams] = useSearchParams()
  const rawTab = searchParams.get('tab')
  const activeTab: LearningSubTab =
    rawTab === 'jargon' || rawTab === 'emoji' || rawTab === 'expression' ? rawTab : 'expression'

  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [importModalOpen, setImportModalOpen] = useState(false)
  const [reloadSignal, setReloadSignal] = useState(0)
  const [createExprSignal, setCreateExprSignal] = useState(0)
  const [createJargonSignal, setCreateJargonSignal] = useState(0)
  const [uploadEmojiSignal, setUploadEmojiSignal] = useState(0)

  useEffect(() => {
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [])

  const setTab = (next: LearningSubTab) => {
    setSearchParams({ tab: next }, { replace: true })
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">学习</h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            对齐 MaiBot 学习中心：按聊天或相通组筛选管理表达方式、黑话词条与表情包库，支持精选审核、固定含义与 Antigravity 队列文本学习。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            onClick={async () => {
              try {
                const res = await apiRequest<{ enqueued_tasks: number }>('/api/learning/scan-now', {
                  method: 'POST',
                })
                await refreshStatus()
                toast(`扫描完成：新入队 ${res.enqueued_tasks} 个 chat_learn 任务`, 'ok')
              } catch (err) {
                toast(err instanceof Error ? err.message : String(err), 'error')
              }
            }}
          >
            <Play className="h-3.5 w-3.5" /> 扫描聊天入队
          </Button>
        </div>
      </div>

      {/* MaiBot 3-Folder-Tab Bar with shared trailing "+ 添加学习内容" button */}
      <FolderTabs
        active={activeTab}
        onChange={setTab}
        tabs={[
          {
            id: 'expression',
            label: '表达',
            subtitle: '情境与风格',
            badge: status?.learning.expressions_count ?? 0,
          },
          {
            id: 'jargon',
            label: '黑话',
            subtitle: '词条与释义',
            badge: status?.learning.jargons_count ?? 0,
          },
          {
            id: 'emoji',
            label: '表情包',
            subtitle: '图片与描述',
            badge: status?.learning.emojis?.total ?? 0,
          },
        ]}
        trailing={
          <Button size="sm" variant="primary" onClick={() => setImportModalOpen(true)}>
            <Plus className="h-3.5 w-3.5" /> 添加学习内容
          </Button>
        }
      />

      {activeTab === 'expression' && (
        <ExpressionTab
          sessions={sessions}
          reloadSignal={reloadSignal}
          openCreateSignal={createExprSignal}
        />
      )}
      {activeTab === 'jargon' && (
        <JargonTab
          sessions={sessions}
          reloadSignal={reloadSignal}
          openCreateSignal={createJargonSignal}
        />
      )}
      {activeTab === 'emoji' && (
        <EmojiTab reloadSignal={reloadSignal} openUploadSignal={uploadEmojiSignal} />
      )}

      <LearningImportModal
        open={importModalOpen}
        onClose={() => setImportModalOpen(false)}
        activeTab={activeTab}
        sessions={sessions}
        onManualCreateExpression={() => {
          setTab('expression')
          setCreateExprSignal((n) => n + 1)
        }}
        onManualCreateJargon={() => {
          setTab('jargon')
          setCreateJargonSignal((n) => n + 1)
        }}
        onManualUploadEmoji={() => {
          setTab('emoji')
          setUploadEmojiSignal((n) => n + 1)
        }}
        onImported={() => {
          setReloadSignal((n) => n + 1)
          refreshStatus().catch(() => {})
        }}
      />
    </div>
  )
}
