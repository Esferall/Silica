import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import { AboutSilica } from '@/components/AboutSilica'
import { Lock } from 'lucide-react'
import { Button, Card, Input } from '@/components/ui/Primitives'
import { apiRequest } from '@/lib/api'
import type { AppConfig, SystemStatus } from '@/types/api'

export type ToastKind = 'info' | 'ok' | 'error'

export interface ToastItem {
  id: number
  message: string
  kind: ToastKind
}

interface AppContextValue {
  config: AppConfig | null
  status: SystemStatus | null
  promptVersion: string
  loading: boolean
  offline: boolean
  theme: 'light' | 'dark'
  toggleTheme: () => void
  refreshConfig: () => Promise<AppConfig>
  refreshStatus: () => Promise<SystemStatus>
  saveConfigPatch: (patch: Record<string, unknown>, successMsg?: string) => Promise<AppConfig>
  toast: (message: string, kind?: ToastKind) => void
  toasts: ToastItem[]
  dismissToast: (id: number) => void
}

const AppContext = createContext<AppContextValue | null>(null)

export function AppProvider({ children }: { children: React.ReactNode }) {
  const [config, setConfig] = useState<AppConfig | null>(null)
  const [status, setStatus] = useState<SystemStatus | null>(null)
  const [promptVersion, setPromptVersion] = useState('')
  const [loading, setLoading] = useState(true)
  const [authenticated, setAuthenticated] = useState<boolean | null>(null)
  const [loginToken, setLoginToken] = useState('')
  const [startupError, setStartupError] = useState('')
  const [loginError, setLoginError] = useState('')
  const [loginBusy, setLoginBusy] = useState(false)
  const [toasts, setToasts] = useState<ToastItem[]>([])
  const [theme, setTheme] = useState<'light' | 'dark'>(() => {
    const saved = localStorage.getItem('maibot_mcp_theme')
    return saved === 'light' || saved === 'dark' ? saved : 'dark'
  })
  const toastSeq = useRef(1)

  useEffect(() => {
    document.documentElement.classList.toggle('dark', theme === 'dark')
    localStorage.setItem('maibot_mcp_theme', theme)
  }, [theme])

  const toggleTheme = useCallback(() => {
    setTheme((prev) => (prev === 'dark' ? 'light' : 'dark'))
  }, [])

  const dismissToast = useCallback((id: number) => {
    setToasts((prev) => prev.filter((item) => item.id !== id))
  }, [])

  const toast = useCallback((message: string, kind: ToastKind = 'info') => {
    const id = toastSeq.current++
    setToasts((prev) => [...prev.slice(-3), { id, message, kind }])
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((item) => item.id !== id))
    }, 3600)
  }, [])

  const refreshConfig = useCallback(async () => {
    const res = await apiRequest<{ config: AppConfig; prompt_version: string }>('/api/config')
    setConfig(res.config)
    setPromptVersion(res.prompt_version)
    return res.config
  }, [])

  const refreshStatus = useCallback(async () => {
    const res = await apiRequest<SystemStatus>('/api/status')
    setStatus(res)
    setPromptVersion(res.prompt_version)
    return res
  }, [])

  const saveConfigPatch = useCallback(
    async (patch: Record<string, unknown>, successMsg?: string) => {
      const res = await apiRequest<{ ok: boolean; config: AppConfig; prompt_version: string }>('/api/config', {
        method: 'PUT',
        body: JSON.stringify(patch),
      })
      setConfig(res.config)
      setPromptVersion(res.prompt_version)
      refreshStatus().catch(() => {})
      if (successMsg) {
        toast(successMsg, 'ok')
      }
      return res.config
    },
    [refreshStatus, toast]
  )

  useEffect(() => {
    const onUnauth = () => {
      setAuthenticated(false)
      setConfig(null)
      setStatus(null)
      setToasts([])
    }
    window.addEventListener('maibot-webui-unauthenticated', onUnauth)
    return () => window.removeEventListener('maibot-webui-unauthenticated', onUnauth)
  }, [])

  useEffect(() => {
    let active = true
    apiRequest<{ authenticated: boolean; auth_enabled: boolean }>('/api/webui/auth/check')
      .then((chk) => {
        if (!active) return
        setAuthenticated(chk.authenticated)
        if (!chk.authenticated) {
          setLoading(false)
        }
      })
      .catch(() => {
        if (active) {
          setAuthenticated(false)
          setLoading(false)
        }
      })
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    if (authenticated !== true) return
    let active = true
    setLoading(true)
    setStartupError('')
    Promise.all([refreshConfig(), refreshStatus()])
      .catch((err) => {
        if (active) setStartupError(`初始化加载失败: ${err instanceof Error ? err.message : String(err)}`)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    const timer = window.setInterval(() => {
      if (!document.hidden) {
        refreshStatus().catch(() => {})
      }
    }, 5000)
    const onVisibility = () => {
      if (!document.hidden) {
        refreshStatus().catch(() => {})
      }
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => {
      active = false
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', onVisibility)
    }
  }, [authenticated, refreshConfig, refreshStatus])

  const submitLogin = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!loginToken.trim()) return
    setLoginBusy(true)
    setLoginError('')
    try {
      const res = await apiRequest<{ valid: boolean; message?: string }>('/api/webui/auth/verify', {
        method: 'POST',
        body: JSON.stringify({ token: loginToken.trim() }),
      })
      if (res.valid) {
        setLoginToken('')
        setLoading(true)
        setAuthenticated(true)
      } else {
        setLoginError(res.message || 'Token 验证未通过')
      }
    } catch (err) {
      setLoginError(err instanceof Error ? err.message : String(err))
    } finally {
      setLoginBusy(false)
    }
  }

  if (authenticated === false) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--bg)] p-4 text-[var(--text)]">
        <Card className="w-full max-w-md space-y-4 p-6">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-[var(--accent-soft)] text-[var(--accent)]">
              <Lock className="h-4 w-4" />
            </div>
            <div>
              <h1 className="text-base font-semibold">Silica 控制台登录</h1>
              <p className="text-xs text-[var(--muted)]">请输入 data/webui_auth.json 中的 access_token</p>
            </div>
          </div>
          <form onSubmit={submitLogin} className="space-y-3">
            <Input
              type="password"
              autoFocus
              placeholder="控制台访问令牌"
              autoComplete="current-password"
              value={loginToken}
              onChange={(ev) => setLoginToken(ev.target.value)}
            />
            {loginError && <p className="text-xs text-[var(--danger)]">{loginError}</p>}
            <Button type="submit" variant="primary" className="w-full" disabled={loginBusy || !loginToken.trim()}>
              {loginBusy ? '验证中...' : '验证并进入控制台'}
            </Button>
          </form>
          <AboutSilica login />
        </Card>
      </div>
    )
  }

  // A deep link may mount a polling page. Wait for both auth and the server's
  // operating mode before allowing any page effects to run.
  if (authenticated !== true || loading || !config || !status) {
    return (
      <div className="grid min-h-screen place-content-center gap-3 bg-[var(--bg)] p-4 text-center text-sm text-[var(--text)]">
        <p role="status">{startupError || '正在加载 Silica 控制台…'}</p>
        {startupError && <Button onClick={() => window.location.reload()}>重新加载</Button>}
      </div>
    )
  }

  return (
    <AppContext.Provider
      value={{
        config,
        status,
        promptVersion,
        loading,
        offline: status.offline !== false,
        theme,
        toggleTheme,
        refreshConfig,
        refreshStatus,
        saveConfigPatch,
        toast,
        toasts,
        dismissToast,
      }}
    >
      {children}
    </AppContext.Provider>
  )
}

export function useApp() {
  const ctx = useContext(AppContext)
  if (!ctx) throw new Error('useApp must be used inside AppProvider')
  return ctx
}
