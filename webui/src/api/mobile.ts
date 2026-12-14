import type {
  MemoryHistoryMode,
  MessageEnvelope,
  MobileGraphInstance,
  MobileNode,
  MobileNodeConversation,
  MobilePc,
} from '../apiTypes'
import { apiFetch, createRequestTraceId, retryApiNetworkRequest } from './http'
import {
  deleteNodeInstanceMemoryMessage,
  deleteNodeInstanceMemoryMessages,
  deleteNodeInstanceMemoryTurn,
} from './memory'

export function getMobileDeviceDirectory(): Promise<{ server_ip: string | null }> {
  return apiFetch('/api/mobile/device-directory')
}

export async function listMobilePcs(): Promise<MobilePc[]> {
  const res = await apiFetch('/api/mobile/pcs')
  return (res.pcs || []) as MobilePc[]
}

export async function listMobileGraphs(pcId: string): Promise<MobileGraphInstance[]> {
  const res = await apiFetch(`/api/mobile/pcs/${encodeURIComponent(pcId)}/graphs`)
  return (res.instances || []) as MobileGraphInstance[]
}

export async function listMobileNodes(pcId: string, graphId: string): Promise<MobileNode[]> {
  const res = await apiFetch(`/api/mobile/pcs/${encodeURIComponent(pcId)}/graphs/${encodeURIComponent(graphId)}/nodes`)
  return (res.nodes || []) as MobileNode[]
}

export function getMobileProjectEntry(pcId: string, graphId: string): Promise<{
  nodes: MobileNode[]
  conversation: { node_id: string; session_id: string | null } | null
}> {
  return apiFetch(`/api/mobile/pcs/${encodeURIComponent(pcId)}/graphs/${encodeURIComponent(graphId)}/entry`)
}

export async function getMobileNodeConversation(
  pcId: string,
  graphId: string,
  nodeId: string,
  historyMode: MemoryHistoryMode = 'conversation',
  turnId?: string,
): Promise<MobileNodeConversation> {
  return apiFetch(
    `/api/mobile/pcs/${encodeURIComponent(pcId)}/graphs/${encodeURIComponent(graphId)}/nodes/${encodeURIComponent(nodeId)}/conversation?history_mode=${historyMode}${turnId ? `&turn_id=${encodeURIComponent(turnId)}` : ''}`,
  ) as Promise<MobileNodeConversation>
}

export async function sendMobileNodeMessage(
  pcId: string,
  graphId: string,
  nodeId: string,
  message: string | MessageEnvelope,
  historyMode: MemoryHistoryMode = 'conversation',
  traceId = createRequestTraceId(),
): Promise<{
  ok: boolean
  queued: boolean
  duplicate?: boolean
  trace_id?: string
  pending_count?: number
  node: MobileNode
  conversation: MobileNodeConversation
}> {
  return retryApiNetworkRequest(() =>
    apiFetch(
      `/api/mobile/pcs/${encodeURIComponent(pcId)}/graphs/${encodeURIComponent(graphId)}/nodes/${encodeURIComponent(nodeId)}/messages?history_mode=${historyMode}`,
      {
        method: 'POST',
        body: JSON.stringify({ message, trace_id: traceId }),
      },
    ),
  )
}

export async function deleteMobileNodeMessage(
  pcId: string,
  graphId: string,
  nodeId: string,
  messageId: string,
): Promise<{ ok: boolean; deleted: number; message_id: string }> {
  if (pcId !== 'local') throw new Error('Mobile agent deletion requires the current device.')
  return deleteNodeInstanceMemoryMessage(nodeId, messageId, graphId)
}

export async function deleteMobileNodeMessages(
  pcId: string,
  graphId: string,
  nodeId: string,
  messageIds: string[],
): Promise<{ ok: boolean; deleted: number; message_ids: string[]; undo_token?: string | null }> {
  if (pcId !== 'local') throw new Error('Mobile agent deletion requires the current device.')
  return deleteNodeInstanceMemoryMessages(nodeId, messageIds, graphId)
}

export async function deleteMobileNodeTurn(
  pcId: string,
  graphId: string,
  nodeId: string,
  userMessageId: string,
): Promise<{ ok: boolean; deleted: number; message_ids: string[]; user_message_id: string; undo_token?: string | null }> {
  if (pcId !== 'local') throw new Error('Mobile agent deletion requires the current device.')
  return deleteNodeInstanceMemoryTurn(nodeId, userMessageId, graphId)
}
