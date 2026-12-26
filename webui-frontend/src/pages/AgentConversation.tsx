import { useEffect, useRef, useState } from 'react'
import { Badge, Button, Textarea } from '@/components/ui/Primitives'
import { apiRequest } from '@/lib/api'
import type { BridgeSettingsConfig, MonitorChatItem } from '@/types/api'

type Delivery = 'webui' | 'sent' | 'failed' | 'unknown'
type Backend = BridgeSettingsConfig['backend']
type Result = {
  ok: boolean
  reply: string
  context_count: number
  backend: Backend
  model: string
  delivery: Delivery
  detail?: string
}
type Turn = { message: string; result: Result }

const historyLimit = 20
const messageLimit = 4000
const backendName = { agy: 'Antigravity', codex: 'Codex' }
const deliveryLabels = {
  webui: { tone: 'default', text: '仅控制台' },
  sent: { tone: 'ok', text: '已发送到 QQ' },
  failed: { tone: 'danger', text: '发送失败' },
  unknown: { tone: 'warn', text: '发送状态未知' },
} as const
const checkDelivery = '请先核对 QQ 会话，避免重复发送。'

export function AgentConversation({ chat, bridge }: { chat: MonitorChatItem; bridge?: BridgeSettingsConfig }) {
  const model = (bridge?.backend === 'codex' ? bridge.codex_model : bridge?.model)?.trim()
  if (!bridge?.backend || !model) {
    return <p className="p-4 text-sm text-[var(--muted)]">请先在「MCP 接入与队列」配置前台值守后端和模型。</p>
  }
  // Changing any part of the destination destroys the entire draft, history and pending authorization.
  return (
    <Conversation
      key={JSON.stringify([chat.session_id, bridge.backend, model])}
      chat={chat}
      backend={bridge.backend}
      model={model}
      timeoutSeconds={bridge.turn_timeout_seconds || 150}
    />
  )
}

