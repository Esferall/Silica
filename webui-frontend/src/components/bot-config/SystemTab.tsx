import { Card, Field, Input, Select, Switch } from '@/components/ui/Primitives'
import type { AppConfig } from '@/types/api'
import type { UpdateDraftFn } from './shared'

interface Props {
  draft: AppConfig
  updateDraft: UpdateDraftFn
  suppressLibrariesText: string
  setSuppressLibrariesText: (value: string) => void
}

export function SystemTab({
  draft,
  updateDraft,
  suppressLibrariesText,
  setSuppressLibrariesText,
}: Props) {
  return (
    <div className="flex flex-col gap-4">
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 className="m-0 text-sm font-semibold">对话监控与决策追踪</h3>
            <Switch
              checked={draft.server.save_reasoning_trace ?? true}
              onChange={(v) => updateDraft('server', { save_reasoning_trace: v })}
            />
          </div>
          <p className="m-0 text-xs text-[var(--muted)]">
            零额外 LLM 开销：记录派发批次、回复决策、局势批注、发送气泡与收发耗时（ms），供左侧「对话监控」页实时排查。
          </p>
          <Field label="追踪记录保留上限 (reasoning_trace_limit)" hint="超出后自动滚动清理最旧记录（最小 50）">
            <Input
              type="number"
              min={50}
              max={5000}
              value={draft.server.reasoning_trace_limit ?? 200}
              onChange={(e) =>
                updateDraft('server', {
                  reasoning_trace_limit: Math.max(50, Number(e.target.value) || 200),
                })
              }
            />
          </Field>
        </Card>

        <Card className="flex flex-col gap-3.5">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2">
            <h3 className="m-0 text-sm font-semibold">事件循环卡顿看门狗 (event_loop_watchdog)</h3>
            <Switch
              checked={draft.server.event_loop_watchdog_enabled ?? true}
              onChange={(v) => updateDraft('server', { event_loop_watchdog_enabled: v })}
            />
          </div>
          <p className="m-0 text-xs text-[var(--muted)]">
            定期测量事件循环的唤醒延迟。超出阈值时记录警告并在「对话监控」显示统计。
          </p>
          <Field label="卡顿告警阈值（秒）" hint="建议 0.5 秒">
            <Input
              type="number"
              step={0.1}
              min={0.05}
              max={30}
              value={draft.server.event_loop_watchdog_warn_seconds ?? 0.5}
              onChange={(e) =>
                updateDraft('server', {
                  event_loop_watchdog_warn_seconds: Math.max(0.05, Number(e.target.value) || 0.5),
                })
              }
            />
          </Field>
        </Card>
      </div>

      <Card className="flex flex-col gap-4">
        <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">
          日志轮转与屏蔽库 ([log])
        </h3>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="日志级别">
            <Select
              value={draft.server.log_level}
              onChange={(e) => updateDraft('server', { log_level: e.target.value })}
            >
              <option value="DEBUG">DEBUG</option>
              <option value="INFO">INFO</option>
              <option value="WARNING">WARNING</option>
              <option value="ERROR">ERROR</option>
            </Select>
          </Field>
          <Field label="单文件上限 (MB)">
            <Input
              type="number"
              min={1}
              max={200}
              value={Math.max(1, Math.round((draft.server.log_file_max_bytes ?? 10 * 1024 * 1024) / (1024 * 1024)))}
              onChange={(e) =>
                updateDraft('server', {
                  log_file_max_bytes: Math.max(1, Number(e.target.value) || 10) * 1024 * 1024,
                })
              }
            />
          </Field>
          <Field label="最多保留轮转份数">
            <Input
              type="number"
              min={1}
              max={100}
              value={draft.server.max_log_files ?? 10}
              onChange={(e) => updateDraft('server', { max_log_files: Math.max(1, Number(e.target.value) || 10) })}
            />
          </Field>
          <Field label="旧日志清理天数">
            <Input
              type="number"
              min={1}
              max={365}
              value={draft.server.log_cleanup_days ?? 30}
              onChange={(e) =>
                updateDraft('server', { log_cleanup_days: Math.max(1, Number(e.target.value) || 30) })
              }
            />
          </Field>
        </div>
        <Field label="屏蔽嘈杂第三方库日志 (suppress_libraries，逗号分隔)">
          <Input
            value={suppressLibrariesText}
            onChange={(e) => setSuppressLibrariesText(e.target.value)}
            placeholder="httpx, httpcore, urllib3, uvicorn.access, aiohttp.access"
          />
        </Field>
      </Card>

      <Card className="flex flex-col gap-4">
        <h3 className="m-0 border-b border-[var(--border)] pb-2 text-sm font-semibold">MCP 协议与超时参数</h3>
        <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
          <Field label="默认长轮询等待（秒）" hint="建议 140s，适配 Antigravity">
            <Input
              type="number"
              min={5}
              max={180}
              value={draft.server.default_wait_timeout_seconds}
              onChange={(e) =>
                updateDraft('server', { default_wait_timeout_seconds: Number(e.target.value) || 140 })
              }
            />
          </Field>
          <Field label="最大长轮询等待（秒）">
            <Input
              type="number"
              min={10}
              max={180}
              value={draft.server.max_wait_timeout_seconds}
              onChange={(e) => updateDraft('server', { max_wait_timeout_seconds: Number(e.target.value) || 150 })}
            />
          </Field>
          <Field label="plan_id 有效期（秒）">
            <Input
              type="number"
              min={10}
              max={300}
              value={draft.server.plan_ttl_seconds}
              onChange={(e) => updateDraft('server', { plan_ttl_seconds: Number(e.target.value) || 90 })}
            />
          </Field>
          <Field label="batch_id 有效期（秒）">
            <Input
              type="number"
              min={15}
              max={300}
              value={draft.server.batch_ttl_seconds}
              onChange={(e) => updateDraft('server', { batch_ttl_seconds: Number(e.target.value) || 120 })}
            />
          </Field>
        </div>
      </Card>
    </div>
  )
}
