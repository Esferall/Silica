import React, { useEffect } from 'react'
import { RotateCcw, Save, Search, X } from 'lucide-react'
import type { ToastItem } from '@/context/AppContext'
import type { TriState } from '@/types/api'

export function Card({
  children,
  className = '',
}: {
  children: React.ReactNode
  className?: string
}) {
  return (
    <div
      className={`rounded-xl border border-[var(--border)] bg-[var(--surface)] p-4 shadow-xs ${className}`}
    >
      {children}
    </div>
  )
}

export function Button({
  children,
  variant = 'secondary',
  size = 'md',
  className = '',
  type = 'button',
  ...rest
}: React.ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'primary' | 'secondary' | 'danger' | 'ghost'
  size?: 'sm' | 'md'
}) {
  const base =
    'inline-flex items-center justify-center gap-1.5 rounded-lg font-medium transition cursor-pointer disabled:opacity-50 disabled:cursor-not-allowed'
  const sizes = size === 'sm' ? 'px-2.5 py-1.5 text-xs' : 'px-3.5 py-2 text-sm'
  const styles: Record<string, string> = {
    primary: 'bg-[var(--accent)] text-white hover:bg-[var(--accent-hover)] border border-transparent',
    secondary:
      'bg-[var(--surface-alt)] text-[var(--text)] border border-[var(--border)] hover:border-[var(--accent)]',
    danger:
      'bg-[var(--danger-soft)] text-[var(--danger)] border border-[var(--danger)]/35 hover:bg-[var(--danger)] hover:text-white',
    ghost: 'bg-transparent text-[var(--text-secondary)] hover:bg-[var(--surface-alt)] border border-transparent',
  }
  return (
    <button type={type} className={`${base} ${sizes} ${styles[variant]} ${className}`} {...rest}>
      {children}
    </button>
  )
}

