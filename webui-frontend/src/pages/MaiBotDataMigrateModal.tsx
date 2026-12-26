import { useState } from 'react'
import { CheckCircle2, Database, FolderSearch, HardDriveDownload, RefreshCw } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'
import { Badge, Button, Field, Input, Modal, Switch } from '@/components/ui/Primitives'

interface InspectResult {
  ok: boolean
  source_root: string
  data_dir: string
  has_a_memorix: boolean
  has_maibot_db: boolean
  has_emoji_semantic_index: boolean
  a_memorix_counts: Record<string, number>
  a_memorix_files: number
  a_memorix_size_mib: number
  emoji_files: number
  emoji_size_mib: number
  active_vector_space: {
    space_id?: string
    model_identifier?: string
    provider?: string
    dimension?: number
    dimension_request_mode?: string
    paragraph_vectors?: number
    graph_vectors?: number
  }
  maibot_db_counts: Record<string, number>
  emoji_index_counts: Record<string, number>
  session_mappings: Array<{
    old_session_id: string
    new_session_id: string
    display_name: string
    platform: string
    chat_type: string
  }>
  person_mapping_count: number
}

interface ExecuteResult {
  ok: boolean
  elapsed_seconds: number
  backup_dir: string
  sessions_migrated: number
  persons_migrated: number
  expressions_added: number
  expressions_skipped: number
  jargons_added: number
  jargons_skipped: number
  emojis_upserted: number
  emoji_files_copied: number
  emoji_vectors_indexed: number
  sharing_groups_merged: number
  a_memorix_files_copied: number
  a_memorix_bytes_copied: number
  a_memorix_remap_counts: Record<string, number>
  config_updates: Record<string, unknown>
  warnings: string[]
}

interface Props {
  open: boolean
  onClose: () => void
  onMigrated?: () => void
}

