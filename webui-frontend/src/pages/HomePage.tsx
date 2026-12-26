import { useNavigate } from 'react-router-dom'
import { Activity, ArrowRight, Box, Cpu, Database, MessageSquare, Network, Settings, Store, Wifi } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { availableOffline } from '@/lib/offline'
import { Badge, Card, StatusLight } from '@/components/ui/Primitives'

export function HomePage() {
  const { status, config, offline } = useApp()
  const navigate = useNavigate()

  const memStats = status?.memory.stats || {}
  const queue = status?.learning.queue || {}
  const pendingByType = status?.learning.pending_by_type || {}
  const embConfigured = Boolean(config?.models.embedding.provider && config?.models.embedding.model)
  const imgEmbConfigured = Boolean(config?.models.image_embedding.provider && config?.models.image_embedding.model)

  const watchdog = status?.watchdog
  const hasTargets = Boolean(config?.onebot.allow_all_groups || config?.onebot.allow_all_users
    || config?.onebot.allow_groups.length || config?.onebot.allow_users.length)
  const needsSetup = !config?.onebot.enabled || !hasTargets
  const shortcuts = [
    {
      title: '对话监控',
      desc: `实时气泡、门控退避与决策耗时追踪 · 记录 ${status?.stats.traces ?? 0} 条`,
      path: '/monitor',
      icon: Activity,
      badge: watchdog?.lag_count
        ? { text: `卡顿 ${watchdog.lag_count}`, tone: 'warn' as const }
        : { text: '实时', tone: 'ok' as const },
    },
    {
      title: '模型管理',
      desc: '管理模型厂商、向量模型和后台任务分工',
      path: '/config/model',
      icon: Box,
      badge: embConfigured && imgEmbConfigured ? { text: '已配置', tone: 'ok' as const } : { text: '待配置', tone: 'warn' as const },
    },
    {
      title: 'Bot 设置',
      desc: '切换人设方案、聊天防抖/引用、学习与记忆开关',
      path: '/config/bot',
      icon: Settings,
    },
    {
      title: '学习',
      desc: `表达 ${status?.learning.expressions_count ?? 0} · 黑话 ${status?.learning.jargons_count ?? 0} · 表情包 ${status?.learning.emojis?.total ?? 0}`,
      path: '/resource/learning',
      icon: MessageSquare,
    },
    {
      title: '长期记忆',
      desc: `段落 ${memStats.paragraphs ?? 0} · 关系 ${memStats.relations ?? 0} · 画像 ${memStats.profiles ?? 0}`,
      path: '/resource/knowledge-base',
      icon: Database,
    },
    {
      title: '相通',
      desc: `共享组 ${config?.sharing_groups.length ?? 0} · 已接入会话 ${status?.stats.sessions ?? 0}`,
      path: '/chat-management',
      icon: Network,
    },
    {
      title: '适配器设置',
      desc: status?.onebot.ws_connected ? `OneBot 已连接 (${status.onebot.bot_qq})` : '配置 OneBot 与 Focus 会话组',
      path: '/adapter-management',
      icon: Wifi,
    },
    {
      title: '插件管理',
      desc: '安装插件，管理各个会话的使用权限',
      path: '/plugin-market',
      icon: Store,
    },
    {
      title: 'MCP 接入与队列',
      desc: `授权 ${status?.stats.grants ?? 0} 个 · 待处理后台任务 ${queue.PENDING ?? 0}`,
      path: '/mcp',
      icon: Cpu,
    },
  ]

  return (
    <div className="flex flex-col gap-5">
      <div>
        <h2 className="m-0 text-xl font-semibold">控制台概览</h2>
        <p className="mt-1 text-sm text-[var(--muted)]">
          Silica · 机器人昵称为 {config?.personality.nickname || '未设置'}。可在 Bot 设置中更改昵称和人设。
        </p>
      </div>

      {(offline || needsSetup) && (
        <Card className="space-y-2">
          <div className="flex items-center gap-2 text-sm font-semibold">
            <Wifi className="h-4 w-4 text-[var(--accent)]" />
            {needsSetup ? '接入 OneBot v11' : '检查联机设置'}
          </div>
          <p className="text-sm leading-6 text-[var(--text-secondary)]">
            在适配器设置中填写 HTTP 和 WebSocket 地址、令牌及允许收发的群或私聊，再启用 OneBot。
            {offline ? '离线保存后不会自动接入。联机前请确认白名单和自动值守设置。' : '保存后可测试连接并拉取通讯录。'}
          </p>
          <button type="button" className="inline-flex items-center gap-1 text-sm text-[var(--accent)] hover:underline" onClick={() => navigate('/adapter-management')}>
            查看适配器设置 <ArrowRight className="h-3.5 w-3.5" />
          </button>
        </Card>
      )}

      {!offline && (
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Card>
          <div className="flex items-center justify-between text-xs text-[var(--muted)]">
            <span>OneBot 连接</span>
            <StatusLight state={status?.onebot.ws_connected ? 'ok' : 'warn'} />
          </div>
          <div className="mt-2 text-lg font-semibold">
            {status?.onebot.ws_connected ? 'WebSocket 已连接' : status?.onebot.enabled ? '等待重连' : '未启用'}
          </div>
          <div className="mt-1 truncate text-xs text-[var(--muted)]">
            Bot QQ: {status?.onebot.bot_qq || '未识别'} {status?.onebot.bot_nickname || ''}
          </div>
        </Card>

        <Card>
          <div className="flex items-center justify-between text-xs text-[var(--muted)]">
            <span>MCP Streamable HTTP</span>
            <StatusLight state={status?.mcp.running ? 'ok' : 'warn'} />
          </div>
          <div className="mt-2 truncate font-mono text-sm font-semibold">{status?.mcp.url || '-'}</div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            在途调用: {status?.mcp.in_flight_calls ?? 0} · 授权数: {status?.stats.grants ?? 0}
          </div>
        </Card>

        <Card>
          <div className="flex items-center justify-between text-xs text-[var(--muted)]">
            <span>A_Memorix 长期记忆</span>
            <StatusLight state={status?.memory.state === 'ready' ? 'ok' : 'warn'} />
          </div>
          <div className="mt-2 text-lg font-semibold">
            {status?.memory.state || '-'}
          </div>
          <div className="mt-1 truncate text-xs text-[var(--muted)]">
            模式: {status?.memory.retrieval_mode || '-'} · 段落 {memStats.paragraphs ?? 0} / 画像 {memStats.profiles ?? 0}
          </div>
        </Card>

        <Card>
          <div className="flex items-center justify-between text-xs text-[var(--muted)]">
            <span>后台学习队列 ({status?.learning.llm_executor || 'agent'})</span>
            <Badge tone={(queue.PENDING ?? 0) > 0 ? 'warn' : 'ok'}>待认领 {queue.PENDING ?? 0}</Badge>
          </div>
          <div className="mt-2 text-lg font-semibold">
            消息 {status?.stats.messages ?? 0} / 会话 {status?.stats.sessions ?? 0}
          </div>
          <div className="mt-1 text-xs text-[var(--muted)]">
            chat:{pendingByType.chat_learn ?? 0} · img:{pendingByType.image_caption ?? 0} · emoji:{pendingByType.emoji_tag ?? 0}
          </div>
        </Card>
      </div>
      )}

      {/* Quick Shortcuts */}
      <div>
        <h3 className="mb-3 text-sm font-semibold text-[var(--text-secondary)]">常用入口</h3>
        <div className="grid grid-cols-1 gap-3 md:grid-cols-2 lg:grid-cols-3">
          {shortcuts.filter(item => !offline || availableOffline(item.path)).map((item) => {
            const Icon = item.icon
            return (
              <button
                key={item.path}
                type="button"
                onClick={() => navigate(item.path)}
                className="group flex items-start gap-3 rounded-xl border border-[var(--border)] bg-[var(--surface)] p-4 text-left transition hover:border-[var(--accent)] cursor-pointer"
              >
                <div className="rounded-lg bg-[var(--accent-soft)] p-2 text-[var(--accent)]">
                  <Icon className="h-5 w-5" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-[var(--text)]">{item.title}</span>
                    {item.badge ? (
                      <Badge tone={item.badge.tone}>{item.badge.text}</Badge>
                    ) : (
                      <ArrowRight className="h-4 w-4 text-[var(--muted)] transition-transform group-hover:translate-x-0.5 group-hover:text-[var(--accent)]" />
                    )}
                  </div>
                  <p className="mt-1 text-xs text-[var(--muted)]">{item.desc}</p>
                </div>
              </button>
            )
          })}
        </div>
      </div>
    </div>
  )
}
