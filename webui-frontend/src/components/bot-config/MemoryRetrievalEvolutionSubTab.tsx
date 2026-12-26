import { Card, Field, Input, Select, Switch } from '@/components/ui/Primitives'
import type { AppConfig, SparseMode, SparseTokenizerMode, VectorPoolsMode } from '@/types/api'
import { SegmentedChoice, type UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  episodeSkipSourcesText: string
  setEpisodeSkipSourcesText: (value: string) => void
}

export function MemoryRetrievalEvolutionSubTab({
  draft,
  updateDraft,
  episodeSkipSourcesText,
  setEpisodeSkipSourcesText,
}: Props) {
  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-col gap-3.5">
        <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">群聊近期话题</h3>
        <Switch
          label="复用话题索引快照"
          description="完整构建后保存索引。重启后先校验向量和消息，一致时跳过重新聚类。"
          checked={draft.memory.topic_index_snapshot ?? false}
          onChange={(v) => updateDraft('memory', { topic_index_snapshot: v })}
        />
        <Field label="话题构建临时目录">
          <Input
            aria-label="话题构建临时目录"
            placeholder="留空使用内存，或填写已有目录"
            value={draft.memory.topic_build_scratch_dir ?? ''}
            onChange={(e) => updateDraft('memory', { topic_build_scratch_dir: e.target.value })}
          />
        </Field>
      </Card>
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="flex flex-col gap-3.5">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            检索融合与向量池 (retrieval)
          </h3>
          <div className="grid grid-cols-3 gap-2.5">
            <Field label="向量权重">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.memory.retrieval_vector_weight}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_vector_weight: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="BM25 权重">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.memory.retrieval_bm25_weight}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_bm25_weight: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="RRF K">
              <Input
                type="number"
                min={1}
                max={500}
                value={draft.memory.retrieval_rrf_k}
                onChange={(e) =>
                  updateDraft('memory', { retrieval_rrf_k: Math.max(1, Number(e.target.value) || 60) })
                }
              />
            </Field>
            <Field label="段落 Top-K">
              <Input
                type="number"
                min={1}
                max={100}
                value={draft.memory.retrieval_top_k_paragraphs}
                onChange={(e) =>
                  updateDraft('memory', { retrieval_top_k_paragraphs: Math.max(1, Number(e.target.value) || 20) })
                }
              />
            </Field>
            <Field label="关系 Top-K">
              <Input
                type="number"
                min={1}
                max={100}
                value={draft.memory.retrieval_top_k_relations}
                onChange={(e) =>
                  updateDraft('memory', { retrieval_top_k_relations: Math.max(1, Number(e.target.value) || 10) })
                }
              />
            </Field>
            <Field label="最终 Top-K">
              <Input
                type="number"
                min={1}
                max={50}
                value={draft.memory.retrieval_top_k_final}
                onChange={(e) =>
                  updateDraft('memory', { retrieval_top_k_final: Math.max(1, Number(e.target.value) || 10) })
                }
              />
            </Field>
          </div>
          <Field label="向量池模式 (vector_pools.mode)">
            <SegmentedChoice
              options={[
                { value: 'dual' as VectorPoolsMode, label: '双池 (dual)' },
                { value: 'single' as VectorPoolsMode, label: '单池 (single)' },
              ]}
              value={draft.memory.vector_pools_mode}
              onChange={(v) => updateDraft('memory', { vector_pools_mode: v })}
            />
          </Field>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
            <Switch
              label="启用图谱 PPR 扩散"
              checked={draft.memory.retrieval_enable_ppr}
              onChange={(v) => updateDraft('memory', { retrieval_enable_ppr: v })}
            />
            <Switch
              label="启用关系向量化"
              checked={draft.memory.relation_vectorization_enabled}
              onChange={(v) => updateDraft('memory', { relation_vectorization_enabled: v })}
            />
          </div>
          <div className="grid grid-cols-3 gap-2.5 border-t border-[var(--border)] pt-3">
            <Field label="PPR 阻尼系数 (alpha)">
              <Input
                type="number"
                step={0.05}
                min={0.05}
                max={0.99}
                value={draft.memory.retrieval_ppr_alpha ?? 0.85}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_ppr_alpha: Math.max(0.05, Math.min(0.99, Number(e.target.value) || 0.85)),
                  })
                }
              />
            </Field>
            <Field label="稀疏检索模式">
              <Select
                value={draft.memory.retrieval_sparse_mode || 'auto'}
                onChange={(e) =>
                  updateDraft('memory', { retrieval_sparse_mode: e.target.value as SparseMode })
                }
              >
                <option value="auto">auto（自动）</option>
                <option value="fallback_only">fallback_only（仅降级）</option>
                <option value="hybrid">hybrid（融合）</option>
              </Select>
            </Field>
            <Field label="稀疏分词模式">
              <Select
                value={draft.memory.retrieval_sparse_tokenizer_mode || 'mixed'}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_sparse_tokenizer_mode: e.target.value as SparseTokenizerMode,
                  })
                }
              >
                <option value="mixed">mixed（混合）</option>
                <option value="jieba">jieba</option>
                <option value="char_2gram">char_2gram</option>
              </Select>
            </Field>
          </div>
        </Card>

        <Card className="flex flex-col gap-3.5">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            动态阈值过滤 (threshold)
          </h3>
          <div className="grid grid-cols-2 gap-3">
            <Field label="最小相似度阈值 (min_threshold)">
              <Input
                type="number"
                step={0.01}
                min={0}
                max={1}
                value={draft.memory.retrieval_similarity_threshold}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_similarity_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="最大阈值 (max_threshold)">
              <Input
                type="number"
                step={0.01}
                min={0}
                max={1}
                value={draft.memory.retrieval_max_threshold}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_max_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="动态百分位 (percentile)">
              <Input
                type="number"
                min={0}
                max={100}
                value={draft.memory.retrieval_percentile}
                onChange={(e) =>
                  updateDraft('memory', {
                    retrieval_percentile: Math.max(0, Math.min(100, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="最少保留条数 (min_results)">
              <Input
                type="number"
                min={1}
                max={20}
                value={draft.memory.retrieval_min_results}
                onChange={(e) =>
                  updateDraft('memory', { retrieval_min_results: Math.max(1, Number(e.target.value) || 4) })
                }
              />
            </Field>
          </div>
        </Card>
      </div>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="flex flex-col gap-3.5">
          <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            情景记忆 (Episode) 与画像维护
          </h3>
          <div className="grid grid-cols-2 gap-3">
            <Switch
              label="启用情景记忆 (episode)"
              checked={draft.memory.episode_enabled}
              onChange={(v) => updateDraft('memory', { episode_enabled: v })}
            />
            <Switch
              label="自动生成 Episode"
              checked={draft.memory.episode_generation_enabled}
              onChange={(v) => updateDraft('memory', { episode_generation_enabled: v })}
            />
          </div>
          <Field label="Episode 跳过来源类型（逗号分隔）">
            <Input
              value={episodeSkipSourcesText}
              onChange={(e) => setEpisodeSkipSourcesText(e.target.value)}
              placeholder="person_fact"
            />
          </Field>
          <div className="grid grid-cols-3 gap-2.5 border-t border-[var(--border)] pt-3">
            <Field label="画像刷新间隔（分）">
              <Input
                type="number"
                min={1}
                max={1440}
                value={draft.memory.person_profile_refresh_interval_minutes}
                onChange={(e) =>
                  updateDraft('memory', {
                    person_profile_refresh_interval_minutes: Math.max(1, Number(e.target.value) || 30),
                  })
                }
              />
            </Field>
            <Field label="活跃窗口（小时）">
              <Input
                type="number"
                min={1}
                max={720}
                value={draft.memory.person_profile_active_window_hours}
                onChange={(e) =>
                  updateDraft('memory', {
                    person_profile_active_window_hours: Math.max(1, Number(e.target.value) || 72),
                  })
                }
              />
            </Field>
            <Field label="证据条数 Top-K">
              <Input
                type="number"
                min={1}
                max={50}
                value={draft.memory.person_profile_top_k_evidence}
                onChange={(e) =>
                  updateDraft('memory', {
                    person_profile_top_k_evidence: Math.max(1, Number(e.target.value) || 12),
                  })
                }
              />
            </Field>
            <Field label="刷新防抖（秒）">
              <Input
                type="number"
                min={0}
                max={3600}
                value={draft.memory.person_profile_refresh_debounce_seconds ?? 120}
                onChange={(e) =>
                  updateDraft('memory', {
                    person_profile_refresh_debounce_seconds: Math.max(0, Number(e.target.value) || 0),
                  })
                }
              />
            </Field>
            <Field label="单周期最多刷新人数">
              <Input
                type="number"
                min={1}
                max={100}
                value={draft.memory.person_profile_max_refresh_per_cycle ?? 10}
                onChange={(e) =>
                  updateDraft('memory', {
                    person_profile_max_refresh_per_cycle: Math.max(1, Number(e.target.value) || 10),
                  })
                }
              />
            </Field>
          </div>
        </Card>

        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 className="m-0 text-sm font-semibold">记忆演化与遗忘 (memory)</h3>
            <Switch
              checked={draft.memory.evolution_enabled}
              onChange={(v) => updateDraft('memory', { evolution_enabled: v })}
            />
          </div>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            <Field label="半衰期（小时）">
              <Input
                type="number"
                min={1}
                max={8760}
                value={draft.memory.evolution_half_life_hours}
                onChange={(e) =>
                  updateDraft('memory', { evolution_half_life_hours: Math.max(1, Number(e.target.value) || 24) })
                }
              />
            </Field>
            <Field label="裁剪阈值">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.memory.evolution_prune_threshold}
                onChange={(e) =>
                  updateDraft('memory', {
                    evolution_prune_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="冻结时长（小时）">
              <Input
                type="number"
                min={1}
                max={8760}
                value={draft.memory.evolution_freeze_duration_hours}
                onChange={(e) =>
                  updateDraft('memory', {
                    evolution_freeze_duration_hours: Math.max(1, Number(e.target.value) || 24),
                  })
                }
              />
            </Field>
            <Field label="恢复阈值">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.memory.evolution_revive_threshold}
                onChange={(e) =>
                  updateDraft('memory', {
                    evolution_revive_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="访问加强系数">
              <Input
                type="number"
                step={0.01}
                min={0}
                max={1}
                value={draft.memory.evolution_access_reinforcement_alpha}
                onChange={(e) =>
                  updateDraft('memory', {
                    evolution_access_reinforcement_alpha: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="访问加强冷却（分钟）">
              <Input
                type="number"
                min={0}
                max={1440}
                value={draft.memory.evolution_access_reinforcement_cooldown_minutes ?? 60}
                onChange={(e) =>
                  updateDraft('memory', {
                    evolution_access_reinforcement_cooldown_minutes: Math.max(0, Number(e.target.value) || 0),
                  })
                }
              />
            </Field>
          </div>
        </Card>
      </div>

      {/* Fuzzy Modify & Feedback Correction (default off, explicit cost warning) */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <div>
              <h3 className="m-0 text-sm font-semibold">自然语言记忆修正 (fuzzy_modify)</h3>
              <p className="mt-0.5 mb-0 text-[11px] text-[var(--muted)]">
                默认关闭；开启后将由后台 memory 任务模型审校和修正模糊记忆条目。
              </p>
            </div>
            <Switch
              checked={draft.memory.fuzzy_modify_enabled ?? false}
              onChange={(v) => updateDraft('memory', { fuzzy_modify_enabled: v })}
            />
          </div>
          <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            <Field label="确认阈值 (0~1)">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.memory.fuzzy_modify_confirm_threshold ?? 0.85}
                onChange={(e) =>
                  updateDraft('memory', {
                    fuzzy_modify_confirm_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="候选条数上限">
              <Input
                type="number"
                min={1}
                max={100}
                value={draft.memory.fuzzy_modify_candidate_limit ?? 20}
                onChange={(e) =>
                  updateDraft('memory', {
                    fuzzy_modify_candidate_limit: Math.max(1, Number(e.target.value) || 20),
                  })
                }
              />
            </Field>
            <Field label="单次目标上限">
              <Input
                type="number"
                min={1}
                max={50}
                value={draft.memory.fuzzy_modify_max_targets ?? 5}
                onChange={(e) =>
                  updateDraft('memory', {
                    fuzzy_modify_max_targets: Math.max(1, Number(e.target.value) || 5),
                  })
                }
              />
            </Field>
          </div>
          <div className="grid grid-cols-2 gap-2">
            <Switch
              label="高置信度自动执行"
              checked={draft.memory.fuzzy_modify_auto_execute_enabled ?? false}
              onChange={(v) => updateDraft('memory', { fuzzy_modify_auto_execute_enabled: v })}
            />
            <Switch
              label="允许跨聊天全局范围"
              checked={draft.memory.fuzzy_modify_allow_global_scope ?? false}
              onChange={(v) => updateDraft('memory', { fuzzy_modify_allow_global_scope: v })}
            />
          </div>
        </Card>

        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <div>
              <h3 className="m-0 text-sm font-semibold">反馈驱动延迟纠错 (feedback_correction)</h3>
              <p className="mt-0.5 mb-0 text-[11px] text-[var(--muted)]">
                默认关闭；开启后会按窗口巡检用户纠偏并触发后台记忆模型修订。
              </p>
            </div>
            <Switch
              checked={draft.memory.feedback_correction_enabled ?? false}
              onChange={(v) => updateDraft('memory', { feedback_correction_enabled: v })}
            />
          </div>
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3">
            <Field label="回看窗口（小时）">
              <Input
                type="number"
                step={1}
                min={0.1}
                max={168}
                value={draft.memory.feedback_correction_window_hours ?? 12}
                onChange={(e) =>
                  updateDraft('memory', {
                    feedback_correction_window_hours: Math.max(0.1, Number(e.target.value) || 12),
                  })
                }
              />
            </Field>
            <Field label="巡检间隔（分）">
              <Input
                type="number"
                min={1}
                max={1440}
                value={draft.memory.feedback_correction_check_interval_minutes ?? 30}
                onChange={(e) =>
                  updateDraft('memory', {
                    feedback_correction_check_interval_minutes: Math.max(1, Number(e.target.value) || 30),
                  })
                }
              />
            </Field>
            <Field label="自动应用阈值 (0~1)">
              <Input
                type="number"
                step={0.05}
                min={0}
                max={1}
                value={draft.memory.feedback_correction_auto_apply_threshold ?? 0.85}
                onChange={(e) =>
                  updateDraft('memory', {
                    feedback_correction_auto_apply_threshold: Math.max(0, Math.min(1, Number(e.target.value))),
                  })
                }
              />
            </Field>
            <Field label="单批处理条数">
              <Input
                type="number"
                min={1}
                max={200}
                value={draft.memory.feedback_correction_batch_size ?? 20}
                onChange={(e) =>
                  updateDraft('memory', {
                    feedback_correction_batch_size: Math.max(1, Number(e.target.value) || 20),
                  })
                }
              />
            </Field>
            <Field label="单批反馈消息上限">
              <Input
                type="number"
                min={1}
                max={200}
                value={draft.memory.feedback_correction_max_feedback_messages ?? 30}
                onChange={(e) =>
                  updateDraft('memory', {
                    feedback_correction_max_feedback_messages: Math.max(1, Number(e.target.value) || 30),
                  })
                }
              />
            </Field>
            <Field label="对账间隔（分）">
              <Input
                type="number"
                min={1}
                max={1440}
                value={draft.memory.feedback_correction_reconcile_interval_minutes ?? 30}
                onChange={(e) =>
                  updateDraft('memory', {
                    feedback_correction_reconcile_interval_minutes: Math.max(1, Number(e.target.value) || 30),
                  })
                }
              />
            </Field>
          </div>
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
            <Switch
              label="预过滤"
              checked={draft.memory.feedback_correction_prefilter_enabled ?? true}
              onChange={(v) => updateDraft('memory', { feedback_correction_prefilter_enabled: v })}
            />
            <Switch
              label="段落标记"
              checked={draft.memory.feedback_correction_paragraph_mark_enabled ?? true}
              onChange={(v) => updateDraft('memory', { feedback_correction_paragraph_mark_enabled: v })}
            />
            <Switch
              label="段落硬过滤"
              checked={draft.memory.feedback_correction_paragraph_hard_filter_enabled ?? true}
              onChange={(v) => updateDraft('memory', { feedback_correction_paragraph_hard_filter_enabled: v })}
            />
            <Switch
              label="阻断错误情景"
              checked={draft.memory.feedback_correction_episode_query_block_enabled ?? true}
              onChange={(v) => updateDraft('memory', { feedback_correction_episode_query_block_enabled: v })}
            />
            <Switch
              label="联动刷新画像"
              checked={draft.memory.feedback_correction_profile_refresh_enabled ?? true}
              onChange={(v) => updateDraft('memory', { feedback_correction_profile_refresh_enabled: v })}
            />
            <Switch
              label="重建情景记忆"
              checked={draft.memory.feedback_correction_episode_rebuild_enabled ?? false}
              onChange={(v) => updateDraft('memory', { feedback_correction_episode_rebuild_enabled: v })}
            />
          </div>
        </Card>
      </div>
    </div>
  )
}
