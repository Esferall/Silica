import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { registry, type Workspace } from '@/plugins/registry'
import {
  AlertTriangle,
  ArrowLeft,
  ArrowUpCircle,
  Eye,
  EyeOff,
  History,
  Power,
  RefreshCw,
  RotateCcw,
  RotateCw,
  Settings2,
  Shield,
  Sparkles,
  Terminal,
  Trash2,
  Wrench,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import {
  Badge,
  Button,
  Card,
  Drawer,
  Field,
  FolderTabs,
  Input,
  Select,
  StatusLight,
  Switch,
  Textarea,
} from '@/components/ui/Primitives'
import { apiRequest } from '@/lib/api'
import { SessionEditorPanel } from '@/pages/SessionEditorPanel'
import type {
  InstalledPluginConfigResponse,
  InstalledPluginItem,
  PluginChatFilterMode,
  PluginHostPolicy,
  PluginTriggerMode,
  PluginUsagePermissionConfig,
  SessionSummary,
} from '@/types/api'

type DrawerTab = 'policy' | 'config' | 'history' | 'logs'

function shortHash(val?: string, len = 10): string {
  if (!val) return ''
  return val.length > len ? val.slice(0, len) : val
}

function fmtTs(ts?: number): string {
  if (!ts) return '-'
  try {
    return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
  } catch {
    return '-'
  }
}

function statusProps(status: InstalledPluginItem['status']): {
  tone: 'ok' | 'warn' | 'danger' | 'default'
  light: 'ok' | 'warn' | 'danger' | 'off'
  label: string
} {
  if (status === 'running') return { tone: 'ok', light: 'ok', label: '运行中' }
  if (status === 'error') return { tone: 'danger', light: 'danger', label: '异常' }
  if (status === 'disabled') return { tone: 'default', light: 'off', label: '已停用' }
  return { tone: 'warn', light: 'warn', label: '未启动' }
}

function parseIdCsv(text: string): string[] {
  return text
    .split(/[\s,，]+/)
    .map((x) => x.trim())
    .filter(Boolean)
}

const EMPTY_USAGE_PERMISSION: PluginUsagePermissionConfig = {
  enabled: false,
  allow_users: [],
  allow_chats: [],
}

function formatFallbackChatLabel(sessionId: string): string {
  const parts = sessionId.split(':')
  if (parts.length === 3) {
    return parts[1] === 'group' ? `群 ${parts[2]}` : `私聊 ${parts[2]}`
  }
  return sessionId
}

const ENUM_LABELS: Record<string, string> = {
  auto: '自动',
  all: '全部放行',
  whitelist: '仅白名单群',
  blacklist: '排除黑名单群',
}

function formatSchemaFieldLabel(key: string, spec: Record<string, unknown>): string {
  const title = typeof spec.title === 'string' ? spec.title.trim() : ''
  // Pydantic auto-generates ASCII title-cased titles like "Cooldown Seconds"; prefer explicit non-default or Chinese titles
  const autoAscii = key
    .split('_')
    .map((p) => (p ? p[0].toUpperCase() + p.slice(1) : ''))
    .join(' ')
  if (title && title.toLowerCase() !== autoAscii.toLowerCase() && title.toLowerCase() !== key.toLowerCase()) {
    return `${title} (${key})`
  }
  return key
}

interface Props {
  plugins: InstalledPluginItem[]
  catalogVersion: string
  loading: boolean
  activeWorkspaceId: string
  onOpenWorkspace: (pluginId: string) => void
  onCloseWorkspace: () => void
  onRefresh: () => Promise<void>
}

export function InstalledPluginsPanel({
  plugins,
  catalogVersion,
  loading,
  activeWorkspaceId,
  onOpenWorkspace,
  onCloseWorkspace,
  onRefresh,
}: Props) {
  const { refreshConfig, toast } = useApp()
  const [busyId, setBusyId] = useState<string>('')
  const [sessions, setSessions] = useState<SessionSummary[]>([])

  const beforeClose = useRef<(() => boolean) | null>(null)

  // Config/policy drawer state
  const [showMatrix, setShowMatrix] = useState(false)
  const [matrixBusyId, setMatrixBusyId] = useState('')
  const [activePlugin, setActivePlugin] = useState<InstalledPluginItem | null>(null)
  const [drawerTab, setDrawerTab] = useState<DrawerTab>('policy')
  const [cfgPayload, setCfgPayload] = useState<InstalledPluginConfigResponse | null>(null)
  const [policyDraft, setPolicyDraft] = useState<PluginHostPolicy | null>(null)
  const [usagePermDraft, setUsagePermDraft] = useState<PluginUsagePermissionConfig>(EMPTY_USAGE_PERMISSION)
  const [usageUsersText, setUsageUsersText] = useState('')
  const [manualChatInput, setManualChatInput] = useState('')
  const [groupsText, setGroupsText] = useState('')
  const [usersText, setUsersText] = useState('')
  const [configDraft, setConfigDraft] = useState<Record<string, unknown>>({})
  const [arrayTextDrafts, setArrayTextDrafts] = useState<Record<string, string>>({})
  const [revealedSecrets, setRevealedSecrets] = useState<Record<string, boolean>>({})
  const [rawTomlMode, setRawTomlMode] = useState(false)
  const [rawTomlText, setRawTomlText] = useState('')
  const [logs, setLogs] = useState<string[]>([])
  const [saving, setSaving] = useState(false)

  const workspaces = useMemo(() => {
    const result: Record<string, Workspace> = Object.create(null)
    for (const plugin of plugins) {
      const definition = plugin.workspace && registry.get(plugin.workspace)
      if (definition) result[plugin.plugin_id] = definition
      const editor = plugin.session_editor
      if (editor && /^[a-z][a-z0-9_]*$/.test(editor.module) && editor.fields.length > 0) {
        result[plugin.plugin_id] = {
          buttonLabel: '管理' + editor.title,
          icon: Sparkles,
          defaultDrawerTab: 'policy',
        }
      }
    }
    return result
  }, [plugins])
  const workspacePlugin = useMemo(
    () => (activeWorkspaceId ? plugins.find((p) => p.plugin_id === activeWorkspaceId) ?? null : null),
    [plugins, activeWorkspaceId],
  )
  const workspaceMeta = activeWorkspaceId ? workspaces[activeWorkspaceId] ?? null : null

  // Load real chat display names on mount and when switching workspaces so UI never exposes raw session_id
  useEffect(() => {
    let active = true
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => {
        if (active) setSessions(res.sessions || [])
      })
      .catch(() => {})
    return () => {
      active = false
    }
  }, [activeWorkspaceId])

  const sessionNameMap = useMemo(() => {
    const map = new Map<string, string>()
    for (const s of sessions) {
      map.set(s.session_id, s.display_name || formatFallbackChatLabel(s.session_id))
    }
    return map
  }, [sessions])

  const resolveChatName = useCallback(
    (sid: string) => sessionNameMap.get(sid) || formatFallbackChatLabel(sid),
    [sessionNameMap],
  )

  const openConfigDrawer = useCallback(
    async (item: InstalledPluginItem, preferredTab?: DrawerTab) => {
      const fallbackTab = preferredTab ?? workspaces[item.plugin_id]?.defaultDrawerTab ?? 'config'
      setActivePlugin(item)
      setDrawerTab(fallbackTab)
      setCfgPayload(null)
      setRawTomlMode(false)
      try {
        const res = await apiRequest<InstalledPluginConfigResponse>(
          `/api/plugins/${encodeURIComponent(item.plugin_id)}/config`,
        )
        const hasSchemaProps =
          res.config_schema &&
          typeof res.config_schema.properties === 'object' &&
          res.config_schema.properties !== null &&
          Object.keys(res.config_schema.properties as Record<string, unknown>).length > 0
        if (!preferredTab && !hasSchemaProps && !(res.raw_toml || '').trim()) {
          setDrawerTab('policy')
        }
        setCfgPayload(res)
        setPolicyDraft(res.policy)
        const nextUsage: PluginUsagePermissionConfig = res.usage_permission ?? EMPTY_USAGE_PERMISSION
        setUsagePermDraft({
          enabled: Boolean(nextUsage.enabled),
          allow_users: [...(nextUsage.allow_users ?? [])],
          allow_chats: [...(nextUsage.allow_chats ?? [])],
        })
        setUsageUsersText((nextUsage.allow_users ?? []).join(', '))
        setManualChatInput('')
        setGroupsText((res.policy.allowed_groups ?? []).join(', '))
        setUsersText((res.policy.allowed_users ?? []).join(', '))
        setConfigDraft({ ...(res.config_data ?? {}) })
        setArrayTextDrafts({})
        setRevealedSecrets({})
        setRawTomlText(res.raw_toml ?? '')
        const logRes = await apiRequest<{ ok: boolean; logs: string[] }>(
          `/api/plugins/${encodeURIComponent(item.plugin_id)}/logs?limit=120`,
        )
        setLogs(logRes.logs ?? [])
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), 'error')
      }
    },
    [toast],
  )

  useEffect(() => {
    if (!activePlugin) return
    const updated = plugins.find((p) => p.plugin_id === activePlugin.plugin_id)
    if (updated) {
      setActivePlugin(updated)
    }
  }, [plugins, activePlugin])

  const handleToggle = async (item: InstalledPluginItem) => {
    setBusyId(item.plugin_id)
    try {
      const action = item.enabled ? 'disable' : 'enable'
      await apiRequest(`/api/plugins/${encodeURIComponent(item.plugin_id)}/${action}`, { method: 'POST' })
      toast(item.enabled ? `已停用 ${item.name}` : `已启用 ${item.name}`, 'ok')
      await Promise.all([onRefresh(), refreshConfig().catch(() => undefined)])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyId('')
    }
  }

  const handleRestart = async (item: InstalledPluginItem) => {
    setBusyId(item.plugin_id)
    try {
      await apiRequest(`/api/plugins/${encodeURIComponent(item.plugin_id)}/restart`, { method: 'POST' })
      toast(`已重启 ${item.name}`, 'ok')
      await onRefresh()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyId('')
    }
  }

  const handleUpgrade = async (item: InstalledPluginItem) => {
    setBusyId(item.plugin_id)
    try {
      const res = await apiRequest<{ ok: boolean; upgraded: boolean; already_latest: boolean; plugin: InstalledPluginItem }>(
        `/api/plugins/${encodeURIComponent(item.plugin_id)}/upgrade`,
        { method: 'POST', body: JSON.stringify({ force: false }) },
      )
      if (res.already_latest) {
        toast(`${item.name} 已是市场最新版本 (v${res.plugin.version})`, 'ok')
      } else {
        toast(`已升级 ${item.name} 至 v${res.plugin.version}（已备份旧版本）`, 'ok')
      }
      await onRefresh()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
      await onRefresh()
    } finally {
      setBusyId('')
    }
  }

  const handleRollback = async (item: InstalledPluginItem) => {
    const prevVer = item.previous_snapshot?.version || '上一版本'
    if (!window.confirm(`确认将插件「${item.name}」从 v${item.version} 回滚到 v${prevVer}？`)) {
      return
    }
    setBusyId(item.plugin_id)
    try {
      const res = await apiRequest<{ ok: boolean; from_version: string; to_version: string }>(
        `/api/plugins/${encodeURIComponent(item.plugin_id)}/rollback`,
        { method: 'POST' },
      )
      toast(`已将 ${item.name} 从 v${res.from_version} 回滚至 v${res.to_version}`, 'ok')
      await onRefresh()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
      await onRefresh()
    } finally {
      setBusyId('')
    }
  }

  const handleUninstall = async (item: InstalledPluginItem) => {
    if (!window.confirm(`确认卸载第三方插件「${item.name}」(${item.plugin_id})？此操作将删除其独立虚拟环境与配置目录。`)) {
      return
    }
    setBusyId(item.plugin_id)
    try {
      await apiRequest(`/api/plugins/${encodeURIComponent(item.plugin_id)}`, { method: 'DELETE' })
      toast(`已卸载 ${item.name}`, 'ok')
      if (activePlugin?.plugin_id === item.plugin_id) {
        setActivePlugin(null)
      }
      await onRefresh()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setBusyId('')
    }
  }

  const handleMatrixToggleEnabled = async (item: InstalledPluginItem, nextEnabled: boolean) => {
    setMatrixBusyId(item.plugin_id)
    const cur = item.usage_permission ?? EMPTY_USAGE_PERMISSION
    try {
      await apiRequest(`/api/plugins/${encodeURIComponent(item.plugin_id)}/usage-permission`, {
        method: 'PUT',
        body: JSON.stringify({
          enabled: nextEnabled,
          allow_users: cur.allow_users ?? [],
          allow_chats: cur.allow_chats ?? [],
        }),
      })
      toast(
        nextEnabled ? `已启用「${item.name}」的使用范围白名单限制` : `已关闭「${item.name}」的使用范围限制`,
        'ok',
      )
      await Promise.all([onRefresh(), refreshConfig().catch(() => undefined)])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setMatrixBusyId('')
    }
  }

  const handleSave = async () => {
    if (!activePlugin || !policyDraft) return
    setSaving(true)
    try {
      const nextPolicy: PluginHostPolicy = {
        ...policyDraft,
        allowed_groups: parseIdCsv(groupsText),
        allowed_users: parseIdCsv(usersText),
      }
      const nextUsagePerm: PluginUsagePermissionConfig = {
        enabled: usagePermDraft.enabled,
        allow_users: parseIdCsv(usageUsersText),
        allow_chats: usagePermDraft.allow_chats,
      }
      const body: Record<string, unknown> = { policy: nextPolicy, usage_permission: nextUsagePerm }
      if (rawTomlMode) {
        body.raw_toml = rawTomlText
      } else if (Object.keys(configDraft).length > 0) {
        body.config_data = configDraft
      }
      const res = await apiRequest<InstalledPluginConfigResponse>(
        `/api/plugins/${encodeURIComponent(activePlugin.plugin_id)}/config`,
        { method: 'PUT', body: JSON.stringify(body) },
      )
      setCfgPayload(res)
      setPolicyDraft(res.policy)
      const savedUsage: PluginUsagePermissionConfig = res.usage_permission ?? nextUsagePerm
      setUsagePermDraft({
        enabled: Boolean(savedUsage.enabled),
        allow_users: [...(savedUsage.allow_users ?? [])],
        allow_chats: [...(savedUsage.allow_chats ?? [])],
      })
      setUsageUsersText((savedUsage.allow_users ?? []).join(', '))
      setConfigDraft({ ...(res.config_data ?? {}) })
      setArrayTextDrafts({})
      setRawTomlText(res.raw_toml ?? '')
      try {
        const logRes = await apiRequest<{ ok: boolean; logs: string[] }>(
          `/api/plugins/${encodeURIComponent(activePlugin.plugin_id)}/logs?limit=120`,
        )
        setLogs(logRes.logs ?? [])
      } catch {
        // Ignore transient log refresh failure
      }
      toast('配置已校验并生效', 'ok')
      await Promise.all([onRefresh(), refreshConfig().catch(() => undefined)])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSaving(false)
    }
  }

  const schemaProps =
    cfgPayload && typeof cfgPayload.config_schema?.properties === 'object' && cfgPayload.config_schema.properties
      ? (cfgPayload.config_schema.properties as Record<string, Record<string, unknown>>)
      : null
  const hasSchemaOrToml = Boolean(
    (schemaProps && Object.keys(schemaProps).length > 0) || (cfgPayload?.raw_toml || '').trim(),
  )

  const handleBackFromWorkspace = () => {
    if (beforeClose.current && !beforeClose.current()) return
    onCloseWorkspace()
  }

  // ---------------- Full-width Builtin Plugin Workspace View ----------------
  const renderWorkspace = () => {
    if (!workspacePlugin || !workspaceMeta) return null
    const st = statusProps(workspacePlugin.status)
    const WsIcon = workspaceMeta.icon
    const Panel = workspaceMeta.Panel
    const busy = busyId === workspacePlugin.plugin_id

    return (
      <div className="flex flex-col gap-4">
        <Card className="flex flex-wrap items-center justify-between gap-3 py-3">
          <div className="flex flex-wrap items-center gap-2.5 min-w-0">
            <Button size="sm" variant="secondary" onClick={handleBackFromWorkspace}>
              <ArrowLeft className="h-3.5 w-3.5" />
              返回插件列表
            </Button>
            <div className="flex items-center gap-2 min-w-0">
              <div className="grid h-8 w-8 shrink-0 place-items-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]">
                <WsIcon className="h-4 w-4" />
              </div>
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-1.5">
                  <StatusLight state={st.light} />
                  <h2 className="m-0 text-sm font-semibold text-[var(--text)]">{workspacePlugin.name}</h2>
                  <span className="font-mono text-[11px] text-[var(--muted)]">v{workspacePlugin.version}</span>
                  <Badge tone={st.tone}>{st.label}</Badge>
                </div>
                <div className="truncate font-mono text-[11px] text-[var(--muted)]">{workspacePlugin.plugin_id}</div>
              </div>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant={workspacePlugin.enabled ? 'secondary' : 'primary'}
              disabled={busy}
              onClick={() => void handleToggle(workspacePlugin)}
            >
              <Power className="h-3.5 w-3.5" />
              {workspacePlugin.enabled ? '停用插件' : '启用插件'}
            </Button>
            <Button size="sm" variant="secondary" onClick={() => void openConfigDrawer(workspacePlugin)}>
              <Settings2 className="h-3.5 w-3.5" />
              {workspaceMeta.settingsLabel ?? '宿主权限与日志'}
            </Button>
          </div>
        </Card>

        {Panel && <Panel key={workspacePlugin.plugin_id} plugin={workspacePlugin} sessions={sessions}
          onRefresh={onRefresh} beforeClose={beforeClose} />}

        {workspacePlugin.session_editor && (
          <SessionEditorPanel key={workspacePlugin.plugin_id} editor={workspacePlugin.session_editor}
            enabled={workspacePlugin.enabled} sessions={sessions} />
        )}
      </div>
    )
  }

  return (
    <div className="flex flex-col gap-4">
      {workspacePlugin && workspaceMeta ? (
        renderWorkspace()
      ) : (
        <>
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--muted)]">
            <div>
              共 <span className="font-semibold text-[var(--text)]">{plugins.length}</span> 个已装插件 · MCP 代理目录版本{' '}
              <span className="font-mono text-[var(--text)]">{catalogVersion}</span>
            </div>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant={showMatrix ? 'primary' : 'secondary'}
                onClick={() => setShowMatrix((v) => !v)}
              >
                <Shield className="h-3.5 w-3.5" />
                权限矩阵
                {plugins.some((p) => p.usage_permission?.enabled) && (
                  <Badge tone="warn">
                    {plugins.filter((p) => p.usage_permission?.enabled).length}
                  </Badge>
                )}
              </Button>
              <Button size="sm" variant="secondary" disabled={loading} onClick={() => void onRefresh()}>
                <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
                刷新状态
              </Button>
            </div>
          </div>

          {showMatrix && plugins.length > 0 && (
            <Card className="flex flex-col gap-3">
              <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
                <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text)]">
                  <Shield className="h-4 w-4 text-[var(--accent)]" />
                  插件级使用权限矩阵 (usage_permissions)
                </div>
                <span className="text-xs text-[var(--muted)]">
                  开启范围限制后按白名单 fail-closed 鉴权：群聊工具仅按放行聊天流，命令与私聊工具额外放行指定用户
                </span>
              </div>
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-xs">
                  <thead>
                    <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                      <th className="py-2 pr-3 font-medium">插件</th>
                      <th className="py-2 pr-3 font-medium">启用限制</th>
                      <th className="py-2 pr-3 font-medium">放行聊天流</th>
                      <th className="py-2 pr-3 font-medium">放行用户</th>
                      <th className="py-2 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {plugins.map((item) => {
                      const up = item.usage_permission ?? EMPTY_USAGE_PERMISSION
                      const busyRow = matrixBusyId === item.plugin_id
                      return (
                        <tr key={item.plugin_id} className="hover:bg-[var(--surface-alt)]/40">
                          <td className="py-2 pr-3">
                            <div className="font-semibold text-[var(--text)]">{item.name}</div>
                            <div className="font-mono text-[11px] text-[var(--muted)]">{item.plugin_id}</div>
                          </td>
                          <td className="py-2 pr-3">
                            <Switch
                              label={up.enabled ? '白名单限制' : '全部放行'}
                              checked={Boolean(up.enabled)}
                              disabled={busyRow}
                              onChange={(v) => void handleMatrixToggleEnabled(item, v)}
                            />
                          </td>
                          <td className="py-2 pr-3">
                            <div className="flex flex-wrap gap-1">
                              {up.allow_chats.length > 0 ? (
                                up.allow_chats.map((sid) => (
                                  <Badge key={sid} tone={up.enabled ? 'accent' : 'default'}>
                                    {resolveChatName(sid)}
                                  </Badge>
                                ))
                              ) : (
                                <span className="text-[var(--muted)]">
                                  {up.enabled ? '未选（当前拒绝全部群聊）' : '无限制'}
                                </span>
                              )}
                            </div>
                          </td>
                          <td className="py-2 pr-3 font-mono text-[11px] text-[var(--text-secondary)]">
                            {up.allow_users.length > 0 ? up.allow_users.join(', ') : '-'}
                          </td>
                          <td className="py-2 text-right">
                            <Button
                              size="sm"
                              variant="secondary"
                              onClick={() => void openConfigDrawer(item, 'policy')}
                            >
                              配置范围
                            </Button>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            </Card>
          )}

          <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2">
            {plugins.map((item) => {
                const st = statusProps(item.status)
                const busy = busyId === item.plugin_id
                const ws = workspaces[item.plugin_id]
                const WsIcon = ws?.icon
                return (
                  <Card key={item.plugin_id} className="flex flex-col justify-between gap-3">
                    <div className="flex flex-col gap-2">
                      <div className="flex items-start justify-between gap-2">
                        <div className="min-w-0">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <StatusLight state={st.light} />
                            <button
                              type="button"
                              onClick={() => (ws ? onOpenWorkspace(item.plugin_id) : void openConfigDrawer(item))}
                              className="cursor-pointer bg-transparent p-0 text-left text-sm font-semibold text-[var(--text)] transition hover:text-[var(--accent)]"
                            >
                              {item.name}
                            </button>
                            <span className="font-mono text-[11px] text-[var(--muted)]">v{item.version}</span>
                            <Badge tone={item.kind === 'native' ? 'accent' : 'default'}>
                              {item.kind === 'native' ? '本机原生' : 'SDK v2 子进程'}
                            </Badge>
                          </div>
                          <div className="mt-0.5 font-mono text-[11px] text-[var(--muted)]">
                            {item.plugin_id} · {item.author || item.source}
                          </div>
                        </div>
                        <Badge tone={st.tone} className="shrink-0 whitespace-nowrap">{st.label}</Badge>
                      </div>

                      <p className="m-0 text-xs leading-relaxed text-[var(--text-secondary)]">
                        {item.description || '暂无简介'}
                      </p>

                      {item.last_error && (
                        <div className="flex items-start gap-1.5 rounded-lg border border-[var(--danger)]/35 bg-[var(--danger-soft)] px-2.5 py-1.5 text-xs text-[var(--danger)]">
                          <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" />
                          <span className="break-all">{item.last_error}</span>
                        </div>
                      )}

                      <div className="flex flex-wrap gap-1.5 pt-1 text-[11px]">
                        {item.commands.length > 0 && (
                          <Badge tone="default">
                            触发：
                            {item.policy.trigger_mode === 'prefix_or_at'
                              ? '/ 或 @机器人'
                              : item.policy.trigger_mode === 'prefix_only'
                                ? '仅 / 前缀'
                                : '允许裸关键词'}
                          </Badge>
                        )}
                        {item.commands.length > 0 && (
                          <Badge tone="default">
                            <Terminal className="h-3 w-3" /> {item.commands.length} 个指令
                          </Badge>
                        )}
                        {item.tools.length > 0 && (
                          <Badge tone="accent">
                            <Wrench className="h-3 w-3" /> {item.tools.length} 个 MCP 工具
                          </Badge>
                        )}
                        {item.usage_permission?.enabled && (
                          <Badge tone="warn">
                            <Shield className="h-3 w-3" /> 范围限制：{item.usage_permission.allow_chats.length} 会话 /{' '}
                            {item.usage_permission.allow_users.length} 用户
                          </Badge>
                        )}
                        {item.target_ref && <Badge tone="default">ref: {item.target_ref}</Badge>}
                        {item.resolved_commit && (
                          <Badge tone="default">commit: {shortHash(item.resolved_commit, 8)}</Badge>
                        )}
                        {item.archive_sha256 && (
                          <Badge tone="default">sha256: {shortHash(item.archive_sha256, 10)}</Badge>
                        )}
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border)] pt-2.5">
                      <div className="flex flex-wrap items-center gap-1.5">
                        {ws && WsIcon && (
                          <Button
                            size="sm"
                            variant={item.enabled ? 'primary' : 'secondary'}
                            onClick={() => onOpenWorkspace(item.plugin_id)}
                          >
                            <WsIcon className="h-3.5 w-3.5" />
                            {ws.buttonLabel}
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant={ws ? 'secondary' : item.enabled ? 'secondary' : 'primary'}
                          disabled={busy}
                          onClick={() => void handleToggle(item)}
                        >
                          <Power className="h-3.5 w-3.5" />
                          {item.enabled ? '停用' : '启用'}
                        </Button>
                        {!ws && (
                          <Button
                            size="sm"
                            variant="secondary"
                            disabled={busy || !item.enabled}
                            onClick={() => void handleRestart(item)}
                          >
                            <RotateCw className="h-3.5 w-3.5" />
                            重启
                          </Button>
                        )}
                        <Button size="sm" variant="secondary" onClick={() => void openConfigDrawer(item)}>
                          <Settings2 className="h-3.5 w-3.5" />
                          {ws ? '权限与参数' : '配置'}
                        </Button>
                        {item.kind === 'sdk_v2' && (
                          <Button size="sm" variant="secondary" disabled={busy} onClick={() => void handleUpgrade(item)}>
                            <ArrowUpCircle className="h-3.5 w-3.5" />
                            升级
                          </Button>
                        )}
                        {item.kind === 'sdk_v2' && item.can_rollback && (
                          <Button size="sm" variant="secondary" disabled={busy} onClick={() => void handleRollback(item)}>
                            <RotateCcw className="h-3.5 w-3.5" />
                            回滚{item.previous_snapshot?.version ? ` v${item.previous_snapshot.version}` : ''}
                          </Button>
                        )}
                      </div>
                      {item.kind === 'sdk_v2' && (
                        <Button size="sm" variant="danger" disabled={busy} onClick={() => void handleUninstall(item)}>
                          <Trash2 className="h-3.5 w-3.5" />
                          卸载
                        </Button>
                      )}
                    </div>
                  </Card>
                )
              })}

            {plugins.length === 0 && (
              <Card className="col-span-full text-sm text-[var(--muted)]">
                暂未安装插件。Silica 本体可独立运行，需要扩展时可在插件市场选择安装。
              </Card>
            )}
          </div>
        </>
      )}

      <Drawer
        open={Boolean(activePlugin)}
        onClose={() => setActivePlugin(null)}
        title={activePlugin ? `插件设置 · ${activePlugin.name}` : '插件设置'}
        subtitle={activePlugin ? `${activePlugin.plugin_id} (${activePlugin.kind})` : ''}
        widthClass="w-full max-w-2xl"
        footer={
          drawerTab === 'config' || drawerTab === 'policy' ? (
            <div className="flex items-center justify-end gap-2">
              <Button variant="secondary" onClick={() => setActivePlugin(null)}>
                取消
              </Button>
              <Button variant="primary" disabled={saving || !policyDraft} onClick={() => void handleSave()}>
                {saving ? '校验保存中...' : '保存并生效'}
              </Button>
            </div>
          ) : undefined
        }
      >
        {activePlugin && policyDraft && (
          <div className="flex flex-col gap-4">
            <FolderTabs<DrawerTab>
              active={drawerTab}
              onChange={setDrawerTab}
              tabs={[
                ...(hasSchemaOrToml ? [{ id: 'config' as const, label: '插件参数' }] : []),
                { id: 'policy', label: '宿主触发与权限' },
                { id: 'history', label: '版本与来源', badge: (activePlugin.install_history ?? []).length },
                { id: 'logs', label: '运行日志', badge: logs.length },
              ]}
            />

            {drawerTab === 'policy' && (
              <div className="flex flex-col gap-3.5">
                {workspaces[activePlugin.plugin_id] && !hasSchemaOrToml && (
                  <div className="rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2 text-xs text-[var(--text-secondary)]">
                    {activeWorkspaceId === activePlugin.plugin_id
                      ? '该插件的业务参数与内容管理请在当前工作台主页面编辑，此处管理宿主级权限与会话放行策略。'
                      : `该插件的业务设置与内容管理位于主界面「${workspaces[activePlugin.plugin_id].buttonLabel}」，此处管理宿主级权限与会话放行策略。`}
                  </div>
                )}
                {activePlugin.commands.length > 0 && (
                  <Field label="命令触发策略 (trigger_mode)" hint="默认仅允许 / 前缀或真实 @机器人，防止裸词误吞正常群聊">
                    <Select
                      value={policyDraft.trigger_mode}
                      onChange={(e) =>
                        setPolicyDraft({ ...policyDraft, trigger_mode: e.target.value as PluginTriggerMode })
                      }
                    >
                      <option value="prefix_or_at">/ 前缀或真实 @机器人（推荐默认）</option>
                      <option value="prefix_only">仅允许 / 前缀指令</option>
                      <option value="bare_allowed">允许无前缀裸关键词触发</option>
                    </Select>
                  </Field>
                )}
                <Field label="会话过滤模式 (chat_filter_mode)">
                  <Select
                    value={policyDraft.chat_filter_mode}
                    onChange={(e) =>
                      setPolicyDraft({ ...policyDraft, chat_filter_mode: e.target.value as PluginChatFilterMode })
                    }
                  >
                    <option value="all">全部放行</option>
                    <option value="whitelist">白名单（仅下方群/用户）</option>
                    <option value="blacklist">黑名单（屏蔽下方群/用户）</option>
                  </Select>
                </Field>
                {policyDraft.chat_filter_mode !== 'all' && (
                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                    <Field label="群号列表（逗号或空格分隔）">
                      <Input value={groupsText} onChange={(e) => setGroupsText(e.target.value)} placeholder="如 20001" />
                    </Field>
                    <Field label="私聊 QQ 号列表（逗号或空格分隔）">
                      <Input value={usersText} onChange={(e) => setUsersText(e.target.value)} placeholder="如 10001" />
                    </Field>
                  </div>
                )}
                <Switch
                  label="允许插件向 QQ 发消息/发图 (allow_send)"
                  checked={policyDraft.allow_send}
                  onChange={(v) => setPolicyDraft({ ...policyDraft, allow_send: v })}
                />
                <Switch
                  label="允许主脑通过 MCP 调用该插件工具 (allow_tool_calls)"
                  checked={policyDraft.allow_tool_calls}
                  onChange={(v) => setPolicyDraft({ ...policyDraft, allow_tool_calls: v })}
                />

                <div className="mt-1 flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--surface-alt)]/60 p-3.5">
                  <div className="flex items-center gap-2 text-xs font-semibold text-[var(--text)]">
                    <Shield className="h-3.5 w-3.5 text-[var(--accent)]" />
                    插件级使用范围权限矩阵 (modules.usage_permissions)
                  </div>
                  <Switch
                    label="启用按聊天流 / 用户白名单限制"
                    description="开启后 fail-closed：群聊工具仅对下方勾选的聊天流放行；指令与私聊工具额外对下方放行用户生效"
                    checked={usagePermDraft.enabled}
                    onChange={(v) => setUsagePermDraft((prev) => ({ ...prev, enabled: v }))}
                  />
                  {usagePermDraft.enabled && (
                    <>
                      <Field label="放行聊天流 (allow_chats)" hint="点击选择已有聊天流（优先显示群聊/私聊名称）">
                        <div className="flex flex-wrap gap-1.5">
                          {sessions.map((s) => {
                            const active = usagePermDraft.allow_chats.includes(s.session_id)
                            return (
                              <button
                                key={s.session_id}
                                type="button"
                                onClick={() =>
                                  setUsagePermDraft((prev) => ({
                                    ...prev,
                                    allow_chats: active
                                      ? prev.allow_chats.filter((x) => x !== s.session_id)
                                      : [...prev.allow_chats, s.session_id],
                                  }))
                                }
                                className={`cursor-pointer rounded-lg border px-2.5 py-1 text-xs transition ${
                                  active
                                    ? 'border-[var(--accent)] bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                                    : 'border-[var(--border)] bg-[var(--surface)] text-[var(--text-secondary)] hover:border-[var(--border-strong)]'
                                }`}
                              >
                                {s.display_name || formatFallbackChatLabel(s.session_id)} (
                                {s.chat_type === 'group' ? '群' : '私聊'})
                              </button>
                            )
                          })}
                          {usagePermDraft.allow_chats
                            .filter((sid) => !sessions.some((s) => s.session_id === sid))
                            .map((sid) => (
                              <button
                                key={sid}
                                type="button"
                                onClick={() =>
                                  setUsagePermDraft((prev) => ({
                                    ...prev,
                                    allow_chats: prev.allow_chats.filter((x) => x !== sid),
                                  }))
                                }
                                className="cursor-pointer rounded-lg border border-[var(--accent)] bg-[var(--accent-soft)] px-2.5 py-1 text-xs font-medium text-[var(--accent)]"
                                title="点击移除"
                              >
                                {resolveChatName(sid)} ×
                              </button>
                            ))}
                        </div>
                        <div className="mt-2 flex items-center gap-2">
                          <Input
                            className="py-1.5 text-xs"
                            value={manualChatInput}
                            onChange={(e) => setManualChatInput(e.target.value)}
                            placeholder="手动补充未建档会话（如 qq:group:20001）"
                          />
                          <Button
                            size="sm"
                            variant="secondary"
                            onClick={() => {
                              const cleaned = manualChatInput.trim()
                              if (!cleaned) return
                              if (!usagePermDraft.allow_chats.includes(cleaned)) {
                                setUsagePermDraft((prev) => ({
                                  ...prev,
                                  allow_chats: [...prev.allow_chats, cleaned],
                                }))
                              }
                              setManualChatInput('')
                            }}
                          >
                            添加
                          </Button>
                        </div>
                      </Field>
                      <Field
                        label="放行用户 (allow_users)"
                        hint="支持 qq:用户ID 或裸 QQ 号（逗号或空格分隔）；适用于插件命令与私聊工具"
                      >
                        <Input
                          value={usageUsersText}
                          onChange={(e) => setUsageUsersText(e.target.value)}
                          placeholder="如 qq:10001"
                        />
                      </Field>
                    </>
                  )}
                </div>
              </div>
            )}

            {drawerTab === 'config' && (
              <div className="flex flex-col gap-3">
                <div className="flex items-center justify-between">
                  <span className="text-xs text-[var(--muted)]">
                    {rawTomlMode
                      ? '直接编辑 config.toml（保存时做语法与模型校验，失败自动回滚）'
                      : '按插件配置 Schema 自动生成表单'}
                  </span>
                  <Button size="sm" variant="secondary" onClick={() => setRawTomlMode((v) => !v)}>
                    {rawTomlMode ? '切回表单视图' : '编辑原始 TOML'}
                  </Button>
                </div>

                {rawTomlMode || !schemaProps ? (
                  <Textarea
                    rows={16}
                    className="font-mono text-xs"
                    value={rawTomlText}
                    onChange={(e) => {
                      setRawTomlMode(true)
                      setRawTomlText(e.target.value)
                    }}
                    placeholder="# config.toml"
                  />
                ) : (
                  <div className="flex flex-col gap-4">
                    {(() => {
                      const grouped = new Map<string, Array<[string, Record<string, unknown>]>>()
                      for (const [k, s] of Object.entries(schemaProps)) {
                        const grp = typeof s.group === 'string' && s.group.trim() ? s.group.trim() : ''
                        const bucket = grouped.get(grp) ?? []
                        bucket.push([k, s])
                        grouped.set(grp, bucket)
                      }
                      return Array.from(grouped.entries()).map(([groupName, entries]) => (
                        <div
                          key={groupName || '__default__'}
                          className={
                            groupName
                              ? 'flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--surface-alt)]/50 p-3.5'
                              : 'flex flex-col gap-3'
                          }
                        >
                          {groupName && (
                            <div className="border-b border-[var(--border)] pb-1.5 text-xs font-semibold text-[var(--text)]">
                              {groupName}
                            </div>
                          )}
                          {entries.map(([key, spec]) => {
                            const val = configDraft[key]
                            const label = formatSchemaFieldLabel(key, spec)
                            const desc = typeof spec.description === 'string' ? spec.description : ''
                            const enumVals = Array.isArray(spec.enum) ? (spec.enum as string[]) : null
                            const ptype = String(spec.type ?? '')

                            if (ptype === 'boolean') {
                              return (
                                <Switch
                                  key={key}
                                  label={label}
                                  description={desc}
                                  checked={Boolean(val)}
                                  onChange={(checked) => setConfigDraft({ ...configDraft, [key]: checked })}
                                />
                              )
                            }
                            if (enumVals) {
                              return (
                                <Field key={key} label={label} hint={desc}>
                                  <Select
                                    value={String(val ?? '')}
                                    onChange={(e) => setConfigDraft({ ...configDraft, [key]: e.target.value })}
                                  >
                                    {enumVals.map((opt) => (
                                      <option key={opt} value={opt}>
                                        {ENUM_LABELS[opt] ? `${ENUM_LABELS[opt]} (${opt})` : opt}
                                      </option>
                                    ))}
                                  </Select>
                                </Field>
                              )
                            }
                            if (ptype === 'integer' || ptype === 'number') {
                              return (
                                <Field key={key} label={label} hint={desc}>
                                  <Input
                                    type="number"
                                    step={ptype === 'number' ? '0.1' : '1'}
                                    value={val === undefined || val === null ? '' : String(val)}
                                    onChange={(e) => {
                                      const num = ptype === 'integer' ? parseInt(e.target.value, 10) : parseFloat(e.target.value)
                                      setConfigDraft({ ...configDraft, [key]: Number.isNaN(num) ? 0 : num })
                                    }}
                                  />
                                </Field>
                              )
                            }
                            if (ptype === 'array') {
                              const strVal =
                                key in arrayTextDrafts
                                  ? arrayTextDrafts[key]
                                  : Array.isArray(val)
                                    ? val.join(', ')
                                    : ''
                              return (
                                <Field key={key} label={label} hint={desc || '逗号分隔多项'}>
                                  <Input
                                    value={strVal}
                                    onChange={(e) => {
                                      const rawText = e.target.value
                                      setArrayTextDrafts({ ...arrayTextDrafts, [key]: rawText })
                                      setConfigDraft({ ...configDraft, [key]: parseIdCsv(rawText) })
                                    }}
                                  />
                                </Field>
                              )
                            }
                            if (spec.multiline === true) {
                              return (
                                <Field key={key} label={label} hint={desc}>
                                  <Textarea
                                    rows={4}
                                    value={val === undefined || val === null ? '' : String(val)}
                                    onChange={(e) => setConfigDraft({ ...configDraft, [key]: e.target.value })}
                                  />
                                </Field>
                              )
                            }
                            if (spec.secret === true) {
                              const shown = Boolean(revealedSecrets[key])
                              return (
                                <Field key={key} label={label} hint={desc}>
                                  <div className="flex items-center gap-2">
                                    <Input
                                      type={shown ? 'text' : 'password'}
                                      autoComplete="off"
                                      value={val === undefined || val === null ? '' : String(val)}
                                      onChange={(e) => setConfigDraft({ ...configDraft, [key]: e.target.value })}
                                    />
                                    <Button
                                      size="sm"
                                      variant="secondary"
                                      onClick={() =>
                                        setRevealedSecrets({ ...revealedSecrets, [key]: !shown })
                                      }
                                      title={shown ? '隐藏密钥' : '显示密钥'}
                                    >
                                      {shown ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
                                    </Button>
                                  </div>
                                </Field>
                              )
                            }
                            return (
                              <Field key={key} label={label} hint={desc}>
                                <Input
                                  value={val === undefined || val === null ? '' : String(val)}
                                  onChange={(e) => setConfigDraft({ ...configDraft, [key]: e.target.value })}
                                />
                              </Field>
                            )
                          })}
                        </div>
                      ))
                    })()}
                  </div>
                )}
              </div>
            )}

            {drawerTab === 'history' && (
              <div className="flex flex-col gap-3 text-xs">
                <div className="flex flex-col gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-3">
                  <div className="font-semibold text-[var(--text)]">当前版本锁定信息</div>
                  <div className="grid grid-cols-1 gap-1 text-[var(--text-secondary)] sm:grid-cols-2">
                    <div>
                      来源：<span className="font-mono text-[var(--text)]">{activePlugin.source || '-'}</span>
                    </div>
                    <div>
                      版本：<span className="font-mono text-[var(--text)]">v{activePlugin.version}</span>
                    </div>
                    <div>
                      引用 Ref：<span className="font-mono text-[var(--text)]">{activePlugin.target_ref || '-'}</span>
                    </div>
                    <div>
                      Commit：<span className="font-mono text-[var(--text)]">{activePlugin.resolved_commit || '-'}</span>
                    </div>
                    <div className="break-all sm:col-span-2">
                      归档 SHA-256：<span className="font-mono text-[var(--text)]">{activePlugin.archive_sha256 || '-'}</span>
                    </div>
                    {activePlugin.repository_url && (
                      <div className="break-all sm:col-span-2">
                        仓库：<span className="font-mono text-[var(--text)]">{activePlugin.repository_url}</span>
                      </div>
                    )}
                    <div className="sm:col-span-2">
                      可回滚备份：
                      <span className="font-mono text-[var(--text)]">
                        {activePlugin.can_rollback && activePlugin.previous_snapshot
                          ? `v${activePlugin.previous_snapshot.version} (${shortHash(activePlugin.previous_snapshot.archive_sha256, 10) || 'local'})`
                          : '无'}
                      </span>
                    </div>
                  </div>
                </div>

                <div className="flex flex-col gap-1.5">
                  <div className="flex items-center gap-1.5 font-semibold text-[var(--text)]">
                    <History className="h-3.5 w-3.5" />
                    安装与变更记录
                  </div>
                  {(activePlugin.install_history ?? []).length === 0 ? (
                    <div className="rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-3 text-[var(--muted)]">
                      暂无变更记录。
                    </div>
                  ) : (
                    <div className="flex flex-col gap-1.5">
                      {[...(activePlugin.install_history ?? [])].reverse().map((ev, idx) => (
                        <div
                          key={`${ev.timestamp}-${idx}`}
                          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] px-3 py-2"
                        >
                          <div className="flex flex-wrap items-center gap-1.5">
                            <Badge tone={ev.action === 'rollback' ? 'warn' : ev.action === 'upgrade' ? 'accent' : 'default'}>
                              {ev.action}
                            </Badge>
                            <span className="font-mono text-[var(--text)]">
                              {ev.from_version ? `v${ev.from_version} → ` : ''}v{ev.version}
                            </span>
                            {ev.target_ref && <span className="font-mono text-[var(--muted)]">@{ev.target_ref}</span>}
                            {ev.archive_sha256 && (
                              <span className="font-mono text-[var(--muted)]">#{shortHash(ev.archive_sha256, 8)}</span>
                            )}
                          </div>
                          <span className="font-mono text-[11px] text-[var(--muted)]">{fmtTs(ev.timestamp)}</span>
                        </div>
                      ))}
                    </div>
                  )}
                </div>
              </div>
            )}

            {drawerTab === 'logs' && (
              <div className="flex flex-col gap-2">
                <div className="max-h-[420px] overflow-auto rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-3 font-mono text-[11px] leading-relaxed text-[var(--text-secondary)]">
                  {logs.length > 0
                    ? logs.map((ln, idx) => <div key={idx}>{ln}</div>)
                    : '暂无插件运行日志（部分原生插件日志亦同步记录在主程序日志页）。'}
                </div>
              </div>
            )}
          </div>
        )}
      </Drawer>
    </div>
  )
}
