import { useCallback, useEffect, useState } from 'react'
import { RefreshCw, Sparkles, Trash2 } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, formatSessionLabel } from '@/lib/api'
import { Badge, Button, Card, Field, Input, Select, Switch, Textarea } from '@/components/ui/Primitives'
import type { SessionEditor, SessionSummary } from '@/types/api'

type Row = { session_id: string; display_name?: string; active: boolean } & Record<string, unknown>

export function SessionEditorPanel({ editor, enabled, sessions }: {
  editor: SessionEditor
  enabled: boolean
  sessions: SessionSummary[]
}) {
  const { toast } = useApp()
  const [busy, setBusy] = useState(false)
  const [states, setStates] = useState<Row[]>([])
  const [sid, setSid] = useState('')
  const [active, setActive] = useState(true)
  const [draft, setDraft] = useState<Record<string, string>>({})
  const { title, fields } = editor
  const url = '/api/modules/' + encodeURIComponent(editor.module)
  const load = useCallback(async () => {
    try {
      const res = await apiRequest<{ states: Row[] }>(url)
      setStates(res.states || [])
    } catch (err) {
      toast('加载失败 ' + String(err), 'error')
    }
  }, [url, toast])
  useEffect(() => { void load() }, [load])

  function select(id: string) {
    const saved = states.find(row => row.session_id === id)
    setSid(id)
    setActive(saved?.active ?? true)
    setDraft(Object.fromEntries(fields.map(f => [f.key, String(saved?.[f.key] ?? f.default ?? '')])))
  }

  async function submit(id: string, remove = false) {
    if (!id) return toast('请先选择目标聊天会话', 'error')
    if (remove && !window.confirm('确认移除该会话的' + title + '？')) return
    setBusy(true)
    try {
      await apiRequest(url + '/' + encodeURIComponent(id), remove
        ? { method: 'DELETE' }
        : { method: 'PUT', body: JSON.stringify({ ...draft, active }) })
      if (remove && sid === id) select('')
      toast((remove ? '已移除' : '已保存') + title, 'ok')
      await load()
    } catch (err) {
      toast('操作失败 ' + String(err), 'error')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {!enabled && <div className="rounded-xl bg-[var(--warn-soft)] px-3.5 py-2.5 text-xs text-[var(--warn)]">
        插件已停用。仍可编辑已保存的会话设置，启用插件后生效。
      </div>}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        <Card className="flex flex-col gap-3.5 lg:col-span-5">
          <div className="flex items-center gap-2 border-b border-[var(--border)] pb-2 text-sm font-semibold">
            <Sparkles className="h-4 w-4 text-[var(--accent)]" /> 编辑会话{title}
          </div>
          <Field label="目标聊天会话">
            <Select value={sid} onChange={e => select(e.target.value)} disabled={busy}>
              <option value="">选择群聊或私聊会话...</option>
              {sessions.map(s => <option key={s.session_id} value={s.session_id}>
                {formatSessionLabel(s, sessions)}
              </option>)}
              {states.filter(st => !sessions.some(s => s.session_id === st.session_id)).map(st =>
                <option key={st.session_id} value={st.session_id}>{st.display_name || st.session_id}</option>)}
            </Select>
          </Field>
          {fields.map(f => {
            const value = draft[f.key] ?? f.default ?? ''
            const set = (v: string) => setDraft(old => ({ ...old, [f.key]: v }))
            return <Field label={f.label} key={f.key}>
              {f.options
                ? <Select value={value} onChange={e => set(e.target.value)}>
                    {Object.entries(f.options).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
                  </Select>
                : f.rows
                  ? <Textarea rows={f.rows} placeholder={f.placeholder} value={value} onChange={e => set(e.target.value)} />
                  : <Input placeholder={f.placeholder} value={value} onChange={e => set(e.target.value)} />}
            </Field>
          })}
          <Switch label={editor.switch_label} checked={active} onChange={setActive} />
          <Button disabled={busy || !sid} onClick={() => void submit(sid)}>保存{title}</Button>
        </Card>
        <Card className="flex flex-col gap-3 lg:col-span-7">
          <div className="flex items-center justify-between border-b border-[var(--border)] pb-2 text-sm font-semibold">
            已保存的{title} ({states.length})
            <Button size="sm" variant="ghost" onClick={() => void load()}><RefreshCw className="h-4 w-4" /> 刷新</Button>
          </div>
          {!states.length && <p className="text-sm text-[var(--muted)]">暂无会话配置</p>}
          {states.map(st => (
            <div key={st.session_id} className="flex flex-col gap-2 rounded-xl border border-[var(--border)] p-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <strong className="mr-auto">{st.display_name || formatSessionLabel(st, sessions)}</strong>
                <Badge tone={st.active ? 'ok' : 'default'}>{st.active ? '已激活' : '已暂停'}</Badge>
                <Button size="sm" variant="secondary" disabled={busy} onClick={() => select(st.session_id)}>编辑</Button>
                <Button size="sm" variant="ghost" disabled={busy} onClick={() => void submit(st.session_id, true)}>
                  <Trash2 className="h-4 w-4" /> 移除
                </Button>
              </div>
              {fields.filter(f => st[f.key]).map(f =>
                <div className="break-words text-xs" key={f.key}>
                  <span className="mr-2 text-[var(--muted)]">{f.label}</span>
                  {f.options?.[String(st[f.key])] ?? String(st[f.key])}
                </div>)}
            </div>
          ))}
        </Card>
      </div>
    </div>
  )
}
