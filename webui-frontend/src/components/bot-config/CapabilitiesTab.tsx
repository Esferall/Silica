import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Download,
  FileText,
  RefreshCw,
  Send,
  Trash2,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime, formatSessionLabel } from '@/lib/api'
import { Badge, Button, Card, Field, Input, Select, Switch, Textarea } from '@/components/ui/Primitives'
import type { AppConfig, ImageQuality, SessionSummary, VisualStyle } from '@/types/api'
import { SegmentedChoice, splitLines, type BotConfigTexts, type UpdateDraftFn } from './shared'

interface ChatFileItem {
  file_id: string
  session_id: string
  display_name: string
  file_name: string
  mime_type: string
  byte_size: number
  has_local_file: boolean
  sender_name: string
  direction: string
  created_at: number
}

function fmtSize(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`
}

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  sessions: SessionSummary[]
  texts: BotConfigTexts
  setTextField: <K extends keyof BotConfigTexts>(key: K, value: string) => void
  cleaningCache: boolean
  onManualCacheCleanup: () => void
}

export function CapabilitiesTab({
  draft,
  updateDraft,
  sessions,
  texts,
  setTextField,
  cleaningCache,
  onManualCacheCleanup,
}: Props) {
  const { toast, offline } = useApp()
  const navigate = useNavigate()

  // Compact Chat Files state (merged directly into CapabilitiesTab)
  const [files, setFiles] = useState<ChatFileItem[]>([])
  const [fileFilterSid, setFileFilterSid] = useState('')
  const [filePreview, setFilePreview] = useState<{ title: string; content: string } | null>(null)
  const [showFilesAdvanced, setShowFilesAdvanced] = useState(false)
  const [sendSid, setSendSid] = useState('')
  const [sendFileName, setSendFileName] = useState('notes.txt')
  const [sendFileText, setSendFileText] = useState('')
  const [filesBusy, setFilesBusy] = useState(false)

  const loadFiles = useCallback(async () => {
    try {
      const qs = fileFilterSid ? `?session_id=${encodeURIComponent(fileFilterSid)}&limit=50` : '?limit=50'
      const res = await apiRequest<{ files: ChatFileItem[] }>(`/api/files${qs}`)
      setFiles(res.files || [])
    } catch {
      /* optional */
    }
  }, [fileFilterSid])

  useEffect(() => {
    if (!offline) void loadFiles()
  }, [loadFiles, offline])

  const resolveChatName = (sid: string) => {
    const found = sessions.find((s) => s.session_id === sid)
    return found ? formatSessionLabel(found, sessions) : sid
  }

  const handleReadFile = async (f: ChatFileItem) => {
    try {
      const res = await apiRequest<{ ok: boolean; is_text?: boolean; content?: string; note?: string; error?: string }>(
        `/api/files/${encodeURIComponent(f.file_id)}/read`,
      )
      setFilePreview({
        title: f.file_name,
        content: res.is_text ? res.content || '' : res.note || res.error || '非纯文本文件',
      })
    } catch (err) {
      toast(`读取失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    }
  }

  const handleSendFile = async () => {
    if (!sendSid || !sendFileName.trim()) {
      toast('请选择目标会话并填写文件名', 'error')
      return
    }
    setFilesBusy(true)
    try {
      await apiRequest('/api/files/send', {
        method: 'POST',
        body: JSON.stringify({
          session_id: sendSid,
          file_name: sendFileName.trim(),
          text_content: sendFileText,
        }),
      })
      toast(`已发送文件「${sendFileName.trim()}」`, 'ok')
      setSendFileText('')
      await loadFiles()
    } catch (err) {
      toast(`发送文件失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setFilesBusy(false)
    }
  }

  const handleDeleteFile = async (fileId: string) => {
    if (!window.confirm('确认删除该聊天附件记录及本地缓存？')) return
    setFilesBusy(true)
    try {
      await apiRequest(`/api/files/${encodeURIComponent(fileId)}`, { method: 'DELETE' })
      toast('已删除附件记录', 'ok')
      await loadFiles()
    } catch (err) {
      toast(`删除失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setFilesBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-5">
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="flex flex-col gap-4">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">图片识别与透传</h3>
          <Switch
            label="通过 MCP ImageContent 透传图片给主脑"
            description="开启后 Antigravity 直接看图，并可在 plan_reply 附带图记说明"
            checked={draft.visual.pass_images_to_mcp}
            onChange={(v) => updateDraft('visual', { pass_images_to_mcp: v })}
          />
          <Field label="视觉透传模式 (visual_style)" hint="对齐 MaiBot [visual].visual_style；表情包固定 256px 缩略图">
            <SegmentedChoice
              options={[
                { value: 'enable' as VisualStyle, label: '全部图片' },
                { value: 'only_emoji' as VisualStyle, label: '仅表情包' },
                { value: 'disable' as VisualStyle, label: '关闭视觉' },
              ]}
              value={draft.visual.visual_style || 'enable'}
              onChange={(v) => updateDraft('visual', { visual_style: v })}
            />
          </Field>
          <Switch
            label="已知表情包直接内联文字描述并跳过传图"
            description="表情库已登记的表情包直接把 [表情包: 描述] 写入事件文本，避免主脑额外看图耗时"
            checked={draft.visual.inline_known_emoji_description ?? true}
            onChange={(v) => updateDraft('visual', { inline_known_emoji_description: v })}
          />
          <Field label="图片画质 (image_quality)">
            <SegmentedChoice
              options={[
                { value: 'normal' as ImageQuality, label: '普通 (512px)' },
                { value: 'high' as ImageQuality, label: '超清 (1024px)' },
              ]}
              value={draft.visual.image_quality}
              onChange={(v) => updateDraft('visual', { image_quality: v })}
            />
          </Field>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="单批最大图片数 (max_image_num)">
              <Input
                type="number"
                min={1}
                max={32}
                value={draft.visual.max_image_num}
                onChange={(e) => updateDraft('visual', { max_image_num: Number(e.target.value) || 16 })}
              />
            </Field>
            <Field label="识图最长等待（秒）" hint="0 表示不等待，直接透传原图给 Antigravity">
              <Input
                type="number"
                min={0}
                max={120}
                value={draft.visual.wait_image_recognize_max_time}
                onChange={(e) =>
                  updateDraft('visual', {
                    wait_image_recognize_max_time: Math.max(0, Number(e.target.value) || 0),
                  })
                }
              />
            </Field>
          </div>
          <div className="flex flex-col gap-3 border-t border-[var(--border)] pt-3">
            <Switch
              label="处理过大图片 (handle_oversized_images)"
              checked={draft.visual.handle_oversized_images}
              onChange={(v) => updateDraft('visual', { handle_oversized_images: v })}
            />
            <div className="grid grid-cols-2 gap-3">
              <Field label="最大体积上限 (MB)">
                <Input
                  type="number"
                  min={1}
                  max={64}
                  value={draft.visual.max_image_size_mb}
                  onChange={(e) => updateDraft('visual', { max_image_size_mb: Number(e.target.value) || 16 })}
                />
              </Field>
              <Field label="超限处理方式">
                <Select
                  value={draft.visual.oversized_image_handle_method}
                  onChange={(e) =>
                    updateDraft('visual', { oversized_image_handle_method: e.target.value as 'compress' | 'discard' })
                  }
                >
                  <option value="compress">压缩后继续处理</option>
                  <option value="discard">直接丢弃大图</option>
                </Select>
              </Field>
            </div>
          </div>
          <div className="flex flex-col gap-3 border-t border-[var(--border)] pt-3">
            <div className="flex items-center justify-between gap-2">
              <Switch
                label="启用图片缓存自动清理"
                description="自动删除超过保留天数的旧图片缓存"
                checked={draft.visual.image_cache_cleanup_enabled}
                onChange={(v) => updateDraft('visual', { image_cache_cleanup_enabled: v })}
              />
              <Button size="sm" variant="secondary" disabled={offline || cleaningCache} onClick={onManualCacheCleanup}>
                {cleaningCache ? '清理中...' : '立即清理缓存'}
              </Button>
            </div>
            <div className="grid grid-cols-3 gap-3">
              <Field label="清理检查间隔（小时）">
                <Input
                  type="number"
                  min={1}
                  max={720}
                  value={draft.visual.image_cache_cleanup_interval_hours}
                  onChange={(e) =>
                    updateDraft('visual', {
                      image_cache_cleanup_interval_hours: Math.max(1, Number(e.target.value) || 24),
                    })
                  }
                />
              </Field>
              <Field label="图片文件保留天数">
                <Input
                  type="number"
                  min={1}
                  max={365}
                  value={draft.visual.image_cache_retention_days}
                  onChange={(e) =>
                    updateDraft('visual', { image_cache_retention_days: Math.max(1, Number(e.target.value) || 14) })
                  }
                />
              </Field>
              <Field label="无文件识图结果保留天数">
                <Input
                  type="number"
                  min={1}
                  max={365}
                  value={draft.visual.no_file_result_retention_days ?? 30}
                  onChange={(e) =>
                    updateDraft('visual', {
                      no_file_result_retention_days: Math.max(1, Number(e.target.value) || 30),
                    })
                  }
                />
              </Field>
            </div>
          </div>
        </Card>

        <Card className="flex flex-col gap-4">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">内置互动动作与工具能力</h3>
          <Switch
            label="允许 QQ 贴表情 (reactions)"
            checked={draft.modules.reactions_enabled}
            onChange={(v) => updateDraft('modules', { reactions_enabled: v })}
          />
          <Switch
            label="允许戳一戳 (poke)"
            checked={draft.modules.poke_enabled}
            onChange={(v) => updateDraft('modules', { poke_enabled: v })}
          />
          <Field label="戳一戳禁用群号（逗号分隔）">
            <Input
              value={texts.pokeBlacklistText}
              onChange={(e) => setTextField('pokeBlacklistText', e.target.value)}
              placeholder="例如：20001, 10002"
            />
          </Field>
          <div className="flex flex-col gap-3 border-t border-[var(--border)] pt-3">
            <Switch
              label="启用入站语音转写 ASR (voice.enable_asr)"
              description="需在「模型配置」中分配 voice 任务模型；收到 QQ 语音自动转写为 [语音消息: 文本]"
              checked={draft.voice?.enable_asr ?? false}
              onChange={(v) =>
                updateDraft('voice', {
                  ...draft.voice,
                  enable_asr: v,
                  max_audio_mb: draft.voice?.max_audio_mb ?? 10,
                })
              }
            />
            {draft.voice?.enable_asr && (
              <Field label="单条语音体积上限 (MB)">
                <Input
                  type="number"
                  min={1}
                  max={32}
                  value={draft.voice?.max_audio_mb ?? 10}
                  onChange={(e) =>
                    updateDraft('voice', {
                      ...draft.voice,
                      enable_asr: draft.voice?.enable_asr ?? true,
                      max_audio_mb: Math.max(0.5, Number(e.target.value) || 10),
                    })
                  }
                />
              </Field>
            )}
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs">
              <span className="text-[var(--muted)]">
                出站语音合成 TTS：
                <strong className="ml-1 text-[var(--text)]">
                  {draft.voice?.tts?.enabled ? `已启用（${draft.voice.tts.voice}）` : '未启用'}
                </strong>
              </span>
              <Button size="sm" variant="ghost" disabled={offline} onClick={() => navigate('/voice-tts')}>
                前往语音合成 <ArrowRight className="h-3.5 w-3.5" />
              </Button>
            </div>
          </div>
          <div className="flex flex-col gap-3 border-t border-[var(--border)] pt-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 flex-1">
                <Switch
                  label="启用定时日程提醒工具 (schedule)"
                  description="允许主脑创建/修改/取消持久化定时提醒，到期自动唤醒对应聊天流"
                  checked={draft.modules.schedule_enabled ?? true}
                  onChange={(v) => updateDraft('modules', { schedule_enabled: v })}
                />
              </div>
              <Button size="sm" variant="ghost" disabled={offline} onClick={() => navigate('/schedules')}>
                管理日程 <ArrowRight className="h-3.5 w-3.5" />
              </Button>
            </div>
            <Switch
              label="启用 /clear 短期上下文清理 (clear_context)"
              description="允许有权限用户在 QQ 发送 /clear 截断短期对话上下文并换新通道（不影响长期记忆，主脑不可自调）"
              checked={draft.modules.clear_context_enabled ?? true}
              onChange={(v) => updateDraft('modules', { clear_context_enabled: v })}
            />
            <Field
              label="/clear 允许触发的 QQ 号（逗号分隔，留空不限制）"
              hint="支持纯 QQ 号或 qq:QQ号；与下方细粒度规则取并集"
            >
              <Input
                value={texts.clearAdminUsersText}
                onChange={(e) => setTextField('clearAdminUsersText', e.target.value)}
                placeholder="留空允许所有用户，或填 10001"
              />
            </Field>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <Switch
                label="指令含 @ 时必须 @ 自己"
                description="避免群友 @ 别人发 /clear 时误触发"
                checked={draft.modules.command_require_self_mention ?? true}
                onChange={(v) => updateDraft('modules', { command_require_self_mention: v })}
              />
              <Switch
                label="无权限时静默忽略"
                description="关闭后会向群/私聊回复“你没有权限使用此命令。”"
                checked={draft.modules.silent_permission_denied ?? true}
                onChange={(v) => updateDraft('modules', { silent_permission_denied: v })}
              />
            </div>
            <Field label="停用命令列表 (disabled_commands，逗号分隔)" hint="例如填写 core.clear 即可按普通消息处理 /clear">
              <Input
                value={texts.disabledCommandsText}
                onChange={(e) => setTextField('disabledCommandsText', e.target.value)}
                placeholder="留空不禁用；如 core.clear"
              />
            </Field>
            <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
              <Field label="core.clear 允许用户 (allow_users)">
                <Input
                  value={texts.clearRuleUsersText}
                  onChange={(e) => setTextField('clearRuleUsersText', e.target.value)}
                  placeholder="qq:10001"
                />
              </Field>
              <Field label="core.clear 允许聊天流 (allow_chats，每行一个)">
                {sessions.length > 0 && (
                  <Select
                    className="mb-1.5 py-1 text-xs"
                    value=""
                    onChange={(e) => {
                      if (!e.target.value) return
                      const cur = splitLines(texts.clearRuleChatsText)
                      if (!cur.includes(e.target.value)) {
                        setTextField('clearRuleChatsText', [...cur, e.target.value].join('\n'))
                      }
                    }}
                  >
                    <option value="">+ 从已知聊天流快选加入...</option>
                    {sessions.map((s) => (
                      <option key={s.session_id} value={s.session_id}>
                        {formatSessionLabel(s, sessions)}
                      </option>
                    ))}
                  </Select>
                )}
                <Textarea
                  rows={2}
                  className="font-mono text-xs"
                  value={texts.clearRuleChatsText}
                  onChange={(e) => setTextField('clearRuleChatsText', e.target.value)}
                  placeholder="qq:group:20001"
                />
              </Field>
            </div>
            <Switch
              label="启用撤回自己消息工具 (recall_message)"
              description="仅允许撤回下方白名单群号中机器人自己刚发送的消息"
              checked={draft.modules.recall_message_enabled ?? false}
              onChange={(v) => updateDraft('modules', { recall_message_enabled: v })}
            />
            <Field label="允许撤回消息的群号白名单（逗号分隔）">
              <Input
                value={texts.recallAllowedGroupsText}
                onChange={(e) => setTextField('recallAllowedGroupsText', e.target.value)}
                placeholder="例如：20001"
              />
            </Field>
          </div>
        </Card>
      </div>

      {/* ================= 精简聊天文件附件（直接并入能力页） ================= */}
      <Card className="flex flex-col gap-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2.5">
          <div className="flex items-center gap-2 text-sm font-semibold">
            <FileText className="h-4 w-4 text-[var(--accent)]" /> 聊天文件附件 (files)
            <Badge tone={draft.files.enabled ? 'ok' : 'default'}>{draft.files.enabled ? '已启用' : '未启用'}</Badge>
          </div>
          <span className="text-xs text-[var(--muted)]">
            自动接收群/私聊文件并暴露 MCP list/read/send_chat_file 工具；参数改动后点击右上角「保存设置」。
          </span>
        </div>

        <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
          {/* 左侧：精简策略参数 + 折叠高级项与快捷发送 */}
          <div className="flex flex-col gap-3 lg:col-span-5">
            <Switch
              label="启用聊天文件附件收发"
              checked={draft.files.enabled}
              onChange={(v) => updateDraft('files', { enabled: v })}
            />

            <div className="grid grid-cols-2 gap-2.5">
              <Field label="单文件上限 (MiB)">
                <Input
                  type="number"
                  min={1}
                  max={500}
                  value={draft.files.max_file_mib}
                  onChange={(e) => updateDraft('files', { max_file_mib: Math.max(1, Number(e.target.value) || 25) })}
                />
              </Field>
              <Field label="总缓存配额 (GiB)">
                <Input
                  type="number"
                  min={0.1}
                  max={100}
                  step={0.5}
                  value={draft.files.max_storage_gib}
                  onChange={(e) =>
                    updateDraft('files', { max_storage_gib: Math.max(0.1, Number(e.target.value) || 2) })
                  }
                />
              </Field>
              <Field label="文本直读上限 (MiB)">
                <Input
                  type="number"
                  min={1}
                  max={50}
                  value={draft.files.max_text_mib}
                  onChange={(e) => updateDraft('files', { max_text_mib: Math.max(1, Number(e.target.value) || 2) })}
                />
              </Field>
              <Field label="保留天数">
                <Input
                  type="number"
                  min={1}
                  max={365}
                  value={draft.files.cache_days}
                  onChange={(e) => updateDraft('files', { cache_days: Math.max(1, Number(e.target.value) || 14) })}
                />
              </Field>
            </div>

            <div className="border-t border-[var(--border)] pt-2.5">
              <button
                type="button"
                onClick={() => setShowFilesAdvanced((v) => !v)}
                className="flex w-full items-center justify-between text-left text-xs font-medium text-[var(--text-secondary)] hover:text-[var(--text)] cursor-pointer"
              >
                <span className="flex items-center gap-1.5">
                  {showFilesAdvanced ? (
                    <ChevronDown className="h-3.5 w-3.5" />
                  ) : (
                    <ChevronRight className="h-3.5 w-3.5" />
                  )}
                  传输高级参数与快捷发文本附件
                </span>
                <span className="text-[11px] text-[var(--muted)]">
                  超时 {draft.files.transfer_timeout}s · 并发 {draft.files.max_concurrent_transfers ?? 4}
                </span>
              </button>

              {showFilesAdvanced && (
                <div className="mt-3 flex flex-col gap-3 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
                  <div className="grid grid-cols-2 gap-2.5">
                    <Field label="传输超时（秒）">
                      <Input
                        type="number"
                        min={5}
                        max={300}
                        value={draft.files.transfer_timeout}
                        onChange={(e) =>
                          updateDraft('files', { transfer_timeout: Math.max(5, Number(e.target.value) || 30) })
                        }
                      />
                    </Field>
                    <Field label="最大并发传输数">
                      <Input
                        type="number"
                        min={1}
                        max={32}
                        value={draft.files.max_concurrent_transfers ?? 4}
                        onChange={(e) =>
                          updateDraft('files', {
                            max_concurrent_transfers: Math.max(1, Number(e.target.value) || 4),
                          })
                        }
                      />
                    </Field>
                  </div>

                  <Field
                    label="受信任下载源白名单（每行一个精确 Origin）"
                    hint="内网/本地地址默认拒绝；仅在此处显式列出协议+主机+端口放行"
                  >
                    <Textarea
                      rows={2}
                      className="font-mono text-xs"
                      value={(draft.files.trusted_download_origins || []).join('\n')}
                      onChange={(e) =>
                        updateDraft('files', {
                          trusted_download_origins: e.target.value
                            .split(/\r?\n/)
                            .map((s) => s.trim())
                            .filter(Boolean),
                        })
                      }
                      placeholder="http://127.0.0.1:3000"
                    />
                  </Field>

                  {!offline && (
                  <div className="flex flex-col gap-2 border-t border-[var(--border)] pt-2.5">
                    <div className="text-xs font-medium">快速向会话发送文本附件</div>
                    <Select value={sendSid} onChange={(e) => setSendSid(e.target.value)}>
                      <option value="">选择目标聊天会话...</option>
                      {sessions
                        .filter((s) => !s.session_id.startsWith('internal:'))
                        .map((s) => (
                          <option key={s.session_id} value={s.session_id}>
                            {formatSessionLabel(s, sessions)}
                          </option>
                        ))}
                    </Select>
                    <Input
                      value={sendFileName}
                      onChange={(e) => setSendFileName(e.target.value)}
                      placeholder="文件名（如 summary.md）"
                    />
                    <Textarea
                      rows={2}
                      value={sendFileText}
                      onChange={(e) => setSendFileText(e.target.value)}
                      placeholder="输入要作为附件发送的文本内容..."
                    />
                    <Button size="sm" variant="primary" disabled={filesBusy} onClick={() => void handleSendFile()}>
                      <Send className="h-3.5 w-3.5" /> 发送附件
                    </Button>
                  </div>
                  )}
                </div>
              )}
            </div>
          </div>

          {offline ? (
            <p className="rounded-lg bg-[var(--bg)] p-3 text-xs text-[var(--muted)] lg:col-span-7">
              联机后可查看最近收发的文件和发送附件。
            </p>
          ) : (
          <div className="flex flex-col gap-2.5 lg:col-span-7">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-semibold text-[var(--text-secondary)]">最近收发文件 ({files.length})</div>
              <div className="flex items-center gap-1.5">
                <Select
                  className="max-w-[200px] py-1 text-xs"
                  value={fileFilterSid}
                  onChange={(e) => setFileFilterSid(e.target.value)}
                >
                  <option value="">全部会话</option>
                  {sessions
                    .filter((s) => !s.session_id.startsWith('internal:'))
                    .map((s) => (
                      <option key={s.session_id} value={s.session_id}>
                        {formatSessionLabel(s, sessions)}
                      </option>
                    ))}
                </Select>
                <Button size="sm" variant="ghost" onClick={() => void loadFiles()}>
                  <RefreshCw className="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>

            {filePreview && (
              <div className="flex flex-col gap-1.5 rounded-xl border border-[var(--accent)]/40 bg-[var(--bg)] p-2.5 text-xs">
                <div className="flex items-center justify-between">
                  <span className="font-medium">预览：{filePreview.title}</span>
                  <Button size="sm" variant="ghost" onClick={() => setFilePreview(null)}>
                    关闭
                  </Button>
                </div>
                <pre className="max-h-[160px] overflow-auto whitespace-pre-wrap rounded-lg bg-[var(--surface)] p-2 font-mono text-[11px]">
                  {filePreview.content}
                </pre>
              </div>
            )}

            {files.length === 0 ? (
              <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] py-10 text-center text-xs text-[var(--muted)]">
                暂无聊天文件附件记录
              </div>
            ) : (
              <div className="flex max-h-[300px] flex-col gap-1.5 overflow-y-auto pr-1">
                {files.map((f) => (
                  <div
                    key={f.file_id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
                  >
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5 font-medium">
                        <span className="truncate">{f.file_name}</span>
                        <Badge tone={f.direction === 'outbound' ? 'accent' : 'ok'}>
                          {f.direction === 'outbound' ? '发出' : '收到'}
                        </Badge>
                        {!f.has_local_file && <Badge tone="warn">仅元数据</Badge>}
                      </div>
                      <div className="mt-0.5 flex flex-wrap gap-2.5 text-[11px] text-[var(--muted)]">
                        <span>{f.display_name || resolveChatName(f.session_id)}</span>
                        <span>{f.sender_name}</span>
                        <span>{fmtSize(f.byte_size)}</span>
                        <span>{fmtTime(f.created_at)}</span>
                      </div>
                    </div>
                    <div className="flex items-center gap-1">
                      {f.has_local_file && (
                        <>
                          <Button size="sm" variant="ghost" onClick={() => void handleReadFile(f)}>
                            查看
                          </Button>
                          <a
                            href={`/api/files/${encodeURIComponent(f.file_id)}/download`}
                            className="inline-flex items-center gap-1 rounded-lg px-2 py-1 text-xs text-[var(--accent)] hover:bg-[var(--surface)]"
                          >
                            <Download className="h-3.5 w-3.5" />
                          </a>
                        </>
                      )}
                      <Button
                        size="sm"
                        variant="ghost"
                        disabled={filesBusy}
                        onClick={() => void handleDeleteFile(f.file_id)}
                      >
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
          )}
        </div>
      </Card>
    </div>
  )
}
