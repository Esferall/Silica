import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Edit3,
  ExternalLink,
  GitBranch,
  Link2,
  Plus,
  RefreshCw,
  Search,
  Sparkles,
  Trash2,
  ZoomIn,
  ZoomOut,
} from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Badge, Button, Card, Input } from '@/components/ui/Primitives'
import type { MemoryRecordType } from './types'

interface GraphNode {
  id: string
  name: string
  attributes?: Record<string, unknown>
}

interface GraphEdge {
  source: string
  target: string
  weight: number
  relation_hashes: string[]
  predicates: string[]
  relation_count: number
  evidence_count: number
  label: string
}

interface GraphSearchItem {
  type: 'entity' | 'relation'
  title: string
  entity_name?: string
  entity_hash?: string
  subject?: string
  predicate?: string
  object?: string
  relation_hash?: string
  confidence?: number
}

interface GraphNodeDetail {
  success: boolean
  error?: string
  node?: {
    id: string
    content: string
    hash: string
    appearance_count: number
    active_evidence_count: number
  }
  relations?: Array<{
    hash: string
    subject: string
    predicate: string
    object: string
    confidence: number
    paragraph_count?: number
    text?: string
  }>
  paragraphs?: Array<{
    hash: string
    source?: string
    content?: string
    preview?: string
    created_at?: number
    updated_at?: number
  }>
  evidence_graph?: {
    nodes: Array<{ id: string; type: string; content: string }>
    edges: Array<{ source: string; target: string; kind: string; label: string }>
    focus_entities: string[]
  }
}

interface Props {
  refreshKey: number
  onSelectRecord: (target: { recordType: MemoryRecordType; recordId: string }) => void
  onMutated: () => void
}

interface PositionedNode {
  node: GraphNode
  x: number
  y: number
  degree: number
}

const CANVAS_W = 860
const CANVAS_H = 540

function computeRadialLayout(nodes: GraphNode[], edges: GraphEdge[]): Map<string, PositionedNode> {
  const deg = new Map<string, number>()
  for (const n of nodes) deg.set(n.id, 0)
  for (const e of edges) {
    deg.set(e.source, (deg.get(e.source) ?? 0) + 1)
    deg.set(e.target, (deg.get(e.target) ?? 0) + 1)
  }

  const sorted = [...nodes].sort((a, b) => {
    const d = (deg.get(b.id) ?? 0) - (deg.get(a.id) ?? 0)
    return d !== 0 ? d : a.name.localeCompare(b.name)
  })

  const cx = CANVAS_W / 2
  const cy = CANVAS_H / 2
  const result = new Map<string, PositionedNode>()

  if (sorted.length === 1) {
    result.set(sorted[0].id, { node: sorted[0], x: cx, y: cy, degree: deg.get(sorted[0].id) ?? 0 })
    return result
  }

  // Place top hub nodes on inner ring, rest on outer rings
  const innerCount = sorted.length <= 10 ? sorted.length : Math.min(10, Math.max(4, Math.floor(sorted.length * 0.25)))
  const midCount = sorted.length <= 28 ? sorted.length - innerCount : Math.min(24, sorted.length - innerCount)
  const outerCount = Math.max(0, sorted.length - innerCount - midCount)

  const placeRing = (slice: GraphNode[], rx: number, ry: number, angleOffset: number) => {
    const n = slice.length
    slice.forEach((node, idx) => {
      const angle = angleOffset + (2 * Math.PI * idx) / Math.max(1, n)
      result.set(node.id, {
        node,
        x: cx + rx * Math.cos(angle),
        y: cy + ry * Math.sin(angle),
        degree: deg.get(node.id) ?? 0,
      })
    })
  }

  placeRing(sorted.slice(0, innerCount), sorted.length <= 10 ? 220 : 125, sorted.length <= 10 ? 170 : 95, -Math.PI / 2)
  if (midCount > 0) {
    placeRing(sorted.slice(innerCount, innerCount + midCount), 265, 185, -Math.PI / 3)
  }
  if (outerCount > 0) {
    placeRing(sorted.slice(innerCount + midCount), 370, 235, 0)
  }

  return result
}