export function MaiBotDataMigrateModal({ open, onClose, onMigrated }: Props) {
  const { toast, refreshConfig, refreshStatus } = useApp()
  const [sourceRoot, setSourceRoot] = useState('')
  const [includeAMemorix, setIncludeAMemorix] = useState(true)
  const [includeLearning, setIncludeLearning] = useState(true)
  const [includeEmojis, setIncludeEmojis] = useState(true)
  const [includeSharingGroups, setIncludeSharingGroups] = useState(true)
  const [syncDimension, setSyncDimension] = useState(true)
  const [backupExisting, setBackupExisting] = useState(true)

  const [inspecting, setInspecting] = useState(false)
  const [migrating, setMigrating] = useState(false)
  const [preview, setPreview] = useState<InspectResult | null>(null)
  const [report, setReport] = useState<ExecuteResult | null>(null)

  const handleInspect = async () => {
    if (!sourceRoot.trim()) {
      toast('请填写源 MaiBot 目录路径', 'error')
      return
    }
    setInspecting(true)
    setReport(null)
    try {
      const res = await apiRequest<InspectResult>('/api/migration/maibot/inspect', {
        method: 'POST',
        body: JSON.stringify({ source_root: sourceRoot.trim() }),
      })
      setPreview(res)
      toast('只读扫描完成，未改动源目录任何文件', 'ok')
    } catch (err) {
      toast(`扫描失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setInspecting(false)
    }
  }

  const handleExecute = async () => {
    if (!sourceRoot.trim()) return
    setMigrating(true)
    try {
      const res = await apiRequest<ExecuteResult>('/api/migration/maibot/execute', {
        method: 'POST',
        body: JSON.stringify({
          source_root: sourceRoot.trim(),
          include_a_memorix: includeAMemorix,
          include_learning: includeLearning,
          include_emojis: includeEmojis,
          include_sharing_groups: includeSharingGroups,
          sync_embedding_dimension: syncDimension,
          backup_existing: backupExisting,
        }),
      })
      setReport(res)
      toast(`迁移完成（耗时 ${res.elapsed_seconds}s），长期记忆与索引已自动热重载`, 'ok')
      await Promise.all([refreshConfig(), refreshStatus()])
      onMigrated?.()
    } catch (err) {
      toast(`迁移失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setMigrating(false)
    }
  }

  return (
    <Modal open={open} onClose={migrating ? () => {} : onClose} title="从原 MaiBot 完整迁移记忆与学习数据" maxWidth="max-w-3xl">
      <div className="flex flex-col gap-4">
        <div className="rounded-xl border border-[var(--accent)]/30 bg-[var(--accent)]/8 p-3 text-xs leading-relaxed text-[var(--text)]">
          <strong>请先退出原 MaiBot。</strong>原目录只读，数据库和已提交的日志在临时副本中合并校验。
          完整拷贝 <code>A_Memorix</code>（元数据、图谱、文本/图片 FAISS 向量索引、图片资产）、表达、黑话、表情包与相通组，
          并自动在<strong>拷贝后的副本</strong>内将旧 MD5 会话/人物 ID 映射为 Silica 规范 ID（零重新向量化）。
        </div>

        <Field label="源 MaiBot 根目录路径">
          <div className="flex items-center gap-2">
            <Input
              value={sourceRoot}
              onChange={(e) => setSourceRoot(e.target.value)}
              placeholder="选择原 MaiBot 安装目录的完整路径"
            />
            <Button size="sm" variant="secondary" disabled={inspecting || migrating} onClick={handleInspect}>
              <FolderSearch className="h-3.5 w-3.5" /> {inspecting ? '扫描中...' : '只读扫描预览'}
            </Button>
          </div>
        </Field>

        {/* Options */}
        <div className="grid grid-cols-1 gap-2.5 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 sm:grid-cols-2">
          <Switch
            label="完整拷贝 A_Memorix 长期记忆"
            description="含段落/实体/关系/情景/画像/图片记忆与全部 FAISS 向量空间"
            checked={includeAMemorix}
            onChange={setIncludeAMemorix}
          />
          <Switch
            label="迁移表达方式与黑话"
            description="自动重映射会话归属并按内容去重"
            checked={includeLearning}
            onChange={setIncludeLearning}
          />
          <Switch
            label="迁移表情包与语义向量索引"
            description="拷贝原图、标签并复用已有向量生成 FAISS 索引"
            checked={includeEmojis}
            onChange={setIncludeEmojis}
          />
          <Switch
            label="合并相通共享组"
            description="同步表达/黑话/记忆共享组规则"
            checked={includeSharingGroups}
            onChange={setIncludeSharingGroups}
          />
          <Switch
            label="自动对齐文本向量维度"
            description="模型一致时自动将 embedding_dimension 对齐到源活跃空间"
            checked={syncDimension}
            onChange={setSyncDimension}
          />
          <Switch
            label="替换前备份当前 a-memorix"
            description="移至 data/backups/ 保留回退点"
            checked={backupExisting}
            onChange={setBackupExisting}
          />
        </div>

        {/* Read-only preview */}
        {preview && (
          <div className="flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 font-semibold">
                <Database className="h-3.5 w-3.5 text-[var(--accent)]" /> 源目录只读扫描结果
              </div>
              <div className="flex flex-wrap gap-1.5">
                <Badge tone="accent">A_Memorix {preview.a_memorix_size_mib} MiB ({preview.a_memorix_files} 文件)</Badge>
                <Badge tone="ok">表情包 {preview.emoji_size_mib} MiB ({preview.emoji_files} 文件)</Badge>
              </div>
            </div>

            <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
              <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2">
                <div className="text-[11px] text-[var(--muted)]">段落 / 实体 / 关系</div>
                <div className="mt-0.5 font-semibold">
                  {preview.a_memorix_counts.paragraphs ?? 0} / {preview.a_memorix_counts.entities ?? 0} /{' '}
                  {preview.a_memorix_counts.relations ?? 0}
                </div>
              </div>
              <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2">
                <div className="text-[11px] text-[var(--muted)]">情景 / 事实 / 画像快照</div>
                <div className="mt-0.5 font-semibold">
                  {preview.a_memorix_counts.episodes ?? 0} / {preview.a_memorix_counts.fact_claims ?? 0} /{' '}
                  {preview.a_memorix_counts.person_profile_snapshots ?? 0}
                </div>
              </div>
              <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2">
                <div className="text-[11px] text-[var(--muted)]">图片资产 / 已嵌入向量</div>
                <div className="mt-0.5 font-semibold">
                  {preview.a_memorix_counts.image_assets ?? 0} / {preview.a_memorix_counts.image_embeddings ?? 0}
                </div>
              </div>
              <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] p-2">
                <div className="text-[11px] text-[var(--muted)]">表达 / 黑话 / 表情包</div>
                <div className="mt-0.5 font-semibold">
                  {preview.maibot_db_counts.expressions ?? 0} / {preview.maibot_db_counts.jargons ?? 0} /{' '}
                  {preview.maibot_db_counts.emojis_total ?? 0}
                </div>
              </div>
            </div>

            {preview.active_vector_space?.model_identifier && (
              <div className="rounded-lg border border-[var(--border)] bg-[var(--surface)] px-2.5 py-2 text-[11px] text-[var(--text-secondary)]">
                活跃文本向量空间：<strong>{preview.active_vector_space.model_identifier}</strong>（
                {preview.active_vector_space.provider} · {preview.active_vector_space.dimension} 维 · 段落向量{' '}
                {preview.active_vector_space.paragraph_vectors ?? 0} · 图谱向量{' '}
                {preview.active_vector_space.graph_vectors ?? 0}）
              </div>
            )}

            {preview.session_mappings.length > 0 && (
              <div className="flex flex-col gap-1">
                <div className="text-[11px] font-medium text-[var(--muted)]">
                  会话 ID 映射预览（共 {preview.session_mappings.length} 个会话，{preview.person_mapping_count} 个人物）：
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {preview.session_mappings.map((m) => (
                    <Badge key={m.new_session_id}>
                      {m.display_name} ({m.new_session_id})
                    </Badge>
                  ))}
                </div>
              </div>
            )}
          </div>
        )}

        {/* Execution report */}
        {report && (
          <div className="flex flex-col gap-2 rounded-xl border border-[var(--ok)]/40 bg-[var(--ok)]/10 p-3 text-xs">
            <div className="flex items-center gap-1.5 font-semibold text-[var(--ok)]">
              <CheckCircle2 className="h-4 w-4" /> 迁移已完成（耗时 {report.elapsed_seconds}s）
            </div>
            <div className="grid grid-cols-2 gap-1.5 sm:grid-cols-3">
              <div>A_Memorix 拷贝：{report.a_memorix_files_copied} 文件 ({(report.a_memorix_bytes_copied / (1024 * 1024)).toFixed(1)} MiB)</div>
              <div>表达新增/跳过：{report.expressions_added} / {report.expressions_skipped}</div>
              <div>黑话新增/跳过：{report.jargons_added} / {report.jargons_skipped}</div>
              <div>表情包登记/原图：{report.emojis_upserted} / {report.emoji_files_copied}</div>
              <div>表情 FAISS 索引：{report.emoji_vectors_indexed} 条</div>
              <div>会话/人物/相通组：{report.sessions_migrated} / {report.persons_migrated} / {report.sharing_groups_merged}</div>
            </div>
            {report.warnings.length > 0 && (
              <div className="text-[var(--warn)]">提示：{report.warnings.join('；')}</div>
            )}
          </div>
        )}

        <div className="flex items-center justify-end gap-2 border-t border-[var(--border)] pt-3">
          <Button variant="ghost" disabled={migrating} onClick={onClose}>
            关闭
          </Button>
          <Button variant="primary" disabled={migrating || inspecting} onClick={handleExecute}>
            {migrating ? (
              <>
                <RefreshCw className="h-3.5 w-3.5 animate-spin" /> 正在完整拷贝与映射（请勿关闭）...
              </>
            ) : (
              <>
                <HardDriveDownload className="h-3.5 w-3.5" /> 开始完整拷贝迁移
              </>
            )}
          </Button>
        </div>
      </div>
    </Modal>
  )
}
