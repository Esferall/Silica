import { useMemo, useRef, useState } from 'react'
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Edit3,
  Eye,
  EyeOff,
  Play,
  Plus,
  RefreshCw,
  Search,
  Server,
  Trash2,
  Wifi,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { LearningCodexPool, type LearningPoolSnapshot } from './LearningCodexPool'
import { apiRequest } from '@/lib/api'
import {
  Badge,
  Button,
  Card,
  Drawer,
  Field,
  FolderTabs,
  Input,
  Modal,
  Select,
  StatusLight,
} from '@/components/ui/Primitives'
import type { ModelEntryConfig, ModelKind, ModelProviderConfig, ModelTaskConfig } from '@/types/api'

interface ProviderTemplate {
  id: string
  label: string
  name: string
  base_url: string
  note?: string
}

const PROVIDER_TEMPLATES: ProviderTemplate[] = [
  { id: 'siliconflow', label: '硅基流动 SiliconFlow', name: 'SiliconFlow', base_url: 'https://api.siliconflow.cn/v1', note: '自动适配多模态图片向量协议' },
  { id: 'dashscope', label: '阿里云百炼 DashScope', name: 'DashScope', base_url: 'https://dashscope.aliyuncs.com/compatible-mode/v1', note: '自动适配百炼原生图片向量接口' },
  { id: 'ark', label: '火山方舟 豆包 Ark', name: 'VolcengineArk', base_url: 'https://ark.cn-beijing.volces.com/api/v3', note: '自动适配豆包多模态向量接口' },
  { id: 'newapi', label: 'New API / OneAPI 中转', name: 'NewAPI', base_url: 'http://127.0.0.1:3000/v1' },
  { id: 'openai', label: 'OpenAI', name: 'OpenAI', base_url: 'https://api.openai.com/v1' },
  { id: 'deepseek', label: 'DeepSeek', name: 'DeepSeek', base_url: 'https://api.deepseek.com/v1' },
  { id: 'zhipu', label: '智谱 BigModel', name: 'Zhipu', base_url: 'https://open.bigmodel.cn/api/paas/v4' },
  { id: 'moonshot', label: '月之暗面 Moonshot', name: 'Moonshot', base_url: 'https://api.moonshot.cn/v1' },
]

const MODEL_KIND_LABELS: Record<ModelKind, string> = {
  text_embedding: '文本嵌入',
  image_embedding: '图片嵌入',
  chat: '对话',
  vlm: '视觉',
  voice: '语音转写',
}

type TaskKey = 'embedding' | 'image_embedding' | 'memory' | 'vlm' | 'fast_model' | 'learner' | 'voice'

const poolJobs: Partial<Record<TaskKey, string>> = {
  memory: '记忆调用与提取',
  vlm: '图片描述',
  learner: '聊天摘要、表达学习和表情标注',
}

function poolRoute(pool: LearningPoolSnapshot | null, task?: TaskKey) {
  if (!pool || pool.error) return { text: '调度状态未知', tone: 'warn' } as const
  if (task === 'learner' && !pool.worker_enabled) return { text: '后台学习未启用 API 队列', tone: 'default' } as const
  if (pool.mode === 'off') return { text: '原有 API 调度', tone: 'default' } as const
  const candidates = pool.accounts.filter(a => a.enabled && a.state === 'signed_in' && a.cooldown_until <= Date.now() / 1000)
  const ready = candidates.some(a => !a.message && a.checked && Date.now() / 1000 - a.checked <= 900)
  if (!ready && candidates.length) {
    return { text: (pool.mode === 'only' ? '只用池' : '优先用池') + ' · 账号状态待核实', tone: 'warn' } as const
  }
  if (pool.mode === 'only') {
    return ready
      ? { text: '只用 Codex 账号池', tone: 'ok' } as const
      : { text: '只用池 · 暂无可用账号', tone: 'warn' } as const
  }
  return ready
    ? { text: '优先用 Codex 账号池', tone: 'accent' } as const
    : { text: '池内无可用账号 · 回退原有调度', tone: 'warn' } as const
}

interface TaskMeta {
  key: TaskKey
  title: string
  shortLabel: string
  desc: string
  requiredInAgent: boolean
  preferredKinds: ModelKind[]
  testModelType: ModelKind
  supportsDimension: boolean
  supportsGenParams: boolean
}

const TASK_META: TaskMeta[] = [
  {
    key: 'embedding',
    title: '文本嵌入 (embedding)',
    shortLabel: '文本嵌入',
    desc: '用于 A_Memorix 长期记忆语义检索与表情包 FAISS 向量索引。',
    requiredInAgent: true,
    preferredKinds: ['text_embedding'],
    testModelType: 'text_embedding',
    supportsDimension: true,
    supportsGenParams: false,
  },
  {
    key: 'image_embedding',
    title: '图片嵌入 (image_embedding)',
    shortLabel: '图片嵌入',
    desc: '用于 A_Memorix 后台图记与以图搜图；自动适配硅基流动 / 百炼 / 豆包 / OpenAI 兼容格式。',
    requiredInAgent: true,
    preferredKinds: ['image_embedding'],
    testModelType: 'image_embedding',
    supportsDimension: true,
    supportsGenParams: false,
  },
  {
    key: 'memory',
    title: '记忆总结 (memory)',
    shortLabel: '记忆',
    desc: '记忆模块的文本请求、摘要和队列中的记忆提取共用后台账号池设置。',
    requiredInAgent: false,
    preferredKinds: ['chat', 'vlm'],
    testModelType: 'chat',
    supportsDimension: false,
    supportsGenParams: true,
  },
  {
    key: 'vlm',
    title: '后台识图 (vlm)',
    shortLabel: '识图',
    desc: '记忆模块在 api / hybrid 模式下的识图与学习队列中的图片描述共用后台账号池设置。',
    requiredInAgent: false,
    preferredKinds: ['vlm', 'chat'],
    testModelType: 'vlm',
    supportsDimension: false,
    supportsGenParams: true,
  },
  {
    key: 'fast_model',
    title: '快速模型 (fast_model)',
    shortLabel: '快速',
    desc: '后台轻量分类与辅助处理（可选）。',
    requiredInAgent: false,
    preferredKinds: ['chat', 'vlm'],
    testModelType: 'chat',
    supportsDimension: false,
    supportsGenParams: true,
  },
  {
    key: 'learner',
    title: '学习与表情 (learner / emoji)',
    shortLabel: '学习',
    desc: '这里配置学习与表情的 API 模型。账号池使用每个账号单独选择的模型。',
    requiredInAgent: false,
    preferredKinds: ['chat', 'vlm'],
    testModelType: 'chat',
    supportsDimension: false,
    supportsGenParams: true,
  },
  {
    key: 'voice',
    title: '语音转写 ASR (voice)',
    shortLabel: '语音',
    desc: '用于入站 QQ 语音转文字（OpenAI / 硅基流动 /audio/transcriptions，如 SenseVoiceSmall / whisper-1）。',
    requiredInAgent: false,
    preferredKinds: ['voice', 'chat'],
    testModelType: 'voice',
    supportsDimension: false,
    supportsGenParams: false,
  },
]

interface ProviderTestState {
  status: 'testing' | 'ok' | 'warn' | 'error'
  latency_ms?: number
  model_count?: number
  message?: string
}

interface ModelTestDetail {
  title: string
  provider: string
  model_identifier: string
  model_type: ModelKind
  ok: boolean
  latency_ms?: number
  dimension?: number
  protocol?: string
  similar_pair_score?: number | null
  unrelated_pair_score?: number | null
  different_image_score?: number | null
  reply?: string
  error?: string
}

