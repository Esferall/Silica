import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Save, Store, Volume2 } from 'lucide-react'
import { useApp } from '@/context/AppContext'
import { apiRequest } from '@/lib/api'
import { Button, StickySaveBar } from '@/components/ui/Primitives'
import { DEFAULT_TTS, VoiceTtsPanel } from '@/components/bot-config/VoiceTtsPanel'
import type { SessionSummary, TtsConfig } from '@/types/api'

function normalizeTts(raw?: Partial<TtsConfig> | null): TtsConfig {
  return {
    ...DEFAULT_TTS,
    ...(raw || {}),
    allowed_chats: [...(raw?.allowed_chats || [])],
    blocked_chats: [...(raw?.blocked_chats || [])],
  }
}

export function VoiceTtsPage() {
  const { config, saveConfigPatch, toast } = useApp()
  const navigate = useNavigate()

  const [ttsDraft, setTtsDraft] = useState<TtsConfig | null>(null)
  const [baselineJson, setBaselineJson] = useState('')
  const [sessions, setSessions] = useState<SessionSummary[]>([])
  const [saving, setSaving] = useState(false)
  const skipNextHydrateRef = useRef(false)
  const isDirtyRef = useRef(false)

  const hydrateFromConfig = useCallback((raw?: Partial<TtsConfig> | null) => {
    const normalized = normalizeTts(raw)
    setTtsDraft(normalized)
    setBaselineJson(JSON.stringify(normalized))
  }, [])

  const isDirty = useMemo(() => {
    if (!ttsDraft || !baselineJson) return false
    return JSON.stringify(ttsDraft) !== baselineJson
  }, [ttsDraft, baselineJson])

  isDirtyRef.current = isDirty

  useEffect(() => {
    if (!config) return
    if (skipNextHydrateRef.current) {
      skipNextHydrateRef.current = false
      return
    }
    if (isDirtyRef.current) return
    hydrateFromConfig(config.voice?.tts)
  }, [config, hydrateFromConfig])

  useEffect(() => {
    apiRequest<{ sessions: SessionSummary[] }>('/api/sessions')
      .then((res) => setSessions(res.sessions || []))
      .catch(() => {})
  }, [])

  const patchTts = useCallback((patch: Partial<TtsConfig>) => {
    setTtsDraft((prev) => (prev ? { ...prev, ...patch } : prev))
  }, [])

  const handleSave = useCallback(async () => {
    if (!ttsDraft) return
    setSaving(true)
    try {
      const updated = await saveConfigPatch({ voice: { tts: ttsDraft } }, '语音合成设置已保存并热重载')
      hydrateFromConfig(updated.voice?.tts ?? ttsDraft)
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), 'error')
    } finally {
      setSaving(false)
    }
  }, [ttsDraft, saveConfigPatch, hydrateFromConfig, toast])

  const handleQuickSaveTts = useCallback(
    async (patch: Partial<TtsConfig>, successMsg: string) => {
      if (saving) return
      setSaving(true)
      skipNextHydrateRef.current = true
      try {
        const updated = await saveConfigPatch({ voice: { tts: patch } }, successMsg)
        const committed = normalizeTts(updated.voice?.tts)
        setTtsDraft((prev) => {
          if (!prev) return committed
          const next: TtsConfig = { ...prev }
          for (const key of Object.keys(patch) as Array<keyof TtsConfig>) {
            ;(next as unknown as Record<string, unknown>)[key] = committed[key]
          }
          return next
        })
        setBaselineJson((prevBase) => {
          if (!prevBase) return JSON.stringify(committed)
          try {
            const parsed = JSON.parse(prevBase) as Record<string, unknown>
            for (const key of Object.keys(patch) as Array<keyof TtsConfig>) {
              parsed[key] = committed[key]
            }
            return JSON.stringify(parsed)
          } catch {
            return prevBase
          }
        })
      } catch (err) {
        skipNextHydrateRef.current = false
        throw err
      } finally {
        setSaving(false)
      }
    },
    [saving, saveConfigPatch],
  )

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
        e.preventDefault()
        if (isDirty && !saving) void handleSave()
      }
    }
    const onBeforeUnload = (e: BeforeUnloadEvent) => {
      if (isDirty) {
        e.preventDefault()
        e.returnValue = ''
      }
    }
    window.addEventListener('keydown', onKeyDown)
    window.addEventListener('beforeunload', onBeforeUnload)
    return () => {
      window.removeEventListener('keydown', onKeyDown)
      window.removeEventListener('beforeunload', onBeforeUnload)
    }
  }, [isDirty, saving, handleSave])

  if (!ttsDraft) {
    return <div className="py-12 text-center text-sm text-[var(--muted)]">正在加载语音合成工作台...</div>
  }

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="m-0 flex items-center gap-2 text-xl font-semibold">
            <Volume2 className="h-5 w-5 text-[var(--accent)]" /> 语音合成 TTS
          </h2>
          <p className="mt-1 text-sm text-[var(--muted)]">
            管理本地 GPT-SoVITS 进程启停、角色音色与推理档位一键切换、浏览器试听及聊天发声权限。
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Button size="sm" variant="secondary" onClick={() => navigate('/plugin-market')}>
            <Store className="h-3.5 w-3.5" /> 插件管理
          </Button>
          <Button variant={isDirty ? 'primary' : 'secondary'} disabled={saving || !isDirty} onClick={() => void handleSave()}>
            <Save className="h-4 w-4" /> {saving ? '保存中...' : isDirty ? '保存设置' : '已保存'}
          </Button>
        </div>
      </div>

      <VoiceTtsPanel
        tts={ttsDraft}
        sessions={sessions}
        patchTts={patchTts}
        onQuickSaveTts={handleQuickSaveTts}
      />

      <StickySaveBar
        dirty={isDirty}
        saving={saving}
        onSave={() => void handleSave()}
        onReset={() => {
          if (config) {
            hydrateFromConfig(config.voice?.tts)
            toast('已放弃未保存的语音合成修改', 'info')
          }
        }}
        label="语音合成配置有未保存的修改"
        saveLabel="保存设置 (Ctrl+S)"
      />
    </div>
  )
}
