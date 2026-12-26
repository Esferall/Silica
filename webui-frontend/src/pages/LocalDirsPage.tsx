import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  AlertTriangle,
  ArrowUp,
  CheckCircle2,
  Folder,
  FolderLock,
  FolderOpen,
  FolderPlus,
  HardDrive,
  Lock,
  PencilLine,
  Plus,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Trash2,
  UserCheck,
  X,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, formatSessionLabel } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Field,
  Input,
  Modal,
  Select,
  StatusLight,
  StickySaveBar,
  Switch,
} from '@/components/ui/Primitives'
import type { LocalDirRule, LocalDirsConfig, SessionSummary } from '@/types/api'

interface LocalDirStatusItem extends LocalDirRule {
  exists: boolean
  is_dir: boolean
  error: string
}

interface LocalDirsStatusResponse {
  ok: boolean
  enabled: boolean
  active: boolean
  allow_sessions: string[]
  enabled_dir_count: number
  writable_dir_count: number
  total_dir_count: number
  directories: LocalDirStatusItem[]
}

interface ValidateDirResponse {
  ok: boolean
  normalized_path: string
  exists: boolean
  is_dir: boolean
  suggested_name: string
  error: string
}

interface BrowseDirEntry {
  name: string
  path: string
  selectable: boolean
  blocked_reason: string
}

interface BrowseDirResponse {
  ok: boolean
  current_path: string
  parent_path: string
  current_selectable: boolean
  current_blocked_reason: string
  entries: BrowseDirEntry[]
}

const DEFAULT_LOCAL_DIRS: LocalDirsConfig = {
  enabled: false,
  allow_sessions: [],
  directories: [],
  max_list_entries: 100,
  max_search_results: 50,
  max_write_mib: 2.0,
}

function cloneLocalDirs(cfg?: LocalDirsConfig | null): LocalDirsConfig {
  const src = cfg || DEFAULT_LOCAL_DIRS
  return {
    enabled: Boolean(src.enabled),
    allow_sessions: [...(src.allow_sessions || [])],
    directories: (src.directories || []).map((d) => ({
      id: d.id || '',
      name: d.name || '',
      path: d.path || '',
      enabled: d.enabled !== false,
      writable: Boolean(d.writable),
      note: d.note || '',
    })),
    max_list_entries: Number(src.max_list_entries ?? 100),
    max_search_results: Number(src.max_search_results ?? 50),
    max_write_mib: Number(src.max_write_mib ?? 2.0),
  }
}

function normalizePathKey(p: string): string {
  return p.trim().replace(/[\\/]+/g, '\\').replace(/\\$/, '').toLowerCase()
}