export function ModelConfigPage() {
  const { config, offline, saveConfigPatch, toast } = useApp()
  const [activeTab, setActiveTab] = useState<'tasks' | 'library'>('tasks')
  const [showMoreTasks, setShowMoreTasks] = useState(true)
  const [pool, setPool] = useState<LearningPoolSnapshot | null>(null)
  const route = poolRoute(pool)

  // Task editor drawer state
  const [editingTaskKey, setEditingTaskKey] = useState<TaskKey | null>(null)
  const editingRoute = poolRoute(pool, editingTaskKey ?? undefined)
  const [draftTask, setDraftTask] = useState<ModelTaskConfig>({
    provider: '',
    model: '',
    temperature: 0.5,
    max_tokens: 4096,
    dimension: 0,
    reasoning_effort: '',
  })

  // Model library state
  const [selectedProvider, setSelectedProvider] = useState<string>('__all__')
  const [kindFilter, setKindFilter] = useState<'all' | ModelKind>('all')
  const [searchQuery, setSearchQuery] = useState('')
  const [providerTests, setProviderTests] = useState<Record<string, ProviderTestState>>({})
  const [testingKey, setTestingKey] = useState<string | null>(null)
  const [testDetail, setTestDetail] = useState<ModelTestDetail | null>(null)

  // Provider modal state
  const [providerModalOpen, setProviderModalOpen] = useState(false)
  const [editingProviderName, setEditingProviderName] = useState<string | null>(null)
  const [provForm, setProvForm] = useState({ name: '', base_url: '', api_key: '', timeout_seconds: 120 })
  const [showApiKey, setShowApiKey] = useState(false)
  const [provModalModels, setProvModalModels] = useState<string[]>([])
  const [provModalFetching, setProvModalFetching] = useState(false)
  const [provModalError, setProvModalError] = useState('')
  const provModalFetchSeqRef = useRef(0)
  const provModalAbortRef = useRef<AbortController | null>(null)
  const [deleteProviderTarget, setDeleteProviderTarget] = useState<ModelProviderConfig | null>(null)

  // Model modal state
  const [modelModalOpen, setModelModalOpen] = useState(false)
  const [editingModelIndex, setEditingModelIndex] = useState<number | null>(null)
  const [modelForm, setModelForm] = useState<ModelEntryConfig>({
    name: '',
    model_identifier: '',
    provider: '',
    model_type: 'text_embedding',
    dimension: 0,
  })
  const [remoteModels, setRemoteModels] = useState<string[]>([])
  const [remoteFetching, setRemoteFetching] = useState(false)
  const [remoteFilter, setRemoteFilter] = useState('')
  const modelModalFetchSeqRef = useRef(0)
  const modelModalAbortRef = useRef<AbortController | null>(null)

  const providers = config?.models.providers || []
  const catalog = config?.models.catalog || []

  const taskAssignmentsByModel = useMemo(() => {
    const map = new Map<string, string[]>()
    if (!config) return map
    for (const meta of TASK_META) {
      const t = config.models[meta.key]
      if (t?.provider && t?.model) {
        const key = `${t.provider}||${t.model}`
        const list = map.get(key) || []
        list.push(meta.shortLabel)
        map.set(key, list)
      }
    }
    return map
  }, [config])

  const providerModelCounts = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const entry of catalog) {
      counts[entry.provider] = (counts[entry.provider] || 0) + 1
    }
    return counts
  }, [catalog])

  const filteredCatalog = useMemo(() => {
    const kw = searchQuery.trim().toLowerCase()
    return catalog
      .map((entry, idx) => ({ entry, idx }))
      .filter(({ entry }) => {
        if (selectedProvider !== '__all__' && entry.provider !== selectedProvider) return false
        if (kindFilter !== 'all' && entry.model_type !== kindFilter) return false
        if (kw) {
          const hay = `${entry.name} ${entry.model_identifier} ${entry.provider}`.toLowerCase()
          if (!hay.includes(kw)) return false
        }
        return true
      })
  }, [catalog, selectedProvider, kindFilter, searchQuery])

  const filteredRemoteModels = useMemo(() => {
    const kw = remoteFilter.trim().toLowerCase()
    if (!kw) return remoteModels.slice(0, 80)
    return remoteModels.filter((m) => m.toLowerCase().includes(kw)).slice(0, 80)
  }, [remoteModels, remoteFilter])

  if (!config) {
    return <div className="py-12 text-center text-sm text-[var(--muted)]">正在加载模型配置...</div>
  }

  const missingCoreTasks = TASK_META.filter(
    (m) => m.requiredInAgent && !(config.models[m.key]?.provider && config.models[m.key]?.model)
  )
  const activeProviderObj =
    selectedProvider !== '__all__' ? providers.find((p) => p.name === selectedProvider) || null : null

  const openTaskDrawer = (key: TaskKey) => {
    const cur = config.models[key]
    setEditingTaskKey(key)
    setDraftTask({
      provider: cur?.provider || '',
      model: cur?.model || '',
      temperature: cur?.temperature ?? 0.5,
      max_tokens: cur?.max_tokens ?? 4096,
      dimension: cur?.dimension ?? 0,
      reasoning_effort: cur?.reasoning_effort || '',
    })
  }

  const saveTaskDrawer = async () => {
    if (!editingTaskKey) return
    const patchModels: Record<string, unknown> = {
      [editingTaskKey]: { ...draftTask },
    }
    if (editingTaskKey === 'learner') {
      patchModels.emoji = { ...draftTask }
    }
    try {
      await saveConfigPatch({ models: patchModels }, `${editingTaskKey} 任务分配已保存`)
      setEditingTaskKey(null)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const runDirectModelTest = async (
    provider: string,
    modelIdentifier: string,
    modelType: ModelKind,
    dimension: number,
    title: string
  ) => {
    const tk = `${provider}||${modelIdentifier}||${modelType}`
    setTestingKey(tk)
    try {
      const res = await apiRequest<ModelTestDetail>('/api/models/test-direct', {
        method: 'POST',
        body: JSON.stringify({
          provider,
          model_identifier: modelIdentifier,
          model_type: modelType,
          dimension,
        }),
      })
      setTestDetail({
        ...res,
        title,
        provider,
        model_identifier: modelIdentifier,
        model_type: modelType,
        ok: true,
      })
      if (modelType === 'text_embedding' && res.dimension && res.dimension !== config.memory.embedding_dimension && dimension === 0) {
        toast(`测试成功：实际维度 ${res.dimension}（耗时 ${res.latency_ms}ms），可检查记忆默认维度是否一致`, 'ok')
      } else {
        toast(`${title} 测试通过（${res.latency_ms}ms）`, 'ok')
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setTestDetail({
        title,
        provider,
        model_identifier: modelIdentifier,
        model_type: modelType,
        ok: false,
        error: msg,
      })
      toast(msg, 'error')
    } finally {
      setTestingKey(null)
    }
  }

  const testProvider = async (providerName: string) => {
    setProviderTests((prev) => ({ ...prev, [providerName]: { status: 'testing' } }))
    try {
      const res = await apiRequest<{
        ok: boolean
        network_ok: boolean
        api_key_valid: boolean | null
        latency_ms: number
        model_count?: number
        note?: string
        error?: string
      }>('/api/models/test-provider', {
        method: 'POST',
        body: JSON.stringify({ provider_name: providerName }),
      })
      if (res.ok && res.api_key_valid !== false) {
        setProviderTests((prev) => ({
          ...prev,
          [providerName]: {
            status: res.api_key_valid === true ? 'ok' : 'warn',
            latency_ms: res.latency_ms,
            model_count: res.model_count,
            message: res.note || `连接正常 · ${res.model_count ?? 0} 个模型 · ${res.latency_ms}ms`,
          },
        }))
        toast(res.note || `${providerName} 连接正常（${res.latency_ms}ms，发现 ${res.model_count ?? 0} 个模型）`, 'ok')
      } else {
        setProviderTests((prev) => ({
          ...prev,
          [providerName]: { status: 'error', latency_ms: res.latency_ms, message: res.error || '连接失败' },
        }))
        toast(res.error || `${providerName} 连接失败`, 'error')
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      setProviderTests((prev) => ({ ...prev, [providerName]: { status: 'error', message: msg } }))
      toast(msg, 'error')
    }
  }

  const resetProvModalPickerState = () => {
    provModalFetchSeqRef.current += 1
    if (provModalAbortRef.current) {
      provModalAbortRef.current.abort()
      provModalAbortRef.current = null
    }
    setProvModalFetching(false)
    setProvModalModels([])
    setProvModalError('')
  }

  const closeProviderModal = () => {
    resetProvModalPickerState()
    setProviderModalOpen(false)
  }

  const openAddProvider = () => {
    resetProvModalPickerState()
    setEditingProviderName(null)
    setProvForm({ name: 'SiliconFlow', base_url: 'https://api.siliconflow.cn/v1', api_key: '', timeout_seconds: 120 })
    setShowApiKey(false)
    setProviderModalOpen(true)
  }

  const openEditProvider = (p: ModelProviderConfig) => {
    resetProvModalPickerState()
    setEditingProviderName(p.name)
    setProvForm({
      name: p.name,
      base_url: p.base_url,
      api_key: p.api_key || '',
      timeout_seconds: p.timeout_seconds || 120,
    })
    setShowApiKey(false)
    setProviderModalOpen(true)
  }

  const fetchModelsInProviderModal = async () => {
    const cleanBase = provForm.base_url.trim()
    const cleanKey = provForm.api_key.trim()
    if (!cleanBase) {
      setProvModalError('请先填写 Base URL')
      return
    }
    resetProvModalPickerState()
    const seq = ++provModalFetchSeqRef.current
    const controller = new AbortController()
    provModalAbortRef.current = controller
    setProvModalFetching(true)
    try {
      const savedProv = editingProviderName ? providers.find((p) => p.name === editingProviderName) : undefined
      const isSameSavedBase =
        Boolean(savedProv) && savedProv!.base_url.trim().replace(/\/+$/, '') === cleanBase.replace(/\/+$/, '')
      const useSavedIdentity = Boolean(savedProv) && isSameSavedBase && (!cleanKey || cleanKey.includes('***'))
      const payload = useSavedIdentity
        ? { provider_name: editingProviderName! }
        : { base_url: cleanBase, api_key: cleanKey }
      const res = await apiRequest<{ ok: boolean; models: string[]; count: number }>('/api/models/fetch', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify(payload),
      })
      if (seq !== provModalFetchSeqRef.current) return
      setProvModalModels(res.models || [])
      toast(`已从接口读取 ${res.count} 个可用模型`, 'ok')
    } catch (err) {
      if (seq !== provModalFetchSeqRef.current || controller.signal.aborted) return
      const msg = err instanceof Error ? err.message : String(err)
      setProvModalError(msg)
      toast(`拉取模型列表失败：${msg}`, 'error')
    } finally {
      if (seq === provModalFetchSeqRef.current) {
        setProvModalFetching(false)
      }
    }
  }

  const saveProvider = async () => {
    const name = provForm.name.trim()
    const base_url = provForm.base_url.trim()
    if (!name || !base_url) {
      toast('请填写厂商名称和 Base URL', 'error')
      return
    }
    const existingIdx = providers.findIndex((p) => p.name === name)
    if (!editingProviderName && existingIdx >= 0) {
      toast(`厂商 "${name}" 已存在，请更换名称或点击编辑`, 'error')
      return
    }
    let nextKey = provForm.api_key.trim()
    const nextProviders = providers.map((p) => ({
      name: p.name,
      base_url: p.base_url,
      api_key: p.api_key || '',
      timeout_seconds: p.timeout_seconds || 120,
    }))
    if (existingIdx >= 0) {
      const prev = providers[existingIdx]
      if (!nextKey && (prev.api_key_set || prev.api_key)) {
        nextKey = prev.api_key || '***'
      }
      nextProviders[existingIdx] = {
        name,
        base_url,
        api_key: nextKey,
        timeout_seconds: Math.max(5, Math.min(600, Number(provForm.timeout_seconds) || 120)),
      }
    } else {
      nextProviders.push({
        name,
        base_url,
        api_key: nextKey,
        timeout_seconds: Math.max(5, Math.min(600, Number(provForm.timeout_seconds) || 120)),
      })
    }
    try {
      await saveConfigPatch({ models: { providers: nextProviders } }, `厂商 "${name}" 已保存`)
      closeProviderModal()
      setActiveTab('library')
      setSelectedProvider(name)
      if (!editingProviderName) {
        // Mirror MaiBot flow: after adding a new vendor, immediately offer adding a model under it
        openAddModel(name)
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const confirmDeleteProvider = async () => {
    if (!deleteProviderTarget) return
    const targetName = deleteProviderTarget.name
    const nextProviders = providers
      .filter((p) => p.name !== targetName)
      .map((p) => ({
        name: p.name,
        base_url: p.base_url,
        api_key: p.api_key || '',
        timeout_seconds: p.timeout_seconds || 120,
      }))
    const nextCatalog = catalog.filter((c) => c.provider !== targetName)
    const clearedTasks: Record<string, unknown> = {}
    for (const key of ['embedding', 'image_embedding', 'memory', 'vlm', 'fast_model', 'learner', 'emoji', 'voice'] as const) {
      const t = config.models[key]
      if (t?.provider === targetName) {
        clearedTasks[key] = { ...t, provider: '', model: '', reasoning_effort: '' }
      }
    }
    try {
      await saveConfigPatch(
        { models: { providers: nextProviders, catalog: nextCatalog, ...clearedTasks } },
        `已删除厂商 "${targetName}" 并清理关联模型与任务引用`
      )
      setDeleteProviderTarget(null)
      if (selectedProvider === targetName) setSelectedProvider('__all__')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const cancelModelModalFetch = () => {
    modelModalFetchSeqRef.current += 1
    if (modelModalAbortRef.current) {
      modelModalAbortRef.current.abort()
      modelModalAbortRef.current = null
    }
    setRemoteFetching(false)
  }

  const fetchRemoteModelsForProvider = async (providerName: string) => {
    if (!providerName) {
      cancelModelModalFetch()
      setRemoteModels([])
      return
    }
    cancelModelModalFetch()
    const seq = ++modelModalFetchSeqRef.current
    const controller = new AbortController()
    modelModalAbortRef.current = controller
    setRemoteFetching(true)
    setRemoteModels([])
    try {
      const res = await apiRequest<{ ok: boolean; models: string[]; count: number }>('/api/models/fetch', {
        method: 'POST',
        signal: controller.signal,
        body: JSON.stringify({ provider_name: providerName }),
      })
      if (seq !== modelModalFetchSeqRef.current) return
      setRemoteModels(res.models || [])
      toast(`已拉取 ${res.count} 个可用模型，可在下方搜索点选`, 'ok')
    } catch (err) {
      if (seq !== modelModalFetchSeqRef.current || controller.signal.aborted) return
      toast(`拉取模型列表失败（仍可手动输入模型 ID）：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      if (seq === modelModalFetchSeqRef.current) {
        setRemoteFetching(false)
      }
    }
  }

  const openAddModel = (presetProvider?: string) => {
    cancelModelModalFetch()
    const defaultProv =
      presetProvider || (selectedProvider !== '__all__' ? selectedProvider : providers[0]?.name || '')
    setEditingModelIndex(null)
    setModelForm({
      name: '',
      model_identifier: '',
      provider: defaultProv,
      model_type: 'text_embedding',
      dimension: 0,
    })
    setRemoteModels([])
    setRemoteFilter('')
    setModelModalOpen(true)
    if (!offline && defaultProv) {
      fetchRemoteModelsForProvider(defaultProv).catch(() => {})
    }
  }

  const openEditModel = (entry: ModelEntryConfig, idx: number) => {
    cancelModelModalFetch()
    setEditingModelIndex(idx)
    setModelForm({ ...entry })
    setRemoteModels([])
    setRemoteFilter('')
    setModelModalOpen(true)
  }

  const closeModelModal = () => {
    cancelModelModalFetch()
    setModelModalOpen(false)
  }

  const saveModelEntry = async () => {
    const provider = modelForm.provider.trim()
    const modelId = modelForm.model_identifier.trim()
    const name = modelForm.name.trim() || modelId
    if (!provider || !modelId) {
      toast('请选择所属厂商并填写模型标识符', 'error')
      return
    }
    const nextEntry: ModelEntryConfig = {
      name,
      model_identifier: modelId,
      provider,
      model_type: modelForm.model_type,
      dimension: Math.max(0, Number(modelForm.dimension) || 0),
    }
    const nextCatalog = [...catalog]
    if (editingModelIndex !== null) {
      nextCatalog[editingModelIndex] = nextEntry
    } else {
      const dupIdx = nextCatalog.findIndex(
        (c) => c.provider === provider && c.model_identifier === modelId && c.model_type === nextEntry.model_type
      )
      if (dupIdx >= 0) nextCatalog[dupIdx] = nextEntry
      else nextCatalog.push(nextEntry)
    }
    try {
      await saveConfigPatch({ models: { catalog: nextCatalog } }, `模型 ${modelId} 已保存到模型库`)
      closeModelModal()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const deleteModelEntry = async (idx: number) => {
    const target = catalog[idx]
    if (!target) return
    const nextCatalog = catalog.filter((_, i) => i !== idx)
    try {
      await saveConfigPatch({ models: { catalog: nextCatalog } }, `已从模型库移除 ${target.model_identifier}`)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const editingMeta = editingTaskKey ? TASK_META.find((m) => m.key === editingTaskKey) || null : null
  const coreTasks = TASK_META.filter((m) => m.requiredInAgent)
  const optionalTasks = TASK_META.filter((m) => !m.requiredInAgent)
  const configuredOptionalCount = optionalTasks.filter(
    (m) => Boolean(config.models[m.key]?.provider && config.models[m.key]?.model)
  ).length

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 text-xl font-semibold">模型管理</h2>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-sm text-[var(--muted)]">
            记忆 <Badge>{config.memory.llm_executor}</Badge>
            后台学习 <Badge>{config.learning.enabled ? config.learning.llm_executor : '关闭'}</Badge>
            {!offline && activeTab === 'tasks' && <Badge tone={route.tone}>{route.text}</Badge>}
          </div>
        </div>
      </div>

      {offline && (
        <p className="text-xs text-[var(--muted)]">
          可手动填写厂商与模型标识。账号池、拉取模型和连接测试需联机后使用。
        </p>
      )}

      {/* Diagnostic Banner */}
      {missingCoreTasks.length > 0 && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--warn)]/40 bg-[var(--warn-soft)] px-4 py-3 text-sm">
          <div className="flex items-center gap-2.5 text-[var(--warn)]">
            <AlertTriangle className="h-4 w-4 shrink-0" />
            <span>
              以下核心向量任务尚未安排模型：{missingCoreTasks.map((m) => m.shortLabel).join('、')}
            </span>
          </div>
          {providers.length === 0 ? (
            <Button size="sm" variant="primary" onClick={openAddProvider}>
              <Plus className="h-3.5 w-3.5" /> 第 1 步：添加模型厂商
            </Button>
          ) : (
            <Button size="sm" variant="secondary" onClick={() => setActiveTab('library')}>
              前往模型库添加模型
            </Button>
          )}
        </div>
      )}

      {/* MaiBot 2-Tab Folder Bar: 分工 | 模型库 */}
      <FolderTabs
        active={activeTab}
        onChange={setActiveTab}
        tabs={[
          { id: 'tasks', label: '分工', subtitle: '按任务安排模型' },
          { id: 'library', label: '模型库', subtitle: '厂商与模型列表', badge: catalog.length },
        ]}
        trailing={
          activeTab === 'library' ? (
            <div className="flex items-center gap-2">
              <Button size="sm" variant="secondary" onClick={openAddProvider}>
                <Plus className="h-3.5 w-3.5" /> 添加厂商
              </Button>
              <Button size="sm" variant="primary" disabled={providers.length === 0} onClick={() => openAddModel()}>
                <Plus className="h-3.5 w-3.5" /> 添加模型
              </Button>
            </div>
          ) : null
        }
      />

      {/* TAB 1: 分工 (Task Assignment Board) */}
      {activeTab === 'tasks' && (
        <div className="flex flex-col gap-4">
          {/* 3-Step Onboarding Strip */}
          <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--surface)] px-4 py-2.5 text-xs text-[var(--muted)]">
            <span className="font-semibold text-[var(--text)]">API 模型配置</span>
            <button
              type="button"
              onClick={() => {
                setActiveTab('library')
                if (providers.length === 0) openAddProvider()
              }}
              className="rounded-md bg-[var(--surface-alt)] px-2 py-1 text-[var(--text)] hover:text-[var(--accent)] cursor-pointer"
            >
              1. 在模型库添加厂商（{providers.length}）
            </button>
            <span>→</span>
            <button
              type="button"
              onClick={() => setActiveTab('library')}
              className="rounded-md bg-[var(--surface-alt)] px-2 py-1 text-[var(--text)] hover:text-[var(--accent)] cursor-pointer"
            >
              2. 拉取或添加模型（{catalog.length}）
            </button>
            <span>→</span>
            <span className="rounded-md bg-[var(--accent-soft)] px-2 py-1 text-[var(--accent)]">
              3. 在下方为对应工作安排模型并测通
            </span>
          </div>

          {!offline && <LearningCodexPool onSnapshot={setPool} />}

          {/* Core Vector Tasks */}
          <div>
            <div className="mb-2.5 flex items-center gap-2 text-xs font-semibold tracking-wider text-[var(--muted)] uppercase">
              <span>核心工作 · 向量模型</span>
              <Badge>不经过账号池</Badge>
            </div>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {coreTasks.map((meta) => {
                const task = config.models[meta.key]
                const assigned = Boolean(task?.provider && task?.model)
                const isTesting = testingKey === `${task.provider}||${task.model}||${meta.testModelType}`
                return (
                  <Card key={meta.key} className={assigned ? '' : 'border-[var(--accent)]/45'}>
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <StatusLight state={assigned ? 'ok' : 'warn'} />
                        <h3 className="m-0 text-sm font-semibold">{meta.title}</h3>
                      </div>
                      <Badge tone={assigned ? 'ok' : 'warn'}>{assigned ? '已安排' : '未安排'}</Badge>
                    </div>
                    <p className="mt-1.5 text-xs text-[var(--muted)]">{meta.desc}</p>
                    <div className="mt-3 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-xs">
                      {assigned ? (
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="min-w-0">
                            <div className="truncate font-mono font-medium text-[var(--text)]">{task.model}</div>
                            <div className="text-[var(--muted)]">
                              厂商: {task.provider} · 维度: {task.dimension > 0 ? task.dimension : '模型默认'}
                            </div>
                          </div>
                        </div>
                      ) : (
                        <span className="text-[var(--muted)]">尚未选择模型，点击右侧按钮安排</span>
                      )}
                    </div>
                    <div className="mt-3 flex items-center justify-end gap-2">
                      {assigned && (
                        <Button
                          size="sm"
                          variant="secondary"
                          disabled={offline || isTesting}
                          onClick={() =>
                            runDirectModelTest(task.provider, task.model, meta.testModelType, task.dimension, meta.title)
                          }
                        >
                          <Play className="h-3.5 w-3.5" /> {isTesting ? '测试中...' : '测试'}
                        </Button>
                      )}
                      <Button size="sm" variant={assigned ? 'secondary' : 'primary'} onClick={() => openTaskDrawer(meta.key)}>
                        {assigned ? '编辑分工' : '+ 安排模型'}
                      </Button>
                    </div>
                  </Card>
                )
              })}
            </div>
          </div>

          {/* Optional / Advanced Tasks (Collapsible) */}
          <Card>
            <button
              type="button"
              onClick={() => setShowMoreTasks((v) => !v)}
              aria-expanded={showMoreTasks}
              className="flex w-full flex-wrap items-center justify-between gap-2 text-left cursor-pointer"
            >
              <div className="flex items-center gap-2">
                {showMoreTasks ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
                <span className="text-sm font-semibold">
                  后台任务与 API 分工（{configuredOptionalCount} / {optionalTasks.length} 已配置 API）
                </span>
              </div>
              <span className="text-xs text-[var(--muted)]">
                {offline ? '测试已停用' : '测试直接请求所选 API，可能消耗该厂商额度'}
              </span>
            </button>
            {showMoreTasks && (
              <div className="mt-3 divide-y divide-[var(--border)] border-t border-[var(--border)]">
                {optionalTasks.map((meta) => {
                  const task = config.models[meta.key]
                  const assigned = Boolean(task?.provider && task?.model)
                  const job = poolJobs[meta.key]
                  const taskRoute = poolRoute(pool, meta.key)
                  const usesPool = job && (meta.key !== 'learner' || pool?.worker_enabled)
                  const isTesting = testingKey === `${task.provider}||${task.model}||${meta.testModelType}`
                  return (
                    <div key={meta.key} data-task={meta.key} className="flex flex-wrap items-center justify-between gap-3 py-3">
                      <div className="min-w-0 flex-auto sm:flex-1">
                        <div className="flex flex-wrap items-center gap-2">
                          <StatusLight state={assigned ? 'ok' : 'off'} />
                          <span className="text-sm font-medium">{meta.title}</span>
                          {!offline && job && <Badge tone={taskRoute.tone}>{job} · {taskRoute.text}</Badge>}
                          {!offline && !job && <Badge>不经过账号池</Badge>}
                        </div>
                        <div className="mt-1.5 flex flex-wrap items-center gap-2 text-xs text-[var(--muted)]">
                          {usesPool && pool?.mode === 'prefer' ? '回退 API' :
                            usesPool && pool?.mode === 'only' ? 'API 配置（当前不使用）' : 'API 配置'}
                          {assigned ? (
                            <div className="flex min-w-0 flex-wrap items-center gap-1.5">
                              <span className="truncate rounded bg-[var(--surface-alt)] px-2 py-0.5 font-mono text-xs text-[var(--text-secondary)]">
                                {task.provider} · {task.model}
                              </span>
                              {meta.supportsGenParams && task.reasoning_effort && (
                                <Badge tone="accent">effort={task.reasoning_effort}</Badge>
                              )}
                            </div>
                          ) : (
                            <span className="text-xs text-[var(--muted)]">
                              未配置
                            </span>
                          )}
                        </div>
                        <p className="mt-0.5 text-xs text-[var(--muted)]">{meta.desc}</p>
                      </div>
                      <div className="flex items-center gap-2">
                        {assigned && (
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={offline || isTesting}
                            onClick={() =>
                              runDirectModelTest(task.provider, task.model, meta.testModelType, 0, meta.title)
                            }
                          >
                            <Play className="h-3.5 w-3.5" /> {isTesting ? '测试中...' : '测试 API'}
                          </Button>
                        )}
                        <Button size="sm" variant="secondary" onClick={() => openTaskDrawer(meta.key)}>
                          {assigned ? '编辑 API' : '配置 API'}
                        </Button>
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </Card>
        </div>
      )}

      {/* TAB 2: 模型库 (Two-Column Provider Sidebar + Model List) */}
      {activeTab === 'library' && (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[260px_1fr]">
          {/* Left: Provider Sidebar */}
          <Card className="flex flex-col gap-2 self-start p-3">
            <div className="flex items-center justify-between px-1">
              <span className="text-xs font-semibold tracking-wider text-[var(--muted)] uppercase">模型厂商</span>
              <span className="text-xs text-[var(--muted)]">{providers.length} 家</span>
            </div>

            <button
              type="button"
              onClick={() => setSelectedProvider('__all__')}
              className={`flex items-center justify-between rounded-lg px-2.5 py-2 text-sm transition cursor-pointer ${
                selectedProvider === '__all__'
                  ? 'bg-[var(--accent-soft)] font-medium text-[var(--accent)]'
                  : 'text-[var(--text-secondary)] hover:bg-[var(--surface-alt)]'
              }`}
            >
              <span className="flex items-center gap-2">
                <Server className="h-4 w-4" /> 全部厂商
              </span>
              <Badge>{catalog.length}</Badge>
            </button>

            <div className="flex flex-col gap-1">
              {providers.map((p) => {
                const count = providerModelCounts[p.name] || 0
                const tState = providerTests[p.name]
                const active = selectedProvider === p.name
                return (
                  <button
                    key={p.name}
                    type="button"
                    onClick={() => setSelectedProvider(p.name)}
                    className={`flex flex-col rounded-lg border px-2.5 py-2 text-left transition cursor-pointer ${
                      active
                        ? 'border-[var(--accent)]/50 bg-[var(--accent-soft)]'
                        : 'border-transparent hover:bg-[var(--surface-alt)]'
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="flex min-w-0 items-center gap-2 text-sm font-medium text-[var(--text)]">
                        <StatusLight
                          state={
                            tState?.status === 'testing'
                              ? 'pulse'
                              : tState?.status === 'error'
                                ? 'danger'
                                : tState?.status === 'ok' || count > 0
                                  ? 'ok'
                                  : 'off'
                          }
                        />
                        <span className="truncate">{p.name}</span>
                      </span>
                      <span className="text-xs text-[var(--muted)]">{count}</span>
                    </div>
                    <span className="mt-0.5 truncate font-mono text-[11px] text-[var(--muted)]">{p.base_url}</span>
                  </button>
                )
              })}
              {providers.length === 0 && (
                <div className="rounded-lg border border-dashed border-[var(--border)] p-3 text-center text-xs text-[var(--muted)]">
                  尚未添加厂商
                </div>
              )}
            </div>

            <Button size="sm" variant="secondary" className="mt-1 w-full" onClick={openAddProvider}>
              <Plus className="h-3.5 w-3.5" /> 添加厂商
            </Button>
          </Card>

          {/* Right: Selected Provider Header + Model Table */}
          <div className="flex min-w-0 flex-col gap-3">
            {activeProviderObj && (
              <Card className="flex flex-wrap items-center justify-between gap-3 py-3">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <h3 className="m-0 text-base font-semibold">{activeProviderObj.name}</h3>
                    <Badge tone={activeProviderObj.api_key_set ? 'ok' : 'warn'}>
                      {activeProviderObj.api_key_set ? `密钥 ${activeProviderObj.api_key}` : '未填密钥'}
                    </Badge>
                    <span className="text-xs text-[var(--muted)]">超时 {activeProviderObj.timeout_seconds}s</span>
                  </div>
                  <div className="mt-0.5 truncate font-mono text-xs text-[var(--muted)]">
                    {activeProviderObj.base_url}
                  </div>
                  {providerTests[activeProviderObj.name]?.message && (
                    <div className="mt-1 text-xs text-[var(--text-secondary)]">
                      {providerTests[activeProviderObj.name].message}
                    </div>
                  )}
                </div>
                <div className="flex items-center gap-2">
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={offline || providerTests[activeProviderObj.name]?.status === 'testing'}
                    onClick={() => testProvider(activeProviderObj.name)}
                  >
                    <Wifi className="h-3.5 w-3.5" />
                    {providerTests[activeProviderObj.name]?.status === 'testing' ? '测连中...' : '测试连接'}
                  </Button>
                  <Button size="sm" variant="secondary" onClick={() => openEditProvider(activeProviderObj)}>
                    <Edit3 className="h-3.5 w-3.5" /> 编辑
                  </Button>
                  <Button size="sm" variant="danger" onClick={() => setDeleteProviderTarget(activeProviderObj)}>
                    <Trash2 className="h-3.5 w-3.5" /> 删除
                  </Button>
                </div>
              </Card>
            )}

            <Card className="flex flex-col gap-3">
              {/* Filter Toolbar */}
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-1.5">
                  {(['all', 'text_embedding', 'image_embedding', 'chat', 'vlm', 'voice'] as const).map((k) => (
                    <button
                      key={k}
                      type="button"
                      onClick={() => setKindFilter(k)}
                      className={`rounded-full border px-3 py-1 text-xs font-medium transition cursor-pointer ${
                        kindFilter === k
                          ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                          : 'border-[var(--border)] bg-[var(--bg)] text-[var(--muted)] hover:text-[var(--text)]'
                      }`}
                    >
                      {k === 'all' ? '全部' : MODEL_KIND_LABELS[k]}
                    </button>
                  ))}
                </div>
                <div className="relative w-full sm:w-64">
                  <Search className="pointer-events-none absolute top-2.5 left-2.5 h-3.5 w-3.5 text-[var(--muted)]" />
                  <Input
                    value={searchQuery}
                    onChange={(e) => setSearchQuery(e.target.value)}
                    placeholder="搜索模型名称、ID 或厂商..."
                    className="pl-8 py-1.5 text-xs"
                  />
                </div>
              </div>

              {/* Models Table */}
              <div className="overflow-x-auto">
                <table className="w-full border-collapse text-left text-sm">
                  <thead>
                    <tr className="border-b border-[var(--border)] text-xs text-[var(--muted)]">
                      <th className="py-2 pr-3 font-medium">模型</th>
                      <th className="py-2 pr-3 font-medium">厂商</th>
                      <th className="py-2 pr-3 font-medium">能力</th>
                      <th className="py-2 pr-3 font-medium">维度</th>
                      <th className="py-2 pr-3 font-medium">负责的工作</th>
                      <th className="py-2 text-right font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-[var(--border)]">
                    {filteredCatalog.map(({ entry, idx }) => {
                      const assignedTasks = taskAssignmentsByModel.get(`${entry.provider}||${entry.model_identifier}`) || []
                      const tk = `${entry.provider}||${entry.model_identifier}||${entry.model_type}`
                      const isTesting = testingKey === tk
                      return (
                        <tr key={`${entry.provider}:${entry.model_identifier}:${entry.model_type}:${idx}`}>
                          <td className="py-2.5 pr-3">
                            <div className="font-medium text-[var(--text)]">{entry.name || entry.model_identifier}</div>
                            <div className="font-mono text-xs text-[var(--muted)]">{entry.model_identifier}</div>
                          </td>
                          <td className="py-2.5 pr-3 text-xs text-[var(--text-secondary)]">{entry.provider}</td>
                          <td className="py-2.5 pr-3">
                            <Badge
                              tone={
                                entry.model_type === 'text_embedding' || entry.model_type === 'image_embedding'
                                  ? 'ok'
                                  : 'default'
                              }
                            >
                              {MODEL_KIND_LABELS[entry.model_type]}
                            </Badge>
                          </td>
                          <td className="py-2.5 pr-3 text-xs text-[var(--muted)]">
                            {entry.dimension > 0 ? entry.dimension : '默认'}
                          </td>
                          <td className="py-2.5 pr-3">
                            {assignedTasks.length > 0 ? (
                              <div className="flex flex-wrap gap-1">
                                {assignedTasks.map((t) => (
                                  <Badge key={t} tone="accent">
                                    {t}
                                  </Badge>
                                ))}
                              </div>
                            ) : (
                              <span className="text-xs text-[var(--muted)]">未分配</span>
                            )}
                          </td>
                          <td className="py-2.5 text-right">
                            <div className="inline-flex items-center gap-1">
                              <Button
                                size="sm"
                                variant="ghost"
                                disabled={offline || isTesting}
                                onClick={() =>
                                  runDirectModelTest(
                                    entry.provider,
                                    entry.model_identifier,
                                    entry.model_type,
                                    entry.dimension,
                                    entry.name || entry.model_identifier
                                  )
                                }
                              >
                                <Play className="h-3.5 w-3.5" /> {isTesting ? '测中' : '测试'}
                              </Button>
                              <Button size="sm" variant="ghost" onClick={() => openEditModel(entry, idx)}>
                                <Edit3 className="h-3.5 w-3.5" />
                              </Button>
                              <Button size="sm" variant="ghost" onClick={() => deleteModelEntry(idx)}>
                                <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                              </Button>
                            </div>
                          </td>
                        </tr>
                      )
                    })}
                    {filteredCatalog.length === 0 && (
                      <tr>
                        <td colSpan={6} className="py-8 text-center text-xs text-[var(--muted)]">
                          {providers.length === 0
                            ? '请先在左侧点击「添加厂商」，再添加或拉取模型。'
                            : '当前筛选下暂无模型，点击右上角「+ 添加模型」从厂商拉取或手动录入。'}
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </div>
            </Card>
          </div>
        </div>
      )}

      {/* Right-Side Drawer: Task Assignment Editor */}
      <Drawer
        open={editingMeta !== null}
        onClose={() => setEditingTaskKey(null)}
        title={editingMeta ? `配置 API · ${editingMeta.title}` : ''}
        subtitle={editingMeta?.desc}
        footer={
          <>
            <Button variant="secondary" onClick={() => setEditingTaskKey(null)}>
              取消
            </Button>
            {draftTask.provider && draftTask.model && editingMeta && (
              <Button
                variant="secondary"
                disabled={offline || testingKey !== null}
                onClick={() =>
                  runDirectModelTest(
                    draftTask.provider,
                    draftTask.model,
                    editingMeta.testModelType,
                    draftTask.dimension,
                    editingMeta.title
                  )
                }
              >
                <Play className="h-3.5 w-3.5" /> 测试所选 API
              </Button>
            )}
            <Button variant="primary" onClick={saveTaskDrawer}>
              保存分工
            </Button>
          </>
        }
      >
        {editingMeta && (
          <div className="flex flex-col gap-4">
            {!offline && poolJobs[editingMeta.key] && (
              <div className="rounded-lg bg-[var(--surface-alt)] p-3 text-xs leading-5 text-[var(--muted)]">
                <Badge tone={editingRoute.tone}>{editingRoute.text}</Badge> 此处只修改 API 配置。池内模型请在「后台学习 · Codex 账号池」中选择。
              </div>
            )}
            <Field label="从模型库选择模型" hint="优先显示匹配类型的模型">
              <Select
                value={draftTask.provider && draftTask.model ? `${draftTask.provider}||${draftTask.model}` : ''}
                onChange={(e) => {
                  const raw = e.target.value
                  if (!raw) {
                    setDraftTask((prev) => ({ ...prev, provider: '', model: '', reasoning_effort: '' }))
                    return
                  }
                  const sep = raw.indexOf('||')
                  const prov = raw.slice(0, sep)
                  const mid = raw.slice(sep + 2)
                  const match = catalog.find((c) => c.provider === prov && c.model_identifier === mid)
                  setDraftTask((prev) => ({
                    ...prev,
                    provider: prov,
                    model: mid,
                    dimension: match && match.dimension > 0 && prev.dimension === 0 ? match.dimension : prev.dimension,
                  }))
                }}
              >
                <option value="">-- 留空（未分配）--</option>
                {catalog.filter((c) => editingMeta.preferredKinds.includes(c.model_type)).length > 0 && (
                  <optgroup label="推荐匹配类型">
                    {catalog
                      .filter((c) => editingMeta.preferredKinds.includes(c.model_type))
                      .map((c) => (
                        <option key={`${c.provider}||${c.model_identifier}||pref`} value={`${c.provider}||${c.model_identifier}`}>
                          {c.provider} · {c.model_identifier} [{MODEL_KIND_LABELS[c.model_type]}]
                        </option>
                      ))}
                  </optgroup>
                )}
                {catalog.filter((c) => !editingMeta.preferredKinds.includes(c.model_type)).length > 0 && (
                  <optgroup label="其他类型模型">
                    {catalog
                      .filter((c) => !editingMeta.preferredKinds.includes(c.model_type))
                      .map((c) => (
                        <option key={`${c.provider}||${c.model_identifier}||other`} value={`${c.provider}||${c.model_identifier}`}>
                          {c.provider} · {c.model_identifier} [{MODEL_KIND_LABELS[c.model_type]}]
                        </option>
                      ))}
                  </optgroup>
                )}
                {draftTask.provider &&
                  draftTask.model &&
                  !catalog.some((c) => c.provider === draftTask.provider && c.model_identifier === draftTask.model) && (
                    <option value={`${draftTask.provider}||${draftTask.model}`}>
                      [当前配置] {draftTask.provider} · {draftTask.model}
                    </option>
                  )}
              </Select>
            </Field>

            {catalog.length === 0 && (
              <div className="rounded-lg border border-dashed border-[var(--border)] p-3 text-xs text-[var(--muted)]">
                模型库里还没有模型。
                <button
                  type="button"
                  onClick={() => {
                    setEditingTaskKey(null)
                    setActiveTab('library')
                    if (providers.length === 0) openAddProvider()
                    else openAddModel()
                  }}
                  className="ml-1 font-medium text-[var(--accent)] underline cursor-pointer"
                >
                  前往模型库添加 →
                </button>
              </div>
            )}

            {editingMeta.supportsDimension && (
              <Field
                label="向量维度覆盖 (dimensions)"
                hint="填 0 = 请求不传 dimensions 参数，沿用模型原生输出维度"
              >
                <Input
                  type="number"
                  min={0}
                  max={16384}
                  value={draftTask.dimension}
                  onChange={(e) => setDraftTask((prev) => ({ ...prev, dimension: Number(e.target.value) || 0 }))}
                />
              </Field>
            )}

            {editingMeta.supportsGenParams && (
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <Field label="温度 (temperature)">
                  <Input
                    type="number"
                    step={0.1}
                    min={0}
                    max={2}
                    value={draftTask.temperature}
                    onChange={(e) => setDraftTask((prev) => ({ ...prev, temperature: Number(e.target.value) }))}
                  />
                </Field>
                <Field label="最大 Token">
                  <Input
                    type="number"
                    min={64}
                    max={65536}
                    value={draftTask.max_tokens}
                    onChange={(e) => setDraftTask((prev) => ({ ...prev, max_tokens: Number(e.target.value) || 4096 }))}
                  />
                </Field>
                <Field label="思考强度 (reasoning_effort)">
                  <Select
                    value={draftTask.reasoning_effort || ''}
                    onChange={(e) => setDraftTask((prev) => ({ ...prev, reasoning_effort: e.target.value }))}
                  >
                    <option value="">默认（不传）</option>
                    <option value="low">low</option>
                    <option value="medium">medium</option>
                    <option value="high">high</option>
                    <option value="xhigh">xhigh</option>
                    <option value="max">max</option>
                  </Select>
                </Field>
              </div>
            )}
          </div>
        )}
      </Drawer>

      {/* Modal: Add / Edit Provider */}
      <Modal
        open={providerModalOpen}
        onClose={closeProviderModal}
        title={editingProviderName ? `编辑厂商 · ${editingProviderName}` : '添加模型厂商'}
        subtitle="支持一键套用常用厂商预设，硅基流动 / 百炼 / 豆包自动适配多模态图片向量协议"
        footer={
          <>
            <Button variant="secondary" onClick={closeProviderModal}>
              取消
            </Button>
            <Button variant="primary" onClick={saveProvider}>
              保存厂商
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          {!editingProviderName && (
            <div>
              <div className="mb-2 text-xs font-medium text-[var(--text-secondary)]">常用厂商预设</div>
              <div className="flex flex-wrap gap-1.5">
                {PROVIDER_TEMPLATES.map((tpl) => (
                  <button
                    key={tpl.id}
                    type="button"
                    onClick={() => {
                      resetProvModalPickerState()
                      setProvForm((prev) => ({
                        ...prev,
                        name: tpl.name,
                        base_url: tpl.base_url,
                        api_key: prev.base_url.trim() === tpl.base_url.trim() ? prev.api_key : '',
                      }))
                    }}
                    className={`rounded-full border px-3 py-1 text-xs transition cursor-pointer ${
                      provForm.base_url === tpl.base_url
                        ? 'border-[var(--accent)] bg-[var(--accent-soft)] text-[var(--accent)]'
                        : 'border-[var(--border)] bg-[var(--surface-alt)] text-[var(--text)] hover:border-[var(--accent)]'
                    }`}
                  >
                    {tpl.label}
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="厂商名称（唯一标识）">
              <Input
                value={provForm.name}
                disabled={editingProviderName !== null}
                onChange={(e) => setProvForm((prev) => ({ ...prev, name: e.target.value }))}
                placeholder="如 SiliconFlow / NewAPI"
              />
            </Field>
            <Field label="请求超时（秒）">
              <Input
                type="number"
                min={5}
                max={600}
                value={provForm.timeout_seconds}
                onChange={(e) => setProvForm((prev) => ({ ...prev, timeout_seconds: Number(e.target.value) || 120 }))}
              />
            </Field>
          </div>

          <Field label="Base URL">
            <Input
              value={provForm.base_url}
              onChange={(e) => {
                resetProvModalPickerState()
                setProvForm((prev) => ({ ...prev, base_url: e.target.value }))
              }}
              placeholder="https://api.siliconflow.cn/v1"
            />
          </Field>

          <Field label="API Key" hint={editingProviderName ? '留空或保持掩码不覆盖原密钥（修改地址后须重填）' : '保存后仅显示掩码'}>
            <div className="flex gap-2">
              <Input
                type={showApiKey ? 'text' : 'password'}
                value={provForm.api_key}
                onChange={(e) => {
                  resetProvModalPickerState()
                  setProvForm((prev) => ({ ...prev, api_key: e.target.value }))
                }}
                placeholder="sk-..."
              />
              <Button variant="secondary" onClick={() => setShowApiKey((v) => !v)}>
                {showApiKey ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </Button>
              <Button variant="secondary" onClick={fetchModelsInProviderModal} disabled={offline || provModalFetching}>
                {provModalFetching ? '拉取中...' : '获取模型列表'}
              </Button>
            </div>
          </Field>

          {provModalError && (
            <div className="rounded-lg border border-red-500/30 bg-red-500/10 px-3 py-2 text-xs text-red-500">
              拉取失败：{provModalError}
            </div>
          )}

          {provModalModels.length > 0 && (
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2.5">
              <div className="mb-1.5 text-xs text-[var(--muted)]">
                接口连通正常 · 共返回 {provModalModels.length} 个模型 ID（保存厂商后可在模型库直接点选）
              </div>
              <div className="flex max-h-32 flex-wrap gap-1 overflow-y-auto">
                {provModalModels.slice(0, 80).map((mid) => (
                  <span
                    key={mid}
                    className="rounded-md border border-[var(--border)] bg-[var(--surface)] px-2 py-0.5 font-mono text-[11px]"
                  >
                    {mid}
                  </span>
                ))}
                {provModalModels.length > 80 && (
                  <span className="px-2 py-0.5 text-[11px] text-[var(--muted)]">
                    ...其余 {provModalModels.length - 80} 个保存后可搜索选择
                  </span>
                )}
              </div>
            </div>
          )}
        </div>
      </Modal>

      {/* Modal: Cascade Delete Provider */}
      <Modal
        open={deleteProviderTarget !== null}
        onClose={() => setDeleteProviderTarget(null)}
        title={`删除厂商 · ${deleteProviderTarget?.name || ''}`}
        footer={
          <>
            <Button variant="secondary" onClick={() => setDeleteProviderTarget(null)}>
              取消
            </Button>
            <Button variant="danger" onClick={confirmDeleteProvider}>
              确认删除
            </Button>
          </>
        }
      >
        <p className="text-sm text-[var(--text-secondary)]">
          删除厂商 <strong>{deleteProviderTarget?.name}</strong> 将同时移除其名下的{' '}
          <strong>{deleteProviderTarget ? providerModelCounts[deleteProviderTarget.name] || 0 : 0}</strong>{' '}
          个模型库条目，并清空引用该厂商的任务分工。此操作会立即保存。
        </p>
      </Modal>

      {/* Modal: Add / Edit Model Entry (with remote /models fetch) */}
      <Modal
        open={modelModalOpen}
        onClose={closeModelModal}
        title={editingModelIndex !== null ? '编辑模型' : '添加模型到模型库'}
        subtitle={offline ? '离线模式下请手动填写模型 ID' : '自动尝试拉取厂商 /models 列表供筛选点选，也支持手动输入任意模型 ID'}
        maxWidth="max-w-2xl"
        footer={
          <>
            <Button variant="secondary" onClick={closeModelModal}>
              取消
            </Button>
            <Button variant="primary" onClick={saveModelEntry}>
              保存到模型库
            </Button>
          </>
        }
      >
        <div className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="所属厂商">
              <Select
                value={modelForm.provider}
                onChange={(e) => {
                  const nextProv = e.target.value
                  setModelForm((prev) => ({ ...prev, provider: nextProv }))
                  if (!offline && nextProv) fetchRemoteModelsForProvider(nextProv).catch(() => {})
                }}
              >
                <option value="">-- 请选择厂商 --</option>
                {providers.map((p) => (
                  <option key={p.name} value={p.name}>
                    {p.name}
                  </option>
                ))}
              </Select>
            </Field>
            <Field label="模型用途类型">
              <Select
                value={modelForm.model_type}
                onChange={(e) => setModelForm((prev) => ({ ...prev, model_type: e.target.value as ModelKind }))}
              >
                <option value="text_embedding">文本嵌入 (text_embedding)</option>
                <option value="image_embedding">图片嵌入 (image_embedding)</option>
                <option value="chat">对话模型 (chat)</option>
                <option value="vlm">视觉模型 (vlm)</option>
                <option value="voice">语音转写 ASR (voice)</option>
              </Select>
            </Field>
          </div>

          <Field
            label="模型标识符 (model_identifier)"
            hint={offline ? '请手动填写厂商提供的模型 ID' : '可直接填写或从下方远端列表点选'}
          >
            <div className="flex gap-2">
              <Input
                value={modelForm.model_identifier}
                onChange={(e) =>
                  setModelForm((prev) => ({
                    ...prev,
                    model_identifier: e.target.value,
                    name: prev.name === prev.model_identifier || !prev.name ? e.target.value : prev.name,
                  }))
                }
                placeholder="如 BAAI/bge-m3 或 Qwen/Qwen3-VL-Embedding-2B"
              />
              <Button
                variant="secondary"
                disabled={offline || !modelForm.provider || remoteFetching}
                onClick={() => fetchRemoteModelsForProvider(modelForm.provider)}
              >
                <RefreshCw className={`h-3.5 w-3.5 ${remoteFetching ? 'animate-spin' : ''}`} />
                {remoteFetching ? '拉取中' : '拉取列表'}
              </Button>
            </div>
          </Field>

          {remoteModels.length > 0 && (
            <div className="rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
              <div className="mb-2 flex items-center justify-between gap-2">
                <span className="text-xs font-medium text-[var(--text-secondary)]">
                  远端可用模型（共 {remoteModels.length} 个，点击即可填入）
                </span>
                <Input
                  value={remoteFilter}
                  onChange={(e) => setRemoteFilter(e.target.value)}
                  placeholder="过滤关键词，如 bge / embed / vl..."
                  className="w-56 py-1 text-xs"
                />
              </div>
              <div className="flex max-h-40 flex-col gap-1 overflow-y-auto">
                {filteredRemoteModels.map((mid) => (
                  <button
                    key={mid}
                    type="button"
                    onClick={() =>
                      setModelForm((prev) => ({
                        ...prev,
                        model_identifier: mid,
                        name: !prev.name || prev.name === prev.model_identifier ? mid : prev.name,
                      }))
                    }
                    className={`flex items-center justify-between rounded-md px-2.5 py-1.5 text-left font-mono text-xs transition cursor-pointer ${
                      modelForm.model_identifier === mid
                        ? 'bg-[var(--accent-soft)] text-[var(--accent)]'
                        : 'hover:bg-[var(--surface-alt)] text-[var(--text)]'
                    }`}
                  >
                    <span className="truncate">{mid}</span>
                    {modelForm.model_identifier === mid && <CheckCircle2 className="h-3.5 w-3.5 shrink-0" />}
                  </button>
                ))}
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <Field label="显示名称（可选，默认同模型 ID）">
              <Input
                value={modelForm.name}
                onChange={(e) => setModelForm((prev) => ({ ...prev, name: e.target.value }))}
                placeholder="默认自动同步模型 ID"
              />
            </Field>
            <Field label="默认向量维度（0 = 不传 dimensions 参数）">
              <Input
                type="number"
                min={0}
                max={16384}
                value={modelForm.dimension}
                onChange={(e) => setModelForm((prev) => ({ ...prev, dimension: Number(e.target.value) || 0 }))}
              />
            </Field>
          </div>
        </div>
      </Modal>

      {/* Modal: Model Test Result Details */}
      <Modal
        open={testDetail !== null}
        onClose={() => setTestDetail(null)}
        title={`模型测试详情 · ${testDetail?.title || ''}`}
        subtitle={testDetail ? `${testDetail.provider} · ${testDetail.model_identifier}` : ''}
        footer={
          <Button variant="primary" onClick={() => setTestDetail(null)}>
            关闭
          </Button>
        }
      >
        {testDetail && (
          <div className="flex flex-col gap-3 text-sm">
            <div className="flex items-center gap-2">
              <Badge tone={testDetail.ok ? 'ok' : 'danger'}>{testDetail.ok ? '测试通过' : '测试失败'}</Badge>
              <Badge>{MODEL_KIND_LABELS[testDetail.model_type]}</Badge>
              {testDetail.latency_ms !== undefined && <Badge tone="accent">耗时 {testDetail.latency_ms} ms</Badge>}
            </div>

            {testDetail.ok ? (
              <div className="grid grid-cols-2 gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 text-xs">
                {testDetail.dimension !== undefined && (
                  <div>
                    <div className="text-[var(--muted)]">返回向量维度</div>
                    <div className="mt-0.5 font-mono text-sm font-semibold">{testDetail.dimension}</div>
                  </div>
                )}
                {testDetail.protocol && (
                  <div>
                    <div className="text-[var(--muted)]">命中图片向量协议</div>
                    <div className="mt-0.5 font-mono text-sm font-semibold">{testDetail.protocol}</div>
                  </div>
                )}
                {testDetail.similar_pair_score !== undefined && testDetail.similar_pair_score !== null && (
                  <div>
                    <div className="text-[var(--muted)]">近义句余弦相似度</div>
                    <div className="mt-0.5 font-mono text-sm font-semibold text-[var(--ok)]">
                      {testDetail.similar_pair_score}
                    </div>
                  </div>
                )}
                {testDetail.unrelated_pair_score !== undefined && testDetail.unrelated_pair_score !== null && (
                  <div>
                    <div className="text-[var(--muted)]">无关句余弦相似度</div>
                    <div className="mt-0.5 font-mono text-sm font-semibold">
                      {testDetail.unrelated_pair_score}
                    </div>
                  </div>
                )}
                {testDetail.different_image_score !== undefined && testDetail.different_image_score !== null && (
                  <div>
                    <div className="text-[var(--muted)]">异色测试图相似度</div>
                    <div className="mt-0.5 font-mono text-sm font-semibold">
                      {testDetail.different_image_score}
                    </div>
                  </div>
                )}
                {testDetail.reply && (
                  <div className="col-span-2">
                    <div className="text-[var(--muted)]">模型回复</div>
                    <div className="mt-0.5 font-mono text-sm">{testDetail.reply}</div>
                  </div>
                )}
              </div>
            ) : (
              <div className="rounded-xl border border-[var(--danger)]/40 bg-[var(--danger-soft)] p-3 font-mono text-xs text-[var(--danger)] whitespace-pre-wrap">
                {testDetail.error}
              </div>
            )}
          </div>
        )}
      </Modal>
    </div>
  )
}
