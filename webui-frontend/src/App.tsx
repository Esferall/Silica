import { Component, lazy, Suspense, type ReactNode } from 'react'
import { BrowserRouter, Navigate, Route, Routes } from 'react-router-dom'
import { AppProvider } from '@/context/AppContext'
import { AppShell } from '@/components/layout/AppShell'
import { HomePage } from '@/pages/HomePage'

const BotConfigPage = lazy(() => import('@/pages/BotConfigPage').then(m => ({ default: m.BotConfigPage })))
const ModelConfigPage = lazy(() => import('@/pages/ModelConfigPage').then(m => ({ default: m.ModelConfigPage })))
const AdapterPage = lazy(() => import('@/pages/AdapterPage').then(m => ({ default: m.AdapterPage })))
const SharingGroupsPage = lazy(() => import('@/pages/SharingGroupsPage').then(m => ({ default: m.SharingGroupsPage })))
const LearningPage = lazy(() => import('@/pages/learning/LearningPage').then(m => ({ default: m.LearningPage })))
const MemoryPage = lazy(() => import('@/pages/memory/MemoryPage').then(m => ({ default: m.MemoryPage })))
const McpAccessPage = lazy(() => import('@/pages/McpAccessPage').then(m => ({ default: m.McpAccessPage })))
const ChatMonitorPage = lazy(() => import('@/pages/ChatMonitorPage').then(m => ({ default: m.ChatMonitorPage })))
const LogsPage = lazy(() => import('@/pages/LogsPage').then(m => ({ default: m.LogsPage })))
const PluginMarketPage = lazy(() => import('@/pages/PluginMarketPage').then(m => ({ default: m.PluginMarketPage })))
const VoiceTtsPage = lazy(() => import('@/pages/VoiceTtsPage').then(m => ({ default: m.VoiceTtsPage })))
import { pages } from '@/plugins/registry'
import { useApp } from '@/context/AppContext'
const LocalDirsPage = lazy(() => import('@/pages/LocalDirsPage').then(m => ({ default: m.LocalDirsPage })))
const SchedulesPage = lazy(() => import('@/pages/SchedulesPage').then(m => ({ default: m.SchedulesPage })))

class PageBoundary extends Component<{ children: ReactNode }> {
  state = { failed: false }

  static getDerivedStateFromError() {
    return { failed: true }
  }

  render() {
    if (this.state.failed) {
      return (
        <div role="alert" className="text-sm">
          页面加载失败，请检查本机服务是否已更新。
          <button className="ml-2 text-[var(--accent)] hover:underline" onClick={() => window.location.reload()}>重新加载</button>
        </div>
      )
    }
    return <Suspense fallback={<p role="status">正在加载页面…</p>}>{this.props.children}</Suspense>
  }
}

export function App() {
  return (
    <BrowserRouter>
      <AppProvider>
        <AppShell>
          <PageBoundary>
            <Routes>
              <Route path="/" element={<HomePage />} />
              <Route path="/config/bot" element={<BotConfigPage />} />
              <Route path="/config/model" element={<ModelConfigPage />} />
              <Route path="/adapter-management" element={<AdapterPage />} />
              <Route path="/resource/learning" element={<LearningPage />} />
              <Route path="/resource/expression" element={<Navigate to="/resource/learning?tab=expression" replace />} />
              <Route path="/resource/jargon" element={<Navigate to="/resource/learning?tab=jargon" replace />} />
              <Route path="/resource/emoji" element={<Navigate to="/resource/learning?tab=emoji" replace />} />
              <Route path="/chat-management" element={<SharingGroupsPage />} />
              <Route path="/resource/knowledge-base" element={<MemoryPage />} />
              <Route path="/local-dirs" element={<LocalDirsPage />} />
              <Route path="/plugin-market" element={<PluginMarketPage />} />
              <Route path="/voice-tts" element={<VoiceTtsPage />} />
              {pages.map(({ key, path, Component }) => (
                <Route key={key} path={path} element={<PluginPage name={key}><Component /></PluginPage>} />
              ))}
              <Route path="/schedules" element={<SchedulesPage />} />
              <Route path="/mcp" element={<McpAccessPage />} />
              <Route path="/monitor" element={<ChatMonitorPage />} />
              <Route path="/logs" element={<LogsPage />} />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Routes>
          </PageBoundary>
        </AppShell>
      </AppProvider>
    </BrowserRouter>
  )
}

function PluginPage({ name, children }: { name: string; children: ReactNode }) {
  const { status } = useApp()
  if (!status) return null
  return status.plugin_workspaces?.includes(name) ? children : <Navigate to="/plugin-market" replace />
}
