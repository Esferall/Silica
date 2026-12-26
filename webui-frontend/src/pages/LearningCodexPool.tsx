import { useCallback, useEffect, useRef, useState } from 'react'
import { LogIn, RefreshCw, Users } from 'lucide-react'
import { Badge, Button, Select } from '@/components/ui/Primitives'
import { apiRequest, fmtShortTime } from '@/lib/api'
import { useApp } from '@/context/AppContext'
import { QuotaWindows, type QuotaWindow } from './AccountQuota'

type PoolAccount = {
  id: string
  state: string
  auth_invalid: boolean
  account: string
  plan: string
  enabled: boolean
  busy: boolean
  activity: string
  busy_since: number
  can_cancel: boolean
  model: string
  models: string[]
  completed: number
  checked: number
  cooldown_until: number
  windows: QuotaWindow[]
  message: string
}

export type LearningPoolSnapshot = {
  mode: 'off' | 'only' | 'prefer'
  accounts: PoolAccount[]
  worker_enabled: boolean
  error: boolean
}

const path = '/api/bridge/codex-pool'
const hints = {
  off: '沿用原有 API 与退化设置。登录后台账号后，核对身份并启用，再选择调度方式。',
  only: '只用已启用的后台账号。全部不可用时，队列任务等待，记忆模块的直接请求返回失败。',
  prefer: '优先在已启用的账号间轮流分配。全部不可用时沿用原有 API 与 AGY 退化设置。',
}

const activities: Record<string, string> = {
  refresh: '正在查询账号和额度', verify: '自动核实授权与额度', remove: '正在退出并移除',
  login: '等待浏览器授权', add: '添加账号，等待浏览器授权', configure: '正在保存设置',
  chat_learn: '整理聊天摘要', text_learn: '学习文本', memory_extract: '提取记忆',
  image_caption: '生成图片描述', emoji_tag: '标注表情', memory: '处理记忆请求', vlm: '识别图片',
  learner: '执行学习任务', emoji: '处理表情',
}

function Elapsed({ since }: { since: number }) {
  const [now, setNow] = useState(Date.now)
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [])
  const seconds = Math.max(0, Math.floor(now / 1000 - since))
  return <span className="tabular-nums text-[var(--muted)]">已用 {seconds} 秒</span>
}

