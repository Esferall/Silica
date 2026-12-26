import { Button, Card, Field, FolderTabs, Input, Switch } from '@/components/ui/Primitives'
import { useApp } from '@/context/AppContext'
import type { AppConfig } from '@/types/api'
import type { BotConfigTexts, UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  advancedVisible: boolean
  learningSubTab: 'expression' | 'jargon' | 'emoji'
  setLearningSubTab: (next: 'expression' | 'jargon' | 'emoji') => void
  texts: BotConfigTexts
  setTextField: <K extends keyof BotConfigTexts>(key: K, value: string) => void
  cleaningCache: boolean
  onManualCacheCleanup: () => void
}

export function LearningTab({
  draft,
  updateDraft,
  advancedVisible,
  learningSubTab,
  setLearningSubTab,
  texts,
  setTextField,
  cleaningCache,
  onManualCacheCleanup,
}: Props) {
  const { offline } = useApp()
  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-wrap items-center justify-between gap-4 py-3">
        <Switch
          label="启用后台学习与偷表情系统"
          description="关闭后暂停自动扫描窗口与偷图入队"
          checked={draft.learning.enabled}
          onChange={(v) => updateDraft('learning', { enabled: v })}
        />
        <div className="flex flex-wrap items-center gap-3 text-xs">
          <Field label="扫描消息阈值">
            <Input
              type="number"
              min={3}
              max={200}
              className="w-24 py-1 text-xs"
              value={draft.learning.chat_learn_message_threshold}
              onChange={(e) =>
                updateDraft('learning', { chat_learn_message_threshold: Number(e.target.value) || 18 })
              }
            />
          </Field>
          <Field label="扫描间隔（秒）">
            <Input
              type="number"
              min={10}
              max={3600}
              className="w-24 py-1 text-xs"
              value={draft.learning.chat_learn_interval_seconds}
              onChange={(e) =>
                updateDraft('learning', { chat_learn_interval_seconds: Number(e.target.value) || 120 })
              }
            />
          </Field>
        </div>
      </Card>

      <FolderTabs
        active={learningSubTab}
        onChange={setLearningSubTab}
        tabs={[
          { id: 'expression', label: '表达' },
          { id: 'jargon', label: '黑话' },
          { id: 'emoji', label: '表情包' },
        ]}
      />

      {learningSubTab === 'expression' && (
        <Card className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <Switch
              label="全局使用表达"
              checked={draft.learning.use_expression}
              onChange={(v) => updateDraft('learning', { use_expression: v })}
            />
            <Switch
              label="全局学习表达"
              checked={draft.learning.learn_expression}
              onChange={(v) => updateDraft('learning', { learn_expression: v })}
            />
            <Switch
              label="仅使用人工精选表达 (expression_checked_only)"
              description="开启后只向主脑注入在「学习 → 表达」里加星精选的表达方式"
              checked={draft.learning.expression_checked_only}
              onChange={(v) => updateDraft('learning', { expression_checked_only: v })}
            />
            <Switch
              label="优化表达方式学习 (expression_self_reflect)"
              description="写入表达前要求后台学习做质量审核，过滤杂乱口癖与短噪声"
              checked={draft.learning.expression_self_reflect}
              onChange={(v) => updateDraft('learning', { expression_self_reflect: v })}
            />
            <Switch
              label="表达向量语义召回 (use_vector_expression)"
              description="开启后利用已配置的文本向量 API 按当前聊天语境匹配最贴合的表达"
              checked={draft.learning.use_vector_expression}
              onChange={(v) => updateDraft('learning', { use_vector_expression: v })}
            />
            <Field label="单次回复最多注入表达数">
              <Input
                type="number"
                min={1}
                max={20}
                value={draft.learning.expression_plan_limit}
                onChange={(e) => updateDraft('learning', { expression_plan_limit: Number(e.target.value) || 8 })}
              />
            </Field>
          </div>
          <Field label="表达学习黑名单（QQ 号逗号分隔）" hint="不学习这些用户的说话方式，仍保留其聊天上下文">
            <Input
              value={texts.exprBlacklistText}
              onChange={(e) => setTextField('exprBlacklistText', e.target.value)}
              placeholder="例如：10001, 10002"
            />
          </Field>
        </Card>
      )}

      {learningSubTab === 'jargon' && (
        <Card className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <Switch
              label="全局使用黑话"
              checked={draft.learning.use_jargon}
              onChange={(v) => updateDraft('learning', { use_jargon: v })}
            />
            <Switch
              label="全局学习黑话"
              checked={draft.learning.learn_jargon}
              onChange={(v) => updateDraft('learning', { learn_jargon: v })}
            />
            <Field label="单批事件黑话预注入上限">
              <Input
                type="number"
                min={1}
                max={20}
                value={draft.learning.jargon_pre_inject_limit}
                onChange={(e) => updateDraft('learning', { jargon_pre_inject_limit: Number(e.target.value) || 6 })}
              />
            </Field>
            {advancedVisible && (
              <Field label="后台任务认领租约超时（秒）">
                <Input
                  type="number"
                  min={30}
                  max={3600}
                  value={draft.learning.claim_lease_seconds}
                  onChange={(e) => updateDraft('learning', { claim_lease_seconds: Number(e.target.value) || 300 })}
                />
              </Field>
            )}
          </div>
          <Field label="黑话学习黑名单（QQ 号逗号分隔）" hint="不从这些用户的消息中学习黑话">
            <Input
              value={texts.jargonBlacklistText}
              onChange={(e) => setTextField('jargonBlacklistText', e.target.value)}
              placeholder="例如：10001, 10002"
            />
          </Field>
        </Card>
      )}

      {learningSubTab === 'emoji' && (
        <Card className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
            <Switch
              label="自动偷取表情包 (steal_emoji)"
              description="收到群/私聊表情包时自动缓存并入队等待打标注册"
              checked={draft.learning.emoji_steal_enabled}
              onChange={(v) => updateDraft('learning', { emoji_steal_enabled: v })}
            />
            <Switch
              label="满额后替换旧表情 (do_replace)"
              description="达到最大数量后优先淘汰最久未用的未注册表情"
              checked={draft.learning.emoji_do_replace}
              onChange={(v) => updateDraft('learning', { emoji_do_replace: v })}
            />
            <Switch
              label="启用内容过滤 (content_filtration)"
              description="后台打标判定不适宜的表情将自动标记拒用，不注册进可用表情库"
              checked={draft.learning.emoji_content_filtration}
              onChange={(v) => updateDraft('learning', { emoji_content_filtration: v })}
            />
            <Switch
              label="启用未注册表情缓存自动清理"
              description="仅清理长期未注册且未使用的缓存，已采用表情包永远不会被自动删除"
              checked={draft.learning.emoji_cache_cleanup_enabled}
              onChange={(v) => updateDraft('learning', { emoji_cache_cleanup_enabled: v })}
            />
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <Field label="表情包最大数量">
              <Input
                type="number"
                min={20}
                max={5000}
                value={draft.learning.emoji_max_count}
                onChange={(e) => updateDraft('learning', { emoji_max_count: Number(e.target.value) || 500 })}
              />
            </Field>
            <Field label="收集单图上限 (MB)">
              <Input
                type="number"
                step={0.5}
                min={0.5}
                max={32}
                value={draft.learning.max_emoji_size_mb}
                onChange={(e) => updateDraft('learning', { max_emoji_size_mb: Number(e.target.value) || 5 })}
              />
            </Field>
            <Field label="语义召回 Top-K">
              <Input
                type="number"
                min={1}
                max={20}
                value={draft.learning.emoji_semantic_top_k}
                onChange={(e) => updateDraft('learning', { emoji_semantic_top_k: Number(e.target.value) || 5 })}
              />
            </Field>
            <Field label="清理检查间隔（小时）">
              <Input
                type="number"
                min={1}
                max={720}
                value={draft.learning.emoji_cache_cleanup_interval_hours}
                onChange={(e) =>
                  updateDraft('learning', {
                    emoji_cache_cleanup_interval_hours: Math.max(1, Number(e.target.value) || 24),
                  })
                }
              />
            </Field>
            <Field label="未注册缓存保留天数">
              <Input
                type="number"
                min={1}
                max={365}
                value={draft.learning.emoji_retention_days}
                onChange={(e) => updateDraft('learning', { emoji_retention_days: Number(e.target.value) || 30 })}
              />
            </Field>
            <Field label="无文件记录保留天数">
              <Input
                type="number"
                min={1}
                max={365}
                value={draft.learning.emoji_no_file_record_retention_days ?? 30}
                onChange={(e) =>
                  updateDraft('learning', {
                    emoji_no_file_record_retention_days: Math.max(1, Number(e.target.value) || 30),
                  })
                }
              />
            </Field>
          </div>
          <div className="flex justify-end border-t border-[var(--border)] pt-3">
            <Button size="sm" variant="secondary" disabled={offline || cleaningCache} onClick={onManualCacheCleanup}>
              {cleaningCache ? '清理中...' : '立即清理过期图片与未注册表情缓存'}
            </Button>
          </div>
        </Card>
      )}
    </div>
  )
}
