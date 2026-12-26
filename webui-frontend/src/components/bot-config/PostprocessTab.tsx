import { Plus, Trash2 } from 'lucide-react'
import { splitCsv } from '@/lib/api'
import { Badge, Button, Card, Field, Input, Switch, Textarea } from '@/components/ui/Primitives'
import type { AppConfig, KeywordReactionRule, TypoMode } from '@/types/api'
import { SegmentedChoice, splitLines, type UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  advancedVisible: boolean
  banWordsText: string
  setBanWordsText: (value: string) => void
  banRegexText: string
  setBanRegexText: (value: string) => void
  regexErrors: string[]
}

const DEFAULT_ANTI_SLOP = {
  enabled: true,
  radar_enabled: true,
  radar_inject_enabled: true,
  window_turns: 20,
  min_turns_before_inject: 8,
  cooldown_turns: 6,
  max_injections_per_window: 3,
  opener_judge_threshold: 4,
  intensifier_frame_threshold: 4,
  tail_hook_threshold: 4,
  casual_3plus_ratio_threshold: 0.38,
  triad_threshold: 3,
  posture_sampling_rate: 0.0,
  expr_exposure_decay_enabled: true,
  expr_min_similarity: 0.32,
  expr_cliche_filter_enabled: true,
  suppress_expr_on_posture: true,
}

