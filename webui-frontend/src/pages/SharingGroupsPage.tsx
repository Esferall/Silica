import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { Activity, Edit3, Network, Plus, Settings, Trash2, Users, X } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtShortTime, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Drawer,
  Field,
  FolderTabs,
  Input,
  Modal,
  SearchInput,
  Switch,
  Textarea,
  TriStateControl,
} from '@/components/ui/Primitives'
import type { ChatOverrideConfig, FocusTargetRule, SessionSummary, SharingGroupConfig } from '@/types/api'

const GROUP_COLORS = ['#3b71f6', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6', '#06b6d4']

export function SharingGroupsPage() {
  const { config, saveConfigPatch, toast } = useApp()
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const rawTab = searchParams.get('tab')
  const activeTab: 'groups' | 'streams' = rawTab === 'streams' ? 'streams' : 'groups'
  const openSidParam = searchParams.get('open') || ''
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [streamSearch, setStreamSearch] = useState('')

  const setActiveTab = (next: 'groups' | 'streams') => {
    const nextParams = new URLSearchParams(searchParams)
    nextParams.set('tab', next)
    if (next !== 'streams') nextParams.delete('open')
    setSearchParams(nextParams, { replace: true })
  }

  // Layer filters (matching MaiBot 相通 layer checkboxes)
  const [layerExpr, setLayerExpr] = useState(true)
  const [layerJargon, setLayerJargon] = useState(true)
  const [layerMemory, setLayerMemory] = useState(true)

  // Sharing group editor modal
  const [groupModalOpen, setGroupModalOpen] = useState(false)
  const [editingIdx, setEditingIdx] = useState<number | null>(null)
  const [groupForm, setGroupForm] = useState<SharingGroupConfig>({
    id: '',
    name: '',
    enabled: true,
    color: GROUP_COLORS[0],
    notes: '',
    targets: [],
    share_expression: true,
    share_jargon: true,
    share_memory: true,
  })
  const [memberFilter, setMemberFilter] = useState('')

  // Per-chat settings drawer
  const [activeSession, setActiveSession] = useState<SessionSummary | null>(null)
  const [overrideDraft, setOverrideDraft] = useState<ChatOverrideConfig>({
    paused: 'inherit',
    learn_expression: 'inherit',
    use_expression: 'inherit',
    learn_jargon: 'inherit',
    use_jargon: 'inherit',
    custom_prompt: '',
  })
  const [savingChat, setSavingChat] = useState(false)

  const loadSessions = useCallback(async () => {
    try {
      const res = await apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      setSessions(res.sessions || [])
    } catch {
      // ignore
    }
  }, [])

  useEffect(() => {
    loadSessions()
  }, [loadSessions, config])

  useEffect(() => {
    if (!openSidParam || sessions.length === 0) return
    const target = sessions.find((s) => s.session_id === openSidParam)
    if (target) {
      setActiveSession(target)
      setOverrideDraft({ ...target.override })
      const nextParams = new URLSearchParams(searchParams)
      nextParams.delete('open')
      setSearchParams(nextParams, { replace: true })
    }
  }, [openSidParam, sessions, searchParams, setSearchParams])

  const sharingGroups = config?.sharing_groups || []

  const filteredSessions = useMemo(() => {
    const kw = streamSearch.trim().toLowerCase()
    if (!kw) return sessions
    return sessions.filter((s) => `${s.display_name} ${s.target_id} ${s.session_id}`.toLowerCase().includes(kw))
  }, [sessions, streamSearch])

  const isGroupHighlighted = (g: SharingGroupConfig) => {
    if (!layerExpr && !layerJargon && !layerMemory) return true
    return (layerExpr && g.share_expression) || (layerJargon && g.share_jargon) || (layerMemory && g.share_memory)
  }

  const resolveRuleLabel = (r: FocusTargetRule) => {
    if (r.item_id === '*') return r.chat_type === 'group' ? '动态：全部群聊' : '动态：全部私聊'
    const found = sessions.find((s) => s.chat_type === r.chat_type && s.target_id === r.item_id)
    return found ? found.display_name : `${r.chat_type === 'group' ? '群' : '私聊'} ${r.item_id}`
  }

  const openCreateGroup = () => {
    setEditingIdx(null)
    setGroupForm({
      id: `sg_${Date.now().toString(36)}`,
      name: '',
      enabled: true,
      color: GROUP_COLORS[sharingGroups.length % GROUP_COLORS.length],
      notes: '',
      targets: [],
      share_expression: true,
      share_jargon: true,
      share_memory: true,
    })
    setMemberFilter('')
    setGroupModalOpen(true)
  }

  const openEditGroup = (g: SharingGroupConfig, idx: number) => {
    setEditingIdx(idx)
    setGroupForm(structuredClone(g))
    setMemberFilter('')
    setGroupModalOpen(true)
  }

  const toggleSessionMember = (s: SessionSummary) => {
    const exists = groupForm.targets.some((r) => r.chat_type === s.chat_type && r.item_id === s.target_id)
    if (exists) {
      setGroupForm((prev) => ({
        ...prev,
        targets: prev.targets.filter((r) => !(r.chat_type === s.chat_type && r.item_id === s.target_id)),
      }))
    } else {
      setGroupForm((prev) => ({
        ...prev,
        targets: [...prev.targets, { platform: s.platform, chat_type: s.chat_type, item_id: s.target_id }],
      }))
    }
  }

  const saveGroup = async () => {
    const name = groupForm.name.trim()
    if (!name) {
      toast('请填写相通组名称', 'error')
      return
    }
    const next = [...sharingGroups]
    const clean: SharingGroupConfig = { ...groupForm, name }
    if (editingIdx !== null) {
      next[editingIdx] = clean
    } else {
      next.push(clean)
    }
    try {
      await saveConfigPatch({ sharing_groups: next }, `相通组「${name}」已保存`)
      setGroupModalOpen(false)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const deleteGroup = async (idx: number) => {
    const target = sharingGroups[idx]
    if (!target) return
    if (!window.confirm(`确认删除相通组「${target.name}」？删除后组内聊天流将不再共享表达、黑话与长期记忆。`)) {
      return
    }
    const next = sharingGroups.filter((_, i) => i !== idx)
    try {
      await saveConfigPatch({ sharing_groups: next }, `已删除相通组「${target.name}」`)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const openSessionDrawer = (s: SessionSummary) => {
    setActiveSession(s)
    setOverrideDraft({ ...s.override })
  }

  const saveSessionSettings = async () => {
    if (!activeSession) return
    setSavingChat(true)
    try {
      await apiRequest(`/api/sessions/${encodeURIComponent(activeSession.session_id)}/settings`, {
        method: 'PUT',
        body: JSON.stringify(overrideDraft),
      })
      toast(`已保存「${activeSession.display_name}」的聊天设置`, 'ok')
      setActiveSession(null)
      await loadSessions()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingChat(false)
    }
  }

  const hasCustomOverride = (ov: ChatOverrideConfig) =>
    ov.paused !== 'inherit' ||
    ov.learn_expression !== 'inherit' ||
    ov.use_expression !== 'inherit' ||
    ov.learn_jargon !== 'inherit' ||
    ov.use_jargon !== 'inherit' ||
    Boolean(ov.custom_prompt.trim())

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">相通与聊天流管理</h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            对齐 MaiBot 相通组与单聊天设置：管理跨群/私聊的表达、黑话与长期记忆共享范围，以及每个聊天的独立开关。
          </p>
        </div>
        {activeTab === 'groups' && (
          <Button variant="primary" onClick={openCreateGroup}>
            <Plus className="h-4 w-4" /> 新建相通组
          </Button>
        )}
      </div>

      <FolderTabs
        active={activeTab}
        onChange={setActiveTab}
        tabs={[
          { id: 'groups', label: '相通组', subtitle: '表达 / 黑话 / 记忆共享', badge: sharingGroups.length },
          { id: 'streams', label: '聊天流设置', subtitle: '按群 / 私聊单独控制', badge: sessions.length },
        ]}
      />

      {/* TAB 1: 相通组 */}
      {activeTab === 'groups' && (
        <div className="flex flex-col gap-4">
          {/* Layer Filter Bar */}
          <div className="flex flex-wrap items-center gap-4 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-4 py-2.5 text-xs">
            <span className="font-semibold text-[var(--text-secondary)]">按共享层高亮：</span>
            <label className="flex cursor-pointer items-center gap-1.5">
              <input type="checkbox" checked={layerExpr} onChange={(e) => setLayerExpr(e.target.checked)} />
              <span>表达层</span>
            </label>
            <label className="flex cursor-pointer items-center gap-1.5">
              <input type="checkbox" checked={layerJargon} onChange={(e) => setLayerJargon(e.target.checked)} />
              <span>黑话层</span>
            </label>
            <label className="flex cursor-pointer items-center gap-1.5">
              <input type="checkbox" checked={layerMemory} onChange={(e) => setLayerMemory(e.target.checked)} />
              <span>记忆层</span>
            </label>
          </div>

          {sharingGroups.length === 0 ? (
            <Card className="flex flex-col items-center gap-3 py-10 text-center">
              <Network className="h-10 w-10 text-[var(--muted)]" />
              <div className="text-sm font-medium">尚未创建任何相通组</div>
              <p className="max-w-md text-xs text-[var(--muted)]">
                相通组可以让多个群聊或私聊互相共享已学习的表达、黑话或 A_Memorix 长期记忆，点击下方按钮即可可视化勾选成员。
              </p>
              <Button variant="primary" onClick={openCreateGroup}>
                <Plus className="h-4 w-4" /> 新建第一个相通组
              </Button>
            </Card>
          ) : (
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {sharingGroups.map((g, idx) => {
                const highlighted = isGroupHighlighted(g)
                return (
                  <Card
                    key={g.id}
                    className={`flex flex-col gap-3 transition ${highlighted ? '' : 'opacity-35'}`}
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-center gap-2.5">
                        <span
                          className="h-3.5 w-3.5 shrink-0 rounded-full"
                          style={{ backgroundColor: g.color || '#3b71f6' }}
                        />
                        <div>
                          <div className="flex items-center gap-2">
                            <strong className="text-sm">{g.name}</strong>
                            <Badge tone={g.enabled ? 'ok' : 'default'}>{g.enabled ? '已启用' : '已停用'}</Badge>
                          </div>
                          {g.notes && <div className="mt-0.5 text-xs text-[var(--muted)]">{g.notes}</div>}
                        </div>
                      </div>
                      <div className="flex items-center gap-1">
                        <Button size="sm" variant="ghost" onClick={() => openEditGroup(g, idx)}>
                          <Edit3 className="h-3.5 w-3.5" />
                        </Button>
                        <Button size="sm" variant="ghost" onClick={() => deleteGroup(idx)}>
                          <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                        </Button>
                      </div>
                    </div>

                    <div className="flex flex-wrap gap-1.5">
                      {g.share_expression && <Badge tone="accent">共享表达</Badge>}
                      {g.share_jargon && <Badge tone="accent">共享黑话</Badge>}
                      {g.share_memory && <Badge tone="ok">共享记忆</Badge>}
                      {!g.share_expression && !g.share_jargon && !g.share_memory && (
                        <Badge tone="warn">未开启任何共享层</Badge>
                      )}
                    </div>

                    <div className="rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs">
                      <div className="mb-1.5 text-[var(--muted)]">成员聊天 / 规则（{g.targets.length}）：</div>
                      <div className="flex flex-wrap gap-1.5">
                        {g.targets.map((r, rIdx) => (
                          <Badge key={`${r.chat_type}:${r.item_id}:${rIdx}`}>{resolveRuleLabel(r)}</Badge>
                        ))}
                        {g.targets.length === 0 && <span className="text-[var(--muted)]">暂无成员</span>}
                      </div>
                    </div>
                  </Card>
                )
              })}
            </div>
          )}
        </div>
      )}

      {/* TAB 2: 聊天流列表与单聊设置 */}
      {activeTab === 'streams' && (
        <Card className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="text-xs text-[var(--muted)]">
              所有已接收过消息的群聊/私聊流（优先显示真实群名称或私聊昵称），点击右侧齿轮打开独立设置抽屉。
            </div>
            <SearchInput
              className="w-full sm:w-64"
              value={streamSearch}
              onChange={setStreamSearch}
              placeholder="搜索群名、昵称或账号..."
            />
          </div>

          <div className="divide-y divide-[var(--border)]">
            {filteredSessions.map((s) => {
              const customized = hasCustomOverride(s.override)
              return (
                <div key={s.session_id} className="flex flex-wrap items-center justify-between gap-3 py-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Users className="h-4 w-4 shrink-0 text-[var(--muted)]" />
                      <strong className="text-sm">{s.display_name}</strong>
                      <Badge>{s.chat_type === 'group' ? '群聊' : '私聊'}</Badge>
                      {s.override.paused === 'on' && <Badge tone="danger">已暂停回复</Badge>}
                      {customized && <Badge tone="accent">已自定义覆盖</Badge>}
                      {s.sharing_groups.map((sg) => (
                        <Badge key={sg.id} tone="default">
                          <span
                            className="h-2 w-2 rounded-full"
                            style={{ backgroundColor: sg.color || '#3b71f6' }}
                          />
                          {sg.name}
                        </Badge>
                      ))}
                    </div>
                    <div className="mt-1 flex flex-wrap gap-3 text-xs text-[var(--muted)]">
                      <span>累计消息 {s.message_count} 条</span>
                      <span title={fmtTime(s.last_active_at)}>最近活跃 {fmtShortTime(s.last_active_at)}</span>
                      <span>
                        Focus 组: {s.focus_groups.map((f) => f.name).join(' / ') || '未匹配'}
                      </span>
                    </div>
                  </div>
                  <div className="flex items-center gap-1.5">
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => navigate(`/monitor?chat=${encodeURIComponent(s.session_id)}`)}
                    >
                      <Activity className="h-3.5 w-3.5" /> 监控
                    </Button>
                    <Button size="sm" variant="secondary" onClick={() => openSessionDrawer(s)}>
                      <Settings className="h-3.5 w-3.5" /> 聊天设置
                    </Button>
                  </div>
                </div>
              )
            })}
            {filteredSessions.length === 0 && (
              <div className="py-10 text-center text-xs text-[var(--muted)]">
                暂无已记录的聊天流。连接 OneBot 并收到第一条消息后会自动出现在此处。
              </div>
            )}
          </div>
        </Card>
      )}

      {/* Modal: Sharing Group Editor */}
      <Modal
        open={groupModalOpen}
        onClose={() => setGroupModalOpen(false)}
        title={editingIdx !== null ? `编辑相通组 · ${groupForm.name}` : '新建相通组'}
        maxWidth="max-w-2xl"
        footer={
          <>
            <Button variant="secondary" onClick={() => setGroupModalOpen(false)}>
              取消
            </Button>
            <Button variant="primary" onClick={saveGroup}>
              保存相通组
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="相通组名称">
              <Input
                value={groupForm.name}
                onChange={(e) => setGroupForm((prev) => ({ ...prev, name: e.target.value }))}
                placeholder="例如：熟人核心群"
              />
            </Field>
            <Field label="标识颜色">
              <div className="flex items-center gap-2 pt-1.5">
                {GROUP_COLORS.map((c) => (
                  <button
                    key={c}
                    type="button"
                    onClick={() => setGroupForm((prev) => ({ ...prev, color: c }))}
                    className={`h-6 w-6 rounded-full border-2 cursor-pointer ${
                      groupForm.color === c ? 'border-white ring-2 ring-[var(--accent)]' : 'border-transparent'
                    }`}
                    style={{ backgroundColor: c }}
                  />
                ))}
              </div>
            </Field>
          </div>

          <Field label="备注（可选）">
            <Input
              value={groupForm.notes}
              onChange={(e) => setGroupForm((prev) => ({ ...prev, notes: e.target.value }))}
              placeholder="记录该相通组的用途"
            />
          </Field>

          <div className="grid grid-cols-1 gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 sm:grid-cols-2">
            <Switch
              label="启用该相通组"
              checked={groupForm.enabled}
              onChange={(v) => setGroupForm((prev) => ({ ...prev, enabled: v }))}
            />
            <Switch
              label="共享表达"
              checked={groupForm.share_expression}
              onChange={(v) => setGroupForm((prev) => ({ ...prev, share_expression: v }))}
            />
            <Switch
              label="共享黑话"
              checked={groupForm.share_jargon}
              onChange={(v) => setGroupForm((prev) => ({ ...prev, share_jargon: v }))}
            />
            <Switch
              label="共享长期记忆"
              checked={groupForm.share_memory}
              onChange={(v) => setGroupForm((prev) => ({ ...prev, share_memory: v }))}
            />
          </div>

          <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
            <div className="mb-2 flex items-center justify-between gap-2">
              <span className="text-xs font-semibold text-[var(--text-secondary)]">
                勾选成员聊天（已选 {groupForm.targets.length}）
              </span>
              <Input
                value={memberFilter}
                onChange={(e) => setMemberFilter(e.target.value)}
                placeholder="筛选群名或私聊..."
                className="w-48 py-1 text-xs"
              />
            </div>

            {groupForm.targets.length > 0 && (
              <div className="mb-2 flex flex-wrap gap-1.5">
                {groupForm.targets.map((r, rIdx) => (
                  <Badge key={`${r.chat_type}:${r.item_id}:${rIdx}`} tone="accent" className="pr-1">
                    <span>{resolveRuleLabel(r)}</span>
                    <button
                      type="button"
                      onClick={() =>
                        setGroupForm((prev) => ({ ...prev, targets: prev.targets.filter((_, i) => i !== rIdx) }))
                      }
                      className="ml-1 rounded-full p-0.5 hover:bg-black/15 cursor-pointer"
                    >
                      <X className="h-3 w-3" />
                    </button>
                  </Badge>
                ))}
              </div>
            )}

            <div className="flex max-h-44 flex-col gap-1 overflow-y-auto">
              {sessions
                .filter((s) =>
                  `${s.display_name} ${s.target_id}`.toLowerCase().includes(memberFilter.trim().toLowerCase())
                )
                .map((s) => {
                  const checked = groupForm.targets.some(
                    (r) => r.chat_type === s.chat_type && r.item_id === s.target_id
                  )
                  return (
                    <label
                      key={s.session_id}
                      className="flex cursor-pointer items-center justify-between rounded-lg px-2.5 py-1.5 text-xs hover:bg-[var(--surface)]"
                    >
                      <span className="flex items-center gap-2">
                        <input type="checkbox" checked={checked} onChange={() => toggleSessionMember(s)} />
                        <span className="font-medium text-[var(--text)]">{s.display_name}</span>
                        <Badge>{s.chat_type === 'group' ? '群聊' : '私聊'}</Badge>
                      </span>
                      <span className="font-mono text-[var(--muted)]">{s.target_id}</span>
                    </label>
                  )
                })}
              {sessions.length === 0 && (
                <div className="py-3 text-center text-xs text-[var(--muted)]">
                  尚无已发现的聊天流，也可点击下方快捷添加通配规则：
                </div>
              )}
            </div>

            <div className="mt-2 flex flex-wrap gap-2 border-t border-[var(--border)] pt-2">
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  if (!groupForm.targets.some((r) => r.chat_type === 'group' && r.item_id === '*')) {
                    setGroupForm((prev) => ({
                      ...prev,
                      targets: [...prev.targets, { platform: 'qq', chat_type: 'group', item_id: '*' }],
                    }))
                  }
                }}
              >
                + 全部群聊 (*)
              </Button>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  if (!groupForm.targets.some((r) => r.chat_type === 'private' && r.item_id === '*')) {
                    setGroupForm((prev) => ({
                      ...prev,
                      targets: [...prev.targets, { platform: 'qq', chat_type: 'private', item_id: '*' }],
                    }))
                  }
                }}
              >
                + 全部私聊 (*)
              </Button>
            </div>
          </div>
        </div>
      </Modal>

      {/* Right-Side Drawer: Per-Chat Stream Settings */}
      <Drawer
        open={activeSession !== null}
        onClose={() => setActiveSession(null)}
        title={activeSession ? `聊天设置 · ${activeSession.display_name}` : ''}
        subtitle={activeSession ? `${activeSession.chat_type === 'group' ? '群聊' : '私聊'} · ${activeSession.target_id}` : ''}
        footer={
          <>
            <Button variant="secondary" onClick={() => setActiveSession(null)}>
              取消
            </Button>
            <Button variant="primary" disabled={savingChat} onClick={saveSessionSettings}>
              {savingChat ? '保存中...' : '保存聊天设置'}
            </Button>
          </>
        }
      >
        {activeSession && (
          <div className="flex flex-col gap-5">
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
              <div className="grid grid-cols-2 gap-2">
                <div>
                  <div className="text-[var(--muted)]">类型</div>
                  <div className="mt-0.5 font-medium">{activeSession.chat_type === 'group' ? '群聊' : '私聊'}</div>
                </div>
                <div>
                  <div className="text-[var(--muted)]">消息数</div>
                  <div className="mt-0.5 font-medium">{activeSession.message_count}</div>
                </div>
                <div className="col-span-2">
                  <div className="text-[var(--muted)]">所属 Focus 组</div>
                  <div className="mt-0.5 font-medium">
                    {activeSession.focus_groups.map((f) => f.name).join(' / ') || '无'}
                  </div>
                </div>
              </div>
            </div>

            <div className="flex items-center justify-between gap-2">
              <div>
                <div className="text-sm font-medium">暂停前台回复</div>
                <div className="text-xs text-[var(--muted)]">暂停后消息仍会落库，但不会派发给主脑回复</div>
              </div>
              <TriStateControl
                value={overrideDraft.paused}
                onChange={(v) => setOverrideDraft((prev) => ({ ...prev, paused: v }))}
                labels={{ inherit: '跟随全局', on: '暂停', off: '允许' }}
              />
            </div>

            <div className="flex flex-col gap-3 border-t border-[var(--border)] pt-4">
              <div className="text-xs font-semibold text-[var(--text-secondary)]">学习策略覆盖</div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm">使用表达</span>
                <TriStateControl
                  value={overrideDraft.use_expression}
                  onChange={(v) => setOverrideDraft((prev) => ({ ...prev, use_expression: v }))}
                />
              </div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm">学习表达</span>
                <TriStateControl
                  value={overrideDraft.learn_expression}
                  onChange={(v) => setOverrideDraft((prev) => ({ ...prev, learn_expression: v }))}
                />
              </div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm">使用黑话</span>
                <TriStateControl
                  value={overrideDraft.use_jargon}
                  onChange={(v) => setOverrideDraft((prev) => ({ ...prev, use_jargon: v }))}
                />
              </div>
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm">学习黑话</span>
                <TriStateControl
                  value={overrideDraft.learn_jargon}
                  onChange={(v) => setOverrideDraft((prev) => ({ ...prev, learn_jargon: v }))}
                />
              </div>
            </div>

            <div className="border-t border-[var(--border)] pt-4">
              <Field
                label="该聊天专属附加 Prompt"
                hint="保存后自动同步至人设 chat_prompts 并刷新 prompt_version"
              >
                <Textarea
                  rows={4}
                  value={overrideDraft.custom_prompt}
                  onChange={(e) => setOverrideDraft((prev) => ({ ...prev, custom_prompt: e.target.value }))}
                  placeholder="例如：在这个群里大家喜欢聊技术，可以多接技术梗，不要太正式..."
                />
              </Field>
            </div>
          </div>
        )}
      </Drawer>
    </div>
  )
}
