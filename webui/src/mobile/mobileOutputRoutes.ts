import type { GraphConfig, GraphOutputRoutes, MobileNode } from '../api'
import { LIVE_OUTPUT_COMMITTED_EVENT, LIVE_STREAM_FINISHED_EVENT } from '../liveCompletionHandoff'
import { normalizeNodeNotes } from '../nodeNotes'

export type MobileView = 'pcs' | 'graphs' | 'nodes' | 'sessions' | 'chat'

export type MobileOutputRouteRow = {
  id: string
  outputIndex: number
  targetNodeId: string
  inputIndex: number
}

export type MobileOutputRouteKeyInput = {
  outputIndex: number
  targetNodeId: string
  inputIndex: number
}

export type MobileGraphSelection = {
  pcId: string
  graphId: string
}

export type MobileChatSelection = MobileGraphSelection & {
  nodeId: string
}

export type ConversationRefreshPolicy = 'preserve_history_depth' | 'replace_history_depth'

export type MobileRuntimeCursors = {
  chatLiveStreamKey: string
  graphEventStreamKey: string
  chatLiveVersion: number
  pendingConversationLiveText: string
  pendingConversationLiveTraceId: string
  loadRequestId: number
  connectionGeneration: number
  graphNodeNavigationVersion: number
  transportSuspended: boolean
}

export function conversationSelectionKey(selection: MobileChatSelection) {
  return JSON.stringify([selection.pcId, selection.graphId, selection.nodeId])
}

export const chatConversationRefreshEvents = new Set([
  LIVE_STREAM_FINISHED_EVENT,
  LIVE_OUTPUT_COMMITTED_EVENT,
  'node_response_started',
  'node_input',
])

export const chatNodeRefreshGraphEvents = new Set([
  'node_input_committed',
  'node_voice_recorded',
  'emit_enqueued',
  'pending_enqueue_api',
  'node_dequeue',
  'node_output',
  'node_error',
  'node_state_set',
  'node_message_done',
  'node_stop_completed',
  'runtime_notice',
  'server_tool_activity',
  'tool_call_start',
  'tool_call_end',
  'node_control',
  'node_created',
  'node_deleted',
  'node_renamed',
  'node_cloned',
  'node_config_updated',
  'node_memory_cleared',
  'node_working_recovered',
  'node_goal_evaluated',
  'node_goal_blocked',
  'node_goal_evaluation_failed',
  'event_dispatch_enqueue',
  'propagate_enqueue',
  'graph_save_api',
  'startup_node_state_recovered',
])

export const chatConversationGraphEvents = new Set([
  'node_input_committed',
  'node_voice_recorded',
  'server_tool_activity',
  'tool_call_start',
  'tool_call_end',
  'node_message_done',
  'node_output',
  'node_input',
  'node_error',
  'node_memory_cleared',
])

export const chatLightweightGraphEvents = new Set([
  'node_input_committed',
  'node_voice_recorded',
  'emit_enqueued',
  'pending_enqueue_api',
  'node_dequeue',
  'node_state_set',
  'tool_call_start',
  'tool_call_end',
  'node_message_done',
  'node_output',
  'node_input',
  'node_stop_completed',
  'runtime_notice',
  'server_tool_activity',
  'node_control',
  'node_goal_evaluated',
  'node_goal_blocked',
  'node_goal_evaluation_failed',
  'event_dispatch_enqueue',
  'propagate_enqueue',
  'startup_node_state_recovered',
])

