import { useCallback, useEffect, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Code2,
  Download,
  ExternalLink,
  FileText,
  HelpCircle,
  RefreshCw,
  RotateCcw,
  ScanSearch,
  Settings2,
  ShieldAlert,
  Star,
  ThumbsUp,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import {
  Badge,
  Button,
  Card,
  Drawer,
  Field,
  FolderTabs,
  Input,
  Modal,
  SearchInput,
  Select,
  Textarea,
} from '@/components/ui/Primitives'
import { apiRequest, fmtTime } from '@/lib/api'
import { InstalledPluginsPanel } from '@/pages/InstalledPluginsPanel'
import type {
  InstalledPluginItem,
  InstalledPluginsListResponse,
  PluginCompatFilter,
  PluginCompatStatus,
  PluginMarketItem,
  PluginMarketSearchResponse,
  PluginMarketSettingsResponse,
  PluginMarketSort,
  PluginMarketSourceId,
} from '@/types/api'

type PageViewTab = 'installed' | 'market'
type DetailTab = 'compat' | 'readme' | 'releases'

const INCOMPATIBLE_HOOK_SET = new Set([
  'maisaka.replyer.before_model_request',
  'maisaka.replyer.after_response',
  'maisaka.planner.after_response',
])

const SORT_OPTIONS: Array<{ value: PluginMarketSort; label: string }> = [
  { value: 'name', label: '按名称排序 (A-Z)' },
  { value: 'downloads', label: '按总下载量排序' },
  { value: 'likes', label: '按点赞数排序' },
  { value: 'rating', label: '按评分排序' },
  { value: 'downloads_growth_7d', label: '7 天下载飙升榜' },
  { value: 'likes_growth_7d', label: '7 天点赞飙升榜' },
  { value: 'downloads_growth_30d', label: '30 天下载飙升榜' },
  { value: 'likes_growth_30d', label: '30 天点赞飙升榜' },
]

function compatBadgeProps(status: PluginCompatStatus): {
  tone: 'danger' | 'warn' | 'ok'
  label: string
} {
  if (status === 'incompatible') {
    return { tone: 'danger', label: '确定不可用' }
  }
  if (status === 'verified') {
    return { tone: 'ok', label: '确定可用（已实测）' }
  }
  return { tone: 'warn', label: '不一定（待验证）' }
}

function decisionSourceLabel(source: string): string {
  switch (source) {
    case 'override':
      return '人工实测归档'
    case 'manifest':
      return 'Manifest 清单规则阻断'
    case 'ast':
      return '已执行源码 AST 扫描'
    default:
      return '仅完成清单扫描（点开自动扫源码）'
  }
}

function PluginIcon({
  name,
  iconUrl,
  size = 'md',
}: {
  name: string
  iconUrl?: string | null
  size?: 'md' | 'lg'
}) {
  const [broken, setBroken] = useState(false)
  const dim = size === 'lg' ? 'h-12 w-12 text-base rounded-xl' : 'h-10 w-10 text-sm rounded-xl'
  const initial = (name.trim().charAt(0) || 'P').toUpperCase()

  useEffect(() => {
    setBroken(false)
  }, [iconUrl])

  if (iconUrl && !broken) {
    return (
      <img
        src={iconUrl}
        alt={name}
        loading="lazy"
        onError={() => setBroken(true)}
        className={`${dim} shrink-0 border border-[var(--border)] bg-[var(--surface-alt)] object-cover`}
      />
    )
  }
  return (
    <div
      className={`${dim} grid shrink-0 place-items-center border border-[var(--border)] bg-[var(--accent-soft)] font-semibold text-[var(--accent)]`}
    >
      {initial}
    </div>
  )
}

export function PluginMarketPage() {
  const { toast } = useApp()

  const [queryInput, setQueryInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [category, setCategory] = useState('')
  const [compatStatus, setCompatStatus] = useState<PluginCompatFilter>('all')
  const [sortBy, setSortBy] = useState<PluginMarketSort>('name')
  const [page, setPage] = useState(1)

  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [searchData, setSearchData] = useState<PluginMarketSearchResponse | null>(null)

  // Source settings modal
  const [settingsOpen, setSettingsOpen] = useState(false)
  const [infoSource, setInfoSource] = useState<PluginMarketSourceId>('cnb')
  const [dlSource, setDlSource] = useState<PluginMarketSourceId>('cnb')
  const [savingSettings, setSavingSettings] = useState(false)

  // Detail drawer state
  const [activePluginId, setActivePluginId] = useState<string | null>(null)
  const [detailPlugin, setDetailPlugin] = useState<PluginMarketItem | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [rescanning, setRescanning] = useState(false)
  const [detailScanError, setDetailScanError] = useState<string | null>(null)
  const [detailTab, setDetailTab] = useState<DetailTab>('compat')

  // README state
  const [readmeLoading, setReadmeLoading] = useState(false)
  const [readmeContent, setReadmeContent] = useState<string | null>(null)
  const [readmeMeta, setReadmeMeta] = useState<{ source: string; ref: string; source_type: string } | null>(null)
  const [readmeError, setReadmeError] = useState<string | null>(null)

  // Manual override form state
  const [overrideNote, setOverrideNote] = useState('')
  const [overrideTestedVer, setOverrideTestedVer] = useState('')
  const [savingOverride, setSavingOverride] = useState(false)

  // Installed plugins runtime state
  const [searchParams, setSearchParams] = useSearchParams()
  const activeWorkspaceId = (searchParams.get('plugin') || '').trim()
  const [pageTab, setPageTab] = useState<PageViewTab>('installed')
  const [installedPlugins, setInstalledPlugins] = useState<InstalledPluginItem[]>([])
  const [catalogVersion, setCatalogVersion] = useState('empty')
  const [installedLoading, setInstalledLoading] = useState(false)
  const [installingId, setInstallingId] = useState('')

  useEffect(() => {
    if (activeWorkspaceId) {
      setPageTab('installed')
    }
  }, [activeWorkspaceId])

  const openWorkspace = useCallback(
    (pluginId: string) => {
      const next = new URLSearchParams(searchParams)
      next.set('plugin', pluginId)
      setSearchParams(next)
      setPageTab('installed')
    },
    [searchParams, setSearchParams],
  )

  const closeWorkspace = useCallback(() => {
    const next = new URLSearchParams(searchParams)
    next.delete('plugin')
    setSearchParams(next)
  }, [searchParams, setSearchParams])

  const fetchInstalled = useCallback(async () => {
    setInstalledLoading(true)
    try {
      const res = await apiRequest<InstalledPluginsListResponse>('/api/plugins')
      setInstalledPlugins(res.plugins ?? [])
      setCatalogVersion(res.catalog_version ?? 'empty')
    } catch {
      // plugin_runtime may be absent in legacy test harnesses
    } finally {
      setInstalledLoading(false)
    }
  }, [])

  useEffect(() => {
    void fetchInstalled()
  }, [fetchInstalled])

  const handleInstallFromMarket = async (plugin: PluginMarketItem) => {
    if (!window.confirm(`确认从市场下载并安装插件「${plugin.name}」(${plugin.id}) 到独立虚拟环境？`)) {
      return
    }
    setInstallingId(plugin.id)
    try {
      await apiRequest('/api/plugins/install', {
        method: 'POST',
        body: JSON.stringify({ plugin_id: plugin.id, enabled: true }),
      })
      toast(`插件「${plugin.name}」已安装并启动`, 'ok')
      await fetchInstalled()
      setActivePluginId(null)
      setDetailPlugin(null)
      setPageTab('installed')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setInstallingId('')
    }
  }

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(queryInput)
      setPage(1)
    }, 240)
    return () => window.clearTimeout(timer)
  }, [queryInput])

  const fetchList = useCallback(
    async (forceRefresh = false) => {
      setLoading(true)
      setLoadError(null)
      try {
        const params = new URLSearchParams({
          query: debouncedQuery,
          category,
          compat_status: compatStatus,
          sort_by: sortBy,
          page: String(page),
          limit: '24',
          force_refresh: forceRefresh ? 'true' : 'false',
        })
        const res = await apiRequest<PluginMarketSearchResponse>(
          `/api/plugin-market/search?${params.toString()}`,
        )
        setSearchData(res)
        setInfoSource(res.information_source)
        setDlSource(res.download_source)
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err)
        setLoadError(msg)
      } finally {
        setLoading(false)
      }
    },
    [debouncedQuery, category, compatStatus, sortBy, page],
  )

  useEffect(() => {
    void fetchList(false)
  }, [fetchList])

  const openSourceSettings = async () => {
    setSettingsOpen(true)
    try {
      const st = await apiRequest<PluginMarketSettingsResponse>('/api/plugin-market/settings')
      setInfoSource(st.information_source)
      setDlSource(st.download_source)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const handleSaveSettings = async () => {
    setSavingSettings(true)
    try {
      await apiRequest('/api/plugin-market/settings', {
        method: 'PUT',
        body: JSON.stringify({
          information_source: infoSource,
          download_source: dlSource,
        }),
      })
      setSettingsOpen(false)
      toast('已切换插件市场源并清空缓存', 'ok')
      setPage(1)
      await fetchList(true)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingSettings(false)
    }
  }

  const syncUpdatedPluginIntoList = useCallback((updated: PluginMarketItem) => {
    setSearchData((prev) => {
      if (!prev) return prev
      const nextPlugins = prev.plugins.map((item) =>
        item.id === updated.id
          ? {
              ...item,
              compatibility: updated.compatibility,
            }
          : item,
      )
      return { ...prev, plugins: nextPlugins }
    })
  }, [])

  const openPluginDetail = async (item: PluginMarketItem) => {
    setActivePluginId(item.id)
    setDetailPlugin(item)
    setDetailTab('compat')
    setDetailScanError(null)
    setReadmeContent(null)
    setReadmeMeta(null)
    setReadmeError(null)
    setOverrideNote(item.compatibility.override?.note || '')
    setOverrideTestedVer(item.compatibility.override?.tested_version || item.version)
    setDetailLoading(true)

    try {
      const res = await apiRequest<{
        ok: boolean
        scan_error: string | null
        plugin: PluginMarketItem
      }>(`/api/plugin-market/plugins/${encodeURIComponent(item.id)}?auto_scan=true`)
      setDetailPlugin(res.plugin)
      setDetailScanError(res.scan_error)
      setOverrideNote(res.plugin.compatibility.override?.note || '')
      setOverrideTestedVer(res.plugin.compatibility.override?.tested_version || res.plugin.version)
      syncUpdatedPluginIntoList(res.plugin)
      // If AST scan turned an uncertain plugin into incompatible, refresh list counts quietly
      if (res.plugin.compatibility.status !== item.compatibility.status) {
        void fetchList(false)
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setDetailLoading(false)
    }
  }

  const handleManualRescan = async () => {
    if (!detailPlugin) return
    setRescanning(true)
    setDetailScanError(null)
    try {
      const res = await apiRequest<{ ok: boolean; plugin: PluginMarketItem }>(
        `/api/plugin-market/plugins/${encodeURIComponent(detailPlugin.id)}/scan`,
        { method: 'POST' },
      )
      setDetailPlugin(res.plugin)
      syncUpdatedPluginIntoList(res.plugin)
      toast('已完成最新源码归档拉取与 AST 静态扫描', 'ok')
      void fetchList(false)
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setDetailScanError(msg)
      toast(msg, 'error')
    } finally {
      setRescanning(false)
    }
  }

  const loadReadme = useCallback(
    async (pluginId: string, force = false) => {
      setReadmeLoading(true)
      setReadmeError(null)
      try {
        const res = await apiRequest<{
          ok: boolean
          content: string
          source: string
          ref: string
          source_type: string
        }>(
          `/api/plugin-market/plugins/${encodeURIComponent(pluginId)}/readme?force_refresh=${force ? 'true' : 'false'}`,
        )
        setReadmeContent(res.content)
        setReadmeMeta({ source: res.source, ref: res.ref, source_type: res.source_type })
      } catch (err) {
        setReadmeError(err instanceof Error ? err.message : String(err))
      } finally {
        setReadmeLoading(false)
      }
    },
    [],
  )

  useEffect(() => {
    if (activePluginId && detailTab === 'readme' && readmeContent === null && !readmeLoading && !readmeError) {
      void loadReadme(activePluginId, false)
    }
  }, [activePluginId, detailTab, readmeContent, readmeLoading, readmeError, loadReadme])

  const handleSetOverride = async (status: 'verified' | 'incompatible') => {
    if (!detailPlugin) return
    setSavingOverride(true)
    try {
      const res = await apiRequest<{ ok: boolean; plugin: PluginMarketItem }>(
        `/api/plugin-market/overrides/${encodeURIComponent(detailPlugin.id)}`,
        {
          method: 'PUT',
          body: JSON.stringify({
            status,
            note: overrideNote.trim(),
            tested_version: overrideTestedVer.trim() || detailPlugin.version,
          }),
        },
      )
      setDetailPlugin(res.plugin)
      syncUpdatedPluginIntoList(res.plugin)
      toast(
        status === 'verified' ? '已归档为「确定可用（已实测）」' : '已归档为「确定不可用」',
        'ok',
      )
      await fetchList(false)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingOverride(false)
    }
  }

  const handleResetOverride = async () => {
    if (!detailPlugin) return
    setSavingOverride(true)
    try {
      const res = await apiRequest<{ ok: boolean; plugin: PluginMarketItem }>(
        `/api/plugin-market/overrides/${encodeURIComponent(detailPlugin.id)}`,
        { method: 'DELETE' },
      )
      setDetailPlugin(res.plugin)
      setOverrideNote('')
      setOverrideTestedVer(res.plugin.version)
      syncUpdatedPluginIntoList(res.plugin)
      toast('已移除人工归档，恢复自动保守判定', 'ok')
      await fetchList(false)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingOverride(false)
    }
  }

  const counts = searchData?.status_counts ?? {
    all: 0,
    uncertain: 0,
    incompatible: 0,
    verified: 0,
  }

  return (
    <div className="flex flex-col gap-4">
      {/* Header (hidden while inside a dedicated plugin workspace to maximize space) */}
      {!activeWorkspaceId && (
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0">
            <div className="flex items-center gap-2.5">
              <h1 className="m-0 text-xl font-semibold text-[var(--text)]">插件管理与市场</h1>
              <Badge tone="accent">原生合约 + SDK v2 运行时</Badge>
            </div>
            <p className="mt-1 text-xs text-[var(--muted)]">
              Silica 默认不安装插件。可在这里管理本机原生插件和 maibot_sdk v2 市场插件，按会话设置使用权限。
            </p>
          </div>
        </div>
      )}

      {/* Top View Switcher (hidden while focused inside a dedicated plugin workspace) */}
      {!activeWorkspaceId && (
        <FolderTabs<PageViewTab>
          active={pageTab}
          onChange={(next) => {
            setPageTab(next)
          }}
          tabs={[
            { id: 'installed', label: '已安装插件', badge: installedPlugins.length },
            { id: 'market', label: '插件市场浏览', badge: counts.all },
          ]}
        />
      )}

      {pageTab === 'installed' && (
        <InstalledPluginsPanel
          plugins={installedPlugins}
          catalogVersion={catalogVersion}
          loading={installedLoading}
          activeWorkspaceId={activeWorkspaceId}
          onOpenWorkspace={openWorkspace}
          onCloseWorkspace={closeWorkspace}
          onRefresh={fetchInstalled}
        />
      )}

      {pageTab === 'market' && (
        <>
      {/* Status Tabs + Market Source Controls */}
      <FolderTabs<PluginCompatFilter>
        active={compatStatus}
        onChange={(next) => {
          setCompatStatus(next)
          setPage(1)
        }}
        tabs={[
          { id: 'all', label: '全部插件', badge: counts.all },
          { id: 'uncertain', label: '不一定（待验证）', badge: counts.uncertain },
          { id: 'incompatible', label: '确定不可用', badge: counts.incompatible },
          { id: 'verified', label: '确定可用（已实测）', badge: counts.verified },
        ]}
        trailing={
          <div className="flex flex-wrap items-center gap-2 text-xs text-[var(--muted)]">
            {searchData && (
              <>
                <span>AST 已扫：{searchData.ast_cached_count}</span>
                <span>人工归档：{searchData.overrides_count}</span>
              </>
            )}
            <Button size="sm" variant="secondary" onClick={() => void openSourceSettings()}>
              <Settings2 className="h-3.5 w-3.5" />
              源设置 ({infoSource.toUpperCase()} / {dlSource.toUpperCase()})
            </Button>
            <Button
              size="sm"
              variant="secondary"
              disabled={loading}
              onClick={() => {
                void fetchList(true).then(() => toast('已强制刷新市场索引', 'ok'))
              }}
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
              刷新索引
            </Button>
          </div>
        }
      />

      {/* Filter Bar */}
      <Card className="flex flex-wrap items-center gap-3 py-3">
        <SearchInput
          value={queryInput}
          onChange={setQueryInput}
          placeholder="搜索插件名称、ID、作者、描述、能力或阻断规则编号 (如 M-03, S-01, custom_pages)..."
          className="min-w-[260px] flex-1"
          inputClassName="py-2 text-sm"
        />
        <div className="w-44">
          <Select
            value={category}
            onChange={(e) => {
              setCategory(e.target.value)
              setPage(1)
            }}
          >
            <option value="">全部分类</option>
            {(searchData?.available_categories ?? []).map((cat) => (
              <option key={cat} value={cat}>
                {cat}
              </option>
            ))}
          </Select>
        </div>
        <div className="w-48">
          <Select
            value={sortBy}
            onChange={(e) => {
              setSortBy(e.target.value as PluginMarketSort)
              setPage(1)
            }}
          >
            {SORT_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </Select>
        </div>
      </Card>

      {/* Stats warning if official stats endpoint failed while browsing by name */}
      {searchData?.stats_error && (
        <div className="flex items-start gap-2.5 rounded-xl border border-[var(--warn)]/40 bg-[var(--warn-soft)] px-4 py-2.5 text-xs text-[var(--warn)]">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" />
          <div>
            <span className="font-semibold">官方下载/评分统计服务暂不可达：</span>
            <span>{searchData.stats_error}（插件清单与兼容性分析仍正常来自 {searchData.information_source.toUpperCase()}）</span>
          </div>
        </div>
      )}

      {/* Error State */}
      {loadError && (
        <Card className="border-[var(--danger)]/45 bg-[var(--danger-soft)]/30">
          <div className="flex items-start justify-between gap-4">
            <div className="flex items-start gap-2.5 text-sm text-[var(--danger)]">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
              <div>
                <div className="font-semibold">加载插件市场失败</div>
                <div className="mt-0.5 text-xs opacity-90">{loadError}</div>
              </div>
            </div>
            <Button size="sm" variant="secondary" onClick={() => void fetchList(true)}>
              重试
            </Button>
          </div>
        </Card>
      )}

      {/* Loading / Empty / Grid */}
      {loading && !searchData ? (
        <Card className="py-14 text-center text-sm text-[var(--muted)]">
          <RefreshCw className="mx-auto mb-2 h-5 w-5 animate-spin text-[var(--accent)]" />
          正在从 {infoSource.toUpperCase()} 拉取插件市场索引...
        </Card>
      ) : searchData && searchData.plugins.length === 0 ? (
        <Card className="py-12 text-center text-sm text-[var(--muted)]">
          当前筛选条件下没有匹配的插件。
        </Card>
      ) : (
        <div className="grid grid-cols-1 gap-3.5 md:grid-cols-2 xl:grid-cols-3">
          {(searchData?.plugins ?? []).map((item) => {
            const badge = compatBadgeProps(item.compatibility.status)
            const firstReason = item.compatibility.reasons[0]
            return (
              <div
                key={item.id}
                onClick={() => void openPluginDetail(item)}
                className="group flex cursor-pointer flex-col justify-between rounded-xl border border-[var(--border)] bg-[var(--surface)] p-4 shadow-xs transition hover:border-[var(--accent)]/60 hover:shadow-md"
              >
                <div>
                  {/* Card Top */}
                  <div className="flex items-start justify-between gap-2.5">
                    <div className="flex min-w-0 items-center gap-3">
                      <PluginIcon name={item.name} iconUrl={item.assets?.icon_64} />
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <h3 className="m-0 truncate text-sm font-semibold text-[var(--text)] group-hover:text-[var(--accent)]">
                            {item.name}
                          </h3>
                          <span className="shrink-0 font-mono text-[11px] text-[var(--muted)]">
                            v{item.version}
                          </span>
                        </div>
                        <div className="mt-0.5 truncate text-xs text-[var(--muted)]">
                          {item.author.name} · <span className="font-mono">{item.id}</span>
                        </div>
                      </div>
                    </div>

                    <Badge tone={badge.tone} className="shrink-0">
                      {item.compatibility.status === 'incompatible' && (
                        <ShieldAlert className="h-3 w-3" />
                      )}
                      {item.compatibility.status === 'verified' && (
                        <CheckCircle2 className="h-3 w-3" />
                      )}
                      {item.compatibility.status === 'uncertain' && (
                        <HelpCircle className="h-3 w-3" />
                      )}
                      {badge.label}
                    </Badge>
                  </div>

                  {/* Description */}
                  <p className="mt-2.5 line-clamp-2 min-h-[2.25rem] text-xs leading-relaxed text-[var(--text-secondary)]">
                    {item.description || '暂无描述'}
                  </p>

                  {/* Hard blocker callout or Manual note */}
                  {firstReason && (
                    <div
                      className={`mt-2 rounded-lg border px-2.5 py-1.5 text-[11px] leading-snug ${
                        item.compatibility.status === 'verified'
                          ? 'border-[var(--ok)]/30 bg-[var(--ok-soft)] text-[var(--ok)]'
                          : 'border-[var(--danger)]/30 bg-[var(--danger-soft)] text-[var(--danger)]'
                      }`}
                    >
                      <span className="mr-1 font-mono font-semibold">[{firstReason.code}]</span>
                      <span>{firstReason.message}</span>
                      {item.compatibility.reasons.length > 1 && (
                        <span className="ml-1 opacity-80">
                          (+{item.compatibility.reasons.length - 1} 项)
                        </span>
                      )}
                    </div>
                  )}

                  {/* Objective Feature Tags */}
                  {item.compatibility.tags.length > 0 && (
                    <div className="mt-2.5 flex flex-wrap gap-1">
                      {item.compatibility.tags.slice(0, 4).map((tag) => (
                        <Badge
                          key={tag}
                          tone={tag === '含插件专属页面' ? 'accent' : 'default'}
                          className="px-2 py-0.5 text-[10px]"
                        >
                          {tag}
                        </Badge>
                      ))}
                      {item.compatibility.tags.length > 4 && (
                        <Badge tone="default" className="px-1.5 py-0.5 text-[10px]">
                          +{item.compatibility.tags.length - 4}
                        </Badge>
                      )}
                    </div>
                  )}
                </div>

                {/* Footer Stats */}
                <div className="mt-3 flex items-center justify-between border-t border-[var(--border)] pt-2.5 text-[11px] text-[var(--muted)]">
                  <div className="flex items-center gap-3">
                    {item.stats ? (
                      <>
                        <span className="inline-flex items-center gap-1" title="下载量">
                          <Download className="h-3 w-3" />
                          {item.stats.downloads}
                        </span>
                        <span className="inline-flex items-center gap-1" title="点赞">
                          <ThumbsUp className="h-3 w-3" />
                          {item.stats.likes}
                        </span>
                        <span className="inline-flex items-center gap-1" title="评分">
                          <Star className="h-3 w-3" />
                          {item.stats.rating.toFixed(1)}
                        </span>
                      </>
                    ) : (
                      <span>暂无统计</span>
                    )}
                  </div>
                  <span className="inline-flex items-center gap-1 text-[var(--text-secondary)] group-hover:text-[var(--accent)]">
                    <ScanSearch className="h-3 w-3" />
                    {item.compatibility.ast_scanned ? '已扫源码 · 详情' : '点开扫源码'}
                  </span>
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* Pagination */}
      {searchData && searchData.pagination.total_pages > 1 && (
        <div className="flex items-center justify-between rounded-xl border border-[var(--border)] bg-[var(--surface)] px-4 py-2.5 text-xs text-[var(--text-secondary)]">
          <div>
            共匹配 <span className="font-semibold text-[var(--text)]">{searchData.matched}</span> 个插件（总收录{' '}
            {searchData.total_catalog}）
          </div>
          <div className="flex items-center gap-2">
            <Button
              size="sm"
              variant="secondary"
              disabled={!searchData.pagination.has_previous || loading}
              onClick={() => setPage((p) => Math.max(1, p - 1))}
            >
              <ChevronLeft className="h-3.5 w-3.5" /> 上一页
            </Button>
            <span className="px-2 font-mono">
              {searchData.page} / {searchData.pagination.total_pages}
            </span>
            <Button
              size="sm"
              variant="secondary"
              disabled={!searchData.pagination.has_next || loading}
              onClick={() => setPage((p) => p + 1)}
            >
              下一页 <ChevronRight className="h-3.5 w-3.5" />
            </Button>
          </div>
        </div>
      )}
        </>
      )}

      {/* Source Settings Modal */}
      <Modal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
        title="插件市场数据源设置"
        subtitle="对齐原版 MaiBot 双源架构，国内网络环境推荐保持 CNB 镜像源"
        footer={
          <>
            <Button variant="secondary" onClick={() => setSettingsOpen(false)}>
              取消
            </Button>
            <Button variant="primary" disabled={savingSettings} onClick={() => void handleSaveSettings()}>
              {savingSettings ? '保存中...' : '保存并刷新'}
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <Field label="市场清单索引源 (information_source)" hint="读取 plugin_details.json 与 plugin_versions.json">
            <Select
              value={infoSource}
              onChange={(e) => setInfoSource(e.target.value as PluginMarketSourceId)}
            >
              <option value="cnb">CNB 国内镜像源（cnb.cool/Mai-with-u）</option>
              <option value="github">GitHub 官方源（raw.githubusercontent.com）</option>
            </Select>
          </Field>
          <Field label="源码归档与文档下载源 (download_source)" hint="用于按需拉取插件图标、README 与源码压缩包做 AST 扫描">
            <Select
              value={dlSource}
              onChange={(e) => setDlSource(e.target.value as PluginMarketSourceId)}
            >
              <option value="cnb">CNB 国内镜像源（零重定向直连归档）</option>
              <option value="github">GitHub 官方源（codeload.github.com）</option>
            </Select>
          </Field>
        </div>
      </Modal>

      {/* Plugin Detail Drawer */}
      <Drawer
        open={Boolean(activePluginId)}
        onClose={() => {
          setActivePluginId(null)
          setDetailPlugin(null)
        }}
        title={detailPlugin ? `${detailPlugin.name} (v${detailPlugin.version})` : '插件详情'}
        subtitle={
          detailPlugin
            ? `${detailPlugin.id} · 作者 ${detailPlugin.author.name} · 协议 ${detailPlugin.license}`
            : ''
        }
        widthClass="w-full max-w-2xl"
      >
        {detailPlugin && (
          <div className="flex flex-col gap-4">
            {/* Top summary & links */}
            <div className="flex items-start justify-between gap-3">
              <div className="flex min-w-0 items-start gap-3">
                <PluginIcon
                  name={detailPlugin.name}
                  iconUrl={detailPlugin.assets?.icon_64}
                  size="lg"
                />
                <div className="min-w-0">
                  <p className="m-0 text-xs leading-relaxed text-[var(--text-secondary)]">
                    {detailPlugin.description || '暂无插件简介'}
                  </p>
                  <div className="mt-2 flex flex-wrap items-center gap-2 text-xs">
                    {detailPlugin.repository_url && (
                      <a
                        href={detailPlugin.repository_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-[var(--accent)] hover:underline"
                      >
                        <ExternalLink className="h-3 w-3" /> 源码仓库
                      </a>
                    )}
                    {detailPlugin.documentation_url && (
                      <a
                        href={detailPlugin.documentation_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-[var(--accent)] hover:underline"
                      >
                        <FileText className="h-3 w-3" /> 文档
                      </a>
                    )}
                    {detailPlugin.issues_url && (
                      <a
                        href={detailPlugin.issues_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 text-[var(--accent)] hover:underline"
                      >
                        <ExternalLink className="h-3 w-3" /> Issues
                      </a>
                    )}
                  </div>
                </div>
              </div>
              <div className="flex shrink-0 flex-col items-end gap-2">
                <Badge tone={compatBadgeProps(detailPlugin.compatibility.status).tone}>
                  {compatBadgeProps(detailPlugin.compatibility.status).label}
                </Badge>
                {installedPlugins.some((p) => p.plugin_id === detailPlugin.id) ? (
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      setActivePluginId(null)
                      setDetailPlugin(null)
                      setPageTab('installed')
                    }}
                  >
                    已安装 · 去管理
                  </Button>
                ) : (
                  <Button
                    size="sm"
                    variant="primary"
                    disabled={
                      detailPlugin.compatibility.status === 'incompatible' ||
                      installingId === detailPlugin.id
                    }
                    onClick={() => void handleInstallFromMarket(detailPlugin)}
                  >
                    <Download className="h-3.5 w-3.5" />
                    {installingId === detailPlugin.id ? '安装中...' : '安装到运行时'}
                  </Button>
                )}
              </div>
            </div>

            <FolderTabs<DetailTab>
              active={detailTab}
              onChange={setDetailTab}
              tabs={[
                { id: 'compat', label: '兼容性分析与归档' },
                { id: 'readme', label: 'README 文档' },
                { id: 'releases', label: '版本与 Manifest' },
              ]}
            />

            {detailTab === 'compat' && (
              <div className="flex flex-col gap-4">
                {/* Scanning status bar */}
                {detailLoading && (
                  <div className="flex items-center gap-2 rounded-xl border border-[var(--accent)]/40 bg-[var(--accent-soft)] px-3.5 py-2.5 text-xs text-[var(--accent)]">
                    <RefreshCw className="h-3.5 w-3.5 animate-spin" />
                    正在按需拉取该插件源码归档并执行 Python AST 静态扫描...
                  </div>
                )}

                {detailScanError && (
                  <div className="flex items-start gap-2 rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] px-3.5 py-2.5 text-xs text-[var(--danger)]">
                    <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0" />
                    <div>
                      <div className="font-semibold">按需源码归档拉取或 AST 扫描失败</div>
                      <div className="mt-0.5">{detailScanError}</div>
                    </div>
                  </div>
                )}

                {/* Verdict & Reasons Card */}
                <Card className="flex flex-col gap-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-xs text-[var(--muted)]">
                      当前判定来源：
                      <span className="ml-1 font-medium text-[var(--text)]">
                        {decisionSourceLabel(detailPlugin.compatibility.decision_source)}
                      </span>
                    </div>
                    <Button
                      size="sm"
                      variant="secondary"
                      disabled={rescanning || detailLoading}
                      onClick={() => void handleManualRescan()}
                    >
                      <ScanSearch className={`h-3.5 w-3.5 ${rescanning ? 'animate-spin' : ''}`} />
                      {rescanning ? '扫描中...' : '重新扫描源码 AST'}
                    </Button>
                  </div>

                  {detailPlugin.compatibility.reasons.length > 0 ? (
                    <div className="flex flex-col gap-1.5">
                      {detailPlugin.compatibility.reasons.map((r, idx) => (
                        <div
                          key={`${r.code}-${idx}`}
                          className={`rounded-lg border px-3 py-2 text-xs ${
                            detailPlugin.compatibility.status === 'verified'
                              ? 'border-[var(--ok)]/35 bg-[var(--ok-soft)] text-[var(--ok)]'
                              : 'border-[var(--danger)]/35 bg-[var(--danger-soft)] text-[var(--danger)]'
                          }`}
                        >
                          <span className="mr-1.5 font-mono font-semibold">[{r.code}]</span>
                          <span>{r.message}</span>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="rounded-lg border border-[var(--warn)]/35 bg-[var(--warn-soft)] px-3 py-2 text-xs text-[var(--warn)]">
                      未检出 100% 硬阻断规则（M-01~M-04 / S-01~S-03）。在实测确认前保持保守状态「不一定（待验证）」。
                    </div>
                  )}

                  {detailPlugin.compatibility.tags.length > 0 && (
                    <div>
                      <div className="mb-1.5 text-[11px] font-medium text-[var(--muted)]">
                        客观特征标签（非可用性承诺）
                      </div>
                      <div className="flex flex-wrap gap-1.5">
                        {detailPlugin.compatibility.tags.map((tag) => (
                          <Badge
                            key={tag}
                            tone={tag === '含插件专属页面' ? 'accent' : 'default'}
                          >
                            {tag}
                          </Badge>
                        ))}
                      </div>
                    </div>
                  )}
                </Card>

                {/* L2 AST Evidence Card */}
                <Card className="flex flex-col gap-3">
                  <div className="flex items-center justify-between">
                    <div className="flex items-center gap-1.5 text-sm font-semibold text-[var(--text)]">
                      <Code2 className="h-4 w-4 text-[var(--accent)]" />
                      源码 AST 静态检视明细
                    </div>
                    {detailPlugin.compatibility.ast_detail?.scanned_at && (
                      <span className="text-[11px] text-[var(--muted)]">
                        扫描于 {fmtTime(detailPlugin.compatibility.ast_detail.scanned_at)}
                      </span>
                    )}
                  </div>

                  {detailPlugin.compatibility.ast_detail ? (
                    <div className="grid grid-cols-1 gap-3 text-xs sm:grid-cols-2">
                      <div className="rounded-lg bg-[var(--surface-alt)] p-2.5">
                        <div className="text-[11px] text-[var(--muted)]">扫描基准与文件数</div>
                        <div className="mt-1 font-mono text-[var(--text)]">
                          ref={detailPlugin.compatibility.ast_detail.target_ref || '-'} ·{' '}
                          {detailPlugin.compatibility.ast_detail.scanned_file_count} 个 .py 文件
                        </div>
                      </div>

                      <div className="rounded-lg bg-[var(--surface-alt)] p-2.5">
                        <div className="text-[11px] text-[var(--muted)]">检出 SDK 组件装饰器</div>
                        <div className="mt-1 flex flex-wrap gap-1">
                          {detailPlugin.compatibility.ast_detail.decorators.length > 0 ? (
                            detailPlugin.compatibility.ast_detail.decorators.map((d) => (
                              <Badge key={d} tone="accent">
                                @{d}
                              </Badge>
                            ))
                          ) : (
                            <span className="text-[var(--muted)]">无显式装饰器</span>
                          )}
                        </div>
                      </div>

                      <div className="rounded-lg bg-[var(--surface-alt)] p-2.5 sm:col-span-2">
                        <div className="text-[11px] text-[var(--muted)]">
                          订阅的 @HookHandler 切面 ({detailPlugin.compatibility.ast_detail.hooks.length})
                        </div>
                        <div className="mt-1 flex flex-wrap gap-1">
                          {detailPlugin.compatibility.ast_detail.hooks.length > 0 ? (
                            detailPlugin.compatibility.ast_detail.hooks.map((h) => (
                              <Badge
                                key={h}
                                tone={INCOMPATIBLE_HOOK_SET.has(h) ? 'danger' : 'default'}
                                className="font-mono"
                              >
                                {h}
                              </Badge>
                            ))
                          ) : (
                            <span className="text-[var(--muted)]">未订阅任何 Hook</span>
                          )}
                        </div>
                      </div>

                      <div className="rounded-lg bg-[var(--surface-alt)] p-2.5 sm:col-span-2">
                        <div className="text-[11px] text-[var(--muted)]">
                          Manifest 声明能力 ({detailPlugin.capabilities.length}) / 源码调用能力 (
                          {detailPlugin.compatibility.ast_detail.called_capabilities.length})
                        </div>
                        <div className="mt-1 flex flex-wrap gap-1">
                          {Array.from(
                            new Set([
                              ...detailPlugin.capabilities,
                              ...detailPlugin.compatibility.ast_detail.called_capabilities,
                            ]),
                          ).map((cap) => (
                            <Badge key={cap} tone="default" className="font-mono">
                              {cap}
                            </Badge>
                          ))}
                          {detailPlugin.capabilities.length === 0 &&
                            detailPlugin.compatibility.ast_detail.called_capabilities.length === 0 && (
                              <span className="text-[var(--muted)]">无能力声明与调用</span>
                            )}
                        </div>
                      </div>

                      {detailPlugin.compatibility.ast_detail.src_imports.length > 0 && (
                        <div className="rounded-lg border border-[var(--danger)]/35 bg-[var(--danger-soft)] p-2.5 sm:col-span-2">
                          <div className="text-[11px] font-semibold text-[var(--danger)]">
                            检出原版私有包导入 (S-01 硬阻断)
                          </div>
                          <div className="mt-1 flex flex-wrap gap-1 font-mono text-[11px] text-[var(--danger)]">
                            {detailPlugin.compatibility.ast_detail.src_imports.map((imp) => (
                              <span key={imp} className="rounded bg-black/10 px-1.5 py-0.5">
                                {imp}
                              </span>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  ) : (
                    <div className="text-xs text-[var(--muted)]">
                      尚未生成 AST 扫描缓存（可能无可用版本或正在扫描中）。
                    </div>
                  )}
                </Card>

                {/* Manual Override Controls */}
                <Card className="flex flex-col gap-3">
                  <div>
                    <div className="text-sm font-semibold text-[var(--text)]">手动实测归档开关</div>
                    <p className="mt-0.5 text-xs text-[var(--muted)]">
                      实测确认某插件可用或不可用后，可写入本地{' '}
                      <span className="font-mono">plugin_compat_overrides.json</span> 覆盖列表状态。
                    </p>
                  </div>

                  <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                    <div className="sm:col-span-1">
                      <Field label="实测版本号">
                        <Input
                          value={overrideTestedVer}
                          onChange={(e) => setOverrideTestedVer(e.target.value)}
                          placeholder={detailPlugin.version}
                        />
                      </Field>
                    </div>
                    <div className="sm:col-span-2">
                      <Field label="实测备注（可选）">
                        <Textarea
                          rows={2}
                          value={overrideNote}
                          onChange={(e) => setOverrideNote(e.target.value)}
                          placeholder="记录实测结论、所需配置或失败原因..."
                        />
                      </Field>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <Button
                      size="sm"
                      variant="primary"
                      disabled={savingOverride}
                      onClick={() => void handleSetOverride('verified')}
                    >
                      <CheckCircle2 className="h-3.5 w-3.5" />
                      标为「确定可用」
                    </Button>
                    <Button
                      size="sm"
                      variant="danger"
                      disabled={savingOverride}
                      onClick={() => void handleSetOverride('incompatible')}
                    >
                      <ShieldAlert className="h-3.5 w-3.5" />
                      标为「确定不可用」
                    </Button>
                    {detailPlugin.compatibility.override && (
                      <Button
                        size="sm"
                        variant="secondary"
                        disabled={savingOverride}
                        onClick={() => void handleResetOverride()}
                      >
                        <RotateCcw className="h-3.5 w-3.5" />
                        重置为自动保守判定
                      </Button>
                    )}
                  </div>
                </Card>
              </div>
            )}

            {detailTab === 'readme' && (
              <Card className="flex flex-col gap-3">
                <div className="flex items-center justify-between gap-2">
                  <div className="truncate text-xs text-[var(--muted)]">
                    {readmeMeta
                      ? `分支/标签: ${readmeMeta.ref} · ${readmeMeta.source_type === 'missing' ? '仓库未提供 README.md' : readmeMeta.source}`
                      : '插件仓库 README.md'}
                  </div>
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={readmeLoading}
                    onClick={() => void loadReadme(detailPlugin.id, true)}
                  >
                    <RefreshCw className={`h-3.5 w-3.5 ${readmeLoading ? 'animate-spin' : ''}`} />
                    刷新文档
                  </Button>
                </div>

                {readmeLoading ? (
                  <div className="py-10 text-center text-xs text-[var(--muted)]">
                    正在读取远端 README.md...
                  </div>
                ) : readmeError ? (
                  <div className="rounded-lg border border-[var(--danger)]/35 bg-[var(--danger-soft)] p-3 text-xs text-[var(--danger)]">
                    读取 README 失败：{readmeError}
                  </div>
                ) : !readmeContent ? (
                  <div className="py-8 text-center text-xs text-[var(--muted)]">
                    该插件仓库未包含 README.md。
                  </div>
                ) : (
                  <pre className="max-h-[60vh] overflow-auto rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3.5 font-sans text-xs leading-relaxed whitespace-pre-wrap text-[var(--text)]">
                    {readmeContent}
                  </pre>
                )}
              </Card>
            )}

            {detailTab === 'releases' && (
              <div className="flex flex-col gap-3">
                <Card className="flex flex-col gap-2.5">
                  <div className="text-sm font-semibold text-[var(--text)]">版本发布记录</div>
                  {detailPlugin.releases ? (
                    <div className="flex flex-col gap-2 text-xs">
                      <div className="text-[var(--muted)]">
                        分发模式：<span className="font-mono text-[var(--text)]">{detailPlugin.releases.mode}</span> ·
                        推荐版本：
                        <span className="ml-1 font-mono text-[var(--text)]">
                          {detailPlugin.releases.recommended_version ||
                            (detailPlugin.releases.mode === 'branch' ? 'main 分支' : '无')}
                        </span>
                      </div>
                      {detailPlugin.releases.versions.length > 0 ? (
                        <div className="flex flex-col gap-1.5">
                          {detailPlugin.releases.versions.map((ver) => (
                            <div
                              key={ver.version}
                              className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--surface-alt)] px-3 py-2"
                            >
                              <div className="flex items-center gap-2">
                                <span className="font-mono font-semibold text-[var(--text)]">
                                  {ver.tag}
                                </span>
                                {ver.prerelease && <Badge tone="warn">预发布</Badge>}
                                {ver.yanked && <Badge tone="danger">已撤回</Badge>}
                                {!ver.yanked && ver.usable && <Badge tone="ok">有效</Badge>}
                              </div>
                              <span className="font-mono text-[11px] text-[var(--muted)]">
                                {ver.commit.slice(0, 8)}
                              </span>
                            </div>
                          ))}
                        </div>
                      ) : (
                        <div className="text-[var(--muted)]">无 Release 标签记录（分支模式或待发布）。</div>
                      )}
                    </div>
                  ) : (
                    <div className="text-xs text-[var(--muted)]">暂无版本详情</div>
                  )}
                </Card>

                <Card className="flex flex-col gap-2">
                  <div className="text-sm font-semibold text-[var(--text)]">原始 _manifest.json</div>
                  <pre className="max-h-80 overflow-auto rounded-lg border border-[var(--border)] bg-[var(--bg)] p-3 font-mono text-[11px] leading-relaxed text-[var(--text-secondary)]">
                    {JSON.stringify(detailPlugin.manifest ?? {}, null, 2)}
                  </pre>
                </Card>
              </div>
            )}
          </div>
        )}
      </Drawer>
    </div>
  )
}