function Conversation({ chat, backend, model, timeoutSeconds }: {
  chat: MonitorChatItem; backend: Backend; model: string; timeoutSeconds: number
}) {
  const [draft, setDraft] = useState('')
  const [history, setHistory] = useState<Turn[]>([])
  const [replyToChat, setReplyToChat] = useState(false)
  const [busy, setBusy] = useState<'webui' | 'relay' | null>(null)
  const [error, setError] = useState('')
  const request = useRef<AbortController | null>(null)
  const stream = useRef<HTMLDivElement>(null)
  const message = draft.trim()
  const length = Array.from(message).length
  const disabled = !!busy || !length || length > messageLimit
  const canRelay = chat.session_id === `qq:${chat.chat_type}:${chat.target_id}` && /^\d+$/.test(chat.target_id)
  const relay = canRelay && replyToChat

  useEffect(() => () => {
    // Stop waiting locally. The server may still deliver a previously authorized reply.
    request.current?.abort()
    request.current = null
  }, [])
  useEffect(() => {
    if (stream.current) stream.current.scrollTop = stream.current.scrollHeight
  }, [history])

  const reset = () => {
    if (request.current) return
    setReplyToChat(false)
    setDraft('')
    setHistory([])
    setError('')
  }

  const submit = async () => {
    if (disabled || request.current) return
    setReplyToChat(false)
    setError('')
    if (!window.crypto?.randomUUID) {
      setError('当前浏览器无法生成请求编号，请通过本机地址或 HTTPS 打开控制台。')
      return
    }
    const controller = new AbortController()
    request.current = controller
    setBusy(relay ? 'relay' : 'webui')
    const timer = window.setTimeout(() => controller.abort(), (timeoutSeconds + 30) * 1000)
    try {
      const result = await apiRequest<Result>('/api/monitor/agent', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({
          session_id: chat.session_id,
          expected_backend: backend,
          expected_model: model,
          message,
          history: history.flatMap(turn => [
            { role: 'user', content: turn.message },
            {
              role: 'assistant', content: Array.from(turn.result.reply).slice(0, messageLimit).join(''),
              sent: turn.result.delivery === 'sent',
            },
          ]),
          reply_to_chat: relay,
          request_id: crypto.randomUUID(),
        }),
      })
      if (request.current !== controller) return
      if (!result?.ok || !result.reply?.trim() || result.backend !== backend || result.model !== model ||
        !Object.hasOwn(deliveryLabels, result.delivery)) {
        setError('Agent 返回的信息不完整或模型已变化，请刷新控制台。' + (relay ? '发送状态未知，' + checkDelivery : ''))
        return
      }
      setHistory(prev => [...prev, { message, result }].slice(-historyLimit / 2))
      setDraft('')
    } catch (err) {
      if (request.current !== controller) return
      const reason = controller.signal.aborted ? '等待 Agent 回复超时。'
        : err instanceof TypeError ? '与控制台的连接中断。'
        : err instanceof Error ? err.message : String(err)
      // An explicit backend rejection (including a generation timeout) is authoritative.
      // A lost response or an upstream gateway error leaves delivery unconfirmed.
      const lostResponse = controller.signal.aborted || err instanceof TypeError || /^HTTP 5\d\d$/.test(reason)
      setError(reason + (relay && lostResponse ? ' 发送状态未知，' + checkDelivery : ''))
    } finally {
      window.clearTimeout(timer)
      if (request.current === controller) {
        request.current = null
        setBusy(null)
      }
    }
  }

  return (
    <section aria-label="Agent 对话" className="flex min-h-0 flex-1 flex-col gap-3 overflow-y-auto">
      <div className="space-y-1 rounded-lg bg-[var(--surface-alt)] p-3 text-xs leading-5 text-[var(--text-secondary)]">
        <div className="flex flex-wrap items-center gap-2">
          <strong className="break-all">{backendName[backend]} · {model}</strong>
          <span>前台值守 Bot 需已启动并接管当前会话。</span>
        </div>
        <p>本次输入、最近会话文本和 Agent 历史会交给该模型，消耗对应账号额度。默认仅在控制台展示回复。</p>
      </div>

      <div ref={stream} role="log" aria-label="Agent 对话记录" className="min-h-24 flex-1 space-y-3 overflow-y-auto pr-1 text-sm">
        {history.length === 0 && (
          <p className="py-6 text-center text-xs leading-5 text-[var(--muted)]">
            续聊保留最近 {historyLimit} 条消息，每条最多 {messageLimit} 字。切换会话、模型或离开此页后清空。
          </p>
        )}
        {history.map(({ message: input, result }, i) => (
          <div key={i} className="space-y-2">
            <div className="ml-auto w-fit max-w-[90%] whitespace-pre-wrap break-words rounded-xl bg-[var(--accent-soft)] px-3 py-2">{input}</div>
            <div className="w-fit max-w-[90%] whitespace-pre-wrap break-words rounded-xl bg-[var(--surface-alt)] px-3 py-2">{result.reply}</div>
            <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--muted)]">
              <Badge tone={deliveryLabels[result.delivery].tone}>{deliveryLabels[result.delivery].text}</Badge>
              <span className="break-all">{backendName[result.backend]} · {result.model} · 会话上下文 {result.context_count} 条</span>
              {result.detail && <span className="break-words">{result.detail}</span>}
              {result.delivery === 'unknown' && !result.detail?.includes('核对') && (
                <span className="text-[var(--warn)]">{checkDelivery}</span>
              )}
            </div>
          </div>
        ))}
      </div>

      {error && <p role="alert" className="break-words text-xs text-[var(--danger)]">{error}</p>}
      <Textarea
        aria-label="Agent 消息"
        rows={2}
        disabled={!!busy}
        value={draft}
        placeholder="输入给 Agent 的消息，按回车换行"
        onChange={e => { setDraft(e.target.value); setError('') }}
      />
      {canRelay && (
        <div className="space-y-1 text-xs leading-5">
          <label className="flex items-start gap-2">
            <input
              type="checkbox"
              className="mt-1 accent-[var(--accent)]"
              checked={relay}
              disabled={!!busy}
              onChange={e => setReplyToChat(e.target.checked)}
            />
            <span className="break-words">
              仅本次将回复发送到 QQ {chat.chat_type === 'group' ? '群聊' : '私聊'}「<bdi>{chat.display_name}</bdi>」({chat.target_id})
            </span>
          </label>
          {(relay || busy === 'relay') && (
            <p role="status" className="text-[var(--warn)]">
              将直接发送一条纯文本回复，不会发送你的输入。切换会话或离开页面不会取消已提交的发送，清空记录也不会撤回消息。
            </p>
          )}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <span className={`mr-auto text-xs ${length > messageLimit ? 'text-[var(--danger)]' : 'text-[var(--muted)]'}`}>
          {length} / {messageLimit} 字
        </span>
        <Button size="sm" variant="ghost" disabled={!!busy} onClick={reset}>清空 Agent 对话</Button>
        <Button size="sm" variant={relay ? 'danger' : 'primary'} disabled={disabled} onClick={() => void submit()}>
          {busy === 'relay' ? '正在生成并发送…' : busy ? '正在生成…' : relay ? '生成并发送到 QQ' : '仅在控制台生成'}
        </Button>
      </div>
    </section>
  )
}