export function sleep(ms: number) {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

export function portIndex(value: unknown, fallback: number) {
  const parsed = Number(value)
  if (!Number.isFinite(parsed)) return fallback
  return Math.max(0, Math.floor(parsed))
}

export function routeKey(row: MobileOutputRouteKeyInput) {
  return `${portIndex(row.outputIndex, 0)}:${String(row.targetNodeId || '').trim()}:${portIndex(row.inputIndex, 0)}`
}

export function normalizeOutputRoutes(rawRoutes: unknown): GraphOutputRoutes {
  if (!rawRoutes || typeof rawRoutes !== 'object' || Array.isArray(rawRoutes)) return {}
  const next: GraphOutputRoutes = {}
  for (const [sourceIdRaw, routesRaw] of Object.entries(rawRoutes as Record<string, unknown>)) {
    const sourceId = String(sourceIdRaw || '').trim()
    if (!sourceId || !Array.isArray(routesRaw)) continue
    const routes = []
    for (const route of routesRaw) {
      if (!route || typeof route !== 'object') continue
      const outputIndex = portIndex((route as any).output_index, 0)
      const targetsRaw = (route as any).targets
      if (!Array.isArray(targetsRaw)) continue
      const targets = []
      const seenTargets = new Set<string>()
      for (const target of targetsRaw) {
        if (!target || typeof target !== 'object') continue
        const nodeId = String((target as any).node_id || '').trim()
        if (!nodeId || nodeId === sourceId) continue
        const inputIndex = portIndex((target as any).input_index, 0)
        const key = `${nodeId}:${inputIndex}`
        if (seenTargets.has(key)) continue
        seenTargets.add(key)
        targets.push({ node_id: nodeId, input_index: inputIndex })
      }
      if (targets.length) routes.push({ output_index: outputIndex, targets })
    }
    if (routes.length) {
      routes.sort((a, b) => a.output_index - b.output_index)
      next[sourceId] = routes
    }
  }
  return next
}

export function normalizeGraphConfig(graph: GraphConfig): GraphConfig {
  return {
    ...graph,
    nodes: Array.isArray(graph.nodes) ? graph.nodes : [],
    node_notes: normalizeNodeNotes(graph.node_notes),
    output_routes: normalizeOutputRoutes(graph.output_routes),
  }
}

export function flattenOutputRoutes(routes: GraphOutputRoutes, sourceNodeId: string): MobileOutputRouteRow[] {
  const sourceId = String(sourceNodeId || '').trim()
  if (!sourceId) return []
  const normalized = normalizeOutputRoutes(routes)
  const rows: MobileOutputRouteRow[] = []
  for (const route of normalized[sourceId] || []) {
    const outputIndex = portIndex(route.output_index, 0)
    for (const target of route.targets || []) {
      const targetNodeId = String(target.node_id || '').trim()
      if (!targetNodeId || targetNodeId === sourceId) continue
      const inputIndex = portIndex(target.input_index, 0)
      rows.push({
        id: `route-${sourceId}-${outputIndex}-${targetNodeId}-${inputIndex}`,
        outputIndex,
        targetNodeId,
        inputIndex,
      })
    }
  }
  return rows.sort((a, b) => {
    if (a.outputIndex !== b.outputIndex) return a.outputIndex - b.outputIndex
    if (a.targetNodeId !== b.targetNodeId) return a.targetNodeId.localeCompare(b.targetNodeId)
    return a.inputIndex - b.inputIndex
  })
}

export function buildOutputRoutes(
  sourceNodeId: string,
  rows: MobileOutputRouteRow[],
  existingRoutes: GraphOutputRoutes,
): GraphOutputRoutes {
  const sourceId = String(sourceNodeId || '').trim()
  if (!sourceId) return normalizeOutputRoutes(existingRoutes)
  const next: GraphOutputRoutes = { ...normalizeOutputRoutes(existingRoutes) }
  const byOutput = new Map<number, Array<{ node_id: string; input_index: number }>>()
  const seenRows = new Set<string>()
  for (const row of rows) {
    const targetNodeId = String(row.targetNodeId || '').trim()
    if (!targetNodeId || targetNodeId === sourceId) continue
    const outputIndex = portIndex(row.outputIndex, 0)
    const inputIndex = portIndex(row.inputIndex, 0)
    const key = `${outputIndex}:${targetNodeId}:${inputIndex}`
    if (seenRows.has(key)) continue
    seenRows.add(key)
    const targets = byOutput.get(outputIndex) || []
    targets.push({ node_id: targetNodeId, input_index: inputIndex })
    byOutput.set(outputIndex, targets)
  }
  if (byOutput.size === 0) {
    delete next[sourceId]
    return next
  }
  next[sourceId] = Array.from(byOutput.entries())
    .sort(([left], [right]) => left - right)
    .map(([outputIndex, targets]) => ({
      output_index: outputIndex,
      targets: targets.sort((a, b) => a.node_id !== b.node_id ? a.node_id.localeCompare(b.node_id) : a.input_index - b.input_index),
    }))
  return next
}

export function pruneOutputRoutesForNode(routes: GraphOutputRoutes, nodeId: string): GraphOutputRoutes {
  const removedNodeId = String(nodeId || '').trim()
  const normalized = normalizeOutputRoutes(routes)
  if (!removedNodeId) return normalized
  const next: GraphOutputRoutes = {}
  for (const [sourceId, sourceRoutes] of Object.entries(normalized)) {
    if (sourceId === removedNodeId) continue
    const prunedRoutes = []
    for (const route of sourceRoutes) {
      const targets = route.targets.filter((target) => target.node_id !== removedNodeId)
      if (targets.length) prunedRoutes.push({ ...route, targets })
    }
    if (prunedRoutes.length) next[sourceId] = prunedRoutes
  }
  return next
}

export function isNodeWorking(node: MobileNode) {
  return (
    String(node.state || 'idle') === 'working' ||
    Number(node.pending_count ?? 0) > 0 ||
    !!node.has_inflight ||
    !!node.stop_requested
  )
}

export function orderNodesForSelectionView(nextNodes: MobileNode[]) {
  return nextNodes
    .map((node, index) => ({ node, index }))
    .sort((left, right) => (Number(isNodeWorking(right.node)) - Number(isNodeWorking(left.node))) || (left.index - right.index))
    .map(({ node }) => node)
}

export function graphEventTargetsSelectedNode(payload: Record<string, unknown>, nodeId: string) {
  const target = String(nodeId || '').trim()
  if (!target) return false
  const candidates = [
    payload.node_instance_id,
    payload.node_id,
    payload.from_id,
    payload.from_node,
    payload.to_node,
    payload.source_node_id,
    payload.new_node_id,
    payload.old_node_id,
  ]
  if (candidates.some((item) => String(item || '').trim() === target)) return true
  const foldedTarget = target.toLowerCase()
  return candidates.some((item) => String(item || '').trim().toLowerCase() === foldedTarget)
}