export function Badge({
  children,
  tone = 'default',
  className = '',
}: {
  children: React.ReactNode
  tone?: 'default' | 'ok' | 'warn' | 'danger' | 'accent'
  className?: string
}) {
  const tones: Record<string, string> = {
    default: 'bg-[var(--surface-alt)] text-[var(--text-secondary)] border-[var(--border)]',
    ok: 'bg-[var(--ok-soft)] text-[var(--ok)] border-[var(--ok)]/30',
    warn: 'bg-[var(--warn-soft)] text-[var(--warn)] border-[var(--warn)]/30',
    danger: 'bg-[var(--danger-soft)] text-[var(--danger)] border-[var(--danger)]/30',
    accent: 'bg-[var(--accent-soft)] text-[var(--accent)] border-[var(--accent)]/35',
  }
  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium ${tones[tone]} ${className}`}
    >
      {children}
    </span>
  )
}

export function StatusLight({
  state,
  className = '',
}: {
  state: 'ok' | 'warn' | 'danger' | 'off' | 'pulse'
  className?: string
}) {
  const color =
    state === 'ok'
      ? 'bg-[var(--ok)]'
      : state === 'warn' || state === 'pulse'
        ? 'bg-[var(--warn)]'
        : state === 'danger'
          ? 'bg-[var(--danger)]'
          : 'bg-[var(--muted)]/50'
  return (
    <span
      className={`inline-block h-2 w-2 shrink-0 rounded-full ${color} ${state === 'pulse' ? 'animate-pulse' : ''} ${className}`}
    />
  )
}

export function Switch({
  checked,
  onChange,
  label,
  description,
  disabled = false,
}: {
  checked: boolean
  onChange: (next: boolean) => void
  label?: string
  description?: string
  disabled?: boolean
}) {
  return (
    <label className={`flex items-center justify-between gap-3 ${disabled ? 'opacity-50' : 'cursor-pointer'}`}>
      {(label || description) && (
        <div className="min-w-0">
          {label && <div className="text-sm font-medium text-[var(--text)]">{label}</div>}
          {description && <div className="text-xs text-[var(--muted)]">{description}</div>}
        </div>
      )}
      <button
        type="button"
        role="switch"
        aria-checked={checked}
        disabled={disabled}
        onClick={() => !disabled && onChange(!checked)}
        className={`relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition ${
          checked
            ? 'border-[var(--accent)] bg-[var(--accent)]'
            : 'border-[var(--border-strong)] bg-[var(--surface-alt)]'
        }`}
      >
        <span
          className={`inline-block h-3.5 w-3.5 rounded-full bg-white shadow transition-transform ${
            checked ? 'translate-x-4' : 'translate-x-0.5'
          }`}
        />
      </button>
    </label>
  )
}

export interface FolderTabItem<T extends string> {
  id: T
  label: string
  subtitle?: string
  badge?: string | number
}

export function FolderTabs<T extends string>({
  tabs,
  active,
  onChange,
  trailing,
}: {
  tabs: FolderTabItem<T>[]
  active: T
  onChange: (id: T) => void
  trailing?: React.ReactNode
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border)] pb-0">
      <div className="flex max-w-full items-end gap-1 overflow-x-auto whitespace-nowrap">
        {tabs.map((tab) => {
          const isActive = tab.id === active
          return (
            <button
              key={tab.id}
              type="button"
              onClick={() => onChange(tab.id)}
              className={`relative -mb-px flex items-center gap-2 rounded-t-lg border px-4 py-2 text-sm font-medium transition cursor-pointer ${
                isActive
                  ? 'border-[var(--border)] border-b-[var(--surface)] bg-[var(--surface)] text-[var(--text)]'
                  : 'border-transparent bg-transparent text-[var(--muted)] hover:text-[var(--text)] hover:bg-[var(--surface-alt)]/60'
              }`}
            >
              <span>{tab.label}</span>
              {tab.subtitle && <span className="hidden text-xs text-[var(--muted)] sm:inline">{tab.subtitle}</span>}
              {tab.badge !== undefined && (
                <span className="rounded-full bg-[var(--surface-alt)] px-1.5 py-0.5 text-[11px] text-[var(--text-secondary)]">
                  {tab.badge}
                </span>
              )}
            </button>
          )
        })}
      </div>
      {trailing && <div className="pb-1.5">{trailing}</div>}
    </div>
  )
}

export function Input({
  className = '',
  ...props
}: React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      className={`w-full rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm text-[var(--text)] placeholder:text-[var(--muted)] focus:border-[var(--accent)] focus:outline-none disabled:opacity-60 ${className}`}
      {...props}
    />
  )
}

export function Select({
  className = '',
  ...props
}: React.SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <select
      className={`w-full rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm text-[var(--text)] focus:border-[var(--accent)] focus:outline-none disabled:opacity-60 ${className}`}
      {...props}
    />
  )
}

export function Textarea({
  className = '',
  ...props
}: React.TextareaHTMLAttributes<HTMLTextAreaElement>) {
  return (
    <textarea
      className={`w-full rounded-lg border border-[var(--border)] bg-[var(--bg)] px-3 py-2 text-sm text-[var(--text)] placeholder:text-[var(--muted)] focus:border-[var(--accent)] focus:outline-none ${className}`}
      {...props}
    />
  )
}

export function Field({
  label,
  hint,
  children,
}: {
  label: string
  hint?: string
  children: React.ReactNode
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-xs font-medium text-[var(--text-secondary)]">{label}</span>
        {hint && <span className="text-[11px] text-[var(--muted)]">{hint}</span>}
      </div>
      {children}
    </div>
  )
}

export function Modal({
  open,
  onClose,
  title,
  subtitle,
  children,
  footer,
  maxWidth = 'max-w-xl',
}: {
  open: boolean
  onClose: () => void
  title: string
  subtitle?: string
  children: React.ReactNode
  footer?: React.ReactNode
  maxWidth?: string
}) {
  useEffect(() => {
    if (!open) return
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null
  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/55 p-4 backdrop-blur-[1px]"
      onMouseDown={(ev) => {
        if (ev.target === ev.currentTarget) onClose()
      }}
    >
      <div
        className={`flex max-h-[88vh] w-full flex-col overflow-hidden rounded-2xl border border-[var(--border)] bg-[var(--surface)] shadow-2xl ${maxWidth}`}
      >
        <div className="flex items-start justify-between gap-4 border-b border-[var(--border)] px-5 py-4">
          <div className="min-w-0">
            <h3 className="m-0 text-base font-semibold text-[var(--text)]">{title}</h3>
            {subtitle && <p className="mt-0.5 text-xs text-[var(--muted)]">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-[var(--muted)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)] cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-5 py-4">{children}</div>
        {footer && (
          <div className="flex items-center justify-end gap-2 border-t border-[var(--border)] bg-[var(--surface-alt)]/50 px-5 py-3">
            {footer}
          </div>
        )}
      </div>
    </div>
  )
}

export function Drawer({
  open,
  onClose,
  title,
  subtitle,
  children,
  footer,
  widthClass = 'w-full max-w-md',
}: {
  open: boolean
  onClose: () => void
  title: string
  subtitle?: string
  children: React.ReactNode
  footer?: React.ReactNode
  widthClass?: string
}) {
  useEffect(() => {
    if (!open) return
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  if (!open) return null
  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/40"
      onMouseDown={(ev) => {
        if (ev.target === ev.currentTarget) onClose()
      }}
    >
      <div
        className={`flex h-full flex-col border-l border-[var(--border)] bg-[var(--surface)] shadow-2xl ${widthClass}`}
      >
        <div className="flex items-start justify-between gap-3 border-b border-[var(--border)] px-5 py-4">
          <div className="min-w-0">
            <h3 className="m-0 truncate text-base font-semibold text-[var(--text)]">{title}</h3>
            {subtitle && <p className="mt-0.5 truncate text-xs text-[var(--muted)]">{subtitle}</p>}
          </div>
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg p-1 text-[var(--muted)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)] cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>
        <div className="flex-1 overflow-y-auto px-5 py-4">{children}</div>
        {footer && (
          <div className="flex items-center justify-end gap-2 border-t border-[var(--border)] bg-[var(--surface-alt)]/50 px-5 py-3">
            {footer}
          </div>
        )}
      </div>
    </div>
  )
}

export function TriStateControl({
  value,
  onChange,
  labels = { inherit: '跟随全局', on: '开启', off: '关闭' },
}: {
  value: TriState
  onChange: (next: TriState) => void
  labels?: { inherit: string; on: string; off: string }
}) {
  const opts: TriState[] = ['inherit', 'on', 'off']
  return (
    <div className="inline-flex rounded-lg border border-[var(--border)] bg-[var(--bg)] p-0.5">
      {opts.map((opt) => {
        const active = value === opt
        return (
          <button
            key={opt}
            type="button"
            onClick={() => onChange(opt)}
            className={`rounded-md px-2.5 py-1 text-xs font-medium transition cursor-pointer ${
              active
                ? opt === 'on'
                  ? 'bg-[var(--ok-soft)] text-[var(--ok)]'
                  : opt === 'off'
                    ? 'bg-[var(--danger-soft)] text-[var(--danger)]'
                    : 'bg-[var(--surface-alt)] text-[var(--text)]'
                : 'text-[var(--muted)] hover:text-[var(--text)]'
            }`}
          >
            {labels[opt]}
          </button>
        )
      })}
    </div>
  )
}

export function SearchInput({
  value,
  onChange,
  placeholder = '搜索...',
  className = '',
  inputClassName = '',
}: {
  value: string
  onChange: (next: string) => void
  placeholder?: string
  className?: string
  inputClassName?: string
}) {
  return (
    <div className={`relative ${className}`}>
      <Search className="pointer-events-none absolute top-1/2 left-2.5 h-3.5 w-3.5 -translate-y-1/2 text-[var(--muted)]" />
      <input
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className={`w-full rounded-lg border border-[var(--border)] bg-[var(--bg)] py-1.5 pr-7 pl-8 text-xs text-[var(--text)] placeholder:text-[var(--muted)] focus:border-[var(--accent)] focus:outline-none ${inputClassName}`}
      />
      {value && (
        <button
          type="button"
          title="清空搜索"
          onClick={() => onChange('')}
          className="absolute top-1/2 right-1.5 -translate-y-1/2 rounded p-0.5 text-[var(--muted)] hover:bg-[var(--surface-alt)] hover:text-[var(--text)] cursor-pointer"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      )}
    </div>
  )
}

export function StickySaveBar({
  dirty,
  saving = false,
  onSave,
  onReset,
  label = '存在未保存的配置修改',
  saveLabel = '保存设置 (Ctrl+S)',
}: {
  dirty: boolean
  saving?: boolean
  onSave: () => void
  onReset?: () => void
  label?: string
  saveLabel?: string
}) {
  if (!dirty) return null
  return (
    <div className="sticky bottom-4 z-40 mt-2 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--accent)]/50 bg-[var(--surface)]/95 px-4 py-2.5 shadow-lg backdrop-blur">
      <div className="flex items-center gap-2 text-xs font-medium text-[var(--text)]">
        <StatusLight state="pulse" />
        <span>{label}</span>
      </div>
      <div className="flex items-center gap-2">
        {onReset && (
          <Button size="sm" variant="secondary" disabled={saving} onClick={onReset}>
            <RotateCcw className="h-3.5 w-3.5" /> 放弃更改
          </Button>
        )}
        <Button size="sm" variant="primary" disabled={saving} onClick={onSave}>
          <Save className="h-3.5 w-3.5" /> {saving ? '保存中...' : saveLabel}
        </Button>
      </div>
    </div>
  )
}

export function ToastContainer({
  toasts,
  onDismiss,
}: {
  toasts: ToastItem[]
  onDismiss: (id: number) => void
}) {
  if (!toasts.length) return null
  return (
    <div className="fixed top-4 right-4 z-[60] flex max-w-sm flex-col gap-2">
      {toasts.map((t) => {
        const border =
          t.kind === 'error'
            ? 'border-[var(--danger)]'
            : t.kind === 'ok'
              ? 'border-[var(--ok)]'
              : 'border-[var(--accent)]'
        return (
          <div
            key={t.id}
            onClick={() => onDismiss(t.id)}
            className={`cursor-pointer rounded-xl border ${border} bg-[var(--surface)] px-4 py-2.5 text-sm text-[var(--text)] shadow-lg`}
          >
            {t.message}
          </div>
        )
      })}
    </div>
  )
}