export function LearningCodexPool({ onSnapshot }: {
  onSnapshot?: (snapshot: LearningPoolSnapshot | null) => void
}) {
  const { toast } = useApp()
  const [pool, setPool] = useState<LearningPoolSnapshot | null>(null)
  const [error, setError] = useState('')
  const [pending, setPending] = useState<Record<string, string>>({})
  const version = useRef(0)
  const working = Object.keys(pending).length > 0 || !!pool?.accounts.some(a => a.busy)

  useEffect(() => {
    onSnapshot?.(error ? null : pool)
  }, [pool, error, onSnapshot])

  const update = useCallback(async () => {
    if (document.hidden) return
    const current = ++version.current
    try {
      const value = await apiRequest<LearningPoolSnapshot>(path)
      if (current === version.current) {
        setPool(value)
        setError('')
      }
    } catch {
      if (current === version.current) setError('读取后台账号失败，请检查值守服务。')
    }
  }, [])
  useEffect(() => {
    void update()
    const timer = window.setInterval(update, working ? 1500 : 6000)
    document.addEventListener('visibilitychange', update)
    return () => {
      version.current++
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', update)
    }
  }, [working, update])

  async function change(action: string, options: Record<string, unknown> = {}) {
    const slot = String(options.slot || '')
    const key = action === 'cancel' || action === 'configure' ? action + slot : slot || action
    if (pending[key]) return
    version.current++
    setPending(old => ({ ...old, [key]: action }))
    try {
      const value = await apiRequest<LearningPoolSnapshot>(path, { method: 'POST', body: JSON.stringify({ action, ...options }) })
      version.current++
      setPool(value)
      setError('')
      if (action === 'cancel') toast('已取消操作', 'ok')
      if (action === 'mode' || action === 'configure') {
        const current = value.accounts.find(a => a.id === slot)
        toast(current?.busy && !current.enabled ? '已停用，当前任务结束后不再接单' : '后台调度设置已保存', 'ok')
      }
    } catch (e) {
      toast(e instanceof Error ? e.message : '后台账号操作失败', 'error')
    } finally {
      setPending(old => {
        const next = { ...old }
        delete next[key]
        return next
      })
      void update()
    }
  }

  const loggingIn = Object.values(pending).some(v => v === 'add' || v === 'login') ||
    pool?.accounts.some(a => a.activity === 'login' || a.activity === 'add')
  const disabled = !pool || pool.error || !!error
  const active = pool?.accounts.filter(a => a.enabled).length ?? 0
  return (
    <section aria-label="后台学习账号池" className="space-y-3 rounded-xl border border-[var(--border)] bg-[var(--bg)]/40 p-3.5">
      <div className="flex flex-wrap items-center gap-2">
        <Users className="h-4 w-4 text-[var(--accent)]" />
        <span className="text-sm font-semibold">后台学习 · Codex 账号池</span>
        <Badge tone={pool && pool.mode !== 'off' ? 'accent' : 'default'}>{active} / {pool?.accounts.length ?? 0} 已启用</Badge>
        <div className="ml-auto flex flex-wrap items-center gap-2">
          <Select className="!w-auto" aria-label="后台调度方式" disabled={disabled || !!pending.mode} value={pool && !error && !pool.error ? pool.mode : '' }
            onChange={e => void change('mode', { mode: e.target.value })}>
            {(!pool || error || pool.error) && <option value="">{error || pool?.error ? '状态不可用' : '读取中…'}</option>}
            <option value="off">关闭账号池</option>
            <option value="prefer">优先用池</option>
            <option value="only">只用池</option>
          </Select>
          <Button variant="secondary" size="sm" disabled={disabled || loggingIn} onClick={() => void change('add')}>
            <LogIn className="h-3.5 w-3.5" />{loggingIn ? '等待浏览器授权' : '添加并登录后台账号'}
          </Button>
        </div>
      </div>
      <div className="text-xs leading-5 text-[var(--muted)]">
        调度方式适用于记忆模块的文本请求、后台识图和学习队列。{pool && !error && !pool.error && hints[pool.mode]} 前台聊天账号仍由你手动切换。
        {pool?.mode === 'off' && active > 0 && !error && (
          <div className="text-[var(--warn)]">账号已启用，调度仍关闭。选择「优先用池」或「只用池」后才会分配任务。</div>
        )}
        {loggingIn && <div className="text-[var(--accent)]">请在浏览器选择后台专用的 ChatGPT 账号，授权完成后回到这里确认。</div>}
        {pool && !pool.worker_enabled && <div className="text-[var(--warn)]">后台学习未启用 API 队列，记忆模块的直接请求仍按上方设置执行。</div>}
        {pool?.mode === 'only' && !active && <div className="text-[var(--warn)]">还没有启用的账号，学习任务将等待。</div>}
        {error && <div className="text-[var(--danger)]">{error} <Button size="sm" onClick={() => void update()}>重试</Button></div>}
        {pool?.error && <div className="text-[var(--danger)]">账号池配置无法读取，队列已暂停。请检查 data/learning_codex_pool.json。</div>}
      </div>
      {pool?.accounts.map((a, i) => {
        const signed = a.state === 'signed_in'
        const cooling = a.cooldown_until * 1000 > Date.now()
        const operation = a.activity || pending[a.id]
        const configuring = !!pending['configure' + a.id]
        const cancelling = !!pending['cancel' + a.id]
        const locked = disabled || a.busy || !!operation || configuring || cancelling
        const stale = !!error || !!a.message || !a.checked || Date.now() / 1000 - a.checked > 900
        const expired = !signed && a.auth_invalid
        const label = !signed ? (expired ? '授权失效 · 已停用' : a.state === 'duplicate' ? '重复账号' : '待登录')
          : !a.enabled ? '已停用' : cooling ? '冷却中' : pool.mode === 'off' ? '调度已关闭'
          : a.busy || operation ? '已启用' : stale ? '待核实' : '可用'
        const running = a.busy && !a.can_cancel && operation !== 'remove'
        return (
          <div key={a.id} className="space-y-2 border-t border-[var(--border)] pt-3 text-xs" data-pool-slot={i + 1}>
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold">#{i + 1} {a.account || '后台账号'}</span>
              {a.plan && <Badge>{a.plan.toUpperCase()}</Badge>}
              <Badge tone={label === '可用' ? 'ok' : expired ? 'danger' : cooling || !signed || label === '待核实' ? 'warn' : 'default'}>{label}</Badge>
              {(operation || a.busy) && (
                <span role="status" className="inline-flex items-center gap-1.5 text-[var(--accent)]">
                  <RefreshCw className="h-3.5 w-3.5 animate-spin" />
                  {cancelling ? '正在取消' : activities[operation] || '正在执行后台任务'}
                  {!!a.busy_since && <Elapsed since={a.busy_since} />}
                </span>
              )}
              <span className="text-[var(--muted)]">已返回 {a.completed} 次</span>
              <div className="ml-auto flex flex-wrap items-center gap-1.5">
                {signed && <>
                  <Select aria-label={'后台模型 ' + (i + 1)} className="!w-auto max-w-52" disabled={locked}
                    value={a.model} onChange={e => void change('configure', { slot: a.id, model: e.target.value, enabled: a.enabled })}>
                    {a.models.map(m => <option key={m} value={m}>{m}</option>)}
                  </Select>
                  <Button size="sm" variant={a.enabled ? 'secondary' : 'primary'}
                    disabled={a.enabled ? disabled || configuring || operation === 'remove' : locked || !a.model}
                    onClick={() => void change('configure', { slot: a.id, enabled: !a.enabled })}>
                    {a.enabled ? '停用' : '启用'}
                  </Button>
                </>}
                {a.can_cancel && <Button size="sm" disabled={cancelling || disabled}
                  onClick={() => void change('cancel', { slot: a.id })}>
                  {operation === 'login' || operation === 'add' ? '取消登录' : '取消查询'}
                </Button>}
                {signed && !a.can_cancel && <Button size="sm" variant="ghost" disabled={locked} onClick={() => void change('refresh', { slot: a.id })}>
                  <RefreshCw className="h-3.5 w-3.5" /> 查额度
                </Button>}
                <Button size="sm" variant="ghost" disabled={locked || loggingIn} onClick={() => void change('login', { slot: a.id })}>
                  {signed || expired ? '重新登录' : '登录'}
                </Button>
                <Button size="sm" variant="ghost" disabled={locked} onClick={() => {
                  if (window.confirm('退出并移除此后台账号？前台聊天登录不变。')) void change('remove', { slot: a.id })
                }}>移除</Button>
              </div>
            </div>
            {signed && a.windows.length > 0 && <QuotaWindows windows={a.windows} checked={a.checked} stale={stale} />}
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[var(--muted)] empty:hidden">
              {running && <span>{a.enabled ? '可以先停用，当前任务会继续完成。' : '当前任务结束后不再接单。'}任务结束后可切换模型、登录或移除。</span>}
              {cooling && <span>预计 {fmtShortTime(a.cooldown_until)} 再试</span>}
              {!a.busy && !operation && a.message && <span className="text-[var(--warn)]">{a.message}</span>}
            </div>
          </div>
        )
      })}
    </section>
  )
}
