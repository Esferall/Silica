import React, { useEffect, useRef, useState } from 'react'
import { AboutSilica } from '@/components/AboutSilica'
import { NavLink, useLocation, useNavigate } from 'react-router-dom'
import {
  Activity,
  Box,
  Clock,
  Cpu,
  Database,
  FolderLock,
  MessageSquare,
  Moon,
  Network,
  PanelLeftClose,
  PanelLeftOpen,
  RefreshCw,
  ScrollText,
  Settings,
  Store,
  Sun,
  Volume2,
  Wifi,
} from 'lucide-react'
import { pages } from '@/plugins/registry'
import { useApp } from '@/context/AppContext'
import { availableOffline, onlineOnly } from '@/lib/offline'
import { Button, Card, StatusLight, ToastContainer } from '@/components/ui/Primitives'

interface NavItemDef {
  label: string
  path: string
  icon: React.ComponentType<{ className?: string }>
  key?: string
}

interface NavSectionDef {
  title: string
  items: NavItemDef[]
}

const SIDEBAR_SECTIONS: NavSectionDef[] = [
  {
    title: '配置管理',
    items: [
      { label: 'Bot 设置', path: '/config/bot', icon: Settings },
      { label: '模型管理', path: '/config/model', icon: Box },
      { label: '适配器设置', path: '/adapter-management', icon: Wifi },
    ],
  },
  {
    title: '常用能力',
    items: [
      { label: '语音合成 TTS', path: '/voice-tts', icon: Volume2 },
      ...pages,
      { label: '定时日程', path: '/schedules', icon: Clock },
    ],
  },
  {
    title: '资源管理',
    items: [
      { label: '学习', path: '/resource/learning', icon: MessageSquare },
      { label: '相通', path: '/chat-management', icon: Network },
      { label: '长期记忆', path: '/resource/knowledge-base', icon: Database },
      { label: '本机目录白名单', path: '/local-dirs', icon: FolderLock },
      { label: '插件管理', path: '/plugin-market', icon: Store },
    ],
  },
  {
    title: '运行监控',
    items: [
      { label: '对话监控', path: '/monitor', icon: Activity },
      { label: 'MCP 接入与队列', path: '/mcp', icon: Cpu },
    ],
  },
]

