import { useEffect, useRef, useState } from 'react'
import { Button, Textarea } from '@/components/ui/Primitives'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'

type Mode = 'preview' | 'generate'
type Message = { role: 'user' | 'assistant'; content: string }
type Result = { ok: boolean; reply: string; context_count: number; model: string }

const historyLimit = 20
const messageLimit = 4000

// Mounted with the selected session as its React key. No transcript is persisted.
export function SessionSimulation({ sessionId }: { sessionId: string }) {
  const { config } = useApp()
  const [draft, setDraft] = useState('')
  const [history, setHistory] = useState<Message[]>([])
  const [preview, setPreview] = useState<Result | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<Mode | null>(null)
  const request = useRef<AbortController | null>(null)
  const stream = useRef<HTMLDivElement>(null)
  const model = [config?.models.fast_model, config?.models.memory].find(m => m?.provider && m.model)
  const message = draft.trim()
  const length = Array.from(message).length
  const disabled = !!busy || !length || length > messageLimit

  useEffect(() => () => request.current?.abort(), [])
  useEffect(() => {
    const el = stream.current
    if (el) el.scrollTop = preview ? 0 : el.scrollHeight
  }, [history, preview])

  const reset = () => {
    request.current?.abort()
    request.current = null
    setDraft('')
    setHistory([])
    setPreview(null)
    setError('')
    setBusy(null)
  }

  const run = async (mode: Mode) => {
    if (disabled || request.current) return
    const controller = new AbortController()
    request.current = controller
    setBusy(mode)
    setPreview(null)
    setError('')
    try {
      const result = await apiRequest<Result>('/api/monitor/simulate', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({
          session_id: sessionId,
          message,
          mode,
          history: history.map(({ role, content }) => ({
            role, content: Array.from(content).slice(0, messageLimit).join(''),
          })),
        }),
      })
      if (controller.signal.aborted) return
      if (!result.ok || !result.reply?.trim()) throw new Error('没有收到有效结果，请重试。')
      if (mode === 'preview') {
        setPreview(result)
      } else {
        const pair: Message[] = [{ role: 'user', content: message }, { role: 'assistant', content: result.reply }]
        setHistory(previous => [...previous, ...pair].slice(-historyLimit))
        setDraft('')
      }
    } catch (err) {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : String(err))
    } finally {
      if (request.current === controller) {
        request.current = null
        setBusy(null)
      }
    }
  }

  return (
    <section aria-label="模拟对话" className="flex min-h-0 flex-1 flex-col gap-3">
      <div className="rounded-lg bg-[var(--surface-alt)] p-3 text-xs leading-5 text-[var(--text-secondary)]">
        <strong>预览仅在本机进行。</strong>生成会将当前会话最近的文本、模拟历史和输入发送给直连模型
        （优先 fast_model，其次 memory），可能产生费用。不会向 QQ 发消息、写入记忆或调用工具。
        <div className="text-[var(--muted)]">
          {model ? `直连模型 · ${model.provider} / ${model.model}` : '尚未配置直连模型，可先预览提示词。'}
        </div>
        {history.some(item => Array.from(item.content).length > messageLimit) && (
          <p className="text-[var(--warn)]">长回复在后续请求中只保留前 {messageLimit} 字。</p>
        )}
      </div>
      <div ref={stream} className="min-h-24 flex-1 space-y-3 overflow-y-auto pr-1 text-sm">
        {preview ? (
          <div className="space-y-2">
            <div className="flex items-center justify-between text-xs text-[var(--muted)]">
              <span>提示词预览 · 会话上下文 {preview.context_count} 条</span>
              <Button size="sm" variant="ghost" onClick={() => setPreview(null)}>关闭预览</Button>
            </div>
            <pre className="whitespace-pre-wrap break-words rounded-lg bg-[var(--bg)] p-3 text-xs leading-5">{preview.reply}</pre>
          </div>
        ) : history.length ? history.map((item, i) => (
          <div key={i} className={item.role === 'user' ? 'flex justify-end' : 'flex'}>
            <div className={`max-w-[90%] whitespace-pre-wrap break-words rounded-xl px-3 py-2 ${item.role === 'user'
              ? 'bg-[var(--accent-soft)]' : 'bg-[var(--surface-alt)]'}`}>{item.content}</div>
          </div>
        )) : (
          <p className="py-6 text-center text-xs leading-5 text-[var(--muted)]">
            模拟历史仅保留最近 {historyLimit} 条。切换会话或离开本页后清空。
          </p>
        )}
      </div>
      {error && <p role="alert" className="text-xs text-[var(--danger)]">{error}</p>}
      <Textarea
        aria-label="模拟消息"
        rows={3}
        value={draft}
        disabled={!!busy}
        placeholder="输入想试试的消息，按回车换行"
        onChange={e => { setDraft(e.target.value); setPreview(null); setError('') }}
      />
      <div className="flex flex-wrap items-center gap-2">
        <span className={`mr-auto text-xs ${length > messageLimit ? 'text-[var(--danger)]' : 'text-[var(--muted)]'}`}>
          {length} / {messageLimit} 字
        </span>
        <Button size="sm" variant="ghost" onClick={reset}>清空模拟</Button>
        <Button size="sm" disabled={disabled} onClick={() => void run('preview')}>
          {busy === 'preview' ? '预览中…' : '预览提示词'}
        </Button>
        <Button size="sm" variant="primary" disabled={disabled || !model} onClick={() => void run('generate')}>
          {busy === 'generate' ? '生成中…' : '调用模型生成'}
        </Button>
      </div>
    </section>
  )
}
