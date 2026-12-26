export async function apiRequest<T>(path: string, options: RequestInit = {}): Promise<T> {
  const res = await fetch(path, {
    credentials: 'same-origin',
    headers: {
      'Content-Type': 'application/json',
      ...(options.headers || {}),
    },
    ...options,
  })
  if (res.status === 401 && !path.startsWith('/api/webui/auth/')) {
    window.dispatchEvent(new CustomEvent('maibot-webui-unauthenticated'))
  }
  const data = await res.json().catch(() => ({}))
  if (!res.ok) {
    const detail = (data as { detail?: string; error?: string }).detail || (data as { error?: string }).error
    throw new Error(detail || `HTTP ${res.status}`)
  }
  return data as T
}

export function fmtTime(ts?: number | null): string {
  if (!ts) return '-'
  return new Date(ts * 1000).toLocaleString('zh-CN', { hour12: false })
}

export function fmtShortTime(ts?: number | null): string {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  const now = new Date()
  const pad = (n: number) => String(n).padStart(2, '0')
  const hms = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
  if (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  ) {
    return hms
  }
  const md = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
  if (d.getFullYear() === now.getFullYear()) {
    return `${md} ${pad(d.getHours())}:${pad(d.getMinutes())}`
  }
  return `${d.getFullYear()}-${md} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

export function splitCsv(raw: string): string[] {
  return raw
    .split(/[,，\n]/)
    .map((s) => s.trim())
    .filter(Boolean)
}

export function formatSessionLabel(
  s: { session_id: string; display_name?: string; platform?: string; chat_type?: string },
  allSessions: Array<{ session_id: string; display_name?: string }>,
): string {
  const base = (s.display_name || '').trim() || s.session_id
  const duplicate = allSessions.filter((other) => ((other.display_name || '').trim() || other.session_id) === base).length > 1
  if (!duplicate) return base
  if (s.session_id.startsWith('internal:')) return `${base}（内部会话）`
  if (s.session_id.startsWith('webui:')) return `${base}（WebUI 调试）`
  if (s.chat_type === 'group') return `${base}（群聊）`
  if (s.chat_type === 'private') return `${base}（私聊）`
  return `${base}（${s.platform || '其他'}）`
}
