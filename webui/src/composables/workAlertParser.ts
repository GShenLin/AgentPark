import { t } from '../i18n'
import type { SessionCompletionCursor } from '../nodeSessionsApi'

type WorkAlertDetails = {
  id: string
  graphId: string
  nodeId: string
  nodeName: string
  title: string
  message: string
  createdAt: string
}

export type WorkAlert = WorkAlertDetails & (
  | { kind: 'work_persisted'; sessionId: string; completionCursor: SessionCompletionCursor | null }
  | { kind: 'user_interaction'; requestId: string }
  | { kind: 'runtime_event' | 'tip' }
)

export type WorkAlertNavigationRequest = {
  graphId: string
  nodeId: string
  sessionId: string
  nonce: number
}

export function workAlertCopy({ kind, title, message }: WorkAlert) {
  if (kind !== 'work_persisted') return { title, message }
  return {
    title: title === 'Node work persisted' ? t('workspaceUi.Work completed') : title,
    message: /^Image generation completed\.(?:\s+\[image\](?:\s+[\s\S]*)?)?$/.test(message)
      ? t('workspaceUi.Image generation completed.')
      : message,
  }
}

export function parseCompletionCursor(value: unknown): SessionCompletionCursor | null {
  if (!value || typeof value !== 'object' || !('generation' in value) || !('sequence' in value)) return null
  const { generation, sequence } = value
  return typeof generation === 'string' && !!generation && typeof sequence === 'number' && Number.isSafeInteger(sequence) && sequence > 0
    ? { generation, sequence } : null
}

export function parseInteractionNotice(payload: Record<string, unknown>) {
  try {
    const value = JSON.parse(String(payload.message || '{}')) as unknown
    return value && typeof value === 'object' ? value as Record<string, unknown> : null
  } catch {
    return null
  }
}

export function normalizeWorkAlert(payload: Record<string, unknown>): WorkAlert | null {
  const eventName = String(payload.event || '').trim()
  const graphId = String(payload.graph_id || '').trim() || 'default'
  if (eventName === 'node_window_alert_failed') {
    const nodeId = String(payload.node_instance_id || '').trim()
    const alertId = String(payload.alert_id || '').trim()
    if (!nodeId || !alertId) return null
    return {
      id: `node-window-error:${alertId}`, kind: 'tip', graphId, nodeId, nodeName: nodeId,
      title: '智能体小窗口未能打开', message: String(payload.message || ''), createdAt: String(payload.ts || ''),
    }
  }
  if (eventName === 'work_persisted_alert') {
    const nodeId = String(payload.node_instance_id || payload.node_id || '').trim()
    const sessionId = typeof payload.session_id === 'string' ? payload.session_id.trim() : ''
    if (!nodeId || !sessionId) return null
    const traceId = String(payload.trace_id || '').trim()
    const id = String(payload.alert_id || '').trim() || `work-persisted:${graphId}:${nodeId}:${sessionId}:${traceId || payload.version || ''}`
    return {
      id,
      kind: 'work_persisted',
      graphId,
      nodeId,
      sessionId,
      completionCursor: parseCompletionCursor(payload.completion_cursor),
      nodeName: String(payload.node_name || '').trim() || nodeId,
      title: String(payload.title || '').trim() || 'Node work persisted',
      message: String(payload.message || '').trim(),
      createdAt: String(payload.ts || '').trim(),
    }
  }

  if (eventName === 'runtime_event_notice') {
    const nodeId = String(payload.node_instance_id || payload.node_id || '').trim()
    if (!nodeId) return null
    const runtimeEvent = String(payload.runtime_event || '').trim()
    const traceId = String(payload.trace_id || '').trim()
    const id = String(payload.alert_id || '').trim()
      || `runtime-event:${graphId}:${nodeId}:${runtimeEvent}:${traceId || payload.version || ''}`
    return {
      id,
      kind: 'runtime_event',
      graphId,
      nodeId,
      nodeName: String(payload.node_name || '').trim() || nodeId,
      title: String(payload.title || '').trim() || '事件已触发',
      message: String(payload.message || '').trim() || (runtimeEvent ? `${runtimeEvent} 已触发。` : '智能体事件已触发。'),
      createdAt: String(payload.ts || '').trim(),
    }
  }

  if (eventName !== 'runtime_notice' || payload.source !== 'user_interaction'
    || (payload.stage !== 'user_interaction_created' && payload.stage !== 'user_tip')) return null
  const notice = parseInteractionNotice(payload)
  if (!notice) return null
  const nodeId = String(notice.node_id || payload.node_instance_id || payload.node_id || '').trim()
  const nodeName = String(notice.node_name || payload.node_name || '').trim() || nodeId || 'Agent'
  if (payload.stage === 'user_tip') {
    if (typeof notice.tip_id !== 'string' || !notice.tip_id.trim()
      || typeof notice.title !== 'string' || !notice.title.trim()
      || typeof notice.message !== 'string' || !notice.message.trim()) return null
    return {
      id: `user-tip:${notice.tip_id}`,
      kind: 'tip',
      graphId,
      nodeId,
      nodeName,
      title: notice.title,
      message: notice.message,
      createdAt: String(payload.ts || '').trim(),
    }
  }
  const requestId = String(notice.request_id || '').trim()
  if (!requestId) return null
  const description = String(notice.description || '').trim()
  return {
    id: `user-interaction:${requestId}`,
    kind: 'user_interaction',
    requestId,
    graphId: String(notice.graph_id || '').trim() || graphId,
    nodeId,
    nodeName,
    title: '需要你的确认',
    message: String(notice.title || '').trim() || description || 'Agent 发起了一条确认请求。',
    createdAt: String(payload.ts || '').trim(),
  }
}
