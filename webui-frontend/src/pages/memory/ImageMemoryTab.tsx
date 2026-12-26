import { useCallback, useEffect, useState } from 'react'
import { Check, Image as ImageIcon, RefreshCw, Search, Trash2, Unlink } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest, fmtTime } from '@/lib/api'
import { Button, Card, Field, Select, Textarea } from '@/components/ui/Primitives'
import type { ImageMemoryAsset, ImageMemoryDetail, MemoryRecordType } from './types'

export function ImageMemoryTab({
  refreshKey,
  onSelectRecord,
}: {
  refreshKey: number
  onSelectRecord: (target: { recordType: MemoryRecordType; recordId: string }) => void
}) {
  const { toast } = useApp()
  const [enabled, setEnabled] = useState(true)
  const [chatStats, setChatStats] = useState<Array<{ chat_id: string; chat_name: string; count?: number; asset_count?: number }>>([])
  const [selectedChat, setSelectedChat] = useState('')
  const [assets, setAssets] = useState<ImageMemoryAsset[]>([])
  const [loading, setLoading] = useState(false)
  const [selectedAssetId, setSelectedAssetId] = useState('')
  const [detail, setDetail] = useState<ImageMemoryDetail | null>(null)
  const [loadingDetail, setLoadingDetail] = useState(false)

  // Inline observation edit & similar search
  const [captionText, setCaptionText] = useState('')
  const [targetOccId, setTargetOccId] = useState('')
  const [savingCaption, setSavingCaption] = useState(false)
  const [similarHits, setSimilarHits] = useState<Array<Record<string, unknown>>>([])
  const [searchingSimilar, setSearchingSimilar] = useState(false)
  const [jobBusy, setJobBusy] = useState(false)

  const loadList = useCallback(async () => {
    setLoading(true)
    try {
      const [chatsRes, listRes] = await Promise.all([
        apiRequest<{ success: boolean; items: Array<{ chat_id: string; chat_name: string; count?: number; asset_count?: number }> }>(
          '/api/memory/images/chats'
        ),
        apiRequest<{ success: boolean; enabled?: boolean; status?: string; items?: ImageMemoryAsset[] }>(
          `/api/memory/images?chat_id=${encodeURIComponent(selectedChat)}&limit=60`
        ),
      ])
      setChatStats(chatsRes.items || [])
      const isDisabled = listRes.enabled === false || listRes.status === 'disabled'
      setEnabled(!isDisabled)
      setAssets(listRes.items || [])
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoading(false)
    }
  }, [selectedChat, toast])

  useEffect(() => {
    loadList()
  }, [loadList, refreshKey])

  const openAsset = async (assetId: string) => {
    setSelectedAssetId(assetId)
    setSimilarHits([])
    setLoadingDetail(true)
    try {
      const res = await apiRequest<ImageMemoryDetail>(`/api/memory/images/${encodeURIComponent(assetId)}`)
      setDetail(res)
      const firstOcc = res.occurrences?.[0]?.occurrence_id || ''
      setTargetOccId(firstOcc)
      const latestObs = res.observations?.[0]?.text || ''
      setCaptionText(latestObs)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setLoadingDetail(false)
    }
  }

  const handleSaveObservation = async () => {
    if (!targetOccId || !captionText.trim()) return toast('请填写图片描述', 'error')
    setSavingCaption(true)
    try {
      await apiRequest('/api/memory/images/observations', {
        method: 'POST',
        body: JSON.stringify({
          occurrence_id: targetOccId,
          text: captionText.trim(),
          confirm_status: 'confirmed',
        }),
      })
      toast('图片记忆描述已保存并确认', 'ok')
      if (selectedAssetId) await openAsset(selectedAssetId)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSavingCaption(false)
    }
  }

  const handleSearchSimilar = async () => {
    if (!selectedAssetId) return
    setSearchingSimilar(true)
    try {
      const res = await apiRequest<{ hits?: Array<Record<string, unknown>>; items?: Array<Record<string, unknown>> }>(
        `/api/memory/images/${encodeURIComponent(selectedAssetId)}/search`,
        {
          method: 'POST',
          body: JSON.stringify({ candidate_limit: 8 }),
        }
      )
      const list = res.hits || res.items || []
      setSimilarHits(list)
      toast(`相似图检索完成：命中 ${list.length} 张`, 'info')
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSearchingSimilar(false)
    }
  }

  const handleDeleteOccurrence = async (occId: string) => {
    if (!window.confirm('确认删除这条图片出现记录？')) return
    try {
      await apiRequest(`/api/memory/images/occurrences/${encodeURIComponent(occId)}`, { method: 'DELETE' })
      toast('已删除图片出现记录', 'ok')
      setSelectedAssetId('')
      setDetail(null)
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const handleUnlink = async (linkId: string) => {
    try {
      await apiRequest(`/api/memory/images/links/${encodeURIComponent(linkId)}`, { method: 'DELETE' })
      toast('已解除关联记忆', 'ok')
      if (selectedAssetId) await openAsset(selectedAssetId)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    }
  }

  const handleImageJobs = async (endpoint: string, label: string) => {
    setJobBusy(true)
    try {
      await apiRequest(endpoint, { method: 'POST' })
      toast(label, 'ok')
      await loadList()
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setJobBusy(false)
    }
  }

  if (!enabled) {
    return (
      <Card className="flex flex-col items-center gap-2 py-12 text-center text-xs text-[var(--muted)]">
        <ImageIcon className="h-8 w-8 opacity-40" />
        <div className="text-sm font-semibold text-[var(--text)]">图片记忆当前未就绪</div>
        <div>请在「模型管理 → 分工」配置图片向量 API（`image_embedding`），并在「Bot 设置 → 记忆」开启图片记忆。</div>
      </Card>
    )
  }

  return (
    <div className="flex flex-col gap-4">
      <Card className="flex flex-wrap items-center justify-between gap-3 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <Select
            className="w-56 text-xs"
            value={selectedChat}
            onChange={(e) => setSelectedChat(e.target.value)}
          >
            <option value="">全部聊天图片（{assets.length}）</option>
            {chatStats.map((c) => (
              <option key={c.chat_id} value={c.chat_id}>
                {c.chat_name} ({c.asset_count ?? c.count ?? 0})
              </option>
            ))}
          </Select>
          <Button size="sm" variant="secondary" disabled={loading} onClick={loadList}>
            <RefreshCw className={`h-3.5 w-3.5 ${loading ? 'animate-spin' : ''}`} /> 刷新相册
          </Button>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant="secondary"
            disabled={jobBusy}
            onClick={() => handleImageJobs('/api/memory/images/reindex', '已触发一轮图片向量建索引')}
          >
            处理图记队列
          </Button>
          <Button
            size="sm"
            variant="secondary"
            disabled={jobBusy}
            onClick={() => handleImageJobs('/api/memory/images/retry-jobs', '已重试失败的图片向量任务')}
          >
            重试失败任务
          </Button>
        </div>
      </Card>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1fr_400px]">
        {/* Thumbnail Grid */}
        <Card className="flex flex-col gap-3">
          {assets.length === 0 ? (
            <div className="py-16 text-center text-xs text-[var(--muted)]">
              {loading ? '正在加载图片记忆...' : '暂无已入库的图片记忆；收到 QQ 图片后会自动进入图片向量库'}
            </div>
          ) : (
            <div className="grid grid-cols-2 gap-3 sm:grid-cols-3 md:grid-cols-4">
              {assets.map((asset) => {
                const active = asset.asset_id === selectedAssetId
                return (
                  <button
                    key={asset.asset_id}
                    type="button"
                    onClick={() => openAsset(asset.asset_id)}
                    className={`group flex flex-col overflow-hidden rounded-xl border text-left transition cursor-pointer ${
                      active
                        ? 'border-[var(--accent)] ring-2 ring-[var(--accent)]/30'
                        : 'border-[var(--border)] hover:border-[var(--accent)]'
                    }`}
                  >
                    <div className="aspect-square w-full overflow-hidden bg-[var(--bg)]">
                      <img
                        src={`/api/memory/images/${encodeURIComponent(asset.asset_id)}/content`}
                        alt={asset.latest_description || asset.asset_id}
                        loading="lazy"
                        className="h-full w-full object-cover transition group-hover:scale-105"
                      />
                    </div>
                    <div className="flex flex-col gap-0.5 bg-[var(--surface)] p-2">
                      <div className="truncate text-[11px] font-medium text-[var(--text)]">
                        {asset.latest_description || '待补充描述'}
                      </div>
                      <div className="flex items-center justify-between text-[10px] text-[var(--muted)]">
                        <span className="truncate">{asset.chat_name || `${asset.width}×${asset.height}`}</span>
                        <span>{Math.max(1, Math.round(asset.byte_size / 1024))} KB</span>
                      </div>
                    </div>
                  </button>
                )
              })}
            </div>
          )}
        </Card>

        {/* Right Detail Panel */}
        <Card className="flex flex-col gap-3.5">
          {!selectedAssetId ? (
            <div className="flex flex-1 flex-col items-center justify-center gap-2 py-16 text-xs text-[var(--muted)]">
              <ImageIcon className="h-8 w-8 opacity-40" />
              <span>点击左侧任意图片查看描述、出现记录与相似图检索</span>
            </div>
          ) : loadingDetail ? (
            <div className="py-12 text-center text-xs text-[var(--muted)]">正在加载图片详情...</div>
          ) : (
            detail && (
              <>
                <div className="overflow-hidden rounded-xl border border-[var(--border)] bg-[var(--bg)]">
                  <img
                    src={`/api/memory/images/${encodeURIComponent(detail.asset.asset_id)}/content`}
                    alt="preview"
                    className="max-h-60 w-full object-contain"
                  />
                </div>
                <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-[var(--muted)]">
                  <span>
                    {detail.asset.width}×{detail.asset.height} · {detail.asset.mime_type} ·{' '}
                    {Math.round(detail.asset.byte_size / 1024)} KB
                  </span>
                  <Button size="sm" variant="secondary" disabled={searchingSimilar} onClick={handleSearchSimilar}>
                    <Search className="h-3.5 w-3.5" /> {searchingSimilar ? '检索中...' : '搜相似图'}
                  </Button>
                </div>

                {/* Inline caption editor */}
                {detail.occurrences.length > 0 && (
                  <div className="flex flex-col gap-2 border-t border-[var(--border)] pt-3">
                    <Field label="编辑并确认图片描述">
                      <Textarea
                        rows={3}
                        value={captionText}
                        onChange={(e) => setCaptionText(e.target.value)}
                        placeholder="输入客观简洁的中文画面描述..."
                      />
                    </Field>
                    <div className="flex items-center justify-between gap-2">
                      {detail.occurrences.length > 1 ? (
                        <Select
                          className="flex-1 text-xs"
                          value={targetOccId}
                          onChange={(e) => setTargetOccId(e.target.value)}
                        >
                          {detail.occurrences.map((o) => (
                            <option key={o.occurrence_id} value={o.occurrence_id}>
                              {o.chat_name || o.chat_id} · {fmtTime(o.occurred_at)}
                            </option>
                          ))}
                        </Select>
                      ) : (
                        <span className="text-[11px] text-[var(--muted)]">
                          来源：{detail.occurrences[0].chat_name || detail.occurrences[0].chat_id}
                        </span>
                      )}
                      <Button size="sm" variant="primary" disabled={savingCaption} onClick={handleSaveObservation}>
                        <Check className="h-3.5 w-3.5" /> {savingCaption ? '保存中...' : '确认描述'}
                      </Button>
                    </div>
                  </div>
                )}

                {/* Similar images results */}
                {similarHits.length > 0 && (
                  <div className="flex flex-col gap-2 border-t border-[var(--border)] pt-3">
                    <div className="text-xs font-semibold">相似图片命中（{similarHits.length}）</div>
                    <div className="grid grid-cols-3 gap-2">
                      {similarHits.map((hit, idx) => {
                        const aid = String(hit.asset_id || '')
                        const score = Number(hit.score ?? hit.similarity ?? 0)
                        return (
                          <button
                            key={`${aid}-${idx}`}
                            type="button"
                            onClick={() => aid && openAsset(aid)}
                            className="flex flex-col overflow-hidden rounded-lg border border-[var(--border)] bg-[var(--bg)] text-left cursor-pointer hover:border-[var(--accent)]"
                          >
                            {aid && (
                              <img
                                src={`/api/memory/images/${encodeURIComponent(aid)}/content`}
                                alt="similar"
                                className="aspect-square w-full object-cover"
                              />
                            )}
                            <div className="px-1.5 py-1 text-center font-mono text-[10px]">
                              {(score * 100).toFixed(1)}%
                            </div>
                          </button>
                        )
                      })}
                    </div>
                  </div>
                )}

                {/* Linked memories */}
                {detail.links.length > 0 && (
                  <div className="flex flex-col gap-1.5 border-t border-[var(--border)] pt-3">
                    <div className="text-xs font-semibold">关联文本记忆（{detail.links.length}）</div>
                    {detail.links.map((lk) => (
                      <div
                        key={lk.link_id}
                        className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2.5 py-1.5 text-xs"
                      >
                        <button
                          type="button"
                          onClick={() => {
                            if (lk.target_type === 'paragraph' || lk.target_type === 'episode') {
                              onSelectRecord({ recordType: lk.target_type, recordId: lk.target_id })
                            }
                          }}
                          className="truncate text-left hover:text-[var(--accent)] cursor-pointer"
                        >
                          {String(lk.memory?.content || lk.memory?.summary || lk.target_id)}
                        </button>
                        <Button size="sm" variant="ghost" onClick={() => handleUnlink(lk.link_id)}>
                          <Unlink className="h-3.5 w-3.5 text-[var(--muted)]" />
                        </Button>
                      </div>
                    ))}
                  </div>
                )}

                {/* Occurrences list */}
                <div className="flex flex-col gap-1.5 border-t border-[var(--border)] pt-3">
                  <div className="text-xs font-semibold">出现记录（{detail.occurrences.length}）</div>
                  {detail.occurrences.map((occ) => (
                    <div
                      key={occ.occurrence_id}
                      className="flex items-center justify-between gap-2 rounded-lg border border-[var(--border)] bg-[var(--bg)] px-2.5 py-1.5 text-xs"
                    >
                      <div className="min-w-0">
                        <div className="truncate font-medium">{occ.chat_name || occ.chat_id || '未知会话'}</div>
                        <div className="text-[10px] text-[var(--muted)]">{fmtTime(occ.occurred_at)}</div>
                      </div>
                      <Button size="sm" variant="ghost" onClick={() => handleDeleteOccurrence(occ.occurrence_id)}>
                        <Trash2 className="h-3.5 w-3.5 text-[var(--danger)]" />
                      </Button>
                    </div>
                  ))}
                </div>
              </>
            )
          )}
        </Card>
      </div>
    </div>
  )
}