export function PostprocessTab({
  draft,
  updateDraft,
  advancedVisible,
  banWordsText,
  setBanWordsText,
  banRegexText,
  setBanRegexText,
  regexErrors,
}: Props) {
  const antiSlop = { ...DEFAULT_ANTI_SLOP, ...(draft.post_process.anti_slop || {}) }
  const patchAntiSlop = (patch: Partial<typeof DEFAULT_ANTI_SLOP>) =>
    updateDraft('post_process', { anti_slop: { ...antiSlop, ...patch } })

  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-col gap-4">
        <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
          <h3 className="m-0 text-sm font-semibold">消息过滤（收消息时直接拦截，不唤醒主脑、不入学习库）</h3>
          <Badge tone="default">
            屏蔽词 {splitLines(banWordsText).length} · 正则 {splitLines(banRegexText).length}
          </Badge>
        </div>
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <Field label="屏蔽词列表 (ban_words，每行一个)" hint="不区分大小写，消息正文包含任意词条即拦截">
            <Textarea
              rows={4}
              value={banWordsText}
              onChange={(e) => setBanWordsText(e.target.value)}
              placeholder={'加群领福利\n代充折扣'}
            />
          </Field>
          <Field label="正则屏蔽规则 (ban_msgs_regex，每行一条)" hint="支持标准正则，保存前自动校验语法">
            <Textarea
              rows={4}
              className="font-mono text-xs"
              value={banRegexText}
              onChange={(e) => setBanRegexText(e.target.value)}
              placeholder={'^/(签到|抽卡)\nhttps?://spam\\.example\\.com'}
            />
          </Field>
        </div>
        {regexErrors.length > 0 && (
          <div className="rounded-lg border border-[var(--danger)]/40 bg-[var(--danger)]/10 px-3 py-2 text-xs text-[var(--danger)]">
            {regexErrors.map((e) => (
              <div key={e}>{e}</div>
            ))}
          </div>
        )}
      </Card>

      <Card className="flex flex-col gap-4">
        <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">回复后处理与自动拆句</h3>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <Switch
            label="启用回复后处理"
            checked={draft.post_process.enable_post_process}
            onChange={(v) => updateDraft('post_process', { enable_post_process: v })}
          />
          <Switch
            label="启用草稿泄漏护栏"
            description="拦截未闭合思考草稿发到 QQ"
            checked={draft.post_process.enable_draft_guard}
            onChange={(v) => updateDraft('post_process', { enable_draft_guard: v })}
          />
          <Switch
            label="启用 Gemini 思考块护栏"
            checked={draft.post_process.enable_gemini_guard}
            onChange={(v) => updateDraft('post_process', { enable_gemini_guard: v })}
          />
          <Switch
            label="去除中文括号旁白"
            checked={draft.post_process.remove_bracket_content}
            onChange={(v) => updateDraft('post_process', { remove_bracket_content: v })}
          />
          <Switch
            label="启用自动拆句气泡"
            checked={draft.post_process.splitter_enable}
            onChange={(v) => updateDraft('post_process', { splitter_enable: v })}
          />
          <Switch
            label="保护颜文字不被拆断"
            checked={draft.post_process.enable_kaomoji_protection}
            onChange={(v) => updateDraft('post_process', { enable_kaomoji_protection: v })}
          />
          {advancedVisible && (
            <Switch
              label="超长文本整体返回不强拆"
              checked={draft.post_process.enable_overflow_return_all}
              onChange={(v) => updateDraft('post_process', { enable_overflow_return_all: v })}
            />
          )}
        </div>

        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="最大气泡数 (max_split_num)">
            <Input
              type="number"
              min={1}
              max={10}
              value={draft.post_process.max_split_num}
              onChange={(e) => updateDraft('post_process', { max_split_num: Number(e.target.value) || 4 })}
            />
          </Field>
          <Field label="最大句数 (max_sentence_num)">
            <Input
              type="number"
              min={1}
              max={32}
              value={draft.post_process.max_sentence_num}
              onChange={(e) => updateDraft('post_process', { max_sentence_num: Number(e.target.value) || 8 })}
            />
          </Field>
          <Field label="最大字符数 (max_length)">
            <Input
              type="number"
              min={32}
              max={4096}
              value={draft.post_process.max_length}
              onChange={(e) => updateDraft('post_process', { max_length: Number(e.target.value) || 512 })}
            />
          </Field>
          <Field label="打字速度倍率 (0 = 无延迟)">
            <Input
              type="number"
              step={0.1}
              min={0}
              max={5}
              value={draft.post_process.typing_speed}
              onChange={(e) => updateDraft('post_process', { typing_speed: Number(e.target.value) })}
            />
          </Field>
        </div>
      </Card>

      {/* Chinese Typo */}
      <Card className="flex flex-col gap-4">
        <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
          <div>
            <h3 className="m-0 text-sm font-semibold">拟真中文错字与撤回式纠正 (chinese_typo)</h3>
            <p className="mt-0.5 mb-0 text-xs text-[var(--muted)]">
              对齐 MaiBot 内置 chinese_typo：按概率在回复中引入同音/近音错字或词表替换，并可紧跟一条引用纠错气泡。
            </p>
          </div>
          <Switch
            checked={draft.post_process.typo?.enabled ?? false}
            onChange={(v) =>
              updateDraft('post_process', {
                typo: {
                  ...(draft.post_process.typo || {
                    enabled: false,
                    mode: 'rule',
                    error_rate: 0.01,
                    min_freq: 9,
                    tone_error_rate: 0.1,
                    word_replace_rate: 0.006,
                  }),
                  enabled: v,
                },
              })
            }
          />
        </div>
        {(draft.post_process.typo?.enabled ?? false) && (
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <Field label="生成模式 (mode)">
              <SegmentedChoice
                options={[
                  { value: 'rule' as TypoMode, label: '拼音规则' },
                  { value: 'dictionary' as TypoMode, label: '词表替换' },
                ]}
                value={draft.post_process.typo?.mode || 'rule'}
                onChange={(v) =>
                  updateDraft('post_process', {
                    typo: { ...draft.post_process.typo, mode: v },
                  })
                }
              />
            </Field>
            <Field label="单字替换率 (error_rate)">
              <Input
                type="number"
                step={0.005}
                min={0}
                max={0.5}
                value={draft.post_process.typo?.error_rate ?? 0.01}
                onChange={(e) =>
                  updateDraft('post_process', {
                    typo: { ...draft.post_process.typo, error_rate: Math.max(0, Math.min(0.5, Number(e.target.value))) },
                  })
                }
              />
            </Field>
            <Field label="常用字门槛 (min_freq)">
              <Input
                type="number"
                min={1}
                max={20}
                value={draft.post_process.typo?.min_freq ?? 9}
                onChange={(e) =>
                  updateDraft('post_process', {
                    typo: { ...draft.post_process.typo, min_freq: Math.max(1, Number(e.target.value) || 9) },
                  })
                }
              />
            </Field>
            <Field label="声调错率 (tone_error_rate)">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.post_process.typo?.tone_error_rate ?? 0.1}
                onChange={(e) =>
                  updateDraft('post_process', {
                    typo: { ...draft.post_process.typo, tone_error_rate: Math.max(0, Math.min(1, Number(e.target.value))) },
                  })
                }
              />
            </Field>
            <Field label="整词错率 (word_replace_rate)">
              <Input
                type="number"
                step={0.002}
                min={0}
                max={0.5}
                value={draft.post_process.typo?.word_replace_rate ?? 0.006}
                onChange={(e) =>
                  updateDraft('post_process', {
                    typo: { ...draft.post_process.typo, word_replace_rate: Math.max(0, Math.min(0.5, Number(e.target.value))) },
                  })
                }
              />
            </Field>
          </div>
        )}
      </Card>

      {/* Dynamic Anti-Slop & Pragmatic Jump Expression */}
      <Card className="flex flex-col gap-4">
        <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
          <div>
            <h3 className="m-0 text-sm font-semibold">动态降八股与跳跃表达 (anti_slop)</h3>
            <p className="mt-0.5 mb-0 text-xs text-[var(--muted)]">
              零额外 LLM 调用：基于三态义务门控保护正经问答，按会话滑窗监测语用套路复读并仅在轻水聊轮次单次下发收敛姿态，配合表达库曝光衰减。
            </p>
          </div>
          <Switch checked={antiSlop.enabled} onChange={(v) => patchAntiSlop({ enabled: v })} />
        </div>

        {antiSlop.enabled && (
          <>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
              <Switch
                label="启用出站套路雷达 (radar_enabled)"
                description="滑窗统计开头判词、夸张骨架、尾句钩子与三段式复读"
                checked={antiSlop.radar_enabled}
                onChange={(v) => patchAntiSlop({ radar_enabled: v })}
              />
              <Switch
                label="下发单批收敛姿态 (radar_inject_enabled)"
                description="超阈值后在下一轮轻水聊注入单次 turn_posture，常态 0 token"
                checked={antiSlop.radar_inject_enabled}
                onChange={(v) => patchAntiSlop({ radar_inject_enabled: v })}
              />
              <Switch
                label="表达候选曝光衰减"
                description="跳过近 3 轮刚注入过的表达并对近 12 轮高频项降权"
                checked={antiSlop.expr_exposure_decay_enabled}
                onChange={(v) => patchAntiSlop({ expr_exposure_decay_enabled: v })}
              />
              <Switch
                label="过滤未审核网感烂梗模板"
                description="拦截自动学入的“氛围感拉满/直接封神”等通用套话（不影响人工审核项）"
                checked={antiSlop.expr_cliche_filter_enabled}
                onChange={(v) => patchAntiSlop({ expr_cliche_filter_enabled: v })}
              />
              <Switch
                label="姿态触发轮次暂停表达注入"
                description="下发 turn_posture 时当轮不叠加 expression_candidates"
                checked={antiSlop.suppress_expr_on_posture}
                onChange={(v) => patchAntiSlop({ suppress_expr_on_posture: v })}
              />
            </div>

            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
              <Field label="统计窗口轮数">
                <Input
                  type="number"
                  min={8}
                  max={60}
                  value={antiSlop.window_turns}
                  onChange={(e) =>
                    patchAntiSlop({ window_turns: Math.max(8, Math.min(60, Number(e.target.value) || 20)) })
                  }
                />
              </Field>
              <Field label="冷却间隔轮数">
                <Input
                  type="number"
                  min={1}
                  max={20}
                  value={antiSlop.cooldown_turns}
                  onChange={(e) =>
                    patchAntiSlop({ cooldown_turns: Math.max(1, Math.min(20, Number(e.target.value) || 6)) })
                  }
                />
              </Field>
              <Field label="开头判词阈值">
                <Input
                  type="number"
                  min={2}
                  max={15}
                  value={antiSlop.opener_judge_threshold}
                  onChange={(e) =>
                    patchAntiSlop({
                      opener_judge_threshold: Math.max(2, Math.min(15, Number(e.target.value) || 4)),
                    })
                  }
                />
              </Field>
              <Field label="夸张骨架阈值">
                <Input
                  type="number"
                  min={2}
                  max={15}
                  value={antiSlop.intensifier_frame_threshold}
                  onChange={(e) =>
                    patchAntiSlop({
                      intensifier_frame_threshold: Math.max(2, Math.min(15, Number(e.target.value) || 4)),
                    })
                  }
                />
              </Field>
              <Field label="尾句反问阈值">
                <Input
                  type="number"
                  min={2}
                  max={15}
                  value={antiSlop.tail_hook_threshold}
                  onChange={(e) =>
                    patchAntiSlop({
                      tail_hook_threshold: Math.max(2, Math.min(15, Number(e.target.value) || 4)),
                    })
                  }
                />
              </Field>
              <Field label="表达最低相似度">
                <Input
                  type="number"
                  step={0.02}
                  min={0}
                  max={0.9}
                  value={antiSlop.expr_min_similarity}
                  onChange={(e) =>
                    patchAntiSlop({
                      expr_min_similarity: Math.max(0, Math.min(0.9, Number(e.target.value))),
                    })
                  }
                />
              </Field>
            </div>

            {advancedVisible && (
              <div className="grid grid-cols-2 gap-3 border-t border-[var(--border)] pt-3 sm:grid-cols-5">
                <Field label="起效最少轮数">
                  <Input
                    type="number"
                    min={4}
                    max={30}
                    value={antiSlop.min_turns_before_inject}
                    onChange={(e) =>
                      patchAntiSlop({
                        min_turns_before_inject: Math.max(4, Math.min(30, Number(e.target.value) || 8)),
                      })
                    }
                  />
                </Field>
                <Field label="窗口最大触发数">
                  <Input
                    type="number"
                    min={1}
                    max={10}
                    value={antiSlop.max_injections_per_window}
                    onChange={(e) =>
                      patchAntiSlop({
                        max_injections_per_window: Math.max(1, Math.min(10, Number(e.target.value) || 3)),
                      })
                    }
                  />
                </Field>
                <Field label="三段式命中阈值">
                  <Input
                    type="number"
                    min={2}
                    max={10}
                    value={antiSlop.triad_threshold}
                    onChange={(e) =>
                      patchAntiSlop({ triad_threshold: Math.max(2, Math.min(10, Number(e.target.value) || 3)) })
                    }
                  />
                </Field>
                <Field label="轻水聊≥3泡比例">
                  <Input
                    type="number"
                    step={0.02}
                    min={0.15}
                    max={0.9}
                    value={antiSlop.casual_3plus_ratio_threshold}
                    onChange={(e) =>
                      patchAntiSlop({
                        casual_3plus_ratio_threshold: Math.max(0.15, Math.min(0.9, Number(e.target.value) || 0.38)),
                      })
                    }
                  />
                </Field>
                <Field label="轻水聊跳跃采样率">
                  <Input
                    type="number"
                    step={0.02}
                    min={0}
                    max={0.5}
                    value={antiSlop.posture_sampling_rate}
                    onChange={(e) =>
                      patchAntiSlop({
                        posture_sampling_rate: Math.max(0, Math.min(0.5, Number(e.target.value))),
                      })
                    }
                  />
                </Field>
              </div>
            )}
          </>
        )}
      </Card>

      {/* Keyword Reaction */}
      <Card className="flex flex-col gap-3.5">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-2">
          <div>
            <h3 className="m-0 text-sm font-semibold">关键词与正则触发指引 (keyword_reaction)</h3>
            <p className="mt-0.5 mb-0 text-xs text-[var(--muted)]">
              命中消息文本时在 wait_events 中注入 `keyword_reaction` 提示；正则规则支持 `[group]` 引用命名捕获组。
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Switch
              checked={draft.post_process.keyword_reaction?.enabled ?? false}
              onChange={(v) =>
                updateDraft('post_process', {
                  keyword_reaction: {
                    enabled: v,
                    rules: draft.post_process.keyword_reaction?.rules || [],
                  },
                })
              }
            />
            <Button
              size="sm"
              variant="secondary"
              onClick={() => {
                const rules = draft.post_process.keyword_reaction?.rules || []
                const nextRule: KeywordReactionRule = {
                  enabled: true,
                  keywords: [],
                  regex: [],
                  reaction: '',
                }
                updateDraft('post_process', {
                  keyword_reaction: {
                    enabled: draft.post_process.keyword_reaction?.enabled ?? true,
                    rules: [...rules, nextRule],
                  },
                })
              }}
            >
              <Plus className="h-3.5 w-3.5" /> 新增规则
            </Button>
          </div>
        </div>
        {(draft.post_process.keyword_reaction?.rules || []).length === 0 ? (
          <div className="rounded-lg border border-dashed border-[var(--border)] py-4 text-center text-xs text-[var(--muted)]">
            暂无关键词/正则响应规则
          </div>
        ) : (
          <div className="flex flex-col gap-2.5">
            {(draft.post_process.keyword_reaction?.rules || []).map((rule, idx) => {
              const updateRule = (patch: Partial<KeywordReactionRule>) => {
                const next = (draft.post_process.keyword_reaction?.rules || []).map((r, i) =>
                  i === idx ? { ...r, ...patch } : r
                )
                updateDraft('post_process', {
                  keyword_reaction: {
                    enabled: draft.post_process.keyword_reaction?.enabled ?? true,
                    rules: next,
                  },
                })
              }
              return (
                <div
                  key={idx}
                  className="flex flex-col gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs"
                >
                  <div className="flex items-center justify-between gap-2">
                    <Switch
                      label={`规则 #${idx + 1}`}
                      checked={rule.enabled}
                      onChange={(v) => updateRule({ enabled: v })}
                    />
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => {
                        const next = (draft.post_process.keyword_reaction?.rules || []).filter((_, i) => i !== idx)
                        updateDraft('post_process', {
                          keyword_reaction: {
                            enabled: draft.post_process.keyword_reaction?.enabled ?? true,
                            rules: next,
                          },
                        })
                      }}
                    >
                      <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                    </Button>
                  </div>
                  <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                    <Field label="关键词（逗号分隔）">
                      <Input
                        value={(rule.keywords || []).join(', ')}
                        onChange={(e) => updateRule({ keywords: splitCsv(e.target.value) })}
                        placeholder="例如：晚安, 睡觉了"
                      />
                    </Field>
                    <Field label="正则列表（逗号分隔，支持命名捕获组）">
                      <Input
                        className="font-mono text-xs"
                        value={(rule.regex || []).join(', ')}
                        onChange={(e) => updateRule({ regex: splitCsv(e.target.value) })}
                        placeholder="例如：想吃(?P<food>.+)"
                      />
                    </Field>
                  </div>
                  <Field label="命中后注入给主脑的回复指引 (reaction)">
                    <Input
                      value={rule.reaction}
                      onChange={(e) => updateRule({ reaction: e.target.value })}
                      placeholder="例如：顺口问对方明天打算几点起，或用 [food] 调侃"
                    />
                  </Field>
                </div>
              )
            })}
          </div>
        )}
      </Card>
    </div>
  )
}
