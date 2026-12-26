import { useEffect, useRef, useState } from 'react'
import { Download, Info, X } from 'lucide-react'
import { apiRequest } from '@/lib/api'

type BuildInfo = { version: string; source_available: boolean }

function useBuildInfo() {
  const [info, setInfo] = useState<BuildInfo | null>(null)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    apiRequest<BuildInfo>('/api/about', { signal: controller.signal })
      .then(data => {
        if (controller.signal.aborted) return
        setInfo(data)
        setFailed(false)
      })
      .catch(() => {
        if (controller.signal.aborted) return
        setInfo(null)
        setFailed(true)
      })
    return () => controller.abort()
  }, [attempt])
  return { info, failed, refresh: () => setAttempt(n => n + 1) }
}

export function AboutSilica({ login = false }: { login?: boolean }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [opened, setOpened] = useState(false)
  const { info, failed, refresh } = useBuildInfo()
  const link = 'text-[var(--accent)] hover:underline underline-offset-2'
  const inlineDownload = info?.source_available && (
    <a href="/source" className={'shrink-0 hover:underline ' + (login ? link : 'hidden sm:inline')}>
      {login ? '下载 Silica 源码' : '下载源码'}
    </a>
  )
  return (
    <>
      <div className="flex shrink-0 items-center justify-center gap-3 text-xs text-[var(--muted)]">
        {inlineDownload}
        <button type="button" aria-label="关于 Silica" title="关于 Silica" onClick={() => {
          setOpened(true)
          refresh()
          dialog.current?.showModal()
        }} className="flex cursor-pointer items-center gap-1 rounded-md px-1 py-1.5 hover:text-[var(--accent)]">
          <Info size={16} />
          <span className={login ? '' : 'hidden lg:inline'}>关于 Silica</span>
        </button>
      </div>
      <dialog ref={dialog} onClose={() => setOpened(false)} aria-labelledby="silica-about-title"
        className="m-auto max-h-[85dvh] w-[min(30rem,92vw)] overflow-y-auto rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-0 text-[var(--text)] shadow-xl backdrop:bg-black/40">
        <div className="flex items-center gap-3 border-b border-[var(--border)] px-5 py-4">
          <div className="grid size-10 shrink-0 place-items-center rounded-xl bg-[var(--accent)] text-xl font-semibold text-white">S</div>
          <div className="min-w-0 flex-1">
            <h2 id="silica-about-title" className="m-0 text-base font-semibold">关于 Silica</h2>
            <div className="text-xs text-[var(--muted)]">{info ? 'v' + info.version : 'QQ · MCP'}</div>
          </div>
          <button type="button" aria-label="关闭关于页面" onClick={() => dialog.current?.close()}
            className="cursor-pointer rounded-lg p-2 text-[var(--muted)] hover:bg-[var(--surface-alt)]"><X size={17} /></button>
        </div>
        <div className="space-y-4 p-5 text-sm leading-relaxed text-[var(--text-secondary)]">
          <p>Silica 移植了 <a className={link} href="https://github.com/Mai-with-u/MaiBot" target="_blank" rel="noreferrer">MaiBot</a> 的聊天、记忆和学习功能。我们把这些能力做成 MCP 工具，让 Antigravity 或 Codex 负责前台对话。</p>
          <p>感谢 MaiBot 团队、<a className={link} href="https://github.com/A-Dawn/A_memorix" target="_blank" rel="noreferrer">A_Memorix</a> 作者及插件贡献者。Silica 由独立贡献者维护。</p>
          <section className="space-y-2">
            <h3 className="font-semibold text-[var(--text)]">许可与署名</h3>
            <p>Silica 自有代码采用 <a className={link} href="https://opensource.org/license/gpl-3-0" target="_blank" rel="noreferrer">GPLv3</a>。内嵌记忆库等组件按 <a className={link} href="https://opensource.org/license/agpl-3-0" target="_blank" rel="noreferrer">AGPLv3</a> 提供。其他组件保留各自许可。本软件不附带担保。</p>
            <p className="text-xs">详见源码中的 LICENSE、LICENSES 目录和 THIRD_PARTY_NOTICES.md。</p>
          </section>
          <section className="space-y-2 rounded-xl bg-[var(--surface-alt)] p-4">
            <h3 className="font-semibold text-[var(--text)]">本版本源码</h3>
            {failed ? <p>暂时无法读取版本信息。<button type="button" className={link} onClick={refresh}>重试</button></p>
              : !info ? <p>正在检查源码包…</p>
              : info.source_available ? opened && <a href="/source" className={'inline-flex items-center gap-1.5 ' + link}>
                <Download size={15} />下载 Silica {info.version} 源码包
              </a> : <>
                <p>尚未生成源码包。使用源码安装时，在项目根目录运行以下命令。</p>
                <code className="block select-all break-all rounded-md bg-[var(--surface)] p-2 text-xs">.\.venv\Scripts\python.exe scripts/build_release.py --source-only</code>
                <button type="button" onClick={refresh} className={'cursor-pointer ' + link}>重新检查源码包</button>
              </>}
          </section>
        </div>
      </dialog>
    </>
  )
}
