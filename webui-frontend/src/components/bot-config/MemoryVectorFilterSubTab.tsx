import { Card, Field, Input, Select, Switch, Textarea } from '@/components/ui/Primitives'
import type {
  AppConfig,
  DimensionRequestMode,
  FilterMode,
  MemorySubtypeFilterConfig,
  SessionSummary,
} from '@/types/api'
import { SegmentedChoice, splitLines, type BotConfigTexts, type UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  sessions: SessionSummary[]
  texts: BotConfigTexts
  setTextField: <K extends keyof BotConfigTexts>(key: K, value: string) => void
}

export function MemoryVectorFilterSubTab({ draft, updateDraft, sessions, texts, setTextField }: Props) {
  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="flex flex-col gap-3.5">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            文本向量化 API 参数 (embedding)
          </h3>
          <div className="grid grid-cols-2 gap-3">
            <Field label="默认向量维度 (dimension)">
              <Input
                type="number"
                min={16}
                max={8192}
                value={draft.memory.embedding_dimension}
                onChange={(e) =>
                  updateDraft('memory', { embedding_dimension: Math.max(16, Number(e.target.value) || 1024) })
                }
              />
            </Field>
            <Field label="维度请求模式" hint="第三方接口不支持 dimensions 参数时选 never">
              <Select
                value={draft.memory.embedding_dimension_request_mode}
                onChange={(e) =>
                  updateDraft('memory', {
                    embedding_dimension_request_mode: e.target.value as DimensionRequestMode,
                  })
                }
              >
                <option value="explicit">explicit（仅模型显式设维时携带）</option>
                <option value="always">always（总是携带 dimensions）</option>
                <option value="never">never（从不携带 dimensions）</option>
              </Select>
            </Field>
            <Field label="单批数量 (batch_size)">
              <Input
                type="number"
                min={1}
                max={256}
                value={draft.memory.embedding_batch_size}
                onChange={(e) =>
                  updateDraft('memory', { embedding_batch_size: Math.max(1, Number(e.target.value) || 32) })
                }
              />
            </Field>
            <Field label="最大并发 (max_concurrent)">
              <Input
                type="number"
                min={1}
                max={32}
                value={draft.memory.embedding_max_concurrent}
                onChange={(e) =>
                  updateDraft('memory', { embedding_max_concurrent: Math.max(1, Number(e.target.value) || 5) })
                }
              />
            </Field>
          </div>
          <Field label="运行期索引训练阈值 (runtime_train_threshold)" hint="达到该向量条数后自动切换训练型 FAISS 索引">
            <Input
              type="number"
              min={16}
              max={100000}
              value={draft.memory.embedding_runtime_train_threshold ?? 256}
              onChange={(e) =>
                updateDraft('memory', {
                  embedding_runtime_train_threshold: Math.max(16, Number(e.target.value) || 256),
                })
              }
            />
          </Field>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="段落索引缓存（MiB）">
              <Input
                aria-label="段落索引缓存（MiB）"
                type="number"
                min={0}
                step={1}
                value={draft.memory.paragraph_index_cache_mib ?? 0}
                onChange={(e) => updateDraft('memory', {
                  paragraph_index_cache_mib: Math.max(0, Math.trunc(Number(e.target.value) || 0)),
                })}
              />
            </Field>
            <Field label="图索引缓存（MiB）">
              <Input
                aria-label="图索引缓存（MiB）"
                type="number"
                min={0}
                step={1}
                value={draft.memory.graph_index_cache_mib ?? 0}
                onChange={(e) => updateDraft('memory', {
                  graph_index_cache_mib: Math.max(0, Math.trunc(Number(e.target.value) || 0)),
                })}
              />
            </Field>
          </div>
          <p className="text-xs text-[var(--muted)]">
            0 让对应索引全部驻留内存。正数限制该索引的 SQ8 编码缓存，超出时分块读盘，慢盘查询可能变慢。修改后保存会重载记忆服务，不影响图片索引。
          </p>
          <Switch
            label="启用向量化缓存 (enable_cache)"
            checked={draft.memory.embedding_enable_cache}
            onChange={(v) => updateDraft('memory', { embedding_enable_cache: v })}
          />
          <Switch
            label="无向量模型时降级纯稀疏检索 (BM25)"
            checked={draft.memory.sparse_only_when_no_embedding}
            onChange={(v) => updateDraft('memory', { sparse_only_when_no_embedding: v })}
          />
        </Card>

        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 className="m-0 text-sm font-semibold">图片记忆参数 (image_memory)</h3>
            <Switch
              checked={draft.memory.image_memory_enabled}
              onChange={(v) => updateDraft('memory', { image_memory_enabled: v })}
            />
          </div>
          <Switch
            label="wait_events 自动预注入同图/相似图历史记忆"
            description="对齐 MaiBot ImageMemoryInjector：收到非表情图片时自动检索过往观察与关联记忆"
            checked={draft.memory.image_memory_pre_inject_enabled ?? true}
            onChange={(v) => updateDraft('memory', { image_memory_pre_inject_enabled: v })}
          />
          <div className="grid grid-cols-2 gap-3">
            <Field label="相似图相似度阈值 (0~1)">
              <Input
                type="number"
                step={0.02}
                min={0}
                max={1}
                value={draft.memory.image_memory_similarity_threshold}
                onChange={(e) =>
                  updateDraft('memory', {
                    image_memory_similarity_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="相似候选上限 (candidate_limit)">
              <Input
                type="number"
                min={1}
                max={50}
                value={draft.memory.image_memory_candidate_limit}
                onChange={(e) =>
                  updateDraft('memory', { image_memory_candidate_limit: Math.max(1, Number(e.target.value) || 8) })
                }
              />
            </Field>
            <Field label="单图体积上限 (MB)">
              <Input
                type="number"
                min={1}
                max={64}
                value={Math.round(draft.memory.image_memory_max_bytes / (1024 * 1024))}
                onChange={(e) =>
                  updateDraft('memory', {
                    image_memory_max_bytes: Math.max(1, Number(e.target.value) || 10) * 1024 * 1024,
                  })
                }
              />
            </Field>
            <Field label="单图最大像素 (万像素)">
              <Input
                type="number"
                min={10}
                max={10000}
                value={Math.round(draft.memory.image_memory_max_pixels / 10000)}
                onChange={(e) =>
                  updateDraft('memory', {
                    image_memory_max_pixels: Math.max(10, Number(e.target.value) || 1600) * 10000,
                  })
                }
              />
            </Field>
          </div>
        </Card>
      </div>

      {/* Chat Memory Filter */}
      <Card className="flex flex-col gap-3.5">
        <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
          <h3 className="m-0 text-sm font-semibold">聊天流记忆过滤 (a_memorix.filter)</h3>
          <Switch
            checked={draft.memory.chat_filter.enabled}
            onChange={(v) =>
              updateDraft('memory', {
                chat_filter: { ...draft.memory.chat_filter, enabled: v },
              })
            }
          />
        </div>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
          <Field label="过滤模式">
            <SegmentedChoice
              options={[
                { value: 'blacklist' as FilterMode, label: '黑名单（排除列表内聊天）' },
                { value: 'whitelist' as FilterMode, label: '白名单（仅允许列表内聊天）' },
              ]}
              value={draft.memory.chat_filter.mode}
              onChange={(v) =>
                updateDraft('memory', {
                  chat_filter: { ...draft.memory.chat_filter, mode: v },
                })
              }
            />
          </Field>
          {sessions.length > 0 && (
            <Field label="快速从已知会话加入过滤列表">
              <Select
                value=""
                onChange={(e) => {
                  if (!e.target.value) return
                  const currentLines = splitLines(texts.memFilterChatsText)
                  if (!currentLines.includes(e.target.value)) {
                    setTextField('memFilterChatsText', [...currentLines, e.target.value].join('\n'))
                  }
                }}
              >
                <option value="">+ 选择群聊或私聊加入...</option>
                {sessions.map((s) => (
                  <option key={s.session_id} value={s.session_id}>
                    {s.display_name} ({s.session_id})
                  </option>
                ))}
              </Select>
            </Field>
          )}
        </div>
        <Field label="过滤聊天列表（每行一条，支持 qq:group:群号 / qq:private:QQ号 / group:群号）">
          <Textarea
            rows={3}
            className="font-mono text-xs"
            value={texts.memFilterChatsText}
            onChange={(e) => setTextField('memFilterChatsText', e.target.value)}
            placeholder={'qq:group:20001\nqq:private:10002'}
          />
        </Field>

        {/* Per-subtype cross-chat retrieval filter (filter.retrieval) */}
        <div className="border-t border-[var(--border)] pt-3 flex flex-col gap-3">
          <div>
            <h4 className="m-0 text-xs font-semibold text-[var(--text)]">
              分类型跨聊检索过滤 (a_memorix.filter.retrieval)
            </h4>
            <p className="mt-0.5 mb-0 text-[11px] text-[var(--muted)]">
              按记忆类型分别控制检索时的聊天流黑白名单，支持聊天原文、聊天摘要与情景记忆独立隔离。
            </p>
          </div>
          <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
            {(
              [
                {
                  key: 'chat_stream' as const,
                  title: '聊天原文 (chat_stream)',
                  textKey: 'retStreamChatsText' as const,
                },
                {
                  key: 'chat_summary' as const,
                  title: '聊天摘要 (chat_summary)',
                  textKey: 'retSummaryChatsText' as const,
                },
                {
                  key: 'episode' as const,
                  title: '情景记忆 (episode)',
                  textKey: 'retEpisodeChatsText' as const,
                },
              ] as const
            ).map((item) => {
              const defSub: MemorySubtypeFilterConfig = { enabled: false, mode: 'blacklist', chats: [] }
              const curRet = draft.memory.chat_filter.retrieval || {
                chat_stream: defSub,
                chat_summary: defSub,
                episode: defSub,
              }
              const sub = curRet[item.key] || defSub
              const textVal = texts[item.textKey]
              const updateSub = (patch: Partial<MemorySubtypeFilterConfig>) =>
                updateDraft('memory', {
                  chat_filter: {
                    ...draft.memory.chat_filter,
                    retrieval: {
                      ...curRet,
                      [item.key]: { ...sub, ...patch },
                    },
                  },
                })
              return (
                <div
                  key={item.key}
                  className="flex flex-col gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-semibold">{item.title}</span>
                    <Switch checked={sub.enabled} onChange={(v) => updateSub({ enabled: v })} />
                  </div>
                  <SegmentedChoice
                    options={[
                      { value: 'blacklist' as FilterMode, label: '黑名单' },
                      { value: 'whitelist' as FilterMode, label: '白名单' },
                    ]}
                    value={sub.mode}
                    onChange={(v) => updateSub({ mode: v })}
                  />
                  {sessions.length > 0 && (
                    <Select
                      className="py-1 text-xs"
                      value=""
                      onChange={(e) => {
                        if (!e.target.value) return
                        const lines = splitLines(textVal)
                        if (!lines.includes(e.target.value)) {
                          setTextField(item.textKey, [...lines, e.target.value].join('\n'))
                        }
                      }}
                    >
                      <option value="">+ 加入已知会话...</option>
                      {sessions.map((s) => (
                        <option key={s.session_id} value={s.session_id}>
                          {s.display_name}
                        </option>
                      ))}
                    </Select>
                  )}
                  <Textarea
                    rows={2}
                    className="font-mono text-xs"
                    value={textVal}
                    onChange={(e) => setTextField(item.textKey, e.target.value)}
                    placeholder="每行一个 session_id"
                  />
                </div>
              )
            })}
          </div>
        </div>
      </Card>
    </div>
  )
}
