import { useCallback, useEffect, useState } from 'react'
import { Copy, KeyRound, Play, Plus, RefreshCw, RotateCw, Trash2 } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Field,
  FolderTabs,
  Input,
  Modal,
  Select,
  Switch,
} from '@/components/ui/Primitives'
import { BridgePanel } from './BridgePanel'
import type { AgentSnippets, BackgroundTaskItem, GrantRecord } from '@/types/api'

export function McpAccessPage() {
  const { config, status, refreshStatus, toast } = useApp()
  const [activeTab, setActiveTab] = useState<'bridge' | 'grants' | 'tasks'>('bridge')
  const [grants, setGrants] = useState<GrantRecord[]>([])
  const [tasks, setTasks] = useState<BackgroundTaskItem[]>([])
  const [taskStatusFilter, setTaskStatusFilter] = useState('all')
  const [snippets, setSnippets] = useState<AgentSnippets | null>(null)

  // New Grant Form
  const [grantName, setGrantName] = useState('Antigravity 主脑')
  const [focusGroupId, setFocusGroupId] = useState('default')
  const [allowedChatType, setAllowedChatType] = useState<'' | 'group' | 'private'>('')
  const [allowedSessionId, setAllowedSessionId] = useState('')
  const [allowSend, setAllowSend] = useState(true)
  const [allowImages, setAllowImages] = useState(true)
  const [allowReactions, setAllowReactions] = useState(true)
  const [allowPoke, setAllowPoke] = useState(true)
  const [allowFiles, setAllowFiles] = useState(true)
  const [allowBackgroundTasks, setAllowBackgroundTasks] = useState(false)

  const knownSessions = (() => {
    const map = new Map<string, { session_id: string; display_name: string }>()
    for (const fg of status?.focus_groups || []) {
      for (const s of fg.sessions || []) {
        if (!map.has(s.session_id)) {
          map.set(s.session_id, {
            session_id: s.session_id,
            display_name: s.display_name && s.display_name !== s.session_id ? s.display_name : s.session_id,
          })
        }
      }
    }
    return Array.from(map.values())
  })()

  const formatSessionLabel = (sid: string) => {
    const hit = knownSessions.find((s) => s.session_id === sid)
    return hit ? hit.display_name : sid
  }

  const loadData = useCallback(async () => {
    try {
      const [gRes, tRes] = await Promise.all([
        apiRequest<{ grants: GrantRecord[] }>('/api/grants'),
        apiRequest<{ tasks: BackgroundTaskItem[] }>(`/api/learning/tasks?limit=40&status=${taskStatusFilter}`),
      ])
      setGrants(gRes.grants || [])
      setTasks(tRes.tasks || [])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }, [taskStatusFilter, toast])

  useEffect(() => {
    loadData()
  }, [loadData])

  useEffect(() => {
    if (config?.focus_groups.length && !config.focus_groups.some((g) => g.id === focusGroupId)) {
      setFocusGroupId(config.focus_groups[0].id)
    }
  }, [config, focusGroupId])

  const createGrant = async () => {
    try {
      const sids = allowedSessionId
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean)
      const res = await apiRequest<{ grant: GrantRecord; snippets: AgentSnippets }>('/api/grants', {
        method: 'POST',
        body: JSON.stringify({
          name: grantName.trim() || 'Antigravity',
          focus_group_id: focusGroupId || 'default',
          allowed_chat_type: allowedChatType,
          allowed_session_ids: sids,
          allow_send: allowSend,
          allow_images: allowImages,
          allow_reactions: allowReactions,
          allow_poke: allowPoke,
          allow_files: allowFiles,
          allow_background_tasks: allowBackgroundTasks,
        }),
      })
      setSnippets(res.snippets)
      await Promise.all([loadData(), refreshStatus()])
      toast('授权已生成，请复制弹窗中的配置片段', 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const copyText = async (text: string, label: string) => {
    await navigator.clipboard.writeText(text)
    toast(`已复制 ${label}`, 'ok')
  }

  const triggerScanNow = async () => {
    try {
      const res = await apiRequest<{ enqueued_tasks: number }>('/api/learning/scan-now', { method: 'POST' })
      await Promise.all([loadData(), refreshStatus()])
      toast(`扫描完成：新入队 ${res.enqueued_tasks} 个 chat_learn 任务`, 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const qStats = status?.learning.queue || {}
  const pendingByType = status?.learning.pending_by_type || {}

  return (
    <div className="flex flex-col gap-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">MCP 接入、无头值守与后台学习</h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            管理 Antigravity 和 Codex 无头值守桥接与后台配额退化、外接授权 Token，以及后台学习任务队列。
          </p>
        </div>
        <Button
          variant="secondary"
          onClick={() => Promise.all([loadData(), refreshStatus()]).then(() => toast('已刷新', 'ok'))}
        >
          <RefreshCw className="h-4 w-4" /> 刷新
        </Button>
      </div>

      <FolderTabs
        active={activeTab}
        onChange={setActiveTab}
        tabs={[
          {
            id: 'bridge',
            label: '无头值守与退化',
            badge: status?.bridge?.running ? `${status.bridge.channels.length} 频道` : '未启动',
          },
          {
            id: 'grants',
            label: 'MCP 授权与接入',
            badge: grants.length,
          },
          {
            id: 'tasks',
            label: '后台学习队列',
            badge: qStats.PENDING ?? 0,
          },
        ]}
      />

      {activeTab === 'bridge' && <BridgePanel />}

      {activeTab === 'grants' && (
        <>
          {/* Create Grant Card */}
      <Card className="flex flex-col gap-4">
        <div className="flex items-center gap-2">
          <KeyRound className="h-4 w-4 text-[var(--accent)]" />
          <h3 className="m-0 text-sm font-semibold">生成新 Agent 授权</h3>
          <span className="ml-auto font-mono text-xs text-[var(--muted)]">{status?.mcp.url}</span>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="授权名称">
            <Input value={grantName} onChange={(e) => setGrantName(e.target.value)} />
          </Field>
          <Field label="绑定的 Focus 会话组">
            <Select value={focusGroupId} onChange={(e) => setFocusGroupId(e.target.value)}>
              {(config?.focus_groups || []).map((g) => (
                <option key={g.id} value={g.id}>
                  {g.name} ({g.id})
                </option>
              ))}
            </Select>
          </Field>
          <Field label="会话类型范围">
            <Select
              value={allowedChatType}
              onChange={(e) => setAllowedChatType(e.target.value as '' | 'group' | 'private')}
            >
              <option value="">不限（跟随 Focus 组）</option>
              <option value="group">仅群聊 (group)</option>
              <option value="private">仅私聊 (private)</option>
            </Select>
          </Field>
          <Field label="限定会话（可选）">
            <Select
              value={knownSessions.some((s) => s.session_id === allowedSessionId) ? allowedSessionId : ''}
              onChange={(e) => setAllowedSessionId(e.target.value)}
            >
              <option value="">全部允许会话</option>
              {knownSessions.map((s) => (
                <option key={s.session_id} value={s.session_id}>
                  {s.display_name}
                </option>
              ))}
            </Select>
          </Field>
        </div>

        <div className="grid grid-cols-2 gap-3 sm:grid-cols-6">
          <Switch label="允许发送消息" checked={allowSend} onChange={setAllowSend} />
          <Switch label="允许图片透传" checked={allowImages} onChange={setAllowImages} />
          <Switch label="允许贴表情" checked={allowReactions} onChange={setAllowReactions} />
          <Switch label="允许戳一戳" checked={allowPoke} onChange={setAllowPoke} />
          <Switch label="允许文件收发" checked={allowFiles} onChange={setAllowFiles} />
          <Switch label="允许后台学习队列" checked={allowBackgroundTasks} onChange={setAllowBackgroundTasks} />
        </div>

        <div className="flex justify-end">
          <Button variant="primary" onClick={createGrant}>
            <Plus className="h-4 w-4" /> 生成授权 Token
          </Button>
        </div>
      </Card>

      {/* Grants List */}
      <Card className="flex flex-col gap-3">
        <h3 className="m-0 text-sm font-semibold">已创建的 MCP 授权（{grants.length}）</h3>
        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-sm">
            <thead>
              <tr className="border-b border-[var(--border)] text-xs text-[var(--muted)]">
                <th className="py-2 pr-3 font-medium">名称</th>
                <th className="py-2 pr-3 font-medium">Token 前缀</th>
                <th className="py-2 pr-3 font-medium">Focus 组</th>
                <th className="py-2 pr-3 font-medium">权限</th>
                <th className="py-2 pr-3 font-medium">状态</th>
                <th className="py-2 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border)]">
              {grants.map((g) => {
                const perms = [
                  g.allow_send && '发消息',
                  g.allow_images && '图片',
                  g.allow_reactions && '贴表情',
                  g.allow_poke && '戳一戳',
                  g.allow_files && '文件',
                  g.allow_background_tasks && '后台队列',
                ].filter(Boolean)
                const scopeParts = [
                  g.focus_group_id,
                  g.allowed_chat_type === 'group' ? '仅群聊' : g.allowed_chat_type === 'private' ? '仅私聊' : '',
                  ...(g.allowed_session_ids || []).map(formatSessionLabel),
                ].filter(Boolean)
                return (
                  <tr key={g.grant_id}>
                    <td className="py-2.5 pr-3 font-medium">{g.name}</td>
                    <td className="py-2.5 pr-3 font-mono text-xs text-[var(--muted)]">{g.token_prefix}...</td>
                    <td className="py-2.5 pr-3 text-xs">{scopeParts.join(' · ')}</td>
                    <td className="py-2.5 pr-3 text-xs text-[var(--text-secondary)]">
                      {perms.join(' / ') || '只读'}
                    </td>
                    <td className="py-2.5 pr-3">
                      <Badge tone={g.enabled ? 'ok' : 'warn'}>{g.enabled ? '启用' : '停用'}</Badge>
                    </td>
                    <td className="py-2.5 text-right">
                      <div className="inline-flex items-center gap-1">
                        <Button
                          size="sm"
                          variant="secondary"
                          onClick={async () => {
                            const sn = await apiRequest<AgentSnippets>(`/api/snippets/${g.grant_id}`)
                            setSnippets(sn)
                          }}
                        >
                          配置片段
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          onClick={async () => {
                            await apiRequest(`/api/grants/${g.grant_id}`, {
                              method: 'PATCH',
                              body: JSON.stringify({ enabled: !g.enabled }),
                            })
                            await loadData()
                            toast(g.enabled ? '授权已停用' : '授权已启用', 'ok')
                          }}
                        >
                          {g.enabled ? '停用' : '启用'}
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          title="轮换 Token"
                          onClick={async () => {
                            if (!window.confirm(`确认轮换授权「${g.name}」的 Token？旧 Token 将立即失效，在线 Agent 需要更新配置。`)) {
                              return
                            }
                            const res = await apiRequest<{ snippets: AgentSnippets }>(
                              `/api/grants/${g.grant_id}/rotate`,
                              { method: 'POST' }
                            )
                            setSnippets(res.snippets)
                            await loadData()
                            toast('Token 已轮换', 'ok')
                          }}
                        >
                          <RotateCw className="h-3.5 w-3.5" />
                        </Button>
                        <Button
                          size="sm"
                          variant="ghost"
                          title="删除授权"
                          onClick={async () => {
                            if (!window.confirm(`确认永久删除授权「${g.name}」(${g.token_prefix}...)？正在使用该 Token 的 Agent 将立即断连。`)) {
                              return
                            }
                            await apiRequest(`/api/grants/${g.grant_id}`, { method: 'DELETE' })
                            await Promise.all([loadData(), refreshStatus()])
                            toast('授权已删除', 'ok')
                          }}
                        >
                          <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                        </Button>
                      </div>
                    </td>
                  </tr>
                )
              })}
              {grants.length === 0 && (
                <tr>
                  <td colSpan={6} className="py-6 text-center text-xs text-[var(--muted)]">
                    暂无授权，请在上方点击「生成授权 Token」。
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </Card>
        </>
      )}

      {activeTab === 'tasks' && (
        <>
          {/* Background Learning Queue */}
      <Card className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="m-0 text-sm font-semibold">
              后台学习任务队列 (background_tasks · 执行模式: {config?.learning.llm_executor || 'agent'})
            </h3>
            <p className="mt-0.5 text-xs text-[var(--muted)]">
              待认领 {qStats.PENDING ?? 0}（chat:{pendingByType.chat_learn ?? 0} · img:{pendingByType.image_caption ?? 0}{' '}
              · emoji:{pendingByType.emoji_tag ?? 0}） · 处理中 {qStats.CLAIMED ?? 0} · 已完成 {qStats.COMPLETED ?? 0} ·
              失败 {qStats.FAILED ?? 0}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Select
              className="w-32 py-1.5 text-xs"
              value={taskStatusFilter}
              onChange={(e) => setTaskStatusFilter(e.target.value)}
            >
              <option value="all">全部状态</option>
              <option value="PENDING">待认领</option>
              <option value="CLAIMED">处理中</option>
              <option value="COMPLETED">已完成</option>
              <option value="FAILED">失败</option>
            </Select>
            <Button size="sm" variant="secondary" onClick={triggerScanNow}>
              <Play className="h-3.5 w-3.5" /> 立即扫描入队
            </Button>
          </div>
        </div>

        <div className="overflow-x-auto">
          <table className="w-full border-collapse text-left text-xs">
            <thead>
              <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                <th className="py-2 pr-3 font-medium">任务类型</th>
                <th className="py-2 pr-3 font-medium">所属会话</th>
                <th className="py-2 pr-3 font-medium">状态</th>
                <th className="py-2 pr-3 font-medium">更新时间</th>
                <th className="py-2 font-medium">备注</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border)]">
              {tasks.map((t) => (
                <tr key={t.task_id}>
                  <td className="py-2 pr-3 font-mono">{t.task_type}</td>
                  <td className="py-2 pr-3 font-medium text-[var(--text)]">{t.display_name}</td>
                  <td className="py-2 pr-3">
                    <Badge
                      tone={
                        t.status === 'COMPLETED'
                          ? 'ok'
                          : t.status === 'FAILED'
                            ? 'danger'
                            : t.status === 'CLAIMED'
                              ? 'accent'
                              : 'warn'
                      }
                    >
                      {t.status}
                    </Badge>
                  </td>
                  <td className="py-2 pr-3 text-[var(--muted)]">{fmtTime(t.updated_at)}</td>
                  <td className="py-2 text-[var(--muted)]">{t.error_message || t.claimed_by || '-'}</td>
                </tr>
              ))}
              {tasks.length === 0 && (
                <tr>
                  <td colSpan={5} className="py-6 text-center text-[var(--muted)]">
                    当前筛选下暂无后台任务记录
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </Card>
        </>
      )}

      {/* Modal: Agent Snippets */}
      <Modal
        open={snippets !== null}
        onClose={() => setSnippets(null)}
        title="接入配置片段（Token 明文仅在创建或轮换时显示一次）"
        maxWidth="max-w-3xl"
        footer={
          <Button variant="primary" onClick={() => setSnippets(null)}>
            关闭
          </Button>
        }
      >
        {snippets && (
          <div className="flex flex-col gap-4">
            {[
              { label: 'Antigravity mcp_config.json', text: snippets.antigravity_mcp_json },
              { label: 'Antigravity 前台对话 Worker 提示词', text: snippets.worker_prompt },
              { label: 'Antigravity 后台学习 Worker 提示词', text: snippets.background_worker_prompt },
              { label: 'Codex config.toml', text: snippets.codex_toml },
            ].map((block) => (
              <div key={block.label} className="flex flex-col gap-1.5">
                <div className="flex items-center justify-between text-xs font-medium text-[var(--text-secondary)]">
                  <span>{block.label}</span>
                  <Button size="sm" variant="secondary" onClick={() => copyText(block.text, block.label)}>
                    <Copy className="h-3.5 w-3.5" /> 复制
                  </Button>
                </div>
                <pre className="m-0 max-h-48 overflow-auto rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs whitespace-pre-wrap">
                  {block.text}
                </pre>
              </div>
            ))}
          </div>
        )}
      </Modal>
    </div>
  )
}
