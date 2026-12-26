import { Plus, Sparkles, Trash2 } from 'lucide-react'
import { Badge, Button, Card, Field, FolderTabs, Input, Select, Switch, Textarea } from '@/components/ui/Primitives'
import type { AppConfig, AttentionDriftConfig, SessionSummary } from '@/types/api'
import {
  ANCHOR_POLICY_OPTIONS,
  DEBOUNCE_OPTIONS,
  DRIFT_LEVEL_OPTIONS,
  QUOTE_OPTIONS,
  REACTION_STYLE_OPTIONS,
  SegmentedChoice,
  type UpdateDraftFn,
} from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  chatSubTab: 'group' | 'private'
  setChatSubTab: (next: 'group' | 'private') => void
  groupSessions: SessionSummary[]
  privateSessions: SessionSummary[]
  resolveSessionName: (sid: string) => string
  setChatCustomPrompt: (sessionId: string, promptText: string) => void
  setPrivatePauseOverride: (sessionId: string, paused: 'inherit' | 'on' | 'off') => void
  onOpenTalkRulesModal: () => void
  newLwPrivateId: string
  setNewLwPrivateId: (value: string) => void
  newPromptSid: string
  setNewPromptSid: (value: string) => void
  newPromptText: string
  setNewPromptText: (value: string) => void
}

