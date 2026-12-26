/// <reference types="vite/client" />
import type { ComponentType, MutableRefObject } from 'react'
import type { LucideIcon } from 'lucide-react'
import type { InstalledPluginItem, SessionSummary } from '@/types/api'

export interface PanelProps {
  plugin: InstalledPluginItem
  sessions: SessionSummary[]
  onRefresh: () => Promise<void>
  beforeClose: MutableRefObject<(() => boolean) | null>
}

export interface Workspace {
  buttonLabel: string
  icon: LucideIcon
  defaultDrawerTab: 'policy' | 'config'
  settingsLabel?: string
  Panel?: ComponentType<PanelProps>
  page?: { label: string; path: string; Component: ComponentType }
}

const modules = import.meta.glob<{ default: Workspace }>('./*/index.tsx', { eager: true })
export const registry = new Map(Object.entries(modules).map(([path, mod]) => [path.split('/')[1], mod.default]))
export const pages = Array.from(registry, ([key, workspace]) => ({ key, ...workspace }))
  .flatMap(({ key, icon, page }) => page ? [{ ...page, icon, key }] : [])
