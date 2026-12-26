export type MemoryRecordType = 'paragraph' | 'entity' | 'relation' | 'episode' | 'fact'

export interface MemoryRecordItem {
  record_type: MemoryRecordType
  record_id: string
  title: string
  summary: string
  content: string
  source: string
  chat_id: string
  chat_name: string
  knowledge_type: string
  created_at: number
  updated_at: number
  is_deleted: boolean
  metadata?: Record<string, unknown>
  extra?: Record<string, unknown>
}

export interface MemoryRecordDetailResponse {
  ok: boolean
  record: MemoryRecordItem
  related: {
    paragraphs: Array<{
      record_type: 'paragraph'
      record_id: string
      content: string
      source: string
      knowledge_type: string
      created_at: number
      is_deleted: boolean
    }>
    entities: Array<{
      record_type: 'entity'
      record_id: string
      name: string
      appearance_count: number
    }>
    relations: Array<{
      record_type: 'relation'
      record_id: string
      subject: string
      predicate: string
      object: string
      confidence: number
      is_inactive: boolean
    }>
  }
}

export interface MemoryProfileItem {
  person_id: string
  person_name: string
  nickname: string
  cardname: string
  summary: string
  updated_at: number
  has_manual_override: boolean
  profile_source: string
}

export interface MemoryFactClaim {
  claim_id: string
  scope_type: string
  scope_id: string
  fact_key: string
  value_text: string
  polarity: string
  cardinality: string
  stability: string
  profile_section: string
  authority: string
  status: string
  confidence: number
  created_at: number
  updated_at: number
}

export interface ImageMemoryAsset {
  asset_id: string
  content_hash: string
  mime_type: string
  byte_size: number
  width: number
  height: number
  status: string
  created_at: number
  updated_at: number
  chat_id?: string
  chat_name?: string
  occurrence_count?: number
  latest_description?: string
}

export interface ImageMemoryDetail {
  success: boolean
  asset: ImageMemoryAsset
  occurrences: Array<{
    occurrence_id: string
    asset_id: string
    chat_id: string
    chat_name?: string
    message_id: string
    occurred_at: number
    external_ref: string
    status: string
  }>
  observations: Array<{
    observation_id: string
    occurrence_id: string
    text: string
    source_kind: string
    confirm_status: string
    created_at: number
  }>
  links: Array<{
    link_id: string
    occurrence_id: string
    target_type: string
    target_id: string
    link_kind: string
    memory?: Record<string, unknown>
  }>
}

export interface TimelineEventItem {
  event_id: string
  event_type: 'paragraph' | 'episode' | 'fact' | 'profile' | 'delete'
  record_type: MemoryRecordType | ''
  record_id: string
  subtype: string
  title: string
  summary: string
  chat_id: string
  chat_name: string
  source: string
  timestamp: number
}

export interface DeletePreviewResponse {
  success: boolean
  error?: string
  mode?: string
  counts?: {
    relations?: number
    paragraphs?: number
    entities?: number
    sources?: number
  }
  sources?: string[]
  items?: Array<{
    item_type?: string
    item_hash?: string
    title?: string
    preview?: string
  }>
  item_count?: number
}

export interface DeleteOperationItem {
  operation_id: string
  mode: string
  reason: string
  requested_by: string
  status: string
  created_at: number
  restored_at?: number | null
  summary?: Record<string, unknown>
}

export interface DeletePrefill {
  mode: 'paragraph' | 'relation' | 'entity' | 'source'
  value: string
  label?: string
}

export const RECORD_TYPE_META: Record<
  MemoryRecordType,
  { label: string; tone: 'accent' | 'ok' | 'warn' | 'danger' | 'default' }
> = {
  paragraph: { label: '段落', tone: 'accent' },
  entity: { label: '实体', tone: 'default' },
  relation: { label: '关系', tone: 'ok' },
  episode: { label: '情景', tone: 'warn' },
  fact: { label: '事实', tone: 'accent' },
}

const INTERNAL_FACT_KEY_PREFIXES = ['statement:']

export function readableFactKey(factKey?: string | null): string {
  const token = (factKey || '').trim()
  if (!token) return ''
  const lower = token.toLowerCase()
  if (INTERNAL_FACT_KEY_PREFIXES.some((prefix) => lower.startsWith(prefix))) {
    return ''
  }
  return token
}

export function cleanFactTitle(title?: string | null, fallbackText?: string | null): string {
  const raw = (title || '').trim()
  if (!raw) return (fallbackText || '').trim()
  if (!/statement:/i.test(raw)) return raw
  // Handle "[scope:id] statement:..." or "statement:... (scope_id)"
  const stripped = raw.replace(/\bstatement:\S+/gi, '').replace(/\s{2,}/g, ' ').trim()
  if (!stripped || /^\[\S+\]$/.test(stripped)) {
    const fb = (fallbackText || '').trim()
    if (fb) return stripped ? `${stripped} ${fb}` : fb
    return stripped ? `${stripped} 事实` : '事实'
  }
  if (/^\(\S+\)$/.test(stripped)) {
    return `事实 ${stripped}`
  }
  return stripped
}
