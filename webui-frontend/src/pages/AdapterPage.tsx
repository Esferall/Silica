import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Activity, Edit3, Pause, Play, Plus, RefreshCw, RotateCcw, Save, Trash2, Wifi, X } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtShortTime, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Field,
  Input,
  Modal,
  Select,
  StickySaveBar,
  Switch,
} from '@/components/ui/Primitives'
import type { FocusGroupConfig, FocusTargetRule, SessionSummary } from '@/types/api'

interface DirectoryResult {
  groups: Array<{ group_id: string; group_name: string }>
  friends: Array<{ user_id: string; nickname: string }>
}

// Masks are placeholders, not transferable credentials. The server enforces
// the same rule, including non-WebUI callers and missing token fields.
function changedTarget(before: string, after: string) {
  try {
    return new URL(before).origin !== new URL(after).origin
  } catch {
    return before.trim() !== after.trim()
  }
}

export function AdapterPage() {
  const { config, status, offline, saveConfigPatch, refreshStatus, toast } = useApp()
  const navigate = useNavigate()
  const [onebot, setOneBot] = useState(config?.onebot || null)
  const [focusGroups, setFocusGroups] = useState<FocusGroupConfig[]>([])
  const [saving, setSaving] = useState(false)
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [directory, setDirectory] = useState<DirectoryResult | null>(null)
  const [testingOneBot, setTestingOneBot] = useState(false)
  const [newGroupId, setNewGroupId] = useState('')
  const [newUserId, setNewUserId] = useState('')
  const [newBanUserId, setNewBanUserId] = useState('')

  // Focus Group Visual Editor Modal
  const [fgModalOpen, setFgModalOpen] = useState(false)
  const [editingFgIdx, setEditingFgIdx] = useState<number | null>(null)
  const [fgForm, setFgForm] = useState<FocusGroupConfig>({
    id: '',
    name: '',
    enabled: true,
    targets: [],
  })
  const [ruleType, setRuleType] = useState<'group' | 'private'>('group')
  const [ruleItemId, setRuleItemId] = useState('*')

  useEffect(() => {
    if (config) {
      setOneBot(structuredClone(config.onebot))
      setFocusGroups(structuredClone(config.focus_groups))
    }
  }, [config])

  useEffect(() => {
    if (offline) return
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [offline])

  const isDirty = useMemo(() => {
    if (!config || !onebot) return false
    return (
      JSON.stringify(onebot) !== JSON.stringify(config.onebot) ||
      JSON.stringify(focusGroups) !== JSON.stringify(config.focus_groups)
    )
  }, [config, onebot, focusGroups])

  const pendingTokens = (['http', 'ws'] as const).filter(kind => {
    if (!config || !onebot) return false
    const token = onebot[`${kind}_token`]
    const previous = config.onebot
    return (previous[`${kind}_token_set`] || previous[`${kind}_token`]) && token.includes('***')
      && changedTarget(previous[`${kind}_url`], onebot[`${kind}_url`])
  })
  const blocked = pendingTokens.length > 0
  const credentialsChanged = onebot && config && (
    onebot.http_url !== config.onebot.http_url || onebot.ws_url !== config.onebot.ws_url ||
    onebot.http_token !== config.onebot.http_token || onebot.ws_token !== config.onebot.ws_token
  )

  const saveAll = useCallback(async () => {
    if (!onebot) return
    if (blocked) {
      toast('请先处理已变更连接的令牌', 'error')
      return
    }
    setSaving(true)
    try {
      await saveConfigPatch(
        {
          onebot,
          focus_groups: focusGroups,
        },
        '适配器与 Focus 会话组配置已保存'
      )
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSaving(false)
    }
  }, [onebot, focusGroups, saveConfigPatch, toast, blocked])

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault()
        if (isDirty && !saving) saveAll()
      }
    }
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (isDirty) {
        e.preventDefault()
        e.returnValue = ''
      }
    }
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('beforeunload', onBeforeUnload)
    }
  }, [isDirty, saving, saveAll])

  if (!onebot) {
    return <div className="py-12 text-center text-sm text-[var(--muted)]">正在加载适配器配置...</div>
  }

  const testOneBotAndLoadDir = async () => {
    setTestingOneBot(true)
    try {
      const dir = await apiRequest<DirectoryResult>('/api/onebot/directory')
      setDirectory(dir)
      await refreshStatus()
      toast(`OneBot 连接正常：${dir.groups.length} 个群，${dir.friends.length} 位好友`, 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setTestingOneBot(false)
    }
  }

  const addAllowGroup = (id: string) => {
    const clean = id.trim()
    if (!clean) return
    if (!onebot.allow_groups.includes(clean)) {
      setOneBot({ ...onebot, allow_groups: [...onebot.allow_groups, clean] })
    }
  }

  const addAllowUser = (id: string) => {
    const clean = id.trim()
    if (!clean) return
    if (!onebot.allow_users.includes(clean)) {
      setOneBot({ ...onebot, allow_users: [...onebot.allow_users, clean] })
    }
  }

  const addBanUser = (id: string) => {
    const clean = id.trim().replace(/^qq:/i, '').trim()
    if (!clean) return
    const cur = onebot.ban_user_ids || []
    if (!cur.includes(clean)) {
      setOneBot({ ...onebot, ban_user_ids: [...cur, clean] })
    }
  }

  const resolveDisplayLabel = (chatType: 'group' | 'private', itemId: string) => {
    if (itemId === '*') return chatType === 'group' ? '全部群聊 (*)' : '全部私聊 (*)'
    const fromSession = sessions.find((s) => s.chat_type === chatType && s.target_id === itemId)
    if (fromSession) return `${fromSession.display_name} (${itemId})`
    if (directory) {
      if (chatType === 'group') {
        const g = directory.groups.find((x) => x.group_id === itemId)
        if (g) return `${g.group_name} (${itemId})`
      } else {
        const f = directory.friends.find((x) => x.user_id === itemId)
        if (f) return `${f.nickname} (${itemId})`
      }
    }
    return `${chatType === 'group' ? '群' : '私聊'} ${itemId}`
  }

  const openAddFocusGroup = () => {
    setEditingFgIdx(null)
    setFgForm({
      id: `fg_${Date.now().toString(36)}`,
      name: '',
      enabled: true,
      targets: [{ platform: 'qq', chat_type: 'group', item_id: '*' }],
    })
    setRuleType('group')
    setRuleItemId('*')
    setFgModalOpen(true)
  }

  const openEditFocusGroup = (g: FocusGroupConfig, idx: number) => {
    setEditingFgIdx(idx)
    setFgForm(structuredClone(g))
    setRuleType('group')
    setRuleItemId('*')
    setFgModalOpen(true)
  }

  const addRuleToForm = (rule: FocusTargetRule) => {
    const exists = fgForm.targets.some(
      (r) => r.platform === rule.platform && r.chat_type === rule.chat_type && r.item_id === rule.item_id
    )
    if (!exists) {
      setFgForm((prev) => ({ ...prev, targets: [...prev.targets, rule] }))
    }
  }

  const saveFocusGroupForm = async () => {
    const id = fgForm.id.trim()
    const name = fgForm.name.trim() || id
    if (!id) {
      toast('请填写 Focus 组 ID', 'error')
      return
    }
    const nextGroups = [...focusGroups]
    const cleanGroup: FocusGroupConfig = { ...fgForm, id, name }
    if (editingFgIdx !== null) {
      nextGroups[editingFgIdx] = cleanGroup
    } else {
      if (nextGroups.some((g) => g.id === id)) {
        toast(`Focus 组 ID "${id}" 已存在`, 'error')
        return
      }
      nextGroups.push(cleanGroup)
    }
    setFocusGroups(nextGroups)
    setFgModalOpen(false)
    try {
      await saveConfigPatch({ focus_groups: nextGroups }, `Focus 会话组「${name}」已保存`)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const deleteFocusGroup = async (idx: number) => {
    const target = focusGroups[idx]
    if (!target) return
    if (focusGroups.length <= 1) {
      toast('至少需保留一个 Focus 会话组', 'error')
      return
    }
    if (!window.confirm(`确认删除 Focus 会话组「${target.name}」(${target.id})？绑定该组的授权将无法继续收发消息。`)) {
      return
    }
    const nextGroups = focusGroups.filter((_, i) => i !== idx)
    setFocusGroups(nextGroups)
    try {
      await saveConfigPatch({ focus_groups: nextGroups }, `已删除 Focus 组「${target.name}」`)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const triggerFocusAction = async (groupId: string, act: 'pause' | 'resume' | 'reset') => {
    if (act === 'reset' && !window.confirm(`确认重置 Focus 组「${groupId}」水位？这会清空待处理队列并跳过当前未读消息。`)) {
      return
    }
    try {
      await apiRequest(`/api/focus/${groupId}/${act}`, { method: 'POST' })
      await refreshStatus()
      toast(`Focus 组 ${groupId} 已执行 ${act}`, 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  return (
    <div className="flex flex-col gap-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">适配器设置</h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            {offline ? '可手填连接地址、令牌和白名单。连接测试和通讯录需联机后使用。'
              : '配置 OneBot v11 连接、群或私聊白名单，以及 Focus 会话组规则与运行水位。'}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="secondary"
            disabled={offline || !status?.onebot.enabled || !!credentialsChanged || testingOneBot}
            title={offline ? '离线时请手动填写白名单' : !status?.onebot.enabled || credentialsChanged ? '请先启用并保存 OneBot 配置' : undefined}
            onClick={testOneBotAndLoadDir}
          >
            <Wifi className="h-4 w-4" /> {testingOneBot ? '测试中...' : '测试连接并拉取通讯录'}
          </Button>
          <Button variant="primary" disabled={saving} onClick={saveAll}>
            <Save className="h-4 w-4" /> 保存配置
          </Button>
        </div>
      </div>

      {/* OneBot Connection Card */}
      <Card className="flex flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <h3 className="m-0 text-sm font-semibold">OneBot v11 连接</h3>
            <Badge tone={status?.onebot.ws_connected ? 'ok' : 'warn'}>
              {status?.onebot.ws_connected ? 'WebSocket 已连接' : '离线'}
            </Badge>
          </div>
          <Switch
            label="启用 OneBot 适配器"
            checked={onebot.enabled}
            onChange={(v) => setOneBot({ ...onebot, enabled: v })}
          />
        </div>

        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
          <Field label="HTTP API 地址">
            <Input aria-label="HTTP API 地址" value={onebot.http_url} onChange={(e) => setOneBot({ ...onebot, http_url: e.target.value })} />
          </Field>
          <Field label="WebSocket 地址">
            <Input aria-label="WebSocket 地址" value={onebot.ws_url} onChange={(e) => setOneBot({ ...onebot, ws_url: e.target.value })} />
          </Field>
          <Field label="Bot QQ（留空自动识别）">
            <Input value={onebot.bot_qq} onChange={(e) => setOneBot({ ...onebot, bot_qq: e.target.value })} />
          </Field>
          <Field label="HTTP Token" hint="同一目标保留掩码即可。更改协议、主机或端口后请重填或清空。">
            <Input
              type="password"
              aria-label="HTTP Token"
              value={onebot.http_token}
              onChange={(e) => setOneBot({ ...onebot, http_token: e.target.value })}
            />
          </Field>
          <Field label="WS Token" hint="同一目标保留掩码即可。更改协议、主机或端口后请重填或清空。">
            <Input
              type="password"
              aria-label="WS Token"
              value={onebot.ws_token}
              onChange={(e) => setOneBot({ ...onebot, ws_token: e.target.value })}
            />
          </Field>
        </div>

        {pendingTokens.map(kind => (
          <div key={kind} role="alert" className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--warn-soft)] px-3 py-2 text-xs text-[var(--warn)]">
            <span>连接目标已变更，请重新填写或清空 {kind.toUpperCase()} Token。</span>
            <Button size="sm" onClick={() => setOneBot({ ...onebot, [`${kind}_token`]: '' })}>
              清空 {kind.toUpperCase()} Token
            </Button>
          </div>
        ))}

        {/* Whitelist Controls */}
        <div className="grid grid-cols-1 gap-4 border-t border-[var(--border)] pt-4 md:grid-cols-2">
          <div className="flex flex-col gap-2">
            <Switch
              label="放行全部群聊"
              checked={onebot.allow_all_groups}
              onChange={(v) => setOneBot({ ...onebot, allow_all_groups: v })}
            />
            {!onebot.allow_all_groups && (
              <>
                <div className="flex gap-2">
                  <Input
                    value={newGroupId}
                    onChange={(e) => setNewGroupId(e.target.value)}
                    placeholder="输入群号加入白名单..."
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        addAllowGroup(newGroupId)
                        setNewGroupId('')
                      }
                    }}
                  />
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      addAllowGroup(newGroupId)
                      setNewGroupId('')
                    }}
                  >
                    添加
                  </Button>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {onebot.allow_groups.map((gid) => (
                    <Badge key={gid} tone="accent" className="pr-1">
                      <span>{resolveDisplayLabel('group', gid)}</span>
                      <button
                        type="button"
                        onClick={() => setOneBot({ ...onebot, allow_groups: onebot.allow_groups.filter((x) => x !== gid) })}
                        className="ml-1 rounded-full p-0.5 hover:bg-black/15 cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </Badge>
                  ))}
                  {onebot.allow_groups.length === 0 && <span className="text-xs text-[var(--muted)]">暂无群白名单</span>}
                </div>
              </>
            )}
          </div>

          <div className="flex flex-col gap-2">
            <Switch
              label="放行全部私聊"
              checked={onebot.allow_all_users}
              onChange={(v) => setOneBot({ ...onebot, allow_all_users: v })}
            />
            {!onebot.allow_all_users && (
              <>
                <div className="flex gap-2">
                  <Input
                    value={newUserId}
                    onChange={(e) => setNewUserId(e.target.value)}
                    placeholder="输入 QQ 号加入私聊白名单..."
                    onKeyDown={(e) => {
                      if (e.key === 'Enter') {
                        addAllowUser(newUserId)
                        setNewUserId('')
                      }
                    }}
                  />
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      addAllowUser(newUserId)
                      setNewUserId('')
                    }}
                  >
                    添加
                  </Button>
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {onebot.allow_users.map((uid) => (
                    <Badge key={uid} tone="ok" className="pr-1">
                      <span>{resolveDisplayLabel('private', uid)}</span>
                      <button
                        type="button"
                        onClick={() => setOneBot({ ...onebot, allow_users: onebot.allow_users.filter((x) => x !== uid) })}
                        className="ml-1 rounded-full p-0.5 hover:bg-black/15 cursor-pointer"
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </Badge>
                  ))}
                  {onebot.allow_users.length === 0 && <span className="text-xs text-[var(--muted)]">暂无私聊白名单</span>}
                </div>
              </>
            )}
          </div>
        </div>

        {/* Global Sender Blacklist */}
        <div className="flex flex-col gap-2 border-t border-[var(--border)] pt-4">
          <Field
            label="全局屏蔽发言人 QQ 黑名单（群聊与私聊消息均直接丢弃）"
            hint="对齐原版适配器 ban_user_id：该列表内的 QQ 号在任何群聊或私聊发送的消息、戳一戳与表情回应均会在入站入口直接忽略，不入库、不进上下文。"
          >
            <div className="flex gap-2">
              <Input
                value={newBanUserId}
                onChange={(e) => setNewBanUserId(e.target.value)}
                placeholder="输入要全局屏蔽的 QQ 号（如群内其他机器人）..."
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    addBanUser(newBanUserId)
                    setNewBanUserId('')
                  }
                }}
              />
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  addBanUser(newBanUserId)
                  setNewBanUserId('')
                }}
              >
                拉黑
              </Button>
            </div>
          </Field>
          <div className="flex flex-wrap gap-1.5">
            {(onebot.ban_user_ids || []).map((uid) => (
              <Badge key={uid} tone="danger" className="pr-1">
                <span>{uid}</span>
                <button
                  type="button"
                  onClick={() =>
                    setOneBot({
                      ...onebot,
                      ban_user_ids: (onebot.ban_user_ids || []).filter((x) => x !== uid),
                    })
                  }
                  className="ml-1 rounded-full p-0.5 hover:bg-black/15 cursor-pointer"
                >
                  <X className="h-3 w-3" />
                </button>
              </Badge>
            ))}
            {(onebot.ban_user_ids || []).length === 0 && (
              <span className="text-xs text-[var(--muted)]">暂无全局屏蔽 QQ 号</span>
            )}
          </div>
        </div>

        {/* Pulled OneBot Directory Chips */}
        {directory && (
          <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
            <div className="font-semibold text-[var(--text)]">
              OneBot 群列表（{directory.groups.length}）— 点击一键加入白名单：
            </div>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {directory.groups.map((g) => (
                <button
                  key={g.group_id}
                  type="button"
                  onClick={() => {
                    addAllowGroup(g.group_id)
                    toast(`已加入群「${g.group_name}」到白名单（记得点击保存）`, 'info')
                  }}
                  className="rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-1 hover:border-[var(--accent)] cursor-pointer"
                >
                  + {g.group_name} ({g.group_id})
                </button>
              ))}
            </div>
            <div className="mt-3 font-semibold text-[var(--text)]">
              OneBot 好友列表（{directory.friends.length}）— 点击一键加入白名单：
            </div>
            <div className="mt-1.5 flex flex-wrap gap-1.5">
              {directory.friends.slice(0, 50).map((f) => (
                <button
                  key={f.user_id}
                  type="button"
                  onClick={() => {
                    addAllowUser(f.user_id)
                    toast(`已加入好友「${f.nickname}」到白名单（记得点击保存）`, 'info')
                  }}
                  className="rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-1 hover:border-[var(--accent)] cursor-pointer"
                >
                  + {f.nickname} ({f.user_id})
                </button>
              ))}
            </div>
          </div>
        )}
      </Card>

      {/* Focus Groups Visual Manager */}
      <div className="flex items-center justify-between">
        <div>
          <h3 className="m-0 text-base font-semibold">Focus 会话组（可视化规则与运行状态）</h3>
          <p className="mt-0.5 text-xs text-[var(--muted)]">
            每个 MCP 授权绑定一个 Focus 会话组，独立隔离事件队列、防抖状态与已处理水位。
          </p>
        </div>
        <Button size="sm" variant="primary" onClick={openAddFocusGroup}>
          <Plus className="h-3.5 w-3.5" /> 新建 Focus 组
        </Button>
      </div>

      <div className="flex flex-col gap-3">
        {focusGroups.map((g, idx) => {
          const rt = offline ? undefined : status?.focus_groups.find((x) => x.group_id === g.id)
          return (
            <Card key={g.id} className="flex flex-col gap-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                  <strong className="text-sm">{g.name}</strong>
                  <span className="font-mono text-xs text-[var(--muted)]">({g.id})</span>
                  <Badge tone={!g.enabled || !rt ? 'default' : rt.paused ? 'warn' : 'ok'}>
                    {!g.enabled ? '已停用' : !rt ? '已配置 · 未运行' : rt.paused ? '已暂停派发' : '运行中'}
                  </Badge>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {rt && (
                    <>
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => triggerFocusAction(g.id, rt.paused ? 'resume' : 'pause')}
                      >
                        {rt.paused ? <Play className="h-3.5 w-3.5" /> : <Pause className="h-3.5 w-3.5" />}
                        {rt.paused ? '恢复派发' : '暂停派发'}
                      </Button>
                      <Button size="sm" variant="secondary" onClick={() => triggerFocusAction(g.id, 'reset')}>
                        <RotateCcw className="h-3.5 w-3.5" /> 重置水位
                      </Button>
                    </>
                  )}
                  <Button size="sm" variant="secondary" onClick={() => openEditFocusGroup(g, idx)}>
                    <Edit3 className="h-3.5 w-3.5" /> 编辑规则
                  </Button>
                  {focusGroups.length > 1 && (
                    <Button size="sm" variant="danger" onClick={() => deleteFocusGroup(idx)}>
                      <Trash2 className="h-3.5 w-3.5" />
                    </Button>
                  )}
                </div>
              </div>

              {/* Target Rules Chips */}
              <div className="flex flex-wrap items-center gap-1.5 text-xs">
                <span className="text-[var(--muted)]">纳管范围：</span>
                {g.targets.map((rule, rIdx) => (
                  <Badge key={`${rule.chat_type}:${rule.item_id}:${rIdx}`} tone="accent">
                    {resolveDisplayLabel(rule.chat_type, rule.item_id)}
                  </Badge>
                ))}
                {g.targets.length === 0 && <span className="text-[var(--muted)]">未配置任何目标规则</span>}
              </div>

              {rt && (
                <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
                  <div className="mb-2 flex flex-wrap gap-4 text-[var(--muted)]">
                    <span>在途等待者: {rt.active_waiters}</span>
                    <span>就绪队列: {rt.ready_count}</span>
                    <span>防抖中: {rt.debouncing_count}</span>
                    <span title={fmtTime(rt.last_agent_poll_at)}>最近拉取: {fmtShortTime(rt.last_agent_poll_at)}</span>
                  </div>
                  {rt.sessions.length > 0 ? (
                    <table className="w-full border-collapse text-left">
                      <thead>
                        <tr className="border-b border-[var(--border)] text-[var(--muted)]">
                          <th className="py-1.5 pr-3">聊天名称</th>
                          <th className="py-1.5 pr-3">已处理 / 最新水位</th>
                          <th className="py-1.5 pr-3">防抖状态</th>
                          <th className="py-1.5 text-right">操作</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border)]">
                        {rt.sessions.map((s) => (
                          <tr key={s.session_id}>
                            <td className="py-1.5 pr-3 font-medium text-[var(--text)]">{s.display_name}</td>
                            <td className="py-1.5 pr-3 font-mono">
                              {s.considered_seq} / {s.latest_seq}
                            </td>
                            <td className="py-1.5 pr-3 text-[var(--muted)]">
                              待合批 {s.pending_count}（{s.last_debounce_reason || '-'}）
                            </td>
                            <td className="py-1.5 text-right">
                              <Button
                                size="sm"
                                variant="ghost"
                                onClick={() => navigate(`/monitor?chat=${encodeURIComponent(s.session_id)}`)}
                              >
                                <Activity className="h-3 w-3" /> 监控
                              </Button>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  ) : (
                    <div className="text-[var(--muted)]">尚无活跃会话事件</div>
                  )}
                </div>
              )}
            </Card>
          )
        })}
      </div>

      {/* Modal: Visual Focus Group Editor */}
      <Modal
        open={fgModalOpen}
        onClose={() => setFgModalOpen(false)}
        title={editingFgIdx !== null ? `编辑 Focus 组 · ${fgForm.name}` : '新建 Focus 会话组'}
        subtitle="通过勾选真实会话或添加通配规则定义该 Focus 组负责的消息范围"
        maxWidth="max-w-2xl"
        footer={
          <>
            <Button variant="secondary" onClick={() => setFgModalOpen(false)}>
              取消
            </Button>
            <Button variant="primary" onClick={saveFocusGroupForm}>
              保存 Focus 组
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="组 ID（用于 MCP 授权绑定）">
              <Input
                value={fgForm.id}
                disabled={editingFgIdx !== null}
                onChange={(e) => setFgForm((prev) => ({ ...prev, id: e.target.value }))}
              />
            </Field>
            <Field label="显示名称">
              <Input
                value={fgForm.name}
                onChange={(e) => setFgForm((prev) => ({ ...prev, name: e.target.value }))}
                placeholder="如 默认会话组 / 核心私聊组"
              />
            </Field>
          </div>

          <Switch
            label="启用该 Focus 组"
            checked={fgForm.enabled}
            onChange={(v) => setFgForm((prev) => ({ ...prev, enabled: v }))}
          />

          <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
            <div className="mb-2 text-xs font-semibold text-[var(--text-secondary)]">已选规则</div>
            <div className="flex flex-wrap gap-1.5">
              {fgForm.targets.map((rule, rIdx) => (
                <Badge key={`${rule.chat_type}:${rule.item_id}:${rIdx}`} tone="accent" className="pr-1">
                  <span>{resolveDisplayLabel(rule.chat_type, rule.item_id)}</span>
                  <button
                    type="button"
                    onClick={() =>
                      setFgForm((prev) => ({ ...prev, targets: prev.targets.filter((_, i) => i !== rIdx) }))
                    }
                    className="ml-1 rounded-full p-0.5 hover:bg-black/15 cursor-pointer"
                  >
                    <X className="h-3 w-3" />
                  </button>
                </Badge>
              ))}
              {fgForm.targets.length === 0 && <span className="text-xs text-[var(--muted)]">请从下方添加规则</span>}
            </div>

            <div className="mt-3 flex flex-wrap items-end gap-2 border-t border-[var(--border)] pt-3">
              <div className="w-28">
                <Field label="类型">
                  <Select value={ruleType} onChange={(e) => setRuleType(e.target.value as 'group' | 'private')}>
                    <option value="group">群聊</option>
                    <option value="private">私聊</option>
                  </Select>
                </Field>
              </div>
              <div className="flex-1">
                <Field label="目标 ID（* 表示全部）">
                  <Input value={ruleItemId} onChange={(e) => setRuleItemId(e.target.value)} placeholder="* 或群号/QQ号" />
                </Field>
              </div>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => addRuleToForm({ platform: 'qq', chat_type: ruleType, item_id: ruleItemId.trim() || '*' })}
              >
                <Plus className="h-3.5 w-3.5" /> 添加规则
              </Button>
            </div>

            {!offline && sessions.length > 0 && (
              <div className="mt-3 border-t border-[var(--border)] pt-3">
                <div className="mb-1.5 flex items-center justify-between text-xs text-[var(--muted)]">
                  <span>从已知聊天流快速添加：</span>
                  <button
                    type="button"
                    onClick={() =>
                      apiRequest<{ sessions: SessionSummary[] }>('/api/sessions').then((r) => setSessions(r.sessions || []))
                    }
                    className="inline-flex items-center gap-1 hover:text-[var(--accent)] cursor-pointer"
                  >
                    <RefreshCw className="h-3 w-3" /> 刷新
                  </button>
                </div>
                <div className="flex max-h-32 flex-wrap gap-1.5 overflow-y-auto">
                  {sessions.map((s) => (
                    <button
                      key={s.session_id}
                      type="button"
                      onClick={() => addRuleToForm({ platform: s.platform, chat_type: s.chat_type, item_id: s.target_id })}
                      className="rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-1 text-xs hover:border-[var(--accent)] cursor-pointer"
                    >
                      + {s.display_name}
                    </button>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>
      </Modal>
      <StickySaveBar
        dirty={isDirty}
        saving={saving}
        onSave={saveAll}
        onReset={() => {
          if (config) {
            setOneBot(structuredClone(config.onebot))
            setFocusGroups(structuredClone(config.focus_groups))
            toast('已放弃适配器与 Focus 组的未保存更改', 'info')
          }
        }}
        label="适配器或 Focus 组配置有未保存修改"
        saveLabel="保存配置 (Ctrl+S)"
      />
    </div>
  )
}
