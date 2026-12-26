import { useCallback, useEffect, useRef, useState } from 'react'
import { Download, FileUp, Package, Plus, Trash2, Upload } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card, Field, FolderTabs, Input, Select, Textarea } from '@/components/ui/Primitives'
import type { SessionSummary } from '@/types/api'

type SubTab = 'facts' | 'paste' | 'bundles'

interface BundleItem {
  installation_id: string
  package_id?: string
  package_name?: string
  package_version?: string
  content_level?: string
  scope_type?: string
  status?: string
  installed_at?: number
}

export function MemoryImportExportTab({
  sessions,
  onMutated,
}: {
  sessions: SessionSummary[]
  onMutated: () => void
}) {
  const { toast } = useApp()
  const [subTab, setSubTab] = useState<SubTab>('facts')

  // 1A: Structured fact form
  const [scopeType, setScopeType] = useState('person')
  const [scopeId, setScopeId] = useState('')
  const [factKey, setFactKey] = useState('')
  const [valueText, setValueText] = useState('')
  const [stability, setStability] = useState('stable')
  const [savingFact, setSavingFact] = useState(false)

  // 1B: Quick note / summary form
  const [noteKind, setNoteKind] = useState<'note' | 'summary' | 'person_fact'>('note')
  const [noteSessionId, setNoteSessionId] = useState('')
  const [notePersonId, setNotePersonId] = useState('')
  const [noteNickname, setNoteNickname] = useState('')
  const [noteText, setNoteText] = useState('')
  const [savingNote, setSavingNote] = useState(false)

  // 2: Long text / document import
  const textFileRef = useRef<HTMLInputElement | null>(null)
  const [pasteMode, setPasteMode] = useState<'direct' | 'queue'>('direct')
  const [pasteSessionId, setPasteSessionId] = useState('')
  const [pasteSourceName, setPasteSourceName] = useState('manual_doc')
  const [pasteChunkSize, setPasteChunkSize] = useState(1600)
  const [pasteText, setPasteText] = useState('')
  const [submittingPaste, setSubmittingPaste] = useState(false)

  // 3: .amembundle export & import
  const bundleFileRef = useRef<HTMLInputElement | null>(null)
  const [bundles, setBundles] = useState<BundleItem[]>([])
  const [exportName, setExportName] = useState('Silica 记忆导出')
  const [exportLevel, setExportLevel] = useState<'knowledge' | 'full'>('knowledge')
  const [exporting, setExporting] = useState(false)
  const [lastExportedFile, setLastExportedFile] = useState('')
  const [importScope, setImportScope] = useState<'global' | 'chat'>('global')
  const [importChatId, setImportChatId] = useState('')
  const [importMode, setImportMode] = useState<'merge' | 'restore'>('merge')
  const [stagedFile, setStagedFile] = useState('')
  const [bundleInspect, setBundleInspect] = useState<Record<string, unknown> | null>(null)
  const [importingBundle, setImportingBundle] = useState(false)

  const loadBundles = useCallback(async () => {
    try {
      const res = await apiRequest<{ success: boolean; items?: BundleItem[] }>('/api/memory/bundles')
      setBundles(res.items || [])
    } catch {
      // Kernel might be disabled
    }
  }, [])

  useEffect(() => {
    if (subTab === 'bundles') {
      loadBundles()
    }
  }, [subTab, loadBundles])

  const handleCreateFact = async () => {
    if (!scopeId.trim() || !factKey.trim() || !valueText.trim()) {
      return toast('请完整填写作用域 ID、事实键名和事实内容', 'error')
    }
    setSavingFact(true)
    try {
      await apiRequest('/api/memory/facts', {
        method: 'POST',
        body: JSON.stringify({
          scope_type: scopeType,
          scope_id: scopeId.trim(),
          fact_key: factKey.trim(),
          value_text: valueText.trim(),
          stability,
        }),
      })
      toast('结构化事实已写入 A_Memorix 账本', 'ok')
      setFactKey('')
      setValueText('')
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingFact(false)
    }
  }

  const handleSaveNote = async () => {
    if (!noteText.trim()) return toast('请输入要写入的记忆文本', 'error')
    if (noteKind === 'person_fact' && !notePersonId.trim()) return toast('人物事实需填写 person_id（如 qq:12345）', 'error')
    setSavingNote(true)
    try {
      await apiRequest('/api/memory/ingest', {
        method: 'POST',
        body: JSON.stringify({
          kind: noteKind,
          mode: 'direct',
          text: noteText.trim(),
          session_id: noteSessionId,
          person_id: notePersonId.trim(),
          nickname: noteNickname.trim(),
        }),
      })
      toast('记忆已写入并建立索引', 'ok')
      setNoteText('')
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingNote(false)
    }
  }

  const handleTextFilePick = async (file: File | null) => {
    if (!file) return
    try {
      const content = await file.text()
      setPasteText(content)
      setPasteSourceName(file.name.replace(/\.[^.]+$/, ''))
    } catch (err) {
      toast(`读取文本文件失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    }
  }

  const handleSubmitPaste = async () => {
    if (!pasteText.trim()) return toast('请先粘贴或选择文本内容', 'error')
    setSubmittingPaste(true)
    try {
      const res = await apiRequest<{
        ok: boolean
        total_chunks?: number
        ingested_chunks?: number
        enqueued_tasks?: number
      }>('/api/memory/ingest', {
        method: 'POST',
        body: JSON.stringify({
          kind: 'document',
          mode: pasteMode,
          text: pasteText.trim(),
          session_id: pasteSessionId,
          source_name: pasteSourceName.trim() || 'paste_import',
          chunk_size: pasteChunkSize,
        }),
      })
      if (pasteMode === 'queue') {
        toast(`已切分并提交 ${res.enqueued_tasks ?? res.total_chunks ?? 0} 个 memory_extract 任务到 Antigravity 后台队列`, 'ok')
      } else {
        toast(`已直接切分并向量入库 ${res.ingested_chunks ?? 0} / ${res.total_chunks ?? 0} 段记忆`, 'ok')
      }
      setPasteText('')
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSubmittingPaste(false)
    }
  }

  const handleExportBundle = async () => {
    setExporting(true)
    try {
      const res = await apiRequest<{ success?: boolean; file_name?: string; error?: string }>(
        '/api/memory/bundles/export',
        {
          method: 'POST',
          body: JSON.stringify({
            name: exportName.trim() || 'Silica 记忆导出',
            content_level: exportLevel,
            selector: { type: 'all' },
          }),
        }
      )
      if (res.file_name) {
        setLastExportedFile(res.file_name)
        toast(`记忆包导出完成：${res.file_name}`, 'ok')
      } else {
        toast(res.error || '记忆包导出完成（可能当前库为空）', 'info')
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setExporting(false)
    }
  }

  const handleBundleFileSelect = async (file: File | null) => {
    if (!file) return
    setImportingBundle(true)
    try {
      const buffer = await file.arrayBuffer()
      let binary = ''
      const bytes = new Uint8Array(buffer)
      for (let i = 0; i < bytes.length; i++) {
        binary += String.fromCharCode(bytes[i])
      }
      const b64 = btoa(binary)
      const res = await apiRequest<Record<string, unknown>>('/api/memory/bundles/import', {
        method: 'POST',
        body: JSON.stringify({
          file_name: file.name,
          data_base64: b64,
          inspect_only: true,
        }),
      })
      setStagedFile(String(res.staged_file_name || ''))
      setBundleInspect(res)
      toast('记忆包校验通过，请确认后点击「确认导入」', 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
      setBundleInspect(null)
      setStagedFile('')
    } finally {
      setImportingBundle(false)
    }
  }

  const handleConfirmImportBundle = async () => {
    if (!stagedFile) return
    setImportingBundle(true)
    try {
      await apiRequest('/api/memory/bundles/import', {
        method: 'POST',
        body: JSON.stringify({
          staged_file_name: stagedFile,
          inspect_only: false,
          scope_type: importScope,
          chat_id: importScope === 'chat' ? importChatId : '',
          mode: importMode,
        }),
      })
      toast('记忆包导入完成', 'ok')
      setStagedFile('')
      setBundleInspect(null)
      await loadBundles()
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setImportingBundle(false)
    }
  }

  const handleUninstallBundle = async (installationId: string) => {
    if (!window.confirm(`确认卸载记忆包安装记录 ${installationId}？`)) return
    try {
      await apiRequest(`/api/memory/bundles/${encodeURIComponent(installationId)}`, { method: 'DELETE' })
      toast('记忆包已卸载', 'ok')
      await loadBundles()
      onMutated()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <FolderTabs
        active={subTab}
        onChange={setSubTab}
        tabs={[
          { id: 'facts', label: '新增事实 / 笔记' },
          { id: 'paste', label: '长文本 / 文档导入' },
          { id: 'bundles', label: '记忆包 (.amembundle)' },
        ]}
      />

      {subTab === 'facts' && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <Card className="flex flex-col gap-3.5">
            <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
              新增结构化事实 (fact_claims)
            </h3>
            <div className="grid grid-cols-2 gap-3">
              <Field label="作用域类型">
                <Select value={scopeType} onChange={(e) => setScopeType(e.target.value)}>
                  <option value="person">人物 (person)</option>
                  <option value="chat">聊天流 (chat)</option>
                  <option value="global">全局 (global)</option>
                </Select>
              </Field>
              <Field label="稳定性">
                <Select value={stability} onChange={(e) => setStability(e.target.value)}>
                  <option value="stable">稳定事实 (stable)</option>
                  <option value="temporary">临时状态 (temporary)</option>
                </Select>
              </Field>
            </div>
            <Field label="作用域 ID（如 qq:10001 或 qq:group:20001）">
              <Input
                value={scopeId}
                onChange={(e) => setScopeId(e.target.value)}
                placeholder="qq:10001"
              />
            </Field>
            <Field label="事实键名 (fact_key)">
              <Input
                value={factKey}
                onChange={(e) => setFactKey(e.target.value)}
                placeholder="例如：偏好题材 / 职业 / 称呼习惯"
              />
            </Field>
            <Field label="事实内容 (value_text)">
              <Textarea
                rows={3}
                value={valueText}
                onChange={(e) => setValueText(e.target.value)}
                placeholder="客观简洁地描述这条事实..."
              />
            </Field>
            <div className="flex justify-end">
              <Button variant="primary" disabled={savingFact} onClick={handleCreateFact}>
                <Plus className="h-4 w-4" /> {savingFact ? '写入中...' : '写入事实账本'}
              </Button>
            </div>
          </Card>

          <Card className="flex flex-col gap-3.5">
            <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
              快速写入记忆段落 / 聊天摘要
            </h3>
            <div className="grid grid-cols-2 gap-3">
              <Field label="记忆类型">
                <Select
                  value={noteKind}
                  onChange={(e) => setNoteKind(e.target.value as 'note' | 'summary' | 'person_fact')}
                >
                  <option value="note">普通记忆笔记</option>
                  <option value="summary">聊天摘要</option>
                  <option value="person_fact">人物事实（同步写入本地人物表）</option>
                </Select>
              </Field>
              <Field label="归属聊天流">
                <Select value={noteSessionId} onChange={(e) => setNoteSessionId(e.target.value)}>
                  <option value="">全局（不限定会话）</option>
                  {sessions.map((s) => (
                    <option key={s.session_id} value={s.session_id}>
                      {s.display_name}
                    </option>
                  ))}
                </Select>
              </Field>
            </div>
            {noteKind === 'person_fact' && (
              <div className="grid grid-cols-2 gap-3">
                <Field label="人物 ID">
                  <Input
                    value={notePersonId}
                    onChange={(e) => setNotePersonId(e.target.value)}
                    placeholder="qq:10001"
                  />
                </Field>
                <Field label="昵称（可选）">
                  <Input
                    value={noteNickname}
                    onChange={(e) => setNoteNickname(e.target.value)}
                    placeholder="例如 小林"
                  />
                </Field>
              </div>
            )}
            <Field label="记忆正文">
              <Textarea
                rows={4}
                value={noteText}
                onChange={(e) => setNoteText(e.target.value)}
                placeholder="输入要存入长期记忆的客观事实或聊天事件摘要..."
              />
            </Field>
            <div className="flex justify-end">
              <Button variant="primary" disabled={savingNote} onClick={handleSaveNote}>
                <Plus className="h-4 w-4" /> {savingNote ? '入库中...' : '直接向量入库'}
              </Button>
            </div>
          </Card>
        </div>
      )}

      {subTab === 'paste' && (
        <Card className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
            <div>
              <h3 className="m-0 text-sm font-semibold">长文本 / 文档批量导入</h3>
              <p className="mt-0.5 mb-0 text-xs text-[var(--muted)]">
                支持直接按段落切分并向量入库（仅用 Embedding API），或投递到 Antigravity 后台队列做语义精炼抽取。
              </p>
            </div>
            <input
              ref={textFileRef}
              type="file"
              accept=".txt,.md,.json,.log"
              className="hidden"
              onChange={(e) => handleTextFilePick(e.target.files?.[0] || null)}
            />
            <Button size="sm" variant="secondary" onClick={() => textFileRef.current?.click()}>
              <FileUp className="h-3.5 w-3.5" /> 读取本地文本文件
            </Button>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <Field label="入库方式">
              <Select value={pasteMode} onChange={(e) => setPasteMode(e.target.value as 'direct' | 'queue')}>
                <option value="direct">直接切分向量入库（无需 Chat LLM）</option>
                <option value="queue">提交到 Antigravity 后台队列精炼</option>
              </Select>
            </Field>
            <Field label="归属聊天流">
              <Select value={pasteSessionId} onChange={(e) => setPasteSessionId(e.target.value)}>
                <option value="">全局知识库</option>
                {sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.display_name}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="来源标识 (source_name)">
              <Input value={pasteSourceName} onChange={(e) => setPasteSourceName(e.target.value)} />
            </Field>
            <Field label="每段目标字符数">
              <Input
                type="number"
                min={300}
                max={6000}
                value={pasteChunkSize}
                onChange={(e) => setPasteChunkSize(Math.max(300, Number(e.target.value) || 1600))}
              />
            </Field>
          </div>

          <Field label={`导入文本内容（当前 ${pasteText.length} 字）`}>
            <Textarea
              rows={9}
              value={pasteText}
              onChange={(e) => setPasteText(e.target.value)}
              placeholder="粘贴聊天记录、设定文档、群规或资料长文本..."
            />
          </Field>

          <div className="flex justify-end">
            <Button variant="primary" disabled={submittingPaste || !pasteText.trim()} onClick={handleSubmitPaste}>
              <Upload className="h-4 w-4" />{' '}
              {submittingPaste
                ? '处理中...'
                : pasteMode === 'queue'
                  ? '投递到 Antigravity 队列'
                  : '切分并立即入库'}
            </Button>
          </div>
        </Card>
      )}

      {subTab === 'bundles' && (
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {/* Export */}
            <Card className="flex flex-col gap-3.5">
              <div className="flex items-center gap-2 border-b border-[var(--border)] pb-2">
                <Package className="h-4 w-4 text-[var(--accent)]" />
                <h3 className="m-0 text-sm font-semibold">导出记忆包 (.amembundle)</h3>
              </div>
              <Field label="记忆包名称">
                <Input value={exportName} onChange={(e) => setExportName(e.target.value)} />
              </Field>
              <Field label="导出级别">
                <Select
                  value={exportLevel}
                  onChange={(e) => setExportLevel(e.target.value as 'knowledge' | 'full')}
                >
                  <option value="knowledge">knowledge（可移植知识包，适合跨实例分享合并）</option>
                  <option value="full">full（完整状态快照，含段落/实体/关系/情景/事实）</option>
                </Select>
              </Field>
              <div className="flex flex-wrap items-center justify-between gap-2">
                <Button variant="primary" disabled={exporting} onClick={handleExportBundle}>
                  <Download className="h-4 w-4" /> {exporting ? '打包中...' : '生成记忆包'}
                </Button>
                {lastExportedFile && (
                  <a
                    href={`/api/memory/bundles/download/${encodeURIComponent(lastExportedFile)}`}
                    className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--accent)] px-3 py-1.5 text-xs font-medium text-[var(--accent)] no-underline hover:bg-[var(--accent-soft)]"
                  >
                    <Download className="h-3.5 w-3.5" /> 下载 {lastExportedFile}
                  </a>
                )}
              </div>
            </Card>

            {/* Import */}
            <Card className="flex flex-col gap-3.5">
              <div className="flex items-center gap-2 border-b border-[var(--border)] pb-2">
                <Upload className="h-4 w-4 text-[var(--accent)]" />
                <h3 className="m-0 text-sm font-semibold">导入记忆包 (.amembundle)</h3>
              </div>
              <div className="grid grid-cols-2 gap-3">
                <Field label="安装范围">
                  <Select
                    value={importScope}
                    onChange={(e) => setImportScope(e.target.value as 'global' | 'chat')}
                  >
                    <option value="global">全局可见 (global)</option>
                    <option value="chat">限定单个聊天流 (chat)</option>
                  </Select>
                </Field>
                <Field label="导入模式">
                  <Select value={importMode} onChange={(e) => setImportMode(e.target.value as 'merge' | 'restore')}>
                    <option value="merge">merge（合并导入）</option>
                    <option value="restore">restore（仅 full 完整包恢复）</option>
                  </Select>
                </Field>
              </div>
              {importScope === 'chat' && (
                <Field label="目标聊天流">
                  <Select value={importChatId} onChange={(e) => setImportChatId(e.target.value)}>
                    <option value="">请选择聊天流...</option>
                    {sessions.map((s) => (
                      <option key={s.session_id} value={s.session_id}>
                        {s.display_name}
                      </option>
                    ))}
                  </Select>
                </Field>
              )}
              <input
                ref={bundleFileRef}
                type="file"
                accept=".amembundle"
                className="hidden"
                onChange={(e) => handleBundleFileSelect(e.target.files?.[0] || null)}
              />
              <div className="flex flex-wrap items-center gap-2">
                <Button variant="secondary" disabled={importingBundle} onClick={() => bundleFileRef.current?.click()}>
                  <FileUp className="h-4 w-4" /> {importingBundle ? '校验中...' : '选择 .amembundle 并校验'}
                </Button>
                {stagedFile && (
                  <Button variant="primary" disabled={importingBundle} onClick={handleConfirmImportBundle}>
                    确认导入 ({stagedFile})
                  </Button>
                )}
              </div>
              {bundleInspect && (
                <pre className="m-0 max-h-36 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 font-mono text-[11px] text-[var(--muted)]">
                  {JSON.stringify(bundleInspect, null, 2)}
                </pre>
              )}
            </Card>
          </div>

          {/* Installed Bundles */}
          <Card className="flex flex-col gap-3">
            <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
              已安装记忆包（{bundles.length}）
            </h3>
            {bundles.length === 0 ? (
              <div className="py-6 text-center text-xs text-[var(--muted)]">暂无已安装的记忆包记录</div>
            ) : (
              <div className="flex flex-col gap-2">
                {bundles.map((b) => (
                  <div
                    key={b.installation_id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
                  >
                    <div className="min-w-0">
                      <div className="flex items-center gap-2 font-medium">
                        <span>{b.package_name || b.package_id || b.installation_id}</span>
                        {b.package_version && <Badge tone="default">v{b.package_version}</Badge>}
                        {b.content_level && <Badge tone="accent">{b.content_level}</Badge>}
                        {b.status && <Badge tone="ok">{b.status}</Badge>}
                      </div>
                      <div className="mt-0.5 text-[11px] text-[var(--muted)]">
                        安装时间：{fmtTime(b.installed_at)} · 范围：{b.scope_type || 'global'}
                      </div>
                    </div>
                    <Button size="sm" variant="ghost" onClick={() => handleUninstallBundle(b.installation_id)}>
                      <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                    </Button>
                  </div>
                ))}
              </div>
            )}
          </Card>
        </div>
      )}
    </div>
  )
}
