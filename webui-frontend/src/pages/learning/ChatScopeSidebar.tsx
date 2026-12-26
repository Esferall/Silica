import { useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Globe, MessageSquare, Network, Settings } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { Badge, Card } from '@/components/ui/Primitives'

export interface ChatCountItem {
  session_id: string
  display_name: string
  count: number
}

export interface ScopeSelection {
  mode: 'all' | 'chat' | 'group' | 'global'
  sessionId: string
  sharingGroupId: string
}

export function ChatScopeSidebar({
  kind,
  chatCounts,
  totalCount,
  globalCount,
  selection,
  onChange,
}: {
  kind: 'expression' | 'jargon'
  chatCounts: ChatCountItem[]
  totalCount: number
  globalCount?: number
  selection: ScopeSelection
  onChange: (next: ScopeSelection) => void
}) {
  const { config } = useApp()
  const navigate = useNavigate()
  const [panelMode, setPanelMode] = useState<'chat' | 'group'>('chat')

  const groups = (config?.sharing_groups || []).filter((g) => {
    if (!g.enabled) return false
    return kind === 'expression' ? g.share_expression : g.share_jargon
  })

  return (
    <Card className="flex flex-col gap-2.5 self-start p-3">
      {/* Mode Switch: 聊天 | 相通 */}
      <div className="flex items-center justify-between gap-1">
        <div className="grid flex-1 grid-cols-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 text-xs font-medium">
          <button
            type="button"
            onClick={() => setPanelMode('chat')}
            className={`flex items-center justify-center gap-1 rounded-md py-1 transition cursor-pointer ${
              panelMode === 'chat'
                ? 'bg-[var(--surface)] text-[var(--text)] shadow-xs'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            <MessageSquare className="h-3.5 w-3.5" /> 聊天
          </button>
          <button
            type="button"
            onClick={() => setPanelMode('group')}
            className={`flex items-center justify-center gap-1 rounded-md py-1 transition cursor-pointer ${
              panelMode === 'group'
                ? 'bg-[var(--surface)] text-[var(--text)] shadow-xs'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            <Network className="h-3.5 w-3.5" /> 相通
          </button>
        </div>
        {panelMode === 'group' && (
          <button
            type="button"
            title="管理相通组"
            onClick={() => navigate('/chat-management')}
            className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-1.5 text-[var(--muted)] hover:border-[var(--accent)] hover:text-[var(--text)] cursor-pointer"
          >
            <Settings className="h-3.5 w-3.5" />
          </button>
        )}
      </div>

      {/* All Option */}
      <button
        type="button"
        onClick={() => onChange({ mode: 'all', sessionId: '', sharingGroupId: '' })}
        className={`flex items-center justify-between rounded-lg px-2.5 py-1.5 text-xs font-medium transition cursor-pointer ${
          selection.mode === 'all'
            ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
            : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
        }`}
      >
        <span>全部范围</span>
        <Badge>{totalCount}</Badge>
      </button>

      {panelMode === 'chat' ? (
        <div className="flex max-h-[55vh] flex-col gap-1 overflow-y-auto">
          {globalCount !== undefined && (
            <button
              type="button"
              onClick={() => onChange({ mode: 'global', sessionId: '', sharingGroupId: '' })}
              className={`flex items-center justify-between rounded-lg px-2.5 py-1.5 text-xs transition cursor-pointer ${
                selection.mode === 'global'
                  ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                  : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
              }`}
            >
              <span className="flex items-center gap-1.5 truncate">
                <Globe className="h-3.5 w-3.5 shrink-0" /> 全局（所有聊天）
              </span>
              <span className="text-[11px] text-[var(--muted)]">{globalCount}</span>
            </button>
          )}
          {chatCounts.map((c) => {
            const active = selection.mode === 'chat' && selection.sessionId === c.session_id
            return (
              <button
                key={c.session_id}
                type="button"
                onClick={() => onChange({ mode: 'chat', sessionId: c.session_id, sharingGroupId: '' })}
                className={`flex items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition cursor-pointer ${
                  active
                    ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
                }`}
              >
                <span className="truncate">{c.display_name}</span>
                <span className="shrink-0 text-[11px] text-[var(--muted)]">{c.count}</span>
              </button>
            )
          })}
          {chatCounts.length === 0 && (
            <div className="py-4 text-center text-[11px] text-[var(--muted)]">暂无分聊天记录</div>
          )}
        </div>
      ) : (
        <div className="flex max-h-[55vh] flex-col gap-1 overflow-y-auto">
          {groups.map((g) => {
            const active = selection.mode === 'group' && selection.sharingGroupId === g.id
            return (
              <button
                key={g.id}
                type="button"
                onClick={() => onChange({ mode: 'group', sessionId: '', sharingGroupId: g.id })}
                className={`flex items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-xs transition cursor-pointer ${
                  active
                    ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                    : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
                }`}
              >
                <span className="flex min-w-0 items-center gap-2">
                  <span
                    className="h-2.5 w-2.5 shrink-0 rounded-full"
                    style={{ backgroundColor: g.color || '#3b71f6' }}
                  />
                  <span className="truncate">{g.name}</span>
                </span>
                <span className="shrink-0 text-[11px] text-[var(--muted)]">{g.targets.length}项</span>
              </button>
            )
          })}
          {groups.length === 0 && (
            <div className="rounded-lg border border-dashed border-[var(--border)] p-3 text-center text-[11px] text-[var(--muted)]">
              暂无启用该共享层的相通组
            </div>
          )}
        </div>
      )}
    </Card>
  )
}
