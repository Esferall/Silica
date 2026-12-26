import { useCallback, useEffect, useState } from 'react'
import { CheckCircle2, FileJson, Plus, RefreshCw, Sparkles, Trash2, Upload } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import {
  Badge,
  Button,
  Field,
  FolderTabs,
  Input,
  Modal,
  Select,
  Switch,
  Textarea,
} from '@/components/ui/Primitives'
import type { SessionSummary } from '@/types/api'

interface TextCandidate {
  title: string
  description: string
  evidence: string
}

interface TextLearningJob {
  job_id: string
  kind: 'expression' | 'jargon'
  mode: 'queue' | 'api'
  status: 'PENDING' | 'PROCESSING' | 'READY' | 'IMPORTED' | 'FAILED'
  chunks_total: number
  chunks_done: number
  candidates: TextCandidate[]
  error_message: string
  created_at: number
  updated_at: number
}

export function LearningImportModal({
  open,
  onClose,
  activeTab,
  sessions,
  onManualCreateExpression,
  onManualCreateJargon,
  onManualUploadEmoji,
  onImported,
}: {
  open: boolean
  onClose: () => void
  activeTab: 'expression' | 'jargon' | 'emoji'
  sessions: SessionSummary[]
  onManualCreateExpression: () => void
  onManualCreateJargon: () => void
  onManualUploadEmoji: () => void
  onImported: () => void
}) {
  const { config, toast } = useApp()
  const [modeTab, setModeTab] = useState<'manual' | 'json' | 'text'>('text')

  // JSON Import State
  const [jsonKind, setJsonKind] = useState<'expression' | 'jargon' | null>(null)
  const [jsonItems, setJsonItems] = useState<Array<Record<string, unknown>>>([])
  const [jsonFileName, setJsonFileName] = useState('')
  const [jsonGlobal, setJsonGlobal] = useState(true)
  const [jsonSessionId, setJsonSessionId] = useState('')
  const [conflictStrategy, setConflictStrategy] = useState<'skip' | 'overwrite'>('skip')

  // Text Auto Learning State (Antigravity Queue + optional API)
  const [textKind, setTextKind] = useState<'expression' | 'jargon'>(
    activeTab === 'jargon' ? 'jargon' : 'expression'
  )
  const [execMode, setExecMode] = useState<'queue' | 'api'>('queue')
  const [rawText, setRawText] = useState('')
  const [submittingText, setSubmittingText] = useState(false)
  const [jobs, setJobs] = useState<TextLearningJob[]>([])
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null)
  const [editableCandidates, setEditableCandidates] = useState<
    Array<TextCandidate & { selected: boolean }>
  >([])
  const [importGlobal, setImportGlobal] = useState(true)
  const [importSessionId, setImportSessionId] = useState('')

  useEffect(() => {
    if (open) {
      if (activeTab === 'jargon') setTextKind('jargon')
      else if (activeTab === 'expression') setTextKind('expression')
      if (!jsonSessionId && sessions[0]) setJsonSessionId(sessions[0].session_id)
      if (!importSessionId && sessions[0]) setImportSessionId(sessions[0].session_id)
    }
  }, [open, activeTab, sessions, jsonSessionId, importSessionId])

  const loadJobs = useCallback(async () => {
    try {
      const res = await apiRequest<{ jobs: TextLearningJob[] }>('/api/learning/text/jobs?limit=15')
      setJobs(res.jobs || [])
    } catch {
      // ignore
    }
  }, [])

  useEffect(() => {
    if (!open || modeTab !== 'text') return
    loadJobs()
    const timer = window.setInterval(loadJobs, 4000)
    return () => window.clearInterval(timer)
  }, [open, modeTab, loadJobs])

  const selectJobForReview = (job: TextLearningJob) => {
    setSelectedJobId(job.job_id)
    setEditableCandidates(job.candidates.map((c) => ({ ...c, selected: true })))
  }

  const handleJsonFile = async (file: File | null) => {
    if (!file) return
    try {
      const content = await file.text()
      const parsed = JSON.parse(content)
      let detected: 'expression' | 'jargon' | null = null
      let items: Array<Record<string, unknown>> = []
      if (parsed?.type === 'maibot.expression.export' || Array.isArray(parsed?.expressions)) {
        detected = 'expression'
        items = parsed.expressions || []
      } else if (parsed?.type === 'maibot.jargon.export' || Array.isArray(parsed?.jargons)) {
        detected = 'jargon'
        items = parsed.jargons || []
      } else if (Array.isArray(parsed) && parsed.length > 0) {
        if ('situation' in parsed[0] || 'style' in parsed[0]) {
          detected = 'expression'
          items = parsed
        } else if ('content' in parsed[0]) {
          detected = 'jargon'
          items = parsed
        }
      }
      if (!detected || !items.length) {
        toast('无法识别该 JSON 文件（请导入 MaiBot 导出的 expression 或 jargon JSON）', 'error')
        return
      }
      setJsonKind(detected)
      setJsonItems(items)
      setJsonFileName(file.name)
      toast(`已识别 ${items.length} 条${detected === 'expression' ? '表达' : '黑话'}`, 'ok')
    } catch (err) {
      toast(`JSON 解析失败: ${err instanceof Error ? err.message : String(err)}`, 'error')
    }
  }

  const runJsonImport = async () => {
    if (!jsonKind || !jsonItems.length) return
    try {
      if (jsonKind === 'expression') {
        const res = await apiRequest<{ imported: number; skipped: number }>('/api/learning/expressions/import', {
          method: 'POST',
          body: JSON.stringify({
            expressions: jsonItems,
            is_global: jsonGlobal,
            session_ids: jsonGlobal ? [] : [jsonSessionId],
          }),
        })
        toast(`导入完成：新增 ${res.imported} 条，跳过 ${res.skipped} 条`, 'ok')
      } else {
        const res = await apiRequest<{ imported: number; skipped: number }>('/api/learning/jargons/import', {
          method: 'POST',
          body: JSON.stringify({
            jargons: jsonItems,
            is_global: jsonGlobal,
            session_ids: jsonGlobal ? [] : [jsonSessionId],
            conflict_strategy: conflictStrategy,
          }),
        })
        toast(`导入完成：写入 ${res.imported} 条，跳过 ${res.skipped} 条`, 'ok')
      }
      setJsonItems([])
      setJsonKind(null)
      onImported()
      onClose()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const submitTextJob = async () => {
    if (!rawText.trim()) {
      toast('请先粘贴要学习的文本', 'error')
      return
    }
    setSubmittingText(true)
    try {
      const res = await apiRequest<{ job: TextLearningJob }>('/api/learning/text/submit', {
        method: 'POST',
        body: JSON.stringify({
          kind: textKind,
          text: rawText,
          mode: execMode,
        }),
      })
      setRawText('')
      await loadJobs()
      if (res.job.status === 'READY') {
        selectJobForReview(res.job)
        toast(`抽取完成，共得到 ${res.job.candidates.length} 条候选`, 'ok')
      } else {
        toast(
          `已切分 ${res.job.chunks_total} 段并投递到 Antigravity 后台学习队列，Worker 认领提交后即可在下方勾选入库`,
          'ok'
        )
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSubmittingText(false)
    }
  }

  const importSelectedCandidates = async () => {
    if (!selectedJobId) return
    const chosen = editableCandidates.filter((c) => c.selected && c.title.trim() && c.description.trim())
    if (!chosen.length) {
      toast('请至少勾选一条候选', 'error')
      return
    }
    try {
      const res = await apiRequest<{ imported: number; skipped: number }>(
        `/api/learning/text/jobs/${selectedJobId}/import`,
        {
          method: 'POST',
          body: JSON.stringify({
            candidates: chosen,
            is_global: importGlobal,
            session_ids: importGlobal ? [] : [importSessionId],
          }),
        }
      )
      toast(`候选已入库：新增 ${res.imported} 条，跳过 ${res.skipped} 条`, 'ok')
      setSelectedJobId(null)
      await loadJobs()
      onImported()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const hasLearnerApi = Boolean(config?.models.learner.provider && config?.models.learner.model)

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="添加学习内容"
      subtitle="对齐 MaiBot 学习导入入口：支持手动录入、兼容 MaiBot 格式的 JSON 导入，以及基于 Antigravity 队列的文本自动学习"
      maxWidth="max-w-3xl"
    >
      <div className="flex flex-col gap-4">
        <FolderTabs
          active={modeTab}
          onChange={setModeTab}
          tabs={[
            { id: 'text', label: '文本自动学习', subtitle: 'Antigravity 队列' },
            { id: 'json', label: '导入 JSON 文件' },
            { id: 'manual', label: '手动录入' },
          ]}
        />

        {/* Tab 1: Manual Quick Routes */}
        {modeTab === 'manual' && (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <button
              type="button"
              onClick={() => {
                onClose()
                onManualCreateExpression()
              }}
              className="flex flex-col items-start gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-4 text-left hover:border-[var(--accent)] cursor-pointer"
            >
              <Plus className="h-5 w-5 text-[var(--accent)]" />
              <strong className="text-sm">手动新建表达</strong>
              <span className="text-xs text-[var(--muted)]">直接填写语境与说话风格</span>
            </button>
            <button
              type="button"
              onClick={() => {
                onClose()
                onManualCreateJargon()
              }}
              className="flex flex-col items-start gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-4 text-left hover:border-[var(--accent)] cursor-pointer"
            >
              <Plus className="h-5 w-5 text-[var(--ok)]" />
              <strong className="text-sm">手动新建黑话</strong>
              <span className="text-xs text-[var(--muted)]">填写词条与释义（默认固定）</span>
            </button>
            <button
              type="button"
              onClick={() => {
                onClose()
                onManualUploadEmoji()
              }}
              className="flex flex-col items-start gap-1.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-4 text-left hover:border-[var(--accent)] cursor-pointer"
            >
              <Upload className="h-5 w-5 text-[var(--warn)]" />
              <strong className="text-sm">手动上传表情包</strong>
              <span className="text-xs text-[var(--muted)]">批量上传图片并标注情绪</span>
            </button>
          </div>
        )}

        {/* Tab 2: MaiBot-Compatible JSON Import */}
        {modeTab === 'json' && (
          <div className="flex flex-col gap-4">
            <label className="flex cursor-pointer flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed border-[var(--border-strong)] bg-[var(--bg)] py-6 text-xs text-[var(--muted)] hover:border-[var(--accent)]">
              <FileJson className="h-6 w-6 text-[var(--accent)]" />
              <span>
                {jsonFileName
                  ? `已加载：${jsonFileName}（${jsonItems.length} 条${jsonKind === 'expression' ? '表达' : '黑话'}）`
                  : '选择 MaiBot / Silica 导出的 .json 文件'}
              </span>
              <input
                type="file"
                accept=".json,application/json"
                className="hidden"
                onChange={(e) => handleJsonFile(e.target.files?.[0] || null)}
              />
            </label>

            {jsonKind && (
              <div className="flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-4">
                <Switch label="导入为全局生效（所有聊天）" checked={jsonGlobal} onChange={setJsonGlobal} />
                {!jsonGlobal && (
                  <Field label="目标聊天">
                    <Select value={jsonSessionId} onChange={(e) => setJsonSessionId(e.target.value)}>
                      <option value="">-- 请选择聊天流 --</option>
                      {sessions.map((s) => (
                        <option key={s.session_id} value={s.session_id}>
                          {s.display_name}
                        </option>
                      ))}
                    </Select>
                  </Field>
                )}
                {jsonKind === 'jargon' && (
                  <Field label="重复词条冲突策略">
                    <Select
                      value={conflictStrategy}
                      onChange={(e) => setConflictStrategy(e.target.value as 'skip' | 'overwrite')}
                    >
                      <option value="skip">跳过已存在词条 (skip)</option>
                      <option value="overwrite">覆盖原释义 (overwrite)</option>
                    </Select>
                  </Field>
                )}
                <div className="flex justify-end">
                  <Button variant="primary" onClick={runJsonImport}>
                    确认导入 {jsonItems.length} 条
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}

        {/* Tab 3: Text Auto Learning (Antigravity Queue + Optional API) */}
        {modeTab === 'text' && (
          <div className="flex flex-col gap-4">
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
              <Field label="抽取目标类型">
                <Select
                  value={textKind}
                  onChange={(e) => setTextKind(e.target.value as 'expression' | 'jargon')}
                >
                  <option value="expression">提取表达方式 (situation / style)</option>
                  <option value="jargon">提取黑话词条 (content / meaning)</option>
                </Select>
              </Field>
              <Field label="执行方式">
                <Select value={execMode} onChange={(e) => setExecMode(e.target.value as 'queue' | 'api')}>
                  <option value="queue">Antigravity 后台队列（推荐，不消耗额外 Chat API）</option>
                  <option value="api" disabled={!hasLearnerApi}>
                    后台 learner API 直接抽取{hasLearnerApi ? '' : '（未配置 learner 模型）'}
                  </option>
                </Select>
              </Field>
            </div>

            <Field label="原始素材文本" hint="自动按段落/句子切分为 <=4500 字块，不直接污染库，先审核再入库">
              <Textarea
                rows={5}
                value={rawText}
                onChange={(e) => setRawText(e.target.value)}
                placeholder="粘贴聊天记录摘录、群梗合集、人物台词或风格素材（最多 200,000 字）..."
              />
            </Field>

            <div className="flex items-center justify-between">
              <span className="text-xs text-[var(--muted)]">
                当前字数：{rawText.length} ·{' '}
                {execMode === 'queue'
                  ? '提交后由 Antigravity 后台 Worker 调用 claim_background_tasks 抽取'
                  : '提交后立即调用已配置的 learner 模型'}
              </span>
              <Button variant="primary" disabled={submittingText || !rawText.trim()} onClick={submitTextJob}>
                <Sparkles className="h-4 w-4" /> {submittingText ? '提交中...' : '开始文本学习'}
              </Button>
            </div>

            {/* Jobs List */}
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="text-xs font-semibold text-[var(--text-secondary)]">
                  文本学习任务与候选审核（{jobs.length}）
                </span>
                <Button size="sm" variant="ghost" onClick={loadJobs}>
                  <RefreshCw className="h-3.5 w-3.5" /> 刷新状态
                </Button>
              </div>
              <div className="flex max-h-40 flex-col gap-1.5 overflow-y-auto">
                {jobs.map((job) => (
                  <div
                    key={job.job_id}
                    className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-xs ${
                      selectedJobId === job.job_id
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)]'
                        : 'border-[var(--border)] bg-[var(--surface)]'
                    }`}
                  >
                    <div className="flex flex-wrap items-center gap-2">
                      <Badge tone={job.kind === 'expression' ? 'accent' : 'ok'}>
                        {job.kind === 'expression' ? '表达' : '黑话'}
                      </Badge>
                      <Badge
                        tone={
                          job.status === 'READY'
                            ? 'ok'
                            : job.status === 'IMPORTED'
                              ? 'default'
                              : job.status === 'FAILED'
                                ? 'danger'
                                : 'warn'
                        }
                      >
                        {job.status === 'PENDING'
                          ? '待 Antigravity 认领'
                          : job.status === 'PROCESSING'
                            ? `抽取中 ${job.chunks_done}/${job.chunks_total}`
                            : job.status === 'READY'
                              ? `候选就绪 (${job.candidates.length})`
                              : job.status === 'IMPORTED'
                                ? '已导入'
                                : '失败'}
                      </Badge>
                      <span className="text-[var(--muted)]">{fmtTime(job.updated_at)}</span>
                    </div>
                    <div className="flex items-center gap-1.5">
                      {job.candidates.length > 0 && (
                        <Button size="sm" variant="secondary" onClick={() => selectJobForReview(job)}>
                          审核候选 ({job.candidates.length})
                        </Button>
                      )}
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={async () => {
                          await apiRequest(`/api/learning/text/jobs/${job.job_id}`, { method: 'DELETE' })
                          if (selectedJobId === job.job_id) setSelectedJobId(null)
                          await loadJobs()
                        }}
                      >
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                  </div>
                ))}
                {jobs.length === 0 && (
                  <div className="py-4 text-center text-xs text-[var(--muted)]">暂无文本学习任务</div>
                )}
              </div>
            </div>

            {/* Candidate Review & Inline Edit Panel */}
            {selectedJobId && (
              <div className="flex flex-col gap-3 rounded-xl border border-[var(--accent)]/40 bg-[var(--surface)] p-3.5">
                <div className="flex items-center justify-between text-xs">
                  <strong className="text-sm">勾选并微调候选内容后导入</strong>
                  <span className="text-[var(--muted)]">
                    已选 {editableCandidates.filter((c) => c.selected).length} / {editableCandidates.length}
                  </span>
                </div>

                <div className="flex max-h-56 flex-col gap-2 overflow-y-auto">
                  {editableCandidates.map((c, idx) => (
                    <div
                      key={idx}
                      className="flex items-start gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5"
                    >
                      <input
                        type="checkbox"
                        className="mt-2"
                        checked={c.selected}
                        onChange={(e) =>
                          setEditableCandidates((prev) =>
                            prev.map((x, i) => (i === idx ? { ...x, selected: e.target.checked } : x))
                          )
                        }
                      />
                      <div className="grid flex-1 grid-cols-1 gap-2 sm:grid-cols-2">
                        <Input
                          className="py-1 text-xs"
                          value={c.title}
                          onChange={(e) =>
                            setEditableCandidates((prev) =>
                              prev.map((x, i) => (i === idx ? { ...x, title: e.target.value } : x))
                            )
                          }
                        />
                        <Input
                          className="py-1 text-xs"
                          value={c.description}
                          onChange={(e) =>
                            setEditableCandidates((prev) =>
                              prev.map((x, i) => (i === idx ? { ...x, description: e.target.value } : x))
                            )
                          }
                        />
                        {c.evidence && (
                          <div className="sm:col-span-2 text-[11px] text-[var(--muted)]">
                            依据：{c.evidence}
                          </div>
                        )}
                      </div>
                    </div>
                  ))}
                </div>

                <div className="flex flex-wrap items-center justify-between gap-3 border-t border-[var(--border)] pt-3">
                  <div className="flex flex-wrap items-center gap-3">
                    <Switch label="导入为全局" checked={importGlobal} onChange={setImportGlobal} />
                    {!importGlobal && (
                      <Select
                        className="w-48 py-1 text-xs"
                        value={importSessionId}
                        onChange={(e) => setImportSessionId(e.target.value)}
                      >
                        <option value="">-- 选择目标聊天 --</option>
                        {sessions.map((s) => (
                          <option key={s.session_id} value={s.session_id}>
                            {s.display_name}
                          </option>
                        ))}
                      </Select>
                    )}
                  </div>
                  <Button variant="primary" size="sm" onClick={importSelectedCandidates}>
                    <CheckCircle2 className="h-3.5 w-3.5" /> 导入所选 (
                    {editableCandidates.filter((c) => c.selected).length})
                  </Button>
                </div>
              </div>
            )}
          </div>
        )}
      </div>
    </Modal>
  )
}