export function LocalDirsPage() {
  const { config, saveConfigPatch, toast } = useApp()

  const serverDraft = useMemo(
    () => cloneLocalDirs(config?.files?.local_dirs),
    [config?.files?.local_dirs],
  )
  const [draft, setDraft] = useState<LocalDirsConfig>(serverDraft)
  const [saving, setSaving] = useState(false)
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [liveStatus, setLiveStatus] = useState<LocalDirsStatusResponse | null>(null)
  const [loadingStatus, setLoadingStatus] = useState(false)

  // Session picker state
  const [selectedPrivateSid, setSelectedPrivateSid] = useState('')
  const [manualQq, setManualQq] = useState('')

  // Add directory form state
  const [newPath, setNewPath] = useState('')
  const [newName, setNewName] = useState('')
  const [newNote, setNewNote] = useState('')
  const [newWritable, setNewWritable] = useState(false)
  const [validating, setValidating] = useState(false)
  const [validationResult, setValidationResult] = useState<ValidateDirResponse | null>(null)

  // Host folder browser modal state
  const [browseOpen, setBrowseOpen] = useState(false)
  const [browseLoading, setBrowseLoading] = useState(false)
  const [browseError, setBrowseError] = useState('')
  const [browseData, setBrowseData] = useState<BrowseDirResponse | null>(null)

  const dirty = useMemo(
    () => JSON.stringify(draft) !== JSON.stringify(serverDraft),
    [draft, serverDraft],
  )

  useEffect(() => {
    setDraft(serverDraft)
  }, [serverDraft])

  const loadStatus = useCallback(async () => {
    setLoadingStatus(true)
    try {
      const res = await apiRequest<LocalDirsStatusResponse>('/api/modules/local-dirs/status')
      setLiveStatus(res)
    } catch (err) {
      toast(`加载目录状态失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setLoadingStatus(false)
    }
  }, [toast])

  useEffect(() => {
    void loadStatus()
  }, [loadStatus])

  useEffect(() => {
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [])

  const privateSessions = useMemo(
    () =>
      sessions.filter(
        (s) =>
          s.chat_type === 'private' &&
          !s.session_id.startsWith('internal:') &&
          !s.session_id.startsWith('webui:'),
      ),
    [sessions],
  )

  const availablePrivateSessions = useMemo(
    () => privateSessions.filter((s) => !draft.allow_sessions.includes(s.session_id)),
    [privateSessions, draft.allow_sessions],
  )

  const resolvePrivateChatName = useCallback(
    (sid: string) => {
      const found = sessions.find((s) => s.session_id === sid)
      if (found) return formatSessionLabel(found, sessions)
      const parts = sid.split(':')
      if (parts.length === 3 && parts[1] === 'private') {
        return `私聊 ${parts[2]}`
      }
      return sid
    },
    [sessions],
  )

  const statusByPath = useMemo(() => {
    const map = new Map<string, LocalDirStatusItem>()
    for (const item of liveStatus?.directories || []) {
      map.set(normalizePathKey(item.path), item)
    }
    return map
  }, [liveStatus])

  const handleSave = useCallback(async () => {
    if (saving || !dirty) return
    setSaving(true)
    try {
      await saveConfigPatch({
        files: {
          local_dirs: draft,
        },
      })
      toast('本机目录白名单已保存（内置桥接器将自动同步权限）', 'ok')
      await loadStatus()
    } catch (err) {
      toast(`保存失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setSaving(false)
    }
  }, [saving, dirty, saveConfigPatch, draft, toast, loadStatus])

  // Ctrl+S shortcut
  useEffect(() => {
    const onKeyDown = (ev: KeyboardEvent) => {
      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === 's') {
        if (dirty) {
          ev.preventDefault()
          void handleSave()
        }
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [dirty, handleSave])

  // Unsaved navigation guard
  useEffect(() => {
    if (!dirty) return
    const onBeforeUnload = (ev: BeforeUnloadEvent) => {
      ev.preventDefault()
      ev.returnValue = ''
    }
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => window.removeEventListener('beforeunload', onBeforeUnload)
  }, [dirty])

  const addSelectedSession = () => {
    const sid = selectedPrivateSid.trim()
    if (!sid) return
    if (draft.allow_sessions.includes(sid)) return
    setDraft((prev) => ({
      ...prev,
      allow_sessions: [...prev.allow_sessions, sid],
    }))
    setSelectedPrivateSid('')
  }

  const addManualSession = () => {
    const raw = manualQq.trim()
    if (!raw) return
    let sid = raw
    if (/^\d+$/.test(raw)) {
      sid = `qq:private:${raw}`
    } else if (!/^[^:*]+:private:[^:*]+$/.test(raw)) {
      toast('仅支持纯 QQ 号或精确私聊标识（如 qq:private:123456），禁止群聊或通配符', 'error')
      return
    }
    if (draft.allow_sessions.includes(sid)) {
      toast('该私聊会话已在授权列表中', 'info')
      return
    }
    setDraft((prev) => ({
      ...prev,
      allow_sessions: [...prev.allow_sessions, sid],
    }))
    setManualQq('')
  }

  const removeAllowedSession = (sid: string) => {
    setDraft((prev) => ({
      ...prev,
      allow_sessions: prev.allow_sessions.filter((item) => item !== sid),
    }))
  }

  const validateCandidatePath = async (rawPath: string): Promise<ValidateDirResponse | null> => {
    const trimmed = rawPath.trim()
    if (!trimmed) {
      setValidationResult(null)
      return null
    }
    setValidating(true)
    try {
      const res = await apiRequest<ValidateDirResponse>('/api/modules/local-dirs/validate', {
        method: 'POST',
        body: JSON.stringify({ path: trimmed }),
      })
      setValidationResult(res)
      if (res.ok && !newName.trim() && res.suggested_name) {
        setNewName(res.suggested_name)
      }
      return res
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setValidationResult({
        ok: false,
        normalized_path: trimmed,
        exists: false,
        is_dir: false,
        suggested_name: '',
        error: msg,
      })
      return null
    } finally {
      setValidating(false)
    }
  }

  const handleAddDirectory = async () => {
    const res = await validateCandidatePath(newPath)
    if (!res || !res.ok) {
      toast(res?.error || '请填写有效的本机绝对目录路径', 'error')
      return
    }
    const normKey = normalizePathKey(res.normalized_path)
    if (draft.directories.some((d) => normalizePathKey(d.path) === normKey)) {
      toast('该目录已在白名单列表中', 'error')
      return
    }
    const nextRule: LocalDirRule = {
      id: '',
      name: newName.trim() || res.suggested_name || res.normalized_path,
      path: res.normalized_path,
      enabled: true,
      writable: newWritable,
      note: newNote.trim(),
    }
    setDraft((prev) => ({
      ...prev,
      directories: [...prev.directories, nextRule],
    }))
    setNewPath('')
    setNewName('')
    setNewNote('')
    setNewWritable(false)
    setValidationResult(null)
  }

  const updateDirField = <K extends keyof LocalDirRule>(index: number, key: K, value: LocalDirRule[K]) => {
    setDraft((prev) => ({
      ...prev,
      directories: prev.directories.map((item, i) => (i === index ? { ...item, [key]: value } : item)),
    }))
  }

  const removeDir = (index: number) => {
    setDraft((prev) => ({
      ...prev,
      directories: prev.directories.filter((_, i) => i !== index),
    }))
  }

  const loadBrowsePath = useCallback(async (targetPath: string) => {
    setBrowseLoading(true)
    setBrowseError('')
    try {
      const qs = targetPath ? `?path=${encodeURIComponent(targetPath)}` : ''
      const res = await apiRequest<BrowseDirResponse>(`/api/modules/local-dirs/browse${qs}`)
      setBrowseData(res)
    } catch (err) {
      setBrowseError(err instanceof Error ? err.message : String(err))
    } finally {
      setBrowseLoading(false)
    }
  }, [])

  const openBrowser = () => {
    setBrowseOpen(true)
    void loadBrowsePath(newPath.trim() || '')
  }

  const pickBrowsedPath = (pickedPath: string, suggestedName?: string) => {
    setNewPath(pickedPath)
    if (!newName.trim() && suggestedName) {
      setNewName(suggestedName)
    }
    setBrowseOpen(false)
    void validateCandidatePath(pickedPath)
  }

  const enabledDirs = draft.directories.filter((d) => d.enabled).length
  const writableDirs = draft.directories.filter((d) => d.enabled && d.writable).length

  return (
    <div className="mx-auto flex w-full max-w-5xl flex-col gap-5 pb-10">
      {/* Page Header */}
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div className="min-w-0">
          <div className="flex items-center gap-2.5">
            <FolderLock className="h-5 w-5 text-[var(--accent)]" />
            <h1 className="m-0 text-xl font-semibold text-[var(--text)]">本机目录白名单</h1>
            <Badge tone={draft.enabled && enabledDirs > 0 && draft.allow_sessions.length > 0 ? 'ok' : 'default'}>
              {draft.enabled && enabledDirs > 0 && draft.allow_sessions.length > 0 ? '已生效' : '未激活'}
            </Badge>
            {writableDirs > 0 && (
              <Badge tone="warn">含 {writableDirs} 个可写目录</Badge>
            )}
          </div>
          <p className="mt-1 text-xs text-[var(--muted)]">
            向指定的私聊会话开放本机白名单目录的浏览、检索与读取权限；默认只读，可按目录单独放开写入。群聊硬隔离不可授权。
          </p>
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" variant="secondary" disabled={loadingStatus} onClick={() => void loadStatus()}>
            <RefreshCw className={`h-3.5 w-3.5 ${loadingStatus ? 'animate-spin' : ''}`} /> 刷新状态
          </Button>
        </div>
      </div>

      {/* Master Switch & Summary */}
      <Card>
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="min-w-0 flex-1">
            <Switch
              checked={draft.enabled}
              onChange={(next) => setDraft((prev) => ({ ...prev, enabled: next }))}
              label="启用本机目录白名单访问"
              description="关闭后立即撤回所有 MCP 本地目录工具与 agy 附加读目录权限（不删除已配置的目录清单）。"
            />
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--muted)]">
            <Badge tone="accent">已授权私聊：{draft.allow_sessions.length}</Badge>
            <Badge tone="default">启用目录：{enabledDirs} / {draft.directories.length}</Badge>
          </div>
        </div>
      </Card>

      {/* Card 1: Authorized Private Sessions */}
      <Card>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <UserCheck className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="m-0 text-sm font-semibold text-[var(--text)]">授权私聊会话</h2>
            <Badge tone="ok">仅限私聊</Badge>
          </div>
          <span className="text-xs text-[var(--muted)]">
            群聊会话永久禁止访问本机文件，避免群内提示词注入越权
          </span>
        </div>

        {/* Active session pills */}
        <div className="mb-4 flex flex-wrap gap-2">
          {draft.allow_sessions.length === 0 ? (
            <div className="w-full rounded-lg border border-dashed border-[var(--border)] bg-[var(--surface-alt)]/40 px-3 py-3 text-xs text-[var(--muted)]">
              尚未绑定任何私聊会话。请从下方选择已有的私聊对话或直接输入 QQ 号添加。
            </div>
          ) : (
            draft.allow_sessions.map((sid) => (
              <div
                key={sid}
                className="inline-flex items-center gap-2 rounded-lg border border-[var(--accent)]/35 bg-[var(--accent-soft)]/50 px-3 py-1.5 text-xs text-[var(--text)]"
              >
                <StatusLight state="ok" />
                <span className="font-medium">{resolvePrivateChatName(sid)}</span>
                <button
                  type="button"
                  title="移除授权"
                  onClick={() => removeAllowedSession(sid)}
                  className="rounded p-0.5 text-[var(--muted)] hover:bg-[var(--danger-soft)] hover:text-[var(--danger)] cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
            ))
          )}
        </div>

        {/* Add private session controls */}
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="从已有私聊会话选择">
            <div className="flex gap-2">
              <Select
                value={selectedPrivateSid}
                onChange={(e) => setSelectedPrivateSid(e.target.value)}
              >
                <option value="">
                  {availablePrivateSessions.length > 0 ? '选择一个私聊会话...' : '暂无可添加的已记录私聊'}
                </option>
                {availablePrivateSessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {formatSessionLabel(s, sessions)}
                  </option>
                ))}
              </Select>
              <Button
                size="sm"
                variant="secondary"
                disabled={!selectedPrivateSid}
                onClick={addSelectedSession}
              >
                <Plus className="h-3.5 w-3.5" /> 添加
              </Button>
            </div>
          </Field>

          <Field label="或按 QQ 号手动添加" hint="自动转为私聊会话">
            <div className="flex gap-2">
              <Input
                value={manualQq}
                onChange={(e) => setManualQq(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault()
                    addManualSession()
                  }
                }}
                placeholder="例如：10001"
              />
              <Button
                size="sm"
                variant="secondary"
                disabled={!manualQq.trim()}
                onClick={addManualSession}
              >
                <Plus className="h-3.5 w-3.5" /> 绑定
              </Button>
            </div>
          </Field>
        </div>
      </Card>

      {/* Card 2: Whitelisted Directories */}
      <Card>
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <FolderOpen className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="m-0 text-sm font-semibold text-[var(--text)]">白名单目录清单</h2>
          </div>
          <span className="text-xs text-[var(--muted)]">
            同步放行至 MCP 工具与 agy 多模态 read_file（图片/音频/PDF 可直接查看）
          </span>
        </div>

        {/* Add new directory form */}
        <div className="mb-4 rounded-xl border border-[var(--border)] bg-[var(--surface-alt)]/45 p-3.5">
          <div className="grid grid-cols-1 gap-3 md:grid-cols-12">
            <div className="md:col-span-6">
              <Field label="本机目录绝对路径">
                <div className="flex gap-2">
                  <Input
                    value={newPath}
                    onChange={(e) => {
                      setNewPath(e.target.value)
                      setValidationResult(null)
                    }}
                    placeholder="输入允许访问的本机目录完整路径"
                  />
                  <Button size="sm" variant="secondary" onClick={openBrowser} className="shrink-0">
                    <HardDrive className="h-3.5 w-3.5" /> 浏览
                  </Button>
                </div>
              </Field>
            </div>
            <div className="md:col-span-3">
              <Field label="目录别名（可选）" hint="给 AI 识别">
                <Input
                  value={newName}
                  onChange={(e) => setNewName(e.target.value)}
                  placeholder="默认取文件夹名"
                />
              </Field>
            </div>
            <div className="md:col-span-3">
              <Field label="用途备注（可选）">
                <Input
                  value={newNote}
                  onChange={(e) => setNewNote(e.target.value)}
                  placeholder="例如：画图输出/笔记"
                />
              </Field>
            </div>
          </div>

          <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-wrap items-center gap-3">
              <Switch
                checked={newWritable}
                onChange={setNewWritable}
                label="允许写入"
                description="默认只读；仅对需要 AI 写文件的目录开启"
              />
              {validationResult && (
                <div
                  className={`flex items-center gap-1.5 text-xs ${
                    validationResult.ok ? 'text-[var(--ok)]' : 'text-[var(--danger)]'
                  }`}
                >
                  {validationResult.ok ? (
                    <>
                      <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />
                      <span>路径校验通过</span>
                    </>
                  ) : (
                    <>
                      <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                      <span>{validationResult.error}</span>
                    </>
                  )}
                </div>
              )}
            </div>
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                variant="secondary"
                disabled={!newPath.trim() || validating}
                onClick={() => void validateCandidatePath(newPath)}
              >
                校验路径
              </Button>
              <Button
                size="sm"
                variant="primary"
                disabled={!newPath.trim() || validating}
                onClick={() => void handleAddDirectory()}
              >
                <FolderPlus className="h-3.5 w-3.5" /> 添加到白名单
              </Button>
            </div>
          </div>
        </div>

        {/* Existing directory list */}
        {draft.directories.length === 0 ? (
          <div className="rounded-lg border border-dashed border-[var(--border)] px-4 py-8 text-center text-xs text-[var(--muted)]">
            当前白名单为空。添加本机目录并保存后，已授权的私聊会话即可访问这些目录。
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            {draft.directories.map((dir, idx) => {
              const live = statusByPath.get(normalizePathKey(dir.path))
              const missingOnDisk = live ? !live.is_dir : false
              return (
                <div
                  key={`${dir.path}-${idx}`}
                  className={`rounded-xl border p-3.5 transition ${
                    dir.enabled
                      ? 'border-[var(--border)] bg-[var(--bg)]'
                      : 'border-[var(--border)]/60 bg-[var(--surface-alt)]/35 opacity-75'
                  }`}
                >
                  <div className="flex flex-wrap items-start justify-between gap-3">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <StatusLight
                          state={
                            !dir.enabled
                              ? 'off'
                              : missingOnDisk
                                ? 'danger'
                                : dir.writable
                                  ? 'warn'
                                  : 'ok'
                          }
                        />
                        <span className="text-sm font-semibold text-[var(--text)]">
                          {dir.name || dir.path}
                        </span>
                        {dir.id && <Badge tone="default">{dir.id}</Badge>}
                        <Badge tone={dir.writable ? 'warn' : 'ok'}>
                          {dir.writable ? (
                            <>
                              <PencilLine className="h-3 w-3" /> 可读写
                            </>
                          ) : (
                            <>
                              <Lock className="h-3 w-3" /> 仅只读
                            </>
                          )}
                        </Badge>
                        {missingOnDisk && (
                          <Badge tone="danger">{live?.error || '目录不存在'}</Badge>
                        )}
                      </div>
                      <div className="mt-1 break-all font-mono text-xs text-[var(--muted)]">
                        {dir.path}
                      </div>
                    </div>

                    <div className="flex flex-wrap items-center gap-3">
                      <Switch
                        checked={dir.enabled}
                        onChange={(next) => updateDirField(idx, 'enabled', next)}
                        label="启用"
                      />
                      <Switch
                        checked={dir.writable}
                        onChange={(next) => updateDirField(idx, 'writable', next)}
                        label="允许写入"
                      />
                      <Button
                        size="sm"
                        variant="danger"
                        title="移除此目录"
                        onClick={() => removeDir(idx)}
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </Button>
                    </div>
                  </div>

                  <div className="mt-3 grid grid-cols-1 gap-2.5 border-t border-[var(--border)]/60 pt-3 sm:grid-cols-2">
                    <Field label="目录别名">
                      <Input
                        value={dir.name}
                        onChange={(e) => updateDirField(idx, 'name', e.target.value)}
                        placeholder="文件夹别名"
                      />
                    </Field>
                    <Field label="用途备注（给 AI 参考）">
                      <Input
                        value={dir.note}
                        onChange={(e) => updateDirField(idx, 'note', e.target.value)}
                        placeholder="说明目录内放什么文件"
                      />
                    </Field>
                  </div>
                </div>
              )
            })}
          </div>
        )}
      </Card>

      {/* Card 3: Quotas & Built-in Hard Security Boundaries */}
      <div className="grid grid-cols-1 gap-5 lg:grid-cols-2">
        <Card>
          <div className="mb-3 flex items-center gap-2">
            <ShieldCheck className="h-4 w-4 text-[var(--accent)]" />
            <h2 className="m-0 text-sm font-semibold text-[var(--text)]">访问上限</h2>
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <Field label="单次列目录上限" hint="10–500">
              <Input
                type="number"
                min={10}
                max={500}
                value={draft.max_list_entries}
                onChange={(e) =>
                  setDraft((prev) => ({
                    ...prev,
                    max_list_entries: Math.max(10, Math.min(500, Number(e.target.value) || 100)),
                  }))
                }
              />
            </Field>
            <Field label="单次搜索上限" hint="5–200">
              <Input
                type="number"
                min={5}
                max={200}
                value={draft.max_search_results}
                onChange={(e) =>
                  setDraft((prev) => ({
                    ...prev,
                    max_search_results: Math.max(5, Math.min(200, Number(e.target.value) || 50)),
                  }))
                }
              />
            </Field>
            <Field label="单文件写入上限 (MiB)" hint="0.1–20">
              <Input
                type="number"
                step="0.5"
                min={0.1}
                max={20}
                value={draft.max_write_mib}
                onChange={(e) =>
                  setDraft((prev) => ({
                    ...prev,
                    max_write_mib: Math.max(0.1, Math.min(20, Number(e.target.value) || 2.0)),
                  }))
                }
              />
            </Field>
          </div>
        </Card>

        <Card>
          <div className="mb-3 flex items-center gap-2">
            <ShieldAlert className="h-4 w-4 text-[var(--warn)]" />
            <h2 className="m-0 text-sm font-semibold text-[var(--text)]">内置硬性安全边界</h2>
          </div>
          <ul className="m-0 list-disc space-y-1.5 pl-4 text-xs leading-relaxed text-[var(--text-secondary)]">
            <li>拒绝磁盘根目录、系统目录（Windows / Program Files）、AppData、用户主目录根路径及 Silica 自身配置/数据目录。</li>
            <li>自动拦截符号链接（symlink）、Windows 目录联接（junction）与 <code className="rounded bg-[var(--surface-alt)] px-1">..</code> 路径穿越。</li>
            <li>自动隐藏并禁止读取 <code className="rounded bg-[var(--surface-alt)] px-1">.env</code>、<code className="rounded bg-[var(--surface-alt)] px-1">*.key / *.pem</code>、<code className="rounded bg-[var(--surface-alt)] px-1">webui_auth.json</code>、<code className="rounded bg-[var(--surface-alt)] px-1">app.sqlite3</code> 等敏感文件；文本内容触发密钥 DLP 自动硬拦截。</li>
            <li>agy 内置 <code className="rounded bg-[var(--surface-alt)] px-1">write_file(*)</code> 保持禁用，所有写入仅通过服务端受控 <code className="rounded bg-[var(--surface-alt)] px-1">write_local_file</code> 执行并记入审计轨迹。</li>
          </ul>
        </Card>
      </div>

      {/* Host Directory Browser Modal */}
      <Modal
        open={browseOpen}
        onClose={() => setBrowseOpen(false)}
        title="浏览本机目录"
        subtitle="点击文件夹进入下一级，选择需要加入白名单的具体目录"
        maxWidth="max-w-2xl"
        footer={
          <>
            <Button size="sm" variant="secondary" onClick={() => setBrowseOpen(false)}>
              取消
            </Button>
            <Button
              size="sm"
              variant="primary"
              disabled={!browseData?.current_path || !browseData?.current_selectable}
              onClick={() => {
                if (browseData?.current_path) {
                  const segs = browseData.current_path.replace(/[\\/]+$/, '').split(/[\\/]/)
                  pickBrowsedPath(browseData.current_path, segs[segs.length - 1] || '')
                }
              }}
            >
              选用当前目录
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2">
            <Button
              size="sm"
              variant="secondary"
              disabled={browseLoading || !browseData?.current_path}
              onClick={() => void loadBrowsePath(browseData?.parent_path || '')}
            >
              <ArrowUp className="h-3.5 w-3.5" /> 上一级
            </Button>
            <div className="min-w-0 flex-1 truncate rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-1.5 font-mono text-xs text-[var(--text)]">
              {browseData?.current_path || '本机磁盘列表'}
            </div>
            <Button
              size="sm"
              variant="secondary"
              disabled={browseLoading}
              onClick={() => void loadBrowsePath(browseData?.current_path || '')}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${browseLoading ? 'animate-spin' : ''}`} />
            </Button>
          </div>

          {browseData?.current_path && !browseData.current_selectable && browseData.current_blocked_reason && (
            <div className="flex items-center gap-2 rounded-lg border border-[var(--warn)]/35 bg-[var(--warn-soft)]/50 px-3 py-2 text-xs text-[var(--warn)]">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span>当前目录不可直接选用：{browseData.current_blocked_reason}</span>
            </div>
          )}

          {browseError && (
            <div className="rounded-lg border border-[var(--danger)]/35 bg-[var(--danger-soft)]/50 px-3 py-2 text-xs text-[var(--danger)]">
              {browseError}
            </div>
          )}

          <div className="max-h-80 overflow-y-auto rounded-xl border border-[var(--border)] bg-[var(--bg)] divide-y divide-[var(--border)]/60">
            {browseLoading ? (
              <div className="px-4 py-8 text-center text-xs text-[var(--muted)]">正在读取目录列表...</div>
            ) : !browseData || browseData.entries.length === 0 ? (
              <div className="px-4 py-8 text-center text-xs text-[var(--muted)]">该目录下没有子文件夹</div>
            ) : (
              browseData.entries.map((entry) => (
                <div
                  key={entry.path}
                  className="flex items-center justify-between gap-3 px-3 py-2 hover:bg-[var(--surface-alt)]/60"
                >
                  <button
                    type="button"
                    onClick={() => void loadBrowsePath(entry.path)}
                    className="flex min-w-0 flex-1 items-center gap-2.5 text-left cursor-pointer"
                  >
                    {browseData.current_path ? (
                      <Folder
                        className={`h-4 w-4 shrink-0 ${
                          entry.selectable ? 'text-[var(--accent)]' : 'text-[var(--muted)]'
                        }`}
                      />
                    ) : (
                      <HardDrive className="h-4 w-4 shrink-0 text-[var(--accent)]" />
                    )}
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm text-[var(--text)]">{entry.name}</div>
                      {!entry.selectable && entry.blocked_reason && (
                        <div className="truncate text-[11px] text-[var(--muted)]">{entry.blocked_reason}</div>
                      )}
                    </div>
                  </button>

                  {entry.selectable ? (
                    <Button
                      size="sm"
                      variant="secondary"
                      onClick={() => pickBrowsedPath(entry.path, entry.name)}
                    >
                      选用
                    </Button>
                  ) : (
                    <Badge tone="default">仅可进入</Badge>
                  )}
                </div>
              ))
            )}
          </div>
        </div>
      </Modal>

      <StickySaveBar
        dirty={dirty}
        saving={saving}
        onSave={() => void handleSave()}
        onReset={() => setDraft(serverDraft)}
        label="本机目录白名单配置已修改，尚未保存"
      />
    </div>
  )
}