export function ChatTab({
  draft,
  updateDraft,
  chatSubTab,
  setChatSubTab,
  groupSessions,
  privateSessions,
  resolveSessionName,
  setChatCustomPrompt,
  setPrivatePauseOverride,
  onOpenTalkRulesModal,
  newLwPrivateId,
  setNewLwPrivateId,
  newPromptSid,
  setNewPromptSid,
  newPromptText,
  setNewPromptText,
}: Props) {

  const updateAttentionDrift = (
    which: 'group_attention_drift' | 'private_attention_drift',
    patch: Partial<AttentionDriftConfig>
  ) => {
    updateDraft('reply_timing', {
      [which]: { ...draft.reply_timing[which], ...patch },
    })
  }

  const talkRuleGroups = draft.reply_timing.talk_rule_groups || {
    active_group: '默认',
    groups: [{ name: '默认', rules: [] }],
  }
  const activeRuleGroup =
    talkRuleGroups.groups.find((g) => g.name === talkRuleGroups.active_group) ||
    talkRuleGroups.groups[0] || { name: '默认', rules: [] }

  const privateOverrideEntries = Object.entries(draft.chat_overrides || {}).filter(
    ([sid, ov]) => sid.includes(':private:') && ov.paused !== 'inherit'
  )

  const activeGroupDebounceDesc =
    DEBOUNCE_OPTIONS.find((o) => o.value === draft.reply_timing.group_debounce_mode)?.desc || ''
  const activePrivateDebounceDesc =
    DEBOUNCE_OPTIONS.find((o) => o.value === draft.reply_timing.private_debounce_mode)?.desc || ''

  return (
    <div className="flex flex-col gap-4">
      <FolderTabs
        active={chatSubTab}
        onChange={setChatSubTab}
        tabs={[
          { id: 'group', label: '群聊' },
          { id: 'private', label: '私聊' },
        ]}
      />

      {chatSubTab === 'group' ? (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {/* Left Column: 回复节奏 + 空闲退避 */}
          <div className="flex flex-col gap-4">
            <Card className="flex flex-col gap-4">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">回复节奏</h3>

              <Field label="上下文消息条数 (max_context_size)" hint="群聊拉取历史上下文的默认条数">
                <Input
                  type="number"
                  min={5}
                  max={200}
                  value={draft.reply_timing.max_context_size}
                  onChange={(e) =>
                    updateDraft('reply_timing', { max_context_size: Math.max(5, Number(e.target.value) || 50) })
                  }
                />
              </Field>

              <div className="flex flex-col gap-1.5">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-medium text-[var(--text-secondary)]">
                    总体发言频率 (talk_value)
                  </span>
                  <div className="flex items-center gap-2">
                    <Input
                      type="number"
                      step={0.05}
                      min={0}
                      max={1}
                      className="w-20 py-1 text-center font-mono text-xs"
                      value={draft.reply_timing.talk_value}
                      onChange={(e) =>
                        updateDraft('reply_timing', {
                          talk_value: Math.max(0, Math.min(1, Number(e.target.value))),
                        })
                      }
                    />
                  </div>
                </div>
                <input
                  type="range"
                  min={0}
                  max={1}
                  step={0.01}
                  value={draft.reply_timing.talk_value}
                  onChange={(e) => updateDraft('reply_timing', { talk_value: Number(e.target.value) })}
                  className="w-full accent-[var(--accent)]"
                />
                <div className="text-[11px] text-[var(--muted)]">
                  越小越安静；设为 0 时群聊不主动发言（仍可由下方 @ / 提及必回复唤醒），动态规则可按群和时间段覆盖此值。
                </div>
              </div>

              <Field label="消息防抖" hint={activeGroupDebounceDesc}>
                <SegmentedChoice
                  options={DEBOUNCE_OPTIONS}
                  value={draft.reply_timing.group_debounce_mode}
                  onChange={(v) => updateDraft('reply_timing', { group_debounce_mode: v })}
                />
              </Field>

              <Field label="引用频率" hint="决定 plan_reply 推荐是否引用目标消息">
                <SegmentedChoice
                  options={QUOTE_OPTIONS}
                  value={draft.reply_timing.group_quote_frequency}
                  onChange={(v) => updateDraft('reply_timing', { group_quote_frequency: v })}
                />
              </Field>
            </Card>

            {/* Idle No-Action Backoff */}
            <Card className="flex flex-col gap-3.5">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
                <h3 className="m-0 text-sm font-semibold">空闲退避 (no_action_backoff)</h3>
                <Switch
                  checked={draft.reply_timing.no_action_backoff_enabled}
                  onChange={(v) => updateDraft('reply_timing', { no_action_backoff_enabled: v })}
                />
              </div>
              <p className="m-0 text-xs text-[var(--muted)]">
                主脑连续决定沉默（silence）时按指数拉长下次唤醒间隔，减少水群频繁唤醒消耗；被 @ / 提及或新消息达到绕过条数时立即唤醒。
              </p>
              {draft.reply_timing.no_action_backoff_enabled && (
                <div className="grid grid-cols-2 gap-3">
                  <Field label="退避基准（秒）">
                    <Input
                      type="number"
                      min={1}
                      max={300}
                      value={draft.reply_timing.no_action_backoff_base_seconds}
                      onChange={(e) =>
                        updateDraft('reply_timing', {
                          no_action_backoff_base_seconds: Math.max(1, Number(e.target.value) || 10),
                        })
                      }
                    />
                  </Field>
                  <Field label="退避上限（秒）">
                    <Input
                      type="number"
                      min={5}
                      max={1800}
                      value={draft.reply_timing.no_action_backoff_cap_seconds}
                      onChange={(e) =>
                        updateDraft('reply_timing', {
                          no_action_backoff_cap_seconds: Math.max(5, Number(e.target.value) || 120),
                        })
                      }
                    />
                  </Field>
                  <Field label="连续沉默起算次数">
                    <Input
                      type="number"
                      min={1}
                      max={20}
                      value={draft.reply_timing.no_action_backoff_start_count}
                      onChange={(e) =>
                        updateDraft('reply_timing', {
                          no_action_backoff_start_count: Math.max(1, Number(e.target.value) || 2),
                        })
                      }
                    />
                  </Field>
                  <Field label="新消息绕过条数 (0=关闭)">
                    <Input
                      type="number"
                      min={0}
                      max={50}
                      value={draft.reply_timing.no_action_backoff_bypass_pending_count}
                      onChange={(e) =>
                        updateDraft('reply_timing', {
                          no_action_backoff_bypass_pending_count: Math.max(0, Number(e.target.value) || 0),
                        })
                      }
                    />
                  </Field>
                </div>
              )}
            </Card>
          </div>

          {/* Right Column: 触发回复 + 动态发言规则 + 注意力漂移 + 单群额外 Prompt */}
          <div className="flex flex-col gap-4">
            <Card className="flex flex-col gap-3.5">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">触发回复</h3>
              <Switch
                label="提及必回复 (mentioned_bot_reply)"
                description="消息中提到机器人昵称或别名时优先唤醒并提示主脑回复"
                checked={draft.reply_timing.mentioned_bot_reply}
                onChange={(v) => updateDraft('reply_timing', { mentioned_bot_reply: v })}
              />
              <Switch
                label="At 必回复 (inevitable_at_reply)"
                description="被 @ 时绕过 0 频率静默限制，优先提醒主脑回复"
                checked={draft.reply_timing.inevitable_at_reply}
                onChange={(v) => updateDraft('reply_timing', { inevitable_at_reply: v })}
              />
              <Switch
                label="允许回复时 @ 对方 (enable_reply_at)"
                description="允许主脑在首条气泡开头 @ 目标群友"
                checked={draft.reply_timing.enable_reply_at}
                onChange={(v) => updateDraft('reply_timing', { enable_reply_at: v })}
              />
              <Switch
                label="创造模式 (creative_mode)"
                description="轻量提示项：在不偏离人设与事实前提下增强表达变化，不增加额外 LLM 调用"
                checked={draft.reply_timing.creative_mode ?? false}
                onChange={(v) => updateDraft('reply_timing', { creative_mode: v })}
              />
            </Card>

            <Card className="flex flex-col gap-3">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
                <h3 className="m-0 text-sm font-semibold">动态发言规则</h3>
                <Button size="sm" variant="primary" onClick={onOpenTalkRulesModal}>
                  配置动态规则 ({activeRuleGroup.rules.length})
                </Button>
              </div>
              <div className="flex items-center justify-between gap-2 text-xs">
                <span className="text-[var(--muted)]">当前生效规则组：</span>
                <Select
                  className="w-40 py-1 text-xs"
                  value={talkRuleGroups.active_group}
                  onChange={(e) =>
                    updateDraft('reply_timing', {
                      talk_rule_groups: { ...talkRuleGroups, active_group: e.target.value },
                    })
                  }
                >
                  {talkRuleGroups.groups.map((g) => (
                    <option key={g.name} value={g.name}>
                      {g.name}（{g.rules.length} 条）
                    </option>
                  ))}
                </Select>
              </div>
              {activeRuleGroup.rules.length > 0 ? (
                <div className="flex flex-col gap-1.5">
                  {activeRuleGroup.rules.slice(0, 4).map((r, idx) => (
                    <div
                      key={idx}
                      className="flex items-center justify-between rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2.5 py-1.5 text-xs"
                    >
                      <span className="truncate">
                        {r.item_id ? resolveSessionName(`qq:group:${r.item_id}`) : '全部群'} ·{' '}
                        <span className="font-mono text-[var(--muted)]">{r.time || '*'}</span>
                      </span>
                      <div className="flex items-center gap-1.5">
                        <Badge tone={r.enabled ? 'accent' : 'default'}>频率 {r.value}</Badge>
                      </div>
                    </div>
                  ))}
                </div>
              ) : (
                <p className="m-0 text-xs text-[var(--muted)]">
                  暂无按群/时间段覆盖规则，当前所有群均沿用左侧总体发言频率 {draft.reply_timing.talk_value.toFixed(2)}。
                </p>
              )}
            </Card>

            {/* Group Attention Drift */}
            <Card className="flex flex-col gap-3">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
                <div className="flex items-center gap-1.5">
                  <Sparkles className="h-4 w-4 text-[var(--accent)]" />
                  <h3 className="m-0 text-sm font-semibold">群聊注意力漂移</h3>
                </div>
                <Switch
                  checked={draft.reply_timing.group_attention_drift.enabled}
                  onChange={(v) => updateAttentionDrift('group_attention_drift', { enabled: v })}
                />
              </div>
              <p className="m-0 text-xs text-[var(--muted)]">
                开启后向主脑注入联想与短反应风格指引，更容易接住有趣新梗并保持上下文连贯。
              </p>
              {draft.reply_timing.group_attention_drift.enabled && (
                <div className="flex flex-col gap-2.5">
                  <Field label="漂移档位">
                    <SegmentedChoice
                      options={DRIFT_LEVEL_OPTIONS}
                      value={draft.reply_timing.group_attention_drift.drift_level}
                      onChange={(v) => updateAttentionDrift('group_attention_drift', { drift_level: v })}
                    />
                  </Field>
                  <Field label="回钩策略">
                    <SegmentedChoice
                      options={ANCHOR_POLICY_OPTIONS}
                      value={draft.reply_timing.group_attention_drift.anchor_policy}
                      onChange={(v) => updateAttentionDrift('group_attention_drift', { anchor_policy: v })}
                    />
                  </Field>
                  <Field label="短反应风格">
                    <SegmentedChoice
                      options={REACTION_STYLE_OPTIONS}
                      value={draft.reply_timing.group_attention_drift.reaction_style}
                      onChange={(v) => updateAttentionDrift('group_attention_drift', { reaction_style: v })}
                    />
                  </Field>
                </div>
              )}
            </Card>

            {/* Group Extra Prompts */}
            <Card className="flex flex-col gap-3">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">单群额外 Prompt</h3>
              {Object.entries(draft.personality.chat_prompts || {})
                .filter(([sid]) => sid.includes(':group:'))
                .map(([sid, pr]) => (
                  <div
                    key={sid}
                    className="flex flex-col gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-medium">{resolveSessionName(sid)}</span>
                      <Button size="sm" variant="ghost" onClick={() => setChatCustomPrompt(sid, '')}>
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                    <Textarea
                      rows={2}
                      value={pr}
                      onChange={(e) => setChatCustomPrompt(sid, e.target.value)}
                    />
                  </div>
                ))}
              <div className="flex flex-col gap-2">
                <div className="flex gap-2">
                  {groupSessions.length > 0 ? (
                    <Select
                      className="flex-1 text-xs"
                      value={newPromptSid}
                      onChange={(e) => setNewPromptSid(e.target.value)}
                    >
                      <option value="">选择群聊添加额外 Prompt...</option>
                      {groupSessions.map((g) => (
                        <option key={g.session_id} value={g.session_id}>
                          {g.display_name} ({g.target_id})
                        </option>
                      ))}
                    </Select>
                  ) : (
                    <Input
                      className="flex-1 text-xs"
                      value={newPromptSid}
                      onChange={(e) => setNewPromptSid(e.target.value)}
                      placeholder="输入 qq:group:群号"
                    />
                  )}
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={!newPromptSid.trim() || !newPromptText.trim()}
                    onClick={() => {
                      setChatCustomPrompt(newPromptSid.trim(), newPromptText.trim())
                      setNewPromptSid('')
                      setNewPromptText('')
                    }}
                  >
                    <Plus className="h-3.5 w-3.5" /> 添加
                  </Button>
                </div>
                <Input
                  className="text-xs"
                  value={newPromptText}
                  onChange={(e) => setNewPromptText(e.target.value)}
                  placeholder="输入该群的补充提示词（例如：该群偏技术讨论，少玩梗）..."
                />
              </div>
            </Card>
          </div>
        </div>
      ) : (
        /* Private Chat 2-Column Layout */
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          <div className="flex flex-col gap-4">
            <Card className="flex flex-col gap-4">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">回复节奏</h3>
              <Field label="上下文消息条数 (max_private_context_size)" hint="私聊默认参考的历史消息数">
                <Input
                  type="number"
                  min={5}
                  max={200}
                  value={draft.reply_timing.max_private_context_size}
                  onChange={(e) =>
                    updateDraft('reply_timing', {
                      max_private_context_size: Math.max(5, Number(e.target.value) || 75),
                    })
                  }
                />
              </Field>
              <Field label="消息防抖" hint={activePrivateDebounceDesc}>
                <SegmentedChoice
                  options={DEBOUNCE_OPTIONS}
                  value={draft.reply_timing.private_debounce_mode}
                  onChange={(v) => updateDraft('reply_timing', { private_debounce_mode: v })}
                />
              </Field>
              <Field label="引用频率">
                <SegmentedChoice
                  options={QUOTE_OPTIONS}
                  value={draft.reply_timing.private_quote_frequency}
                  onChange={(v) => updateDraft('reply_timing', { private_quote_frequency: v })}
                />
              </Field>
            </Card>

            {/* Private Attention Drift */}
            <Card className="flex flex-col gap-3">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
                <div className="flex items-center gap-1.5">
                  <Sparkles className="h-4 w-4 text-[var(--accent)]" />
                  <h3 className="m-0 text-sm font-semibold">私聊注意力漂移</h3>
                </div>
                <Switch
                  checked={draft.reply_timing.private_attention_drift.enabled}
                  onChange={(v) => updateAttentionDrift('private_attention_drift', { enabled: v })}
                />
              </div>
              {draft.reply_timing.private_attention_drift.enabled && (
                <div className="flex flex-col gap-2.5">
                  <Field label="漂移档位">
                    <SegmentedChoice
                      options={DRIFT_LEVEL_OPTIONS}
                      value={draft.reply_timing.private_attention_drift.drift_level}
                      onChange={(v) => updateAttentionDrift('private_attention_drift', { drift_level: v })}
                    />
                  </Field>
                  <Field label="回钩策略">
                    <SegmentedChoice
                      options={ANCHOR_POLICY_OPTIONS}
                      value={draft.reply_timing.private_attention_drift.anchor_policy}
                      onChange={(v) => updateAttentionDrift('private_attention_drift', { anchor_policy: v })}
                    />
                  </Field>
                  <Field label="短反应风格">
                    <SegmentedChoice
                      options={REACTION_STYLE_OPTIONS}
                      value={draft.reply_timing.private_attention_drift.reaction_style}
                      onChange={(v) => updateAttentionDrift('private_attention_drift', { reaction_style: v })}
                    />
                  </Field>
                </div>
              )}
            </Card>
          </div>

          <div className="flex flex-col gap-4">
            <Card className="flex flex-col gap-3.5">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
                <h3 className="m-0 text-sm font-semibold">暂停回复</h3>
                <Switch
                  checked={draft.reply_timing.private_reply_paused}
                  onChange={(v) => updateDraft('reply_timing', { private_reply_paused: v })}
                />
              </div>
              <p className="m-0 text-xs text-[var(--muted)]">
                开启总开关后，所有私聊仅落库维护历史、不派发给主脑；可在下方为单个好友设置例外覆盖。
              </p>

              <div className="flex flex-col gap-2">
                {privateOverrideEntries.map(([sid, ov]) => (
                  <div
                    key={sid}
                    className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
                  >
                    <span className="truncate font-medium">{resolveSessionName(sid)}</span>
                    <div className="flex items-center gap-2">
                      <Badge tone={ov.paused === 'on' ? 'danger' : 'ok'}>
                        {ov.paused === 'on' ? '单独暂停' : '单独允许'}
                      </Badge>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => setPrivatePauseOverride(sid, ov.paused === 'on' ? 'off' : 'on')}
                      >
                        切换
                      </Button>
                      <Button size="sm" variant="ghost" onClick={() => setPrivatePauseOverride(sid, 'inherit')}>
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                  </div>
                ))}
                {privateOverrideEntries.length === 0 && (
                  <div className="rounded-lg border border-dashed border-[var(--border)] py-4 text-center text-xs text-[var(--muted)]">
                    暂无单个私聊例外规则
                  </div>
                )}
              </div>

              {privateSessions.length > 0 && (
                <Field label="为好友添加单独暂停/允许规则">
                  <Select
                    value=""
                    onChange={(e) => {
                      if (e.target.value) {
                        setPrivatePauseOverride(
                          e.target.value,
                          draft.reply_timing.private_reply_paused ? 'off' : 'on'
                        )
                      }
                    }}
                  >
                    <option value="">+ 选择私聊好友添加覆盖规则...</option>
                    {privateSessions.map((s) => (
                      <option key={s.session_id} value={s.session_id}>
                        {s.display_name} ({s.target_id})
                      </option>
                    ))}
                  </Select>
                </Field>
              )}
            </Card>

            {/* Lightweight Private Chats */}
            <Card className="flex flex-col gap-3">
              <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
                <h3 className="m-0 text-sm font-semibold">轻量化私聊 (lightweight_private_chats)</h3>
                <Badge tone="default">{(draft.reply_timing.lightweight_private_chats || []).length} 条</Badge>
              </div>
              <p className="m-0 text-xs text-[var(--muted)]">
                命中的私聊将跳过 wait_events 自动记忆/画像/黑话/表达预注入，并标记 lightweight_mode=true，以降低日常私聊 token 开销（仍可手动调用工具查记忆）。
              </p>
              <div className="flex flex-col gap-1.5">
                {(draft.reply_timing.lightweight_private_chats || []).map((rule, idx) => {
                  const sid = `${rule.platform || 'qq'}:private:${rule.item_id}`
                  return (
                    <div
                      key={`${sid}-${idx}`}
                      className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-1.5 text-xs"
                    >
                      <span className="truncate font-medium">
                        {rule.item_id === '*' ? '全部私聊 (*)' : resolveSessionName(sid)}
                      </span>
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() =>
                          updateDraft('reply_timing', {
                            lightweight_private_chats: (draft.reply_timing.lightweight_private_chats || []).filter(
                              (_, i) => i !== idx
                            ),
                          })
                        }
                      >
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                  )
                })}
                {(draft.reply_timing.lightweight_private_chats || []).length === 0 && (
                  <div className="rounded-lg border border-dashed border-[var(--border)] py-3 text-center text-xs text-[var(--muted)]">
                    暂未配置轻量化私聊
                  </div>
                )}
              </div>
              <div className="flex gap-2">
                {privateSessions.length > 0 ? (
                  <Select
                    className="flex-1 text-xs"
                    value={newLwPrivateId}
                    onChange={(e) => setNewLwPrivateId(e.target.value)}
                  >
                    <option value="">选择私聊好友或输入 QQ 号...</option>
                    <option value="*">全部私聊 (*)</option>
                    {privateSessions.map((s) => (
                      <option key={s.session_id} value={s.target_id}>
                        {s.display_name} ({s.target_id})
                      </option>
                    ))}
                  </Select>
                ) : (
                  <Input
                    className="flex-1 text-xs"
                    value={newLwPrivateId}
                    onChange={(e) => setNewLwPrivateId(e.target.value)}
                    placeholder="输入 QQ 号或 *"
                  />
                )}
                <Button
                  size="sm"
                  variant="secondary"
                  disabled={!newLwPrivateId.trim()}
                  onClick={() => {
                    const tid = newLwPrivateId.trim()
                    const cur = draft.reply_timing.lightweight_private_chats || []
                    if (!cur.some((r) => r.item_id === tid)) {
                      updateDraft('reply_timing', {
                        lightweight_private_chats: [
                          ...cur,
                          { platform: 'qq', chat_type: 'private', item_id: tid },
                        ],
                      })
                    }
                    setNewLwPrivateId('')
                  }}
                >
                  <Plus className="h-3.5 w-3.5" /> 添加
                </Button>
              </div>
            </Card>

            {/* Private Extra Prompts */}
            <Card className="flex flex-col gap-3">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">单个私聊额外 Prompt</h3>
              {Object.entries(draft.personality.chat_prompts || {})
                .filter(([sid]) => sid.includes(':private:'))
                .map(([sid, pr]) => (
                  <div
                    key={sid}
                    className="flex flex-col gap-1.5 rounded-lg border border-[var(--border)] bg-[var(--bg)] p-2.5 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-medium">{resolveSessionName(sid)}</span>
                      <Button size="sm" variant="ghost" onClick={() => setChatCustomPrompt(sid, '')}>
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                    <Textarea
                      rows={2}
                      value={pr}
                      onChange={(e) => setChatCustomPrompt(sid, e.target.value)}
                    />
                  </div>
                ))}
              <div className="flex flex-col gap-2">
                <div className="flex gap-2">
                  {privateSessions.length > 0 ? (
                    <Select
                      className="flex-1 text-xs"
                      value={newPromptSid}
                      onChange={(e) => setNewPromptSid(e.target.value)}
                    >
                      <option value="">选择私聊好友添加额外 Prompt...</option>
                      {privateSessions.map((s) => (
                        <option key={s.session_id} value={s.session_id}>
                          {s.display_name} ({s.target_id})
                        </option>
                      ))}
                    </Select>
                  ) : (
                    <Input
                      className="flex-1 text-xs"
                      value={newPromptSid}
                      onChange={(e) => setNewPromptSid(e.target.value)}
                      placeholder="输入 qq:private:QQ号"
                    />
                  )}
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={!newPromptSid.trim() || !newPromptText.trim()}
                    onClick={() => {
                      setChatCustomPrompt(newPromptSid.trim(), newPromptText.trim())
                      setNewPromptSid('')
                      setNewPromptText('')
                    }}
                  >
                    <Plus className="h-3.5 w-3.5" /> 添加
                  </Button>
                </div>
                <Input
                  className="text-xs"
                  value={newPromptText}
                  onChange={(e) => setNewPromptText(e.target.value)}
                  placeholder="输入针对该好友的补充要求..."
                />
              </div>
            </Card>
          </div>
        </div>
      )}
    </div>
  )
}
