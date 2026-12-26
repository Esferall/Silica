import { useRef, useState } from 'react'
import { CheckCircle2, FileUp, Info, Upload } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'
import { Badge, Button, Field, Modal, Textarea } from '@/components/ui/Primitives'

interface ImportPreview {
  imported_items: string[]
  skipped_items: string[]
}

export function MaiBotImportModal({
  open,
  onClose,
}: {
  open: boolean
  onClose: () => void
}) {
  const { refreshConfig, refreshStatus, toast } = useApp()
  const fileInputRef = useRef<HTMLInputElement | null>(null)
  const [tomlText, setTomlText] = useState('')
  const [fileName, setFileName] = useState('')
  const [loading, setLoading] = useState(false)
  const [applying, setApplying] = useState(false)
  const [preview, setPreview] = useState<ImportPreview | null>(null)

  const handleFileChange = async (file: File | null) => {
    if (!file) return
    try {
      const content = await file.text()
      setTomlText(content)
      setFileName(file.name)
      setPreview(null)
    } catch (err) {
      toast(`读取文件失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    }
  }

  const handlePreview = async () => {
    if (!tomlText.trim()) return toast('请先选择或粘贴 bot_config.toml 内容', 'error')
    setLoading(true)
    try {
      const res = await apiRequest<{
        ok: boolean
        imported_items: string[]
        skipped_items: string[]
      }>('/api/config/import-maibot', {
        method: 'POST',
        body: JSON.stringify({ toml_content: tomlText, apply: false }),
      })
      setPreview({
        imported_items: res.imported_items || [],
        skipped_items: res.skipped_items || [],
      })
      toast(`解析成功：检测到 ${res.imported_items.length} 类可导入配置`, 'ok')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoading(false)
    }
  }

  const handleApply = async () => {
    if (!tomlText.trim()) return
    setApplying(true)
    try {
      const res = await apiRequest<{
        ok: boolean
        imported_items: string[]
      }>('/api/config/import-maibot', {
        method: 'POST',
        body: JSON.stringify({ toml_content: tomlText, apply: true }),
      })
      await Promise.all([refreshConfig(), refreshStatus()])
      toast(`已成功导入 ${res.imported_items.length} 类 MaiBot 配置并热重载`, 'ok')
      setTomlText('')
      setFileName('')
      setPreview(null)
      onClose()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setApplying(false)
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="从 MaiBot bot_config.toml 导入兼容配置"
      subtitle="只读解析你选择的配置文件并映射兼容项，不会对原 MaiBot 目录做任何写入"
      maxWidth="max-w-2xl"
      footer={
        <div className="flex w-full flex-wrap items-center justify-between gap-2">
          <Button variant="secondary" disabled={loading || !tomlText.trim()} onClick={handlePreview}>
            {loading ? '解析中...' : '解析预览'}
          </Button>
          <div className="flex items-center gap-2">
            <Button variant="ghost" onClick={onClose}>
              取消
            </Button>
            <Button variant="primary" disabled={applying || !preview} onClick={handleApply}>
              <Upload className="h-4 w-4" /> {applying ? '导入中...' : '确认导入并生效'}
            </Button>
          </div>
        </div>
      }
    >
      <div className="flex flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-dashed border-[var(--border)] bg-[var(--bg)] p-3">
          <div className="flex items-center gap-2 text-xs text-[var(--text-secondary)]">
            <FileUp className="h-4 w-4 text-[var(--accent)]" />
            <span>{fileName ? `已读取：${fileName} (${tomlText.length} 字符)` : '选择原 MaiBot 的 config/bot_config.toml 文件'}</span>
          </div>
          <input
            ref={fileInputRef}
            type="file"
            accept=".toml,.txt"
            className="hidden"
            onChange={(e) => handleFileChange(e.target.files?.[0] || null)}
          />
          <Button size="sm" variant="secondary" onClick={() => fileInputRef.current?.click()}>
            选择 .toml 文件
          </Button>
        </div>

        <Field label="或直接粘贴 bot_config.toml 内容">
          <Textarea
            rows={7}
            className="font-mono text-xs"
            value={tomlText}
            onChange={(e) => {
              setTomlText(e.target.value)
              setPreview(null)
            }}
            placeholder="选择文件后将自动填充，或手动粘贴 TOML 内容..."
          />
        </Field>

        {preview && (
          <div className="flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3.5 text-xs">
            <div>
              <div className="mb-1.5 flex items-center gap-1.5 font-semibold text-[var(--ok)]">
                <CheckCircle2 className="h-3.5 w-3.5" /> 将导入并覆盖的兼容配置（{preview.imported_items.length} 项）
              </div>
              <div className="flex flex-wrap gap-1.5">
                {preview.imported_items.length > 0 ? (
                  preview.imported_items.map((item) => (
                    <Badge key={item} tone="ok">
                      {item}
                    </Badge>
                  ))
                ) : (
                  <span className="text-[var(--muted)]">未识别到可映射的配置段</span>
                )}
              </div>
            </div>
            {preview.skipped_items.length > 0 && (
              <div className="border-t border-[var(--border)] pt-2.5">
                <div className="mb-1 flex items-center gap-1.5 font-medium text-[var(--muted)]">
                  <Info className="h-3.5 w-3.5" /> 架构不适用 / 暂跳过的原版段落
                </div>
                <ul className="m-0 list-disc pl-4 text-[11px] text-[var(--muted)]">
                  {preview.skipped_items.map((item) => (
                    <li key={item}>{item}</li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        )}
      </div>
    </Modal>
  )
}