export function AppShell({ children }: { children: React.ReactNode }) {
  const { status, offline, theme, toggleTheme, refreshConfig, refreshStatus, toast, toasts, dismissToast } = useApp()
  const location = useLocation()
  const navigate = useNavigate()
  const blocked = offline && !availableOffline(location.pathname)
  const isLogs = !offline && location.pathname.startsWith('/logs')
  const lastWorkspacePathRef = useRef<string>('/')
  const [compact, setCompact] = useState(() => window.matchMedia('(max-width: 767px)').matches)
  const [menuOpen, setMenuOpen] = useState(false)
  const [sidebarCollapsed, setSidebarCollapsed] = useState<boolean>(() => {
    try {
      return localStorage.getItem('maibot_mcp_sidebar_collapsed') === '1'
    } catch {
      return false
    }
  })

  useEffect(() => {
    if (!location.pathname.startsWith('/logs')) {
      lastWorkspacePathRef.current = `${location.pathname}${location.search}`
    }
  }, [location.pathname, location.search])

  useEffect(() => {
    const media = window.matchMedia('(max-width: 767px)')
    const resize = () => {
      setCompact(media.matches)
      setMenuOpen(false)
    }
    media.addEventListener('change', resize)
    return () => media.removeEventListener('change', resize)
  }, [])

  const showSidebar = compact ? menuOpen : !sidebarCollapsed
  const toggleSidebar = () => {
    if (compact) {
      setMenuOpen(prev => !prev)
      return
    }
    setSidebarCollapsed((prev) => {
      const next = !prev
      try {
        localStorage.setItem('maibot_mcp_sidebar_collapsed', next ? '1' : '0')
      } catch {
        // ignore
      }
      return next
    })
  }

  const oneBotConnected = Boolean(status?.onebot.ws_connected)
  const mcpRunning = Boolean(status?.mcp.running)
  const memReady = status?.memory.state === 'ready'

  return (
    <div className="flex min-h-screen bg-[var(--bg)] text-[var(--text)]">
      {compact && menuOpen && (
        <button type="button" aria-label="关闭侧边栏" onClick={toggleSidebar} className="fixed inset-0 z-40 bg-black/40" />
      )}
      {showSidebar && (
        <aside className="fixed left-0 top-0 z-50 flex h-dvh md:sticky md:z-auto w-56 shrink-0 flex-col border-r border-[var(--border)] bg-[var(--surface)]">
        {/* Logo Area -> Home */}
        <button
          type="button"
          aria-label="Silica 首页"
          onClick={() => { setMenuOpen(false); navigate('/') }}
          className="flex items-center gap-3 border-b border-[var(--border)] px-4 py-3.5 text-left transition hover:bg-[var(--surface-alt)]/60 cursor-pointer"
        >
          <div className="grid h-9 w-9 place-items-center rounded-xl bg-gradient-to-br from-[#3b71f6] to-[#7c5cff] text-base font-bold text-white shadow-xs">
            S
          </div>
          <div className="min-w-0">
            <div className="truncate text-sm font-semibold text-[var(--text)]">Silica</div>
            <div className="truncate text-[11px] text-[var(--muted)]">
              {status ? `v${status.version}` : '本地控制台'}
            </div>
          </div>
        </button>

        {/* Grouped Menu Sections */}
        <nav className="flex-1 overflow-y-auto px-3 py-3">
          {SIDEBAR_SECTIONS.map((sec) => (
            <div key={sec.title} className="mb-4">
              <div className="mb-1.5 px-2.5 text-[11px] font-semibold tracking-wider text-[var(--muted)] uppercase">
                {sec.title}
              </div>
              <div className="flex flex-col gap-0.5">
                {sec.items.map((item) => {
                  if (item.key && !status?.plugin_workspaces?.includes(item.key)) return null
                  const Icon = item.icon
                  if (offline && !availableOffline(item.path)) {
                    return (
                      <button
                        key={item.path}
                        type="button"
                        disabled
                        title={onlineOnly}
                        className="flex cursor-not-allowed items-center gap-2.5 px-2.5 py-2 text-sm text-[var(--muted)] opacity-65"
                      >
                        <Icon className="h-4 w-4 shrink-0" />
                        <span className="truncate">{item.label}</span>
                      </button>
                    )
                  }
                  return (
                    <NavLink
                      key={item.path}
                      to={item.path}
                      onClick={() => setMenuOpen(false)}
                      className={({ isActive }) =>
                        `flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium transition ${
                          isActive
                            ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                            : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)]'
                        }`
                      }
                    >
                      <Icon className="h-4 w-4 shrink-0" />
                      <span className="truncate">{item.label}</span>
                    </NavLink>
                  )
                })}
              </div>
            </div>
          ))}
        </nav>

        {/* Footer Live Status Lights */}
        {offline ? (
          <div className="border-t border-[var(--border)] p-4 text-xs leading-5 text-[var(--muted)]">
            <span className="block font-medium text-[var(--text)]">本机配置</span>
            OneBot、MCP 和后台任务均已停止
          </div>
        ) : (
        <div className="flex flex-col gap-1.5 border-t border-[var(--border)] p-3 text-xs">
          <div className="flex items-center justify-between rounded-lg bg-[var(--surface-alt)] px-2.5 py-1.5">
            <span className="flex items-center gap-2 text-[var(--text-secondary)]">
              <StatusLight state={oneBotConnected ? 'ok' : 'warn'} />
              OneBot
            </span>
            <span className={oneBotConnected ? 'text-[var(--ok)]' : 'text-[var(--warn)]'}>
              {oneBotConnected ? '已连接' : '离线'}
            </span>
          </div>
          <div className="flex items-center justify-between rounded-lg bg-[var(--surface-alt)] px-2.5 py-1.5">
            <span className="flex items-center gap-2 text-[var(--text-secondary)]">
              <StatusLight state={mcpRunning ? 'ok' : 'warn'} />
              MCP
            </span>
            <span className="font-mono text-[var(--muted)]">
              {mcpRunning ? `:${status?.mcp.port}` : '停止'}
            </span>
          </div>
          <div className="flex items-center justify-between rounded-lg bg-[var(--surface-alt)] px-2.5 py-1.5">
            <span className="flex items-center gap-2 text-[var(--text-secondary)]">
              <StatusLight state={memReady ? 'ok' : 'warn'} />
              A_Memorix
            </span>
            <span className={memReady ? 'text-[var(--ok)]' : 'text-[var(--warn)]'}>
              {status?.memory.state || '-'}
            </span>
          </div>
        </div>
        )}
        </aside>
      )}

      {/* Main Content Area */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex h-13 items-center justify-between gap-2 border-b border-[var(--border)] bg-[var(--surface)]/95 px-2 sm:gap-4 sm:px-6 backdrop-blur">
          <div className="flex items-center gap-2">
            <button
              type="button"
              aria-expanded={showSidebar}
              title={showSidebar ? '收起侧边栏' : '展开侧边栏'}
              onClick={toggleSidebar}
              className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] p-1.5 text-[var(--text-secondary)] hover:border-[var(--accent)] hover:text-[var(--text)] cursor-pointer"
            >
              {!showSidebar ? (
                <PanelLeftOpen className="h-4 w-4" />
              ) : (
                <PanelLeftClose className="h-4 w-4" />
              )}
            </button>
            <div className="inline-flex whitespace-nowrap rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5 text-xs font-medium">
              <button
                type="button"
                onClick={() => navigate(isLogs ? lastWorkspacePathRef.current || '/' : location.pathname)}
                className={`rounded-md px-3 py-1 transition cursor-pointer ${
                  !isLogs
                    ? 'bg-[var(--surface)] text-[var(--text)] shadow-xs'
                    : 'text-[var(--muted)] hover:text-[var(--text)]'
                }`}
              >
                控制台
              </button>
              <button
                type="button"
                disabled={offline}
                title={offline ? onlineOnly : undefined}
                onClick={() => navigate('/logs')}
                className={`flex items-center gap-1 rounded-md px-3 py-1 transition cursor-pointer disabled:cursor-not-allowed disabled:opacity-50 ${
                  isLogs
                    ? 'bg-[var(--surface)] text-[var(--text)] shadow-xs'
                    : 'text-[var(--muted)] hover:text-[var(--text)]'
                }`}
              >
                <ScrollText className="h-3.5 w-3.5" />
                日志
              </button>
            </div>
            {!offline && status?.onebot.bot_qq && (
              <span className="hidden text-xs text-[var(--muted)] md:inline">
                Bot QQ: <span className="font-mono">{status.onebot.bot_qq}</span>
              </span>
            )}
          </div>

          <div className="flex items-center gap-1 sm:gap-2">
            <AboutSilica />
            <button
              type="button"
              title="刷新配置与状态"
              onClick={() =>
                Promise.all([refreshConfig(), refreshStatus()])
                  .then(() => toast('已刷新状态与配置', 'ok'))
                  .catch((e) => toast(e instanceof Error ? e.message : String(e), 'error'))
              }
              className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] p-1.5 text-[var(--text-secondary)] hover:border-[var(--accent)] hover:text-[var(--text)] cursor-pointer"
            >
              <RefreshCw className="h-4 w-4" />
            </button>
            <button
              type="button"
              title={theme === 'dark' ? '切换浅色主题' : '切换深色主题'}
              onClick={toggleTheme}
              className="rounded-lg border border-[var(--border)] bg-[var(--surface-alt)] p-1.5 text-[var(--text-secondary)] hover:border-[var(--accent)] hover:text-[var(--text)] cursor-pointer"
            >
              {theme === 'dark' ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            </button>
          </div>
        </header>

        <main className="mx-auto w-full max-w-7xl flex-1 px-3 py-5 sm:px-6" key={offline ? 'offline' : 'online'}>
          {offline && (
            <div role="status" className="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl bg-[var(--accent-soft)] px-4 py-3 text-xs leading-5">
              <strong className="text-[var(--accent)]">离线模式</strong>
              <span>仅保存本机配置，不连接外部服务。需要联机时，请用 <code>silica --online</code> 重新启动。</span>
            </div>
          )}
          {blocked ? (
            <Card className="space-y-3">
              <h2 className="font-semibold">此页面需要联机运行</h2>
              <p className="text-sm text-[var(--muted)]">离线时可编辑 Bot、模型和适配器设置。账号授权和运行数据仅在联机后可用。</p>
              <Button onClick={() => navigate('/')}>返回控制台</Button>
            </Card>
          ) : children}
        </main>
      </div>

      <ToastContainer toasts={toasts} onDismiss={dismissToast} />
    </div>
  )
}
