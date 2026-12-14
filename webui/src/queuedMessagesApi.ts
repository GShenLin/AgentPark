import { getActiveApiBase, requestApiJson, type MessageEnvelope } from './api'

export type QueuedMessage = {
  id: string
  revision: number
  delivery: 'queue' | 'immediate'
  message: MessageEnvelope
}
export type MessageQueue = {
  items: QueuedMessage[]
  state: string
  capability: { mode: 'steer' | 'redirect' | 'interrupt' | 'unsupported'; description: string }
  can_start_session: boolean
}
export type QueueMutationResult = MessageQueue & { created_session_id?: string }
export type QueueTarget = { base: string; graph: string; node: string; session?: string }
export type QueueAction = { action: 'delete' | 'send_now'; revision: number }
  | { action: 'edit'; revision: number; text: string }
  | { action: 'move'; revision: number; anchor_id: string; anchor_revision: number; position: 'before' | 'after' }
  | { action: 'new_session'; revision: number }

export function queueTarget(graph: string, node: string, session?: string): QueueTarget {
  return { base: getActiveApiBase(), graph, node, session }
}
function query(target: QueueTarget) {
  const params = new URLSearchParams({ graph_id: target.graph })
  if (target.session) params.set('session_id', target.session)
  return params.toString()
}
function path(target: QueueTarget) {
  return `/api/nodes/instances/${encodeURIComponent(target.node)}/message-queue`
}
export function readMessageQueue(target: QueueTarget): Promise<MessageQueue> {
  return requestApiJson(target.base, `${path(target)}?${query(target)}`)
}
export function changeQueuedMessage(target: QueueTarget, id: string, action: QueueAction): Promise<QueueMutationResult> {
  return requestApiJson(target.base, `${path(target)}/${encodeURIComponent(id)}?${query(target)}`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(action),
  })
}
export function queuedMessageText(item: QueuedMessage): string {
  return item.message.parts.filter(part => part.type === 'text').map(part => part.text).join('\n')
}
