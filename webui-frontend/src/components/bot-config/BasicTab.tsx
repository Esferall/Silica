import { User } from 'lucide-react'
import { Badge, Button, Card, Field, Input, Select, Switch, Textarea } from '@/components/ui/Primitives'
import type { AppConfig } from '@/types/api'
import type { BotTab, UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  aliasText: string
  setAliasText: (value: string) => void
  onNavigateTab: (tab: BotTab) => void
  onSwitchProfile: (profileId: string) => void
  onOpenProfileModal: () => void
  onOpenAltStyleModal: () => void
}

export function BasicTab({
  draft,
  updateDraft,
  aliasText,
  setAliasText,
  onNavigateTab,
  onSwitchProfile,
  onOpenProfileModal,
  onOpenAltStyleModal,
}: Props) {
  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-col gap-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <User className="h-4 w-4 text-[var(--accent)]" />
            <h3 className="m-0 text-sm font-semibold">身份与人格</h3>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Select
              className="w-44 py-1.5 text-xs"
              value={draft.personality.active_profile_id || ''}
              onChange={(e) => onSwitchProfile(e.target.value)}
            >
              <option value="">当前人设</option>
              {draft.personality.profiles.map((p) => (
                <option key={p.id} value={p.id}>
                  方案：{p.name}
                </option>
              ))}
            </Select>
            <Button size="sm" variant="secondary" onClick={onOpenProfileModal}>
              管理 / 导入人设 ({draft.personality.profiles.length})
            </Button>
            <Button size="sm" variant="secondary" onClick={onOpenAltStyleModal}>
              备用表达风格 ({draft.personality.multiple_reply_style.length})
            </Button>
          </div>
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
          <Field label="机器人昵称">
            <Input
              value={draft.personality.nickname}
              onChange={(e) => updateDraft('personality', { nickname: e.target.value })}
            />
          </Field>
          <Field label="别名（逗号分隔，用于提及识别）">
            <Input value={aliasText} onChange={(e) => setAliasText(e.target.value)} placeholder="多个别名用逗号分隔" />
          </Field>
        </div>

        <Field label="人格设定 (personality)">
          <Textarea
            rows={3}
            value={draft.personality.personality}
            onChange={(e) => updateDraft('personality', { personality: e.target.value })}
          />
        </Field>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="行为风格 (behavior_style)">
            <Textarea
              rows={2}
              value={draft.personality.behavior_style}
              onChange={(e) => updateDraft('personality', { behavior_style: e.target.value })}
            />
          </Field>
          <Field
            label="表达风格 (reply_style)"
            hint={
              draft.personality.multiple_probability > 0
                ? `备用风格触发概率 ${(draft.personality.multiple_probability * 100).toFixed(0)}%`
                : undefined
            }
          >
            <Textarea
              rows={2}
              value={draft.personality.reply_style}
              onChange={(e) => updateDraft('personality', { reply_style: e.target.value })}
            />
          </Field>
        </div>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="群聊提示词 (group_chat_prompt)">
            <Textarea
              rows={2}
              value={draft.personality.group_chat_prompt}
              onChange={(e) => updateDraft('personality', { group_chat_prompt: e.target.value })}
            />
          </Field>
          <Field label="私聊提示词 (private_chat_prompt)">
            <Textarea
              rows={2}
              value={draft.personality.private_chat_prompt}
              onChange={(e) => updateDraft('personality', { private_chat_prompt: e.target.value })}
            />
          </Field>
        </div>
      </Card>

      {/* MaiBot-style Quick Chat Card on Basic Page */}
      <Card className="flex flex-col gap-3">
        <div className="flex items-center justify-between">
          <h3 className="m-0 text-sm font-semibold">快捷聊天控制</h3>
          <button
            type="button"
            onClick={() => onNavigateTab('chat')}
            className="text-xs font-medium text-[var(--accent)] hover:underline cursor-pointer"
          >
            前往完整聊天设置 →
          </button>
        </div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div className="flex flex-col gap-2">
            <div className="flex items-center justify-between text-xs">
              <span className="font-medium text-[var(--text-secondary)]">群聊发言频率 (talk_value)</span>
              <Badge tone="accent">{draft.reply_timing.talk_value.toFixed(2)}</Badge>
            </div>
            <input
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={draft.reply_timing.talk_value}
              onChange={(e) => updateDraft('reply_timing', { talk_value: Number(e.target.value) })}
              className="w-full accent-[var(--accent)]"
            />
            <div className="flex justify-between text-[11px] text-[var(--muted)]">
              <span>0.00（静默，仅 @/提及唤醒）</span>
              <span>1.00（正常活跃）</span>
            </div>
          </div>
          <div className="flex flex-col gap-2.5">
            <Switch
              label="提及必回复"
              checked={draft.reply_timing.mentioned_bot_reply}
              onChange={(v) => updateDraft('reply_timing', { mentioned_bot_reply: v })}
            />
            <Switch
              label="At 必回复"
              checked={draft.reply_timing.inevitable_at_reply}
              onChange={(v) => updateDraft('reply_timing', { inevitable_at_reply: v })}
            />
            <Switch
              label="暂停全部私聊回复"
              checked={draft.reply_timing.private_reply_paused}
              onChange={(v) => updateDraft('reply_timing', { private_reply_paused: v })}
            />
          </div>
        </div>
      </Card>

      {/* Quick Learning & Memory Cards */}
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <Card className="flex flex-col gap-3">
          <h3 className="m-0 text-sm font-semibold">全局学习开关</h3>
          <Switch
            label="使用表达"
            description="plan_reply 时注入当前聊天学到的表达风格"
            checked={draft.learning.use_expression}
            onChange={(v) => updateDraft('learning', { use_expression: v })}
          />
          <Switch
            label="学习表达"
            description="从聊天窗口提炼说话方式入队"
            checked={draft.learning.learn_expression}
            onChange={(v) => updateDraft('learning', { learn_expression: v })}
          />
          <Switch
            label="使用黑话"
            description="wait_events 命中群黑话时自动预注入释义"
            checked={draft.learning.use_jargon}
            onChange={(v) => updateDraft('learning', { use_jargon: v })}
          />
          <Switch
            label="学习黑话"
            description="从聊天窗口提炼群黑话与梗"
            checked={draft.learning.learn_jargon}
            onChange={(v) => updateDraft('learning', { learn_jargon: v })}
          />
        </Card>

        <Card className="flex flex-col gap-3">
          <h3 className="m-0 text-sm font-semibold">记忆快捷开关</h3>
          <Switch
            label="启用 A_Memorix 长期记忆"
            description="独立存储于 data/a-memorix/"
            checked={draft.memory.enabled}
            onChange={(v) => updateDraft('memory', { enabled: v })}
          />
          <Switch
            label="人物画像"
            description="维护与注入群友/好友人物画像特征"
            checked={draft.memory.person_profile_enabled}
            onChange={(v) => updateDraft('memory', { person_profile_enabled: v })}
          />
          <Switch
            label="自动预注入记忆"
            description="wait_events 自动附带相关记忆"
            checked={draft.memory.auto_pre_inject}
            onChange={(v) => updateDraft('memory', { auto_pre_inject: v })}
          />
          <Switch
            label="后台图记与图片向量"
            description="配合图片向量 API 建立图片记忆"
            checked={draft.memory.image_memory_enabled}
            onChange={(v) => updateDraft('memory', { image_memory_enabled: v })}
          />
        </Card>
      </div>
    </div>
  )
}
