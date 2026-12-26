import { useState } from 'react'
import { Download, Plus, Trash2, Upload } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { Badge, Button, Field, Input, Modal, Select, Textarea } from '@/components/ui/Primitives'
import type { AppConfig, PersonalityProfileConfig, SessionSummary, TalkRuleItem } from '@/types/api'
import type { UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  groupSessions: SessionSummary[]
  profileModalOpen: boolean
  onCloseProfileModal: () => void
  altStyleModalOpen: boolean
  onCloseAltStyleModal: () => void
  talkRulesModalOpen: boolean
  onCloseTalkRulesModal: () => void
  onSwitchProfile: (profileId: string) => void
}

export function BotConfigModals({
  draft,
  updateDraft,
  groupSessions,
  profileModalOpen,
  onCloseProfileModal,
  altStyleModalOpen,
  onCloseAltStyleModal,
  talkRulesModalOpen,
  onCloseTalkRulesModal,
  onSwitchProfile,
}: Props) {
  const { toast } = useApp()
  const [newProfileName, setNewProfileName] = useState('')
  const [importJsonText, setImportJsonText] = useState('')
  const [newAltStyle, setNewAltStyle] = useState('')
  const [newRuleGroupName, setNewRuleGroupName] = useState('')

  const createProfileFromCurrent = () => {
    const name = newProfileName.trim()
    if (!name) return toast('请输入人设方案名称', 'error')
    const id = `prof_${Date.now().toString(36)}`
    const profile: PersonalityProfileConfig = {
      id,
      name,
      personality: draft.personality.personality,
      behavior_style: draft.personality.behavior_style,
      reply_style: draft.personality.reply_style,
      group_chat_prompt: draft.personality.group_chat_prompt,
      private_chat_prompt: draft.personality.private_chat_prompt,
    }
    updateDraft('personality', { active_profile_id: id, profiles: [...draft.personality.profiles, profile] })
    setNewProfileName('')
    toast(`已保存人设方案「${name}」（记得点击保存设置）`, 'ok')
  }

  const importProfileJson = () => {
    try {
      const parsed = JSON.parse(importJsonText)
      const name = String(parsed.name || parsed.nickname || `导入人设_${Date.now().toString(36)}`).trim()
      const id = `prof_${Date.now().toString(36)}`
      const profile: PersonalityProfileConfig = {
        id,
        name,
        personality: String(parsed.personality || draft.personality.personality),
        behavior_style: String(parsed.behavior_style || draft.personality.behavior_style),
        reply_style: String(parsed.reply_style || draft.personality.reply_style),
        group_chat_prompt: String(parsed.group_chat_prompt || draft.personality.group_chat_prompt),
        private_chat_prompt: String(
          parsed.private_chat_prompt || parsed.private_chat_prompts || draft.personality.private_chat_prompt
        ),
      }
      updateDraft('personality', {
        active_profile_id: id,
        profiles: [...draft.personality.profiles, profile],
        personality: profile.personality,
        behavior_style: profile.behavior_style,
        reply_style: profile.reply_style,
        group_chat_prompt: profile.group_chat_prompt,
        private_chat_prompt: profile.private_chat_prompt,
      })
      setImportJsonText('')
      toast(`已导入并切换为人设「${name}」（记得点击保存设置）`, 'ok')
    } catch (err) {
      toast(`人设 JSON 格式无效：${err instanceof Error ? err.message : String(err)}`, 'error')
    }
  }

  const exportCurrentProfile = () => {
    const payload = {
      name: draft.personality.nickname,
      personality: draft.personality.personality,
      behavior_style: draft.personality.behavior_style,
      reply_style: draft.personality.reply_style,
      group_chat_prompt: draft.personality.group_chat_prompt,
      private_chat_prompts: draft.personality.private_chat_prompt,
      multiple_reply_style: draft.personality.multiple_reply_style,
      multiple_probability: draft.personality.multiple_probability,
    }
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `personality-${draft.personality.nickname || 'bot'}.json`
    a.click()
    URL.revokeObjectURL(url)
    toast('当前人设 JSON 已导出', 'ok')
  }

  const talkRuleGroups = draft.reply_timing.talk_rule_groups || {
    active_group: '默认',
    groups: [{ name: '默认', rules: [] }],
  }
  const activeRuleGroup =
    talkRuleGroups.groups.find((g) => g.name === talkRuleGroups.active_group) ||
    talkRuleGroups.groups[0] || { name: '默认', rules: [] }

  const updateActiveRuleGroupRules = (nextRules: TalkRuleItem[]) => {
    const nextGroups = talkRuleGroups.groups.map((g) =>
      g.name === activeRuleGroup.name ? { ...g, rules: nextRules } : g
    )
    updateDraft('reply_timing', {
      talk_rule_groups: { ...talkRuleGroups, groups: nextGroups },
    })
  }

  const addTalkRule = (groupId = '') => {
    const nextRule: TalkRuleItem = {
      enabled: true,
      platform: 'qq',
      chat_type: 'group',
      item_id: groupId,
      time: '00:00-23:59',
      value: 0.5,
    }
    updateActiveRuleGroupRules([...activeRuleGroup.rules, nextRule])
  }

  const addTalkRuleGroup = () => {
    const name = newRuleGroupName.trim()
    if (!name) return
    if (talkRuleGroups.groups.some((g) => g.name === name)) {
      toast(`规则组「${name}」已存在`, 'error')
      return
    }
    updateDraft('reply_timing', {
      talk_rule_groups: {
        active_group: name,
        groups: [...talkRuleGroups.groups, { name, rules: [] }],
      },
    })
    setNewRuleGroupName('')
  }

  return (
    <>
      {/* Modal: Personality Profiles & JSON Import/Export */}
      <Modal
        open={profileModalOpen}
        onClose={onCloseProfileModal}
        title="管理与导入人设方案"
        maxWidth="max-w-2xl"
        footer={
          <div className="flex w-full items-center justify-between">
            <Button size="sm" variant="secondary" onClick={exportCurrentProfile}>
              <Download className="h-3.5 w-3.5" /> 导出当前人设 JSON
            </Button>
            <Button variant="primary" onClick={onCloseProfileModal}>
              完成
            </Button>
          </div>
        }
      >
        <div className="flex flex-col gap-4">
          <div className="flex gap-2">
            <Input
              value={newProfileName}
              onChange={(e) => setNewProfileName(e.target.value)}
              placeholder="输入方案名称，保存当前编辑区人设..."
            />
            <Button variant="primary" onClick={createProfileFromCurrent}>
              <Plus className="h-4 w-4" /> 保存当前
            </Button>
          </div>

          <div className="flex flex-col gap-2">
            {draft.personality.profiles.map((p) => (
              <div
                key={p.id}
                className="flex items-center justify-between gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] px-3 py-2.5"
              >
                <div className="min-w-0">
                  <div className="flex items-center gap-2 text-sm font-medium">
                    <span>{p.name}</span>
                    {draft.personality.active_profile_id === p.id && <Badge tone="accent">当前</Badge>}
                  </div>
                  <div className="mt-0.5 truncate text-xs text-[var(--muted)]">{p.personality || '(空人设)'}</div>
                </div>
                <div className="flex items-center gap-1.5">
                  <Button size="sm" variant="secondary" onClick={() => onSwitchProfile(p.id)}>
                    载入
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() =>
                      updateDraft('personality', {
                        profiles: draft.personality.profiles.filter((x) => x.id !== p.id),
                        active_profile_id:
                          draft.personality.active_profile_id === p.id ? '' : draft.personality.active_profile_id,
                      })
                    }
                  >
                    <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                  </Button>
                </div>
              </div>
            ))}
          </div>

          <div className="border-t border-[var(--border)] pt-3 flex flex-col gap-2">
            <Field label="从 MaiBot 人设 JSON 导入">
              <Textarea
                rows={3}
                value={importJsonText}
                onChange={(e) => setImportJsonText(e.target.value)}
                placeholder='粘贴人设 JSON（如 {"name":"...","personality":"...","reply_style":"..."}）'
              />
            </Field>
            <div className="flex justify-end">
              <Button size="sm" variant="secondary" disabled={!importJsonText.trim()} onClick={importProfileJson}>
                <Upload className="h-3.5 w-3.5" /> 解析并导入
              </Button>
            </div>
          </div>
        </div>
      </Modal>

      {/* Modal: Alternate Reply Styles */}
      <Modal
        open={altStyleModalOpen}
        onClose={onCloseAltStyleModal}
        title="备用表达风格 (multiple_reply_style)"
        subtitle="每次回复按触发概率随机抽取一条临时风格注入主脑，增强回复变化感"
        footer={
          <Button variant="primary" onClick={onCloseAltStyleModal}>
            完成
          </Button>
        }
      >
        <div className="flex flex-col gap-4">
          <div className="flex flex-col gap-1.5">
            <div className="flex items-center justify-between text-xs">
              <span className="font-medium text-[var(--text-secondary)]">临时风格注入概率 (multiple_probability)</span>
              <Badge tone="accent">{(draft.personality.multiple_probability * 100).toFixed(0)}%</Badge>
            </div>
            <input
              type="range"
              min={0}
              max={1}
              step={0.05}
              value={draft.personality.multiple_probability}
              onChange={(e) => updateDraft('personality', { multiple_probability: Number(e.target.value) })}
              className="w-full accent-[var(--accent)]"
            />
          </div>

          <div className="flex gap-2">
            <Input
              value={newAltStyle}
              onChange={(e) => setNewAltStyle(e.target.value)}
              placeholder="新增一条备用表达风格（如：用 1~3 个字极简回复）..."
            />
            <Button
              variant="secondary"
              onClick={() => {
                if (!newAltStyle.trim()) return
                updateDraft('personality', {
                  multiple_reply_style: [...draft.personality.multiple_reply_style, newAltStyle.trim()],
                })
                setNewAltStyle('')
              }}
            >
              <Plus className="h-4 w-4" /> 添加
            </Button>
          </div>

          <div className="flex flex-col gap-2">
            {draft.personality.multiple_reply_style.map((st, idx) => (
              <div
                key={idx}
                className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs"
              >
                <span className="flex-1">{st}</span>
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() =>
                    updateDraft('personality', {
                      multiple_reply_style: draft.personality.multiple_reply_style.filter((_, i) => i !== idx),
                    })
                  }
                >
                  <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                </Button>
              </div>
            ))}
            {draft.personality.multiple_reply_style.length === 0 && (
              <div className="py-4 text-center text-xs text-[var(--muted)]">暂无备用表达风格</div>
            )}
          </div>
        </div>
      </Modal>

      {/* Modal: Dynamic Talk Frequency Rule Groups */}
      <Modal
        open={talkRulesModalOpen}
        onClose={onCloseTalkRulesModal}
        title="动态发言频率规则组 (talk_rule_groups)"
        subtitle="按群聊和时间段覆盖默认发言频率；时间支持 * 全天或 HH:MM-HH:MM（支持跨午夜如 23:00-02:00）"
        maxWidth="max-w-3xl"
        footer={
          <Button variant="primary" onClick={onCloseTalkRulesModal}>
            完成（记得点右上角保存设置）
          </Button>
        }
      >
        <div className="flex flex-col gap-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="text-xs font-medium text-[var(--text-secondary)]">当前规则组：</span>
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
                    {g.name}
                  </option>
                ))}
              </Select>
            </div>
            <div className="flex items-center gap-2">
              <Input
                className="w-36 py-1 text-xs"
                value={newRuleGroupName}
                onChange={(e) => setNewRuleGroupName(e.target.value)}
                placeholder="新建规则组名..."
              />
              <Button size="sm" variant="secondary" onClick={addTalkRuleGroup}>
                <Plus className="h-3.5 w-3.5" /> 新建组
              </Button>
            </div>
          </div>

          <div className="flex flex-col gap-2">
            {activeRuleGroup.rules.map((rule, idx) => (
              <div
                key={idx}
                className="grid grid-cols-1 items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 sm:grid-cols-[auto_1fr_130px_110px_auto]"
              >
                <input
                  type="checkbox"
                  checked={rule.enabled}
                  onChange={(e) =>
                    updateActiveRuleGroupRules(
                      activeRuleGroup.rules.map((r, i) => (i === idx ? { ...r, enabled: e.target.checked } : r))
                    )
                  }
                />
                <Input
                  className="py-1 text-xs"
                  value={rule.item_id}
                  onChange={(e) =>
                    updateActiveRuleGroupRules(
                      activeRuleGroup.rules.map((r, i) => (i === idx ? { ...r, item_id: e.target.value } : r))
                    )
                  }
                  placeholder="群号（留空或 * 匹配全部群）"
                />
                <Input
                  className="py-1 font-mono text-xs"
                  value={rule.time}
                  onChange={(e) =>
                    updateActiveRuleGroupRules(
                      activeRuleGroup.rules.map((r, i) => (i === idx ? { ...r, time: e.target.value } : r))
                    )
                  }
                  placeholder="23:00-02:00"
                />
                <Input
                  type="number"
                  step={0.05}
                  min={0}
                  max={1}
                  className="py-1 font-mono text-xs"
                  value={rule.value}
                  onChange={(e) =>
                    updateActiveRuleGroupRules(
                      activeRuleGroup.rules.map((r, i) =>
                        i === idx ? { ...r, value: Math.max(0, Math.min(1, Number(e.target.value))) } : r
                      )
                    )
                  }
                />
                <Button
                  size="sm"
                  variant="ghost"
                  onClick={() => updateActiveRuleGroupRules(activeRuleGroup.rules.filter((_, i) => i !== idx))}
                >
                  <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                </Button>
              </div>
            ))}
            {activeRuleGroup.rules.length === 0 && (
              <div className="rounded-xl border border-dashed border-[var(--border)] py-6 text-center text-xs text-[var(--muted)]">
                该规则组暂无规则
              </div>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <Button size="sm" variant="primary" onClick={() => addTalkRule('')}>
              <Plus className="h-3.5 w-3.5" /> 新增规则
            </Button>
            {groupSessions.length > 0 && (
              <Select
                className="w-56 py-1 text-xs"
                value=""
                onChange={(e) => {
                  if (e.target.value) addTalkRule(e.target.value)
                }}
              >
                <option value="">+ 按已知群聊快速添加规则...</option>
                {groupSessions.map((g) => (
                  <option key={g.session_id} value={g.target_id}>
                    {g.display_name} ({g.target_id})
                  </option>
                ))}
              </Select>
            )}
          </div>
        </div>
      </Modal>
    </>
  )
}
