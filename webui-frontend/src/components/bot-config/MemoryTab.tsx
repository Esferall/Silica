import { Card, Field, FolderTabs, Input, Select, Switch } from '@/components/ui/Primitives'
import type { AppConfig, LlmExecutorMode, SessionSummary } from '@/types/api'
import { MemoryRetrievalEvolutionSubTab } from './MemoryRetrievalEvolutionSubTab'
import { MemoryVectorFilterSubTab } from './MemoryVectorFilterSubTab'
import type { BotConfigTexts, UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  sessions: SessionSummary[]
  memorySubTab: 'integration' | 'vector_filter' | 'retrieval_evolution'
  setMemorySubTab: (next: 'integration' | 'vector_filter' | 'retrieval_evolution') => void
  texts: BotConfigTexts
  setTextField: <K extends keyof BotConfigTexts>(key: K, value: string) => void
}

export function MemoryTab({
  draft,
  updateDraft,
  sessions,
  memorySubTab,
  setMemorySubTab,
  texts,
  setTextField,
}: Props) {
  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-wrap items-center justify-between gap-4 py-3">
        <Switch
          label="启用 A_Memorix 长期记忆系统"
          description="独立存储于 data/a-memorix/，关闭后暂停检索与写入"
          checked={draft.memory.enabled}
          onChange={(v) => updateDraft('memory', { enabled: v })}
        />
        <div className="w-72">
          <Field label="LLM/VLM 执行归属 (llm_executor)">
            <Select
              value={draft.memory.llm_executor}
              onChange={(e) => {
                const mode = e.target.value as LlmExecutorMode
                updateDraft('memory', { llm_executor: mode })
                updateDraft('learning', { llm_executor: mode })
              }}
            >
              <option value="agent">agent（交给 Antigravity，自备向量 API）</option>
              <option value="hybrid">hybrid（优先 Antigravity，缺省走 API）</option>
              <option value="api">api（后台直调 OpenAI 兼容 Chat/VLM）</option>
            </Select>
          </Field>
        </div>
      </Card>

      <FolderTabs
        active={memorySubTab}
        onChange={setMemorySubTab}
        tabs={[
          { id: 'integration', label: '聊天中使用记忆' },
          { id: 'vector_filter', label: '向量、过滤与图记' },
          { id: 'retrieval_evolution', label: '检索与演化（高级）' },
        ]}
      />

      {memorySubTab === 'integration' && (
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            <Card className="flex flex-col gap-3.5">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
                工具检索与人物画像注入
              </h3>
              <Switch
                label="启用记忆检索工具 (enable_memory_query_tool)"
                description="允许主脑调用 search_memory 主动查询长期记忆"
                checked={draft.memory.enable_memory_query_tool}
                onChange={(v) => updateDraft('memory', { enable_memory_query_tool: v })}
              />
              <Field label="默认回忆条数 (memory_query_default_limit)">
                <Input
                  type="number"
                  min={1}
                  max={20}
                  value={draft.memory.memory_query_default_limit}
                  onChange={(e) =>
                    updateDraft('memory', { memory_query_default_limit: Math.max(1, Number(e.target.value) || 5) })
                  }
                />
              </Field>
              <Switch
                label="启用人物画像系统 (person_profile)"
                checked={draft.memory.person_profile_enabled}
                onChange={(v) => updateDraft('memory', { person_profile_enabled: v })}
              />
              <Switch
                label="允许主脑查询人物画像 (enable_person_profile_query_tool)"
                checked={draft.memory.enable_person_profile_query_tool}
                onChange={(v) => updateDraft('memory', { enable_person_profile_query_tool: v })}
              />
              <Switch
                label="wait_events 自动注入发言者人物画像"
                checked={draft.memory.person_profile_injection_enabled}
                onChange={(v) => updateDraft('memory', { person_profile_injection_enabled: v })}
              />
              <Field label="单轮自动注入画像上限 (max_profiles)">
                <Input
                  type="number"
                  min={1}
                  max={12}
                  value={draft.memory.person_profile_injection_max_profiles}
                  onChange={(e) =>
                    updateDraft('memory', {
                      person_profile_injection_max_profiles: Math.max(1, Number(e.target.value) || 3),
                    })
                  }
                />
              </Field>
            </Card>

            <Card className="flex flex-col gap-3.5">
              <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
                跨聊隔离与自动写回
              </h3>
              <Switch
                label="允许跨聊天流启发式拉起 (cross_chat)"
                description="关闭时 wait_events 预注入仅检索当前聊天流，避免串聊泄密"
                checked={draft.memory.cross_chat_recall_enabled}
                onChange={(v) => updateDraft('memory', { cross_chat_recall_enabled: v })}
              />
              <Switch
                label="私聊允许拉起群聊记忆 (group_to_private)"
                checked={draft.memory.group_to_private_recall_enabled}
                onChange={(v) => updateDraft('memory', { group_to_private_recall_enabled: v })}
              />
              <Switch
                label="群聊允许拉起私聊记忆 (private_to_group)"
                description="谨慎开启：防止私聊内容在群里被自然带出"
                checked={draft.memory.private_to_group_recall_enabled}
                onChange={(v) => updateDraft('memory', { private_to_group_recall_enabled: v })}
              />
              <div className="border-t border-[var(--border)] pt-3 flex flex-col gap-3">
                <Switch
                  label="写回人物事实 (person_fact_writeback)"
                  checked={draft.memory.person_fact_writeback_enabled}
                  onChange={(v) => updateDraft('memory', { person_fact_writeback_enabled: v })}
                />
                <Switch
                  label="自动重试人物事实核验"
                  description="已确认发言人但内容待核实时，每小时复查一次原话，最多三次。关闭后暂停重试，读取画像时仍会核验。"
                  checked={draft.memory.person_fact_retry_enabled ?? true}
                  disabled={!draft.memory.person_fact_writeback_enabled}
                  onChange={(v) => updateDraft('memory', { person_fact_retry_enabled: v })}
                />
                <Switch
                  label="后台定时聊天摘要写回 (chat_summary_writeback)"
                  checked={draft.memory.background_ingest_enabled}
                  onChange={(v) => updateDraft('memory', { background_ingest_enabled: v })}
                />
                <div className="grid grid-cols-3 gap-2">
                  <Field label="触发消息阈值">
                    <Input
                      type="number"
                      min={3}
                      max={200}
                      value={draft.memory.ingest_message_threshold}
                      onChange={(e) =>
                        updateDraft('memory', { ingest_message_threshold: Math.max(3, Number(e.target.value) || 18) })
                      }
                    />
                  </Field>
                  <Field label="回看上下文条数">
                    <Input
                      type="number"
                      min={5}
                      max={200}
                      value={draft.memory.ingest_context_length}
                      onChange={(e) =>
                        updateDraft('memory', { ingest_context_length: Math.max(5, Number(e.target.value) || 36) })
                      }
                    />
                  </Field>
                  <Field label="轮询间隔（秒）">
                    <Input
                      type="number"
                      min={10}
                      max={3600}
                      value={draft.memory.ingest_interval_seconds}
                      onChange={(e) =>
                        updateDraft('memory', { ingest_interval_seconds: Math.max(10, Number(e.target.value) || 120) })
                      }
                    />
                  </Field>
                </div>
              </div>
            </Card>
          </div>

          <Card className="flex flex-col gap-3.5">
            <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
              <h3 className="m-0 text-sm font-semibold">wait_events 启发式自动预注入节流</h3>
              <Switch
                checked={draft.memory.auto_pre_inject}
                onChange={(v) => updateDraft('memory', { auto_pre_inject: v })}
              />
            </div>
            <Field label="群聊话题图输入">
              <Select
                aria-label="群聊话题图输入"
                value={draft.memory.topic_graph_input ?? 'window'}
                onChange={(e) => updateDraft('memory', {
                  topic_graph_input: e.target.value === 'filtered' ? 'filtered' : 'window',
                })}
              >
                <option value="window">完整近期窗口（MaiBot 默认）</option>
                <option value="filtered">先筛选相关消息（Silica 原方案）</option>
              </Select>
            </Field>
            <p className="text-xs text-[var(--muted)]">
              完整窗口按「印象窗口条数」取最近的群消息。原方案从最近最多 40 条中按引用、发言人和关键词筛选，共取最多 260 字。私聊和普通检索保持原样。
            </p>
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-6">
              <Field label="自然拉起条数">
                <Input
                  type="number"
                  min={1}
                  max={20}
                  value={draft.memory.pre_inject_limit}
                  onChange={(e) => updateDraft('memory', { pre_inject_limit: Math.max(1, Number(e.target.value) || 5) })}
                />
              </Field>
              <Field label="最大注入字符">
                <Input
                  type="number"
                  min={100}
                  max={8000}
                  value={draft.memory.heuristic_recall_max_chars}
                  onChange={(e) =>
                    updateDraft('memory', { heuristic_recall_max_chars: Math.max(100, Number(e.target.value) || 900) })
                  }
                />
              </Field>
              <Field label="印象窗口条数">
                <Input
                  type="number"
                  min={3}
                  max={100}
                  value={draft.memory.heuristic_recall_window_size}
                  onChange={(e) =>
                    updateDraft('memory', { heuristic_recall_window_size: Math.max(3, Number(e.target.value) || 20) })
                  }
                />
              </Field>
              <Field label="冷却秒数 (0=关闭)">
                <Input
                  type="number"
                  min={0}
                  max={3600}
                  value={draft.memory.heuristic_recall_min_interval_seconds}
                  onChange={(e) =>
                    updateDraft('memory', {
                      heuristic_recall_min_interval_seconds: Math.max(0, Number(e.target.value) || 0),
                    })
                  }
                />
              </Field>
              <Field label="新增消息门槛">
                <Input
                  type="number"
                  min={0}
                  max={200}
                  value={draft.memory.heuristic_recall_min_new_messages}
                  onChange={(e) =>
                    updateDraft('memory', {
                      heuristic_recall_min_new_messages: Math.max(0, Number(e.target.value) || 0),
                    })
                  }
                />
              </Field>
              <Field label="缓存有效秒数">
                <Input
                  type="number"
                  min={0}
                  max={3600}
                  value={draft.memory.heuristic_recall_cache_ttl_seconds}
                  onChange={(e) =>
                    updateDraft('memory', {
                      heuristic_recall_cache_ttl_seconds: Math.max(0, Number(e.target.value) || 0),
                    })
                  }
                />
              </Field>
            </div>
          </Card>
        </div>
      )}

      {memorySubTab === 'vector_filter' && (
        <MemoryVectorFilterSubTab
          draft={draft}
          updateDraft={updateDraft}
          sessions={sessions}
          texts={texts}
          setTextField={setTextField}
        />
      )}

      {memorySubTab === 'retrieval_evolution' && (
        <MemoryRetrievalEvolutionSubTab
          draft={draft}
          updateDraft={updateDraft}
          episodeSkipSourcesText={texts.episodeSkipSourcesText}
          setEpisodeSkipSourcesText={(v) => setTextField('episodeSkipSourcesText', v)}
        />
      )}
    </div>
  )
}