export function MemoryGraphTab({ refreshKey, onSelectRecord, onMutated }: Props) {
  const { toast } = useApp()
  const [nodes, setNodes] = useState<GraphNode[]>([])
  const [edges, setEdges] = useState<GraphEdge[]>([])
  const [totalNodes, setTotalNodes] = useState(0)
  const [totalEdges, setTotalEdges] = useState(0)
  const [limit, setLimit] = useState(120)
  const [loading, setLoading] = useState(false)

  const [searchText, setSearchText] = useState('')
  const [searchResults, setSearchResults] = useState<GraphSearchItem[]>([])
  const [searching, setSearching] = useState(false)

  const [selectedNodeId, setSelectedNodeId] = useState<string>('')
  const [nodeDetail, setNodeDetail] = useState<GraphNodeDetail | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)

  const [zoom, setZoom] = useState(1)
  const [pan, setPan] = useState({ x: 0, y: 0 })
  const [dragging, setDragging] = useState<{ sx: number; sy: number; ox: number; oy: number } | null>(null)

  // Quick create modals / inline forms
  const [showCreateNode, setShowCreateNode] = useState(false)
  const [newNodeName, setNewNodeName] = useState('')
  const [showCreateEdge, setShowCreateEdge] = useState(false)
  const [edgeSubject, setEdgeSubject] = useState('')
  const [edgePredicate, setEdgePredicate] = useState('')
  const [edgeObject, setEdgeObject] = useState('')
  const [edgeConfidence, setEdgeConfidence] = useState(0.9)

  // Rename state
  const [renaming, setRenaming] = useState(false)
  const [renameTarget, setRenameTarget] = useState('')
  const [busyAction, setBusyAction] = useState(false)

  const loadGraph = useCallback(async () => {
    setLoading(true)
    try {
      const res = await apiRequest<{
        success: boolean
        nodes: GraphNode[]
        edges: GraphEdge[]
        total_nodes: number
        total_edges: number
      }>(`/api/memory/graph?limit=${limit}`)
      setNodes(res.nodes || [])
      setEdges(res.edges || [])
      setTotalNodes(res.total_nodes ?? (res.nodes || []).length)
      setTotalEdges(res.total_edges ?? (res.edges || []).length)
    } catch (err) {
      toast(`加载实体关系图失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setLoading(false)
    }
  }, [limit, toast])

  useEffect(() => {
    loadGraph()
  }, [loadGraph, refreshKey])

  const loadNodeDetail = useCallback(
    async (nodeId: string) => {
      if (!nodeId.trim()) {
        setNodeDetail(null)
        return
      }
      setDetailLoading(true)
      try {
        const res = await apiRequest<GraphNodeDetail>(
          `/api/memory/graph/node-detail?node_id=${encodeURIComponent(nodeId)}&relation_limit=30&paragraph_limit=20`
        )
        setNodeDetail(res)
      } catch (err) {
        toast(`读取节点详情失败：${err instanceof Error ? err.message : String(err)}`, 'error')
      } finally {
        setDetailLoading(false)
      }
    },
    [toast]
  )

  useEffect(() => {
    if (selectedNodeId) {
      loadNodeDetail(selectedNodeId)
    } else {
      setNodeDetail(null)
    }
  }, [selectedNodeId, loadNodeDetail, refreshKey])

  const positions = useMemo(() => computeRadialLayout(nodes, edges), [nodes, edges])

  const highlightedIds = useMemo(() => {
    const s = new Set<string>()
    if (selectedNodeId) s.add(selectedNodeId)
    for (const item of searchResults) {
      if (item.entity_name) s.add(item.entity_name)
      if (item.subject) s.add(item.subject)
      if (item.object) s.add(item.object)
    }
    return s
  }, [selectedNodeId, searchResults])

  const handleSearch = async () => {
    const q = searchText.trim()
    if (!q) {
      setSearchResults([])
      return
    }
    setSearching(true)
    try {
      const res = await apiRequest<{ success: boolean; items: GraphSearchItem[] }>(
        `/api/memory/graph/search?query=${encodeURIComponent(q)}&limit=40`
      )
      setSearchResults(res.items || [])
    } catch (err) {
      toast(`图检索失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setSearching(false)
    }
  }

  const handleCreateNode = async () => {
    const name = newNodeName.trim()
    if (!name) return
    setBusyAction(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>('/api/memory/graph/node', {
        method: 'POST',
        body: JSON.stringify({ name }),
      })
      if (!res.success) throw new Error(res.error || '创建节点失败')
      toast(`已创建实体节点「${name}」`, 'ok')
      setNewNodeName('')
      setShowCreateNode(false)
      setSelectedNodeId(name)
      await loadGraph()
      onMutated()
    } catch (err) {
      toast(`创建节点失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyAction(false)
    }
  }

  const handleCreateEdge = async () => {
    if (!edgeSubject.trim() || !edgePredicate.trim() || !edgeObject.trim()) {
      toast('请填写完整的主语、谓词与宾语', 'error')
      return
    }
    setBusyAction(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>('/api/memory/graph/edge', {
        method: 'POST',
        body: JSON.stringify({
          subject: edgeSubject.trim(),
          predicate: edgePredicate.trim(),
          object: edgeObject.trim(),
          confidence: edgeConfidence,
        }),
      })
      if (!res.success) throw new Error(res.error || '创建关系边失败')
      toast('已新增关系边', 'ok')
      setEdgePredicate('')
      setEdgeObject('')
      setShowCreateEdge(false)
      setSelectedNodeId(edgeSubject.trim())
      await loadGraph()
      await loadNodeDetail(edgeSubject.trim())
      onMutated()
    } catch (err) {
      toast(`创建关系边失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyAction(false)
    }
  }

  const handleRenameNode = async () => {
    if (!selectedNodeId || !renameTarget.trim() || renameTarget.trim() === selectedNodeId) return
    setBusyAction(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string; new_name?: string }>(
        '/api/memory/graph/node/rename',
        {
          method: 'POST',
          body: JSON.stringify({ name: selectedNodeId, new_name: renameTarget.trim() }),
        }
      )
      if (!res.success) throw new Error(res.error || '重命名失败')
      const nextName = res.new_name || renameTarget.trim()
      toast(`已将「${selectedNodeId}」重命名为「${nextName}」`, 'ok')
      setRenaming(false)
      setSelectedNodeId(nextName)
      await loadGraph()
      onMutated()
    } catch (err) {
      toast(`重命名节点失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyAction(false)
    }
  }

  const handleDeleteNode = async (name: string) => {
    if (!window.confirm(`确认删除实体节点「${name}」及其直接关联？可在「记忆抹除」中恢复。`)) return
    setBusyAction(true)
    try {
      await apiRequest(`/api/memory/graph/node?name=${encodeURIComponent(name)}`, { method: 'DELETE' })
      toast(`已删除实体节点「${name}」`, 'ok')
      setSelectedNodeId('')
      setNodeDetail(null)
      await loadGraph()
      onMutated()
    } catch (err) {
      toast(`删除节点失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyAction(false)
    }
  }

  const handleDeleteEdge = async (hash: string) => {
    if (!window.confirm('确认删除该条关系边？可在回收站或抹除审计中恢复。')) return
    setBusyAction(true)
    try {
      await apiRequest(`/api/memory/graph/edge?hash=${encodeURIComponent(hash)}`, { method: 'DELETE' })
      toast('已删除关系边', 'ok')
      await loadGraph()
      if (selectedNodeId) await loadNodeDetail(selectedNodeId)
      onMutated()
    } catch (err) {
      toast(`删除关系失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyAction(false)
    }
  }

  const handleUpdateWeight = async (hash: string, weight: number) => {
    setBusyAction(true)
    try {
      const res = await apiRequest<{ success: boolean; error?: string }>('/api/memory/graph/edge/weight', {
        method: 'POST',
        body: JSON.stringify({ hash, weight }),
      })
      if (!res.success) throw new Error(res.error || '更新权重失败')
      toast(`已更新置信度为 ${weight.toFixed(2)}`, 'ok')
      await loadGraph()
      if (selectedNodeId) await loadNodeDetail(selectedNodeId)
    } catch (err) {
      toast(`更新权重失败：${err instanceof Error ? err.message : String(err)}`, 'error')
    } finally {
      setBusyAction(false)
    }
  }

  return (
    <div className="flex flex-col gap-4">
      {/* Toolbar */}
      <Card className="flex flex-col gap-3">
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative min-w-[220px] flex-1">
            <Input
              value={searchText}
              onChange={(e) => setSearchText(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && handleSearch()}
              placeholder="搜索实体名称、关系谓词或哈希..."
            />
          </div>
          <Button size="sm" variant="primary" disabled={searching} onClick={handleSearch}>
            <Search className="h-3.5 w-3.5" /> 检索
          </Button>
          {searchResults.length > 0 && (
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setSearchText('')
                setSearchResults([])
              }}
            >
              清除高亮 ({searchResults.length})
            </Button>
          )}
          <select
            value={limit}
            onChange={(e) => setLimit(Number(e.target.value))}
            className="rounded-xl border border-[var(--border)] bg-[var(--surface)] px-2.5 py-1.5 text-xs"
          >
            <option value={60}>显示 60 节点</option>
            <option value={120}>显示 120 节点</option>
            <option value={260}>显示 260 节点</option>
          </select>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => {
              setShowCreateNode((v) => !v)
              setShowCreateEdge(false)
            }}
          >
            <Plus className="h-3.5 w-3.5" /> 新建节点
          </Button>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => {
              if (selectedNodeId && !edgeSubject) setEdgeSubject(selectedNodeId)
              setShowCreateEdge((v) => !v)
              setShowCreateNode(false)
            }}
          >
            <Link2 className="h-3.5 w-3.5" /> 新建关系
          </Button>
          <Button size="sm" variant="ghost" disabled={loading} onClick={loadGraph}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} />
          </Button>
        </div>

        {/* Inline create node form */}
        {showCreateNode && (
          <div className="flex flex-wrap items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3">
            <Input
              className="max-w-xs"
              value={newNodeName}
              onChange={(e) => setNewNodeName(e.target.value)}
              placeholder="实体名称（如：林小雨 / 咖啡馆）"
              onKeyDown={(e) => e.key === 'Enter' && handleCreateNode()}
            />
            <Button size="sm" variant="primary" disabled={busyAction} onClick={handleCreateNode}>
              确认创建
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setShowCreateNode(false)}>
              取消
            </Button>
          </div>
        )}

        {/* Inline create edge form */}
        {showCreateEdge && (
          <div className="grid grid-cols-1 gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-3 sm:grid-cols-5">
            <Input
              value={edgeSubject}
              onChange={(e) => setEdgeSubject(e.target.value)}
              placeholder="主语实体 (Subject)"
            />
            <Input
              value={edgePredicate}
              onChange={(e) => setEdgePredicate(e.target.value)}
              placeholder="关系谓词 (如 喜欢 / 认识)"
            />
            <Input
              value={edgeObject}
              onChange={(e) => setEdgeObject(e.target.value)}
              placeholder="宾语实体 (Object)"
            />
            <Input
              type="number"
              min={0}
              max={1}
              step={0.05}
              value={edgeConfidence}
              onChange={(e) => setEdgeConfidence(Number(e.target.value))}
              placeholder="置信度 0~1"
            />
            <div className="flex items-center gap-2">
              <Button size="sm" variant="primary" disabled={busyAction} onClick={handleCreateEdge}>
                添加关系
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setShowCreateEdge(false)}>
                取消
              </Button>
            </div>
          </div>
        )}

        {/* Search result chips */}
        {searchResults.length > 0 && (
          <div className="flex flex-wrap gap-1.5 border-t border-[var(--border)] pt-2">
            {searchResults.slice(0, 20).map((item, idx) => (
              <button
                key={`${item.type}-${idx}`}
                type="button"
                onClick={() => {
                  const target = item.entity_name || item.subject || ''
                  if (target) setSelectedNodeId(target)
                }}
                className="inline-flex items-center gap-1 rounded-full border border-[var(--border)] bg-[var(--bg)] px-2.5 py-1 text-xs hover:border-[var(--accent)] cursor-pointer"
              >
                <Badge tone={item.type === 'entity' ? 'accent' : 'ok'}>
                  {item.type === 'entity' ? '实体' : '关系'}
                </Badge>
                <span className="max-w-[200px] truncate">{item.title}</span>
              </button>
            ))}
          </div>
        )}
      </Card>

      {/* Main split: Graph Canvas + Node / Evidence Inspector */}
      <div className="grid grid-cols-1 gap-4 lg:grid-cols-12">
        {/* SVG Canvas */}
        <Card className="flex flex-col gap-2 lg:col-span-8">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--muted)]">
            <div className="flex items-center gap-2">
              <GitBranch className="h-3.5 w-3.5 text-[var(--accent)]" />
              <span>
                实体关系图 · 显示 {nodes.length}/{totalNodes} 节点 · {edges.length}/{totalEdges} 边
              </span>
            </div>
            <div className="flex items-center gap-1">
              <Button size="sm" variant="ghost" onClick={() => setZoom((z) => Math.min(2.4, z + 0.2))}>
                <ZoomIn className="h-3.5 w-3.5" />
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setZoom((z) => Math.max(0.45, z - 0.2))}>
                <ZoomOut className="h-3.5 w-3.5" />
              </Button>
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  setZoom(1)
                  setPan({ x: 0, y: 0 })
                }}
              >
                重置视角
              </Button>
            </div>
          </div>

          {nodes.length === 0 ? (
            <div className="flex h-[420px] flex-col items-center justify-center gap-3 rounded-xl border border-dashed border-[var(--border)] bg-[var(--bg)] text-center">
              <Sparkles className="h-7 w-7 text-[var(--muted)]" />
              <div className="text-sm text-[var(--muted)]">当前知识图谱暂无实体节点</div>
              <Button size="sm" variant="primary" onClick={() => setShowCreateNode(true)}>
                <Plus className="h-3.5 w-3.5" /> 新建第一个实体节点
              </Button>
            </div>
          ) : (
            <div
              className="relative h-[500px] overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg)] select-none"
              onMouseDown={(e) => {
                if ((e.target as HTMLElement).tagName.toLowerCase() === 'svg') {
                  setDragging({ sx: e.clientX, sy: e.clientY, ox: pan.x, oy: pan.y })
                }
              }}
              onMouseMove={(e) => {
                if (!dragging) return
                setPan({ x: dragging.ox + (e.clientX - dragging.sx), y: dragging.oy + (e.clientY - dragging.sy) })
              }}
              onMouseUp={() => setDragging(null)}
              onMouseLeave={() => setDragging(null)}
            >
              <svg
                viewBox={`0 0 ${CANVAS_W} ${CANVAS_H}`}
                className="h-full w-full cursor-grab active:cursor-grabbing"
              >
                <defs>
                  <marker
                    id="mem-arrow"
                    viewBox="0 0 10 10"
                    refX="20"
                    refY="5"
                    markerWidth="6"
                    markerHeight="6"
                    orient="auto-start-reverse"
                  >
                    <path d="M 0 1 L 10 5 L 0 9 z" fill="var(--muted)" opacity="0.65" />
                  </marker>
                </defs>
                <g transform={`translate(${pan.x}, ${pan.y}) scale(${zoom})`} style={{ transformOrigin: 'center' }}>
                  {/* Edges */}
                  {edges.map((edge, idx) => {
                    const p1 = positions.get(edge.source)
                    const p2 = positions.get(edge.target)
                    if (!p1 || !p2) return null
                    const active = selectedNodeId === edge.source || selectedNodeId === edge.target
                    const mx = (p1.x + p2.x) / 2
                    const my = (p1.y + p2.y) / 2
                    return (
                      <g
                        key={`${edge.source}-${edge.target}-${idx}`}
                        className="cursor-pointer"
                        onClick={() => setSelectedNodeId(edge.source)}
                      >
                        <line
                          x1={p1.x}
                          y1={p1.y}
                          x2={p2.x}
                          y2={p2.y}
                          stroke={active ? 'var(--accent)' : 'var(--border)'}
                          strokeWidth={active ? 2.2 : Math.max(1, Math.min(2.5, edge.relation_count * 0.8))}
                          strokeOpacity={selectedNodeId && !active ? 0.25 : 0.85}
                          markerEnd="url(#mem-arrow)"
                        />
                        {edge.label && (active || edges.length <= 36) && (
                          <text
                            x={mx}
                            y={my - 4}
                            textAnchor="middle"
                            fontSize={10}
                            fill={active ? 'var(--accent)' : 'var(--muted)'}
                          >
                            {edge.label.slice(0, 14)}
                          </text>
                        )}
                      </g>
                    )
                  })}

                  {/* Nodes */}
                  {nodes.map((node) => {
                    const pos = positions.get(node.id)
                    if (!pos) return null
                    const isSelected = selectedNodeId === node.id
                    const isHit = highlightedIds.has(node.id)
                    const radius = Math.min(22, 10 + Math.sqrt(pos.degree) * 3.2)
                    return (
                      <g
                        key={node.id}
                        transform={`translate(${pos.x}, ${pos.y})`}
                        className="cursor-pointer"
                        onClick={() => {
                          setSelectedNodeId(node.id)
                          setRenaming(false)
                        }}
                      >
                        <circle
                          r={radius + (isSelected ? 4 : 0)}
                          fill={isSelected ? 'var(--accent)' : isHit ? 'var(--ok)' : 'var(--surface)'}
                          stroke={isSelected ? 'var(--accent)' : isHit ? 'var(--ok)' : 'var(--accent)'}
                          strokeWidth={isSelected ? 3 : 1.6}
                          fillOpacity={isSelected ? 0.95 : isHit ? 0.25 : 0.95}
                        />
                        <text
                          y={radius + 14}
                          textAnchor="middle"
                          fontSize={11}
                          fontWeight={isSelected ? 600 : 400}
                          fill="var(--text)"
                        >
                          {node.name.length > 12 ? `${node.name.slice(0, 12)}…` : node.name}
                        </text>
                      </g>
                    )
                  })}
                </g>
              </svg>
            </div>
          )}
        </Card>

        {/* Right Inspector: Node Detail + Evidence View */}
        <Card className="flex flex-col gap-3 lg:col-span-4">
          {!selectedNodeId ? (
            <div className="flex h-full min-h-[260px] flex-col items-center justify-center gap-2 text-center text-xs text-[var(--muted)]">
              <GitBranch className="h-6 w-6 opacity-60" />
              <div>点击左侧任意实体节点，查看其关联三元组、证据段落与快捷编辑操作。</div>
            </div>
          ) : detailLoading ? (
            <div className="py-12 text-center text-xs text-[var(--muted)]">正在加载节点与证据视图...</div>
          ) : !nodeDetail?.success || !nodeDetail.node ? (
            <div className="py-8 text-center text-xs text-[var(--danger)]">
              {nodeDetail?.error || `未找到节点「${selectedNodeId}」详情`}
            </div>
          ) : (
            <>
              <div className="flex items-start justify-between gap-2 border-b border-[var(--border)] pb-2.5">
                <div className="min-w-0">
                  <div className="flex items-center gap-2">
                    <h3 className="m-0 truncate text-base font-semibold">{nodeDetail.node.content}</h3>
                    <Badge tone="accent">实体</Badge>
                  </div>
                  <div className="mt-1 text-[11px] text-[var(--muted)]">
                    提及 {nodeDetail.node.appearance_count} 次 · 活跃证据 {nodeDetail.node.active_evidence_count} 段
                  </div>
                </div>
                <div className="flex items-center gap-1">
                  {nodeDetail.node.hash && (
                    <Button
                      size="sm"
                      variant="ghost"
                      title="在右侧详情抽屉查看"
                      onClick={() => onSelectRecord({ recordType: 'entity', recordId: nodeDetail.node!.hash })}
                    >
                      <ExternalLink className="h-3.5 w-3.5" />
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="ghost"
                    title="重命名节点"
                    onClick={() => {
                      setRenameTarget(nodeDetail.node!.content)
                      setRenaming((v) => !v)
                    }}
                  >
                    <Edit3 className="h-3.5 w-3.5" />
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    title="删除节点"
                    disabled={busyAction}
                    onClick={() => handleDeleteNode(nodeDetail.node!.content)}
                  >
                    <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                  </Button>
                </div>
              </div>

              {renaming && (
                <div className="flex items-center gap-2 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2">
                  <Input
                    value={renameTarget}
                    onChange={(e) => setRenameTarget(e.target.value)}
                    placeholder="输入新实体名称"
                  />
                  <Button size="sm" variant="primary" disabled={busyAction} onClick={handleRenameNode}>
                    改名
                  </Button>
                </div>
              )}

              {/* Evidence summary */}
              {nodeDetail.evidence_graph && (
                <div className="flex flex-wrap items-center gap-2 rounded-xl bg-[var(--bg)] px-3 py-2 text-[11px] text-[var(--muted)]">
                  <span>证据子图：</span>
                  <Badge>{nodeDetail.evidence_graph.nodes.length} 节点</Badge>
                  <Badge>{nodeDetail.evidence_graph.edges.length} 证据链</Badge>
                  <Button
                    size="sm"
                    variant="ghost"
                    className="ml-auto h-6 px-2 text-[11px]"
                    onClick={() => {
                      setEdgeSubject(nodeDetail.node!.content)
                      setShowCreateEdge(true)
                    }}
                  >
                    + 从此节点建边
                  </Button>
                </div>
              )}

              {/* Relations */}
              <div className="flex flex-col gap-1.5">
                <div className="text-xs font-medium text-[var(--text-secondary)]">
                  关联关系 ({(nodeDetail.relations || []).length})
                </div>
                <div className="flex max-h-[200px] flex-col gap-1.5 overflow-y-auto pr-1">
                  {(nodeDetail.relations || []).length === 0 ? (
                    <div className="text-xs text-[var(--muted)]">暂无活跃关系</div>
                  ) : (
                    (nodeDetail.relations || []).map((rel) => (
                      <div
                        key={rel.hash}
                        className="flex flex-col gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2 text-xs"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="truncate font-medium">
                            {rel.subject} <span className="text-[var(--accent)]">[{rel.predicate}]</span> {rel.object}
                          </span>
                          <div className="flex shrink-0 items-center gap-1">
                            <button
                              type="button"
                              className="text-[var(--muted)] hover:text-[var(--accent)] cursor-pointer"
                              title="查看关系详情"
                              onClick={() => onSelectRecord({ recordType: 'relation', recordId: rel.hash })}
                            >
                              <ExternalLink className="h-3 w-3" />
                            </button>
                            <button
                              type="button"
                              className="text-[var(--muted)] hover:text-[var(--danger)] cursor-pointer"
                              title="删除此边"
                              onClick={() => handleDeleteEdge(rel.hash)}
                            >
                              <Trash2 className="h-3 w-3" />
                            </button>
                          </div>
                        </div>
                        <div className="flex items-center gap-2 text-[11px] text-[var(--muted)]">
                          <span>置信度 {rel.confidence.toFixed(2)}</span>
                          <input
                            type="range"
                            min={0.1}
                            max={1}
                            step={0.05}
                            defaultValue={rel.confidence}
                            onMouseUp={(e) => handleUpdateWeight(rel.hash, Number((e.target as HTMLInputElement).value))}
                            className="h-1 flex-1 accent-[var(--accent)]"
                          />
                          {rel.paragraph_count !== undefined && <span>证据 {rel.paragraph_count}</span>}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </div>

              {/* Supporting Paragraphs (Evidence View) */}
              <div className="flex flex-col gap-1.5">
                <div className="text-xs font-medium text-[var(--text-secondary)]">
                  证据段落 ({(nodeDetail.paragraphs || []).length})
                </div>
                <div className="flex max-h-[210px] flex-col gap-1.5 overflow-y-auto pr-1">
                  {(nodeDetail.paragraphs || []).length === 0 ? (
                    <div className="text-xs text-[var(--muted)]">暂无关联证据段落</div>
                  ) : (
                    (nodeDetail.paragraphs || []).map((para) => (
                      <button
                        key={para.hash}
                        type="button"
                        onClick={() => onSelectRecord({ recordType: 'paragraph', recordId: para.hash })}
                        className="flex flex-col gap-1 rounded-xl border border-[var(--border)] bg-[var(--bg)] p-2 text-left text-xs transition hover:border-[var(--accent)] cursor-pointer"
                      >
                        <div className="line-clamp-3 text-[var(--text)]">{para.preview || para.content}</div>
                        <div className="flex items-center justify-between text-[10px] text-[var(--muted)]">
                          <span className="truncate">{para.source || '未标注来源'}</span>
                          <span>{fmtTime(para.updated_at || para.created_at || 0)}</span>
                        </div>
                      </button>
                    ))
                  )}
                </div>
              </div>
            </>
          )}
        </Card>
      </div>
    </div>
  )
}
