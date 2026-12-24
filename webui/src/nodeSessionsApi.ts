import { getActiveApiBase, requestApiJson, type LiveActivityBlock, type MessageEnvelope } from './api'
import type { MessageResource } from './composables/messageAttachments'
import type { LiveResponseState } from './liveResponses'

export type SessionCompletionCursor = { generation: string; sequence: number }
export type SessionCategory = 'default' | 'group'
export type NodeSession = {
  id: string; title: string; created_at: string; archived: boolean
  category?: SessionCategory
  group_task?: boolean
  title_source: 'pending' | 'automatic' | 'manual' | null
  processing: boolean
  unread_completion_id: string | null
  read_completion_cursor: SessionCompletionCursor | null
}
export type SessionTarget = { graphId: string; nodeId: string }
export type SessionDraft = { text: string; attachments: MessageResource[]; skills: string[] }
export type SessionDraftSnapshot = { revision: string | null; draft: SessionDraft }
export type SessionLive = LiveResponseState & {
  graph_id?: string
  node_id?: string
  trace_id?: string
  history_version: string
  unread_completion_id: string | null
  active_turn_id: string
  node_state: string
  live_message: string
  thinking_message: string
  activity_blocks: LiveActivityBlock[]
}

function sessionRequest<T>(target: SessionTarget, suffix = '', init?: RequestInit, turnId?: string, base = getActiveApiBase()): Promise<T> {
  const query = new URLSearchParams({ graph_id: target.graphId })
  if (turnId) query.set('turn_id', turnId)
  return requestApiJson(base, `/api/nodes/instances/${encodeURIComponent(target.nodeId)}/sessions${suffix}?${query}`, init)
}

function jsonRequest(method: string, data: object): RequestInit {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) }
}

export function listNodeSessions(target: SessionTarget, signal?: AbortSignal) {
  return sessionRequest<{ sessions: NodeSession[] }>(target, '', { signal })
}

export function readSessionDraft(target: SessionTarget, id: string, base = getActiveApiBase()) {
  return sessionRequest<SessionDraftSnapshot>(target, `/${encodeURIComponent(id)}/draft`, undefined, undefined, base)
}

export function saveSessionDraft(target: SessionTarget, id: string, snapshot: SessionDraftSnapshot, base = getActiveApiBase()) {
  return sessionRequest<SessionDraftSnapshot>(target, `/${encodeURIComponent(id)}/draft`, jsonRequest('PUT', snapshot), undefined, base)
}

export function sendSessionDraft(target: SessionTarget, id: string, revision: string, traceId: string) {
  return requestApiJson(getActiveApiBase(), `/api/graphs/${encodeURIComponent(target.graphId)}/emit`, jsonRequest('POST', {
    from_id: target.nodeId, session_id: id, draft_revision: revision, trace_id: traceId,
  })) as Promise<{ session_title?: string; draft_revision: string }>
}

export function createNodeSession(target: SessionTarget) {
  return sessionRequest<NodeSession>(target, '', jsonRequest('POST', {}))
}

export function copyNodeSession(target: SessionTarget, id: string, upToMessageId?: string) {
  const init: RequestInit = upToMessageId
    ? jsonRequest('POST', { up_to_message_id: upToMessageId })
    : { method: 'POST' }
  return sessionRequest<NodeSession>(target, `/${encodeURIComponent(id)}/copy`, init)
}

export function moveNodeSession(target: SessionTarget, id: string, anchorId: string, position: 'before' | 'after') {
  return sessionRequest<{ ok: boolean }>(target, `/${encodeURIComponent(id)}/move`,
    jsonRequest('POST', { anchor_id: anchorId, position }))
}

export function clearArchivedSessions(target: SessionTarget, ids: string[]) {
  return sessionRequest<{ ok: boolean }>(target, '/clear-archived', jsonRequest('POST', { session_ids: ids }))
}

export function depositNodeSession(target: SessionTarget, id: string, libraryId: string) {
  return sessionRequest<{ saved_messages: number; skipped_messages: number }>(target,
    `/${encodeURIComponent(id)}/knowledge-deposit`, jsonRequest('POST', { library_id: libraryId }))
}

export function updateNodeSession(target: SessionTarget, id: string, changes: Partial<Pick<NodeSession, 'title' | 'archived'>>) {
  return sessionRequest<NodeSession>(target, `/${encodeURIComponent(id)}`, jsonRequest('PATCH', changes))
}

export async function readSessionHistory(target: SessionTarget, id: string, signal: AbortSignal, turnId?: string) {
  const data = await sessionRequest<{ messages: MessageEnvelope[] }>(target, `/${encodeURIComponent(id)}/history`, { signal }, turnId)
  return data.messages
}

export function readSessionLive(target: SessionTarget, id: string, signal: AbortSignal) {
  return sessionRequest<SessionLive>(target, `/${encodeURIComponent(id)}/live`, { signal })
}

export function sendSessionMessage(target: SessionTarget, id: string, text: string, traceId: string) {
  return sessionRequest<{ ok: boolean; duplicate: boolean }>(target, `/${encodeURIComponent(id)}/messages`,
    jsonRequest('POST', { text, trace_id: traceId }))
}

export function deleteSessionHistory(target: SessionTarget, id: string,
  selection: { kind: 'messages'; message_ids: string[] } | { kind: 'turn'; user_message_id: string }) {
  return sessionRequest<{ ok: boolean; deleted: number; message_ids: string[]; undo_token?: string | null }>(
    target, `/${encodeURIComponent(id)}/history/delete`, jsonRequest('POST', selection))
}

export function acknowledgeSessionCompletion(target: SessionTarget, id: string, completionId: string, signal: AbortSignal) {
  return sessionRequest<{ ok: boolean; read_completion_cursor: SessionCompletionCursor | null }>(target, `/${encodeURIComponent(id)}/read`, {
    ...jsonRequest('POST', { completion_id: completionId }), signal,
  })
}

export function markGroupTasksRead(target: SessionTarget, completions: Record<string, string>) {
  return sessionRequest<{ read_completion_cursors: Record<string, SessionCompletionCursor | null> }>(
    target, '/read-group-tasks', jsonRequest('POST', { completions }))
}

export function stopSessionTurn(target: SessionTarget, id: string, turnId: string) {
  return sessionRequest<{ ok: boolean }>(target, `/${encodeURIComponent(id)}/stop`, jsonRequest('POST', { turn_id: turnId }))
}
