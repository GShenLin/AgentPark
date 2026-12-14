import type {
  LatestTurnProgressSummary,
  LiveActivityBlock,
  MemoryHistoryMode,
  MessageEnvelope,
  NodeInstanceState,
} from '../apiTypes'
import type { LiveResponseState } from '../liveResponses'
import { apiFetch } from './http'

export type CliSessionSummary = {
  id: string
  title: string
  preview: string
  created_at: string
  updated_at: string
  cwd: string
  source: string
  model_provider: string
}

export type CliSessionListResponse = {
  supported: boolean
  session_kind: string
  session_label: string
  node_id: string
  graph_id: string
  active_session_id: string
  is_new_session: boolean
  sessions: CliSessionSummary[]
}

export async function getNodeInstanceMemory(
  nodeId: string,
  maxChars = 20000,
  graphId?: string,
  historyMode: MemoryHistoryMode = 'recent',
  options: { signal?: AbortSignal; turnId?: string } = {},
): Promise<LiveResponseState & {
  memory_path: string | null
  messages_path?: string | null
  text: string
  messages?: MessageEnvelope[]
  history_complete?: boolean
  latest_turn_progress_loaded?: boolean
  latest_turn_metadata_loaded?: boolean
  latest_turn_progress_summary?: LatestTurnProgressSummary
  state?: NodeInstanceState
  last_message?: string
  live_message?: string
  thinking_message?: string
  live_version?: number
  activity_message?: string
  activity_blocks?: LiveActivityBlock[]
}> {
  const query = graphId ? `&graph_id=${encodeURIComponent(graphId)}` : ''
  return apiFetch(
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/memory?max_chars=${maxChars}&history_mode=${historyMode}${query}${options.turnId ? `&turn_id=${encodeURIComponent(options.turnId)}` : ''}`,
    { signal: options.signal },
  )
}

export async function listCliSessions(
  nodeId: string,
  graphId?: string,
  nodeSessionId?: string,
): Promise<CliSessionListResponse> {
  const params = new URLSearchParams()
  if (graphId) params.set('graph_id', graphId)
  if (nodeSessionId) params.set('session_id', nodeSessionId)
  const query = params.toString()
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/cli-sessions${query ? `?${query}` : ''}`)
}

export async function selectCliSession(
  nodeId: string,
  sessionId: string,
  graphId?: string,
  nodeSessionId?: string,
): Promise<CliSessionListResponse & { ok: boolean }> {
  const params = new URLSearchParams()
  if (graphId) params.set('graph_id', graphId)
  if (nodeSessionId) params.set('node_session_id', nodeSessionId)
  const query = params.toString()
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/cli-sessions/select${query ? `?${query}` : ''}`, {
    method: 'POST',
    body: JSON.stringify({ session_id: String(sessionId || '').trim() }),
  })
}

export async function deleteNodeInstanceMemoryMessage(
  nodeId: string,
  messageId: string,
  graphId?: string,
): Promise<{ ok: boolean; deleted: number; message_id: string; undo_token?: string | null }> {
  const query = graphId ? `?graph_id=${encodeURIComponent(graphId)}` : ''
  return apiFetch(
    `/api/nodes/instances/${encodeURIComponent(nodeId)}/memory/messages/${encodeURIComponent(messageId)}${query}`,
    { method: 'DELETE' },
  )
}

export async function deleteNodeInstanceMemoryMessages(
  nodeId: string,
  messageIds: string[],
  graphId?: string,
): Promise<{ ok: boolean; deleted: number; message_ids: string[]; undo_token?: string | null }> {
  const query = graphId ? `?graph_id=${encodeURIComponent(graphId)}` : ''
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/memory/messages/delete${query}`, {
    method: 'POST',
    body: JSON.stringify({ message_ids: messageIds }),
  })
}

export async function deleteNodeInstanceMemoryTurn(
  nodeId: string,
  userMessageId: string,
  graphId?: string,
): Promise<{ ok: boolean; deleted: number; message_ids: string[]; user_message_id: string; undo_token?: string | null }> {
  const query = graphId ? `?graph_id=${encodeURIComponent(graphId)}` : ''
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/memory/turns/delete${query}`, {
    method: 'POST',
    body: JSON.stringify({ user_message_id: userMessageId }),
  })
}

export async function undoDeletion(token: string): Promise<{
  ok: boolean
  token: string
  kind: 'delete_node' | 'delete_graph' | 'delete_dialogue'
  graph_id?: string
  node_id?: string
  restored?: number
}> {
  return apiFetch(`/api/undo/${encodeURIComponent(token)}`, { method: 'POST' })
}

export async function getNodeInstanceLive(
  nodeId: string,
  graphId?: string,
  options: { signal?: AbortSignal } = {},
): Promise<LiveResponseState & {
  node_id: string
  graph_id: string
  live_message: string
  thinking_message?: string
  activity_message?: string
  activity_blocks?: LiveActivityBlock[]
}> {
  const query = graphId ? `?graph_id=${encodeURIComponent(graphId)}` : ''
  return apiFetch(`/api/nodes/instances/${encodeURIComponent(nodeId)}/live${query}`, { signal: options.signal })
}
