import type { LiveActivityBlock } from './apiTypes'

export const NETWORK_RETRY_ACTIVITY = 'network_retry'
export const MODEL_RECOVERY_STAGE = 'model_recovery_retry'

export type NetworkRetry = {
  userMessageId: string
  error: string
  attempt: number
  retryAtMs: number
} & (
  | { maxRetries: number; reason?: never }
  | { maxRetries: null; reason: 'model_unavailable' }
)

export function readNetworkRetry(blocks: readonly LiveActivityBlock[] | undefined): NetworkRetry | null {
  const block = blocks?.find(item => item.type === NETWORK_RETRY_ACTIVITY && item.id === 'network_retry:current')
  const userMessageId = block?.response_id
  if (typeof userMessageId !== 'string' || !userMessageId.trim() || block?.status !== 'in_progress' || !block.details) return null
  const { error, attempt, max_retries: maxRetries, retry_at_ms: retryAtMs, reason } = block.details
  if (typeof error !== 'string' || !error.trim()
    || typeof attempt !== 'number' || !Number.isSafeInteger(attempt) || attempt < 1
    || typeof retryAtMs !== 'number' || !Number.isSafeInteger(retryAtMs) || retryAtMs < 1) return null
  if (reason === 'model_unavailable' && maxRetries === null) {
    return { userMessageId, error, attempt, maxRetries, retryAtMs, reason }
  }
  if (reason !== undefined || typeof maxRetries !== 'number' || !Number.isSafeInteger(maxRetries) || maxRetries < attempt) return null
  return { userMessageId, error, attempt, maxRetries, retryAtMs }
}

function parseObject(value: unknown): Record<string, unknown> | null {
  if (value && typeof value === 'object' && !Array.isArray(value)) return value as Record<string, unknown>
  if (typeof value !== 'string' || !value.trim()) return null
  try {
    const parsed = JSON.parse(value)
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed as Record<string, unknown> : null
  } catch {
    return null
  }
}

function findStringField(value: unknown, keys: string[], depth = 0): string {
  if (depth > 4 || value == null) return ''
  if (Array.isArray(value)) {
    for (const item of value) {
      const found = findStringField(item, keys, depth + 1)
      if (found) return found
    }
    return ''
  }
  if (typeof value !== 'object') return ''
  const item = value as Record<string, unknown>
  for (const key of keys) {
    const raw = item[key]
    if (typeof raw === 'string' && raw.trim()) return raw.trim()
    if (typeof raw === 'number' || typeof raw === 'boolean') return String(raw)
  }
  for (const raw of Object.values(item)) {
    const found = findStringField(raw, keys, depth + 1)
    if (found) return found
  }
  return ''
}

// An empty string clears an earlier notice. Unrelated events leave it in place.
export function formatLiveActivity(eventType: string, eventData: Record<string, unknown> | null): string | undefined {
  const safeEventType = String(eventType || '').trim()
  if (safeEventType === 'server_tool_activity' || safeEventType === 'node_response_started') return ''
  if (safeEventType !== 'runtime_notice' || !eventData) return undefined
  const stage = String(eventData.stage || '').trim()
  if (stage === MODEL_RECOVERY_STAGE) return ''
  if (stage === 'network_reconnecting' || stage === 'network_reconnected') return String(eventData.message || '')
  if (stage !== 'openai_chat_native_web_search') return undefined

  const payload = parseObject(eventData.message)
  if (!payload || String(payload.event || '') !== 'native_web_search') return 'Web search activity'
  const preview = parseObject(payload.preview)
  const query = findStringField(preview, ['query', 'keyword', 'keywords', 'search_query'])
  const status = findStringField(preview, ['status', 'state'])
  const suffix = status ? ` (${status})` : ''
  return query ? `Web search: ${query}${suffix}` : `Web search activity${suffix}`
}
