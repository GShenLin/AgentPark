import { apiFetch } from './http'

export type RuntimeEventName = string
export type RuntimeEventAction = string

export type RuntimeEventRule = {
  enabled?: boolean
  only_when_files_changed?: boolean
  action: RuntimeEventAction | string
  target: string
  params?: {
    ttl?: 'current_run' | 'next_turn' | 'persistent' | string
    priority?: 'low' | 'normal' | 'high' | string
    max_chars?: number
    profile_ids?: string[]
    graph_id?: string
    mode?: 'message' | 'drafts'
    message?: string
    include_persisted?: boolean
    paths?: string[]
    role?: 'developer' | 'system' | 'user' | 'assistant' | string
  }
}

export type RuntimeEventRules = Record<string, Record<string, Record<string, RuntimeEventRule[]>>>

export type RuntimeEventReceiver = {
  graph_id: string
  node_id: string
}

export type RuntimeEventReceiverGroup = {
  enabled?: boolean
  graph_id?: string
  merge_target: RuntimeEventReceiver
  receivers?: RuntimeEventReceiver[]
}

export type RuntimeEventConfig = {
  schema_version: number
  enabled: boolean
  rules: RuntimeEventRules
  context_producers: Record<string, Record<string, unknown>>
  notice_writers: Record<string, Record<string, unknown>>
  receiver_groups: Record<string, RuntimeEventReceiverGroup>
  context_policy?: Record<string, unknown>
}

export type RuntimeEventApplyResponse = {
  ok: boolean
  schema_version?: number
  compiled?: Record<string, number>
  warnings?: string[]
  errors?: Array<Record<string, unknown>>
}

export type RuntimeEventDeleteResponse = {
  ok: boolean
  config?: RuntimeEventConfig
  removed_handlers?: number
  error?: string
}

export type RuntimeEventDiagnostics = {
  ok: boolean
  enabled: boolean
  compiled: Record<string, number>
  metrics: Record<string, unknown>
  context_artifacts: Record<string, unknown>
  diagnostics?: Array<Record<string, unknown>>
}

export type RuntimeEventSchema = {
  ok: boolean
  schema_version: number
  events: RuntimeEventName[]
  actions: RuntimeEventAction[]
  ttls: string[]
  priorities: string[]
  context_roles: string[]
  rules_shape: string
  max_enabled_handlers_per_source_node: number
  targets?: Record<RuntimeEventAction | string, string[]>
}

export async function loadRuntimeEventConfig(): Promise<{
  config: RuntimeEventConfig
  content: string
  path: string
}> {
  const res = await apiFetch('/api/settings/events')
  return {
    config: res.data as RuntimeEventConfig,
    content: String(res.content || ''),
    path: String(res.path || 'config/events.json'),
  }
}

export async function loadRuntimeEventSchema(): Promise<RuntimeEventSchema> {
  return apiFetch('/api/events/schema') as Promise<RuntimeEventSchema>
}

export async function applyRuntimeEventConfig(
  config?: RuntimeEventConfig | Record<string, unknown>,
): Promise<RuntimeEventApplyResponse> {
  const body = config ? { config } : {}
  return apiFetch('/api/events/apply', {
    method: 'POST',
    body: JSON.stringify(body),
  }) as Promise<RuntimeEventApplyResponse>
}

export async function deleteRuntimeEventConfigEntry(payload: {
  event: string
  graph_id: string
  node_id: string
  handler_index?: number
}): Promise<RuntimeEventDeleteResponse> {
  return apiFetch('/api/events/delete', {
    method: 'POST',
    body: JSON.stringify(payload),
  }) as Promise<RuntimeEventDeleteResponse>
}

export async function getRuntimeEventDiagnostics(): Promise<RuntimeEventDiagnostics> {
  return apiFetch('/api/events/diagnostics') as Promise<RuntimeEventDiagnostics>
}
