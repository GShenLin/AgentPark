import type { Ref } from 'vue'
import {
  controlNodeInstance,
  createNodeInstance,
  emitGraph,
  setNodeInstanceState,
  setNodeInstanceVisibility,
  startGraphRunner,
  stopNodeRun,
  updateNodeInstanceConfig,
  type MessageEnvelope,
  type NodeInstanceConfig,
  type NodeInstanceState,
} from '../../api'
import type { MessageSendTiming } from '../../messageSendTiming'
import { setNodeNote as updateNodeNoteMap } from '../../nodeNotes'
import { ensureBoundRemoteWorkerOnline } from '../../remoteWorkerConnection'
import { applyNodeFieldPatchToCard, mergeNodeConfigFields, messageToText } from './boardModel'
import {
  getBoardNodeState,
  isBoardClockNode,
  isBoardClockRunning,
  isBoardNodeStopped,
  isBoardNodeWorking,
  resolveBoardNodeTypeId,
} from './boardNodeRuntime'
import type { NodeCard, NodeRunState } from './context'

export function useBoardNodeExecution(options: {
  currentGraphId: Ref<string | null>
  selectedNodeId: Ref<string | null>
  memoryMode: Ref<string>
  memoryRefreshRequest: Ref<number>
  nodeTriggerInputs: Ref<Record<string, string>>
  lastError: Ref<string | null>
  nodes: Ref<NodeCard[]>
  nodeNotes: Ref<Record<string, string>>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  nodeStates: Ref<Record<string, NodeInstanceState>>
  nodeRuns: Ref<Record<string, NodeRunState>>
  nodeDonePulse: Ref<Record<string, number>>
  syncSelectedNodeWorkingPath: (nodeId?: string) => void
  refreshNodeConfigsAndMemory: () => Promise<unknown>
  pruneInvalidLinksForNode: (nodeId: string) => boolean
  syncGraphSnapshot: () => void
  persistGraphConfig: (reason: string) => Promise<void>
}) {
  const {
    currentGraphId,
    selectedNodeId,
    memoryMode,
    memoryRefreshRequest,
    nodeTriggerInputs,
    lastError,
    nodes,
    nodeNotes,
    nodeConfigs,
    nodeStates,
    nodeRuns,
    nodeDonePulse,
    syncSelectedNodeWorkingPath,
    refreshNodeConfigsAndMemory,
    pruneInvalidLinksForNode,
    syncGraphSnapshot,
    persistGraphConfig,
  } = options

  function triggerNodeDone(nodeId: string) {
    nodeDonePulse.value = { ...nodeDonePulse.value, [nodeId]: Date.now() }
  }

  function getNodeState(nodeId: string): NodeInstanceState {
    return getBoardNodeState(nodeStates.value, nodeId)
  }

  function isNodeWorking(nodeId: string) {
    return isBoardNodeWorking(nodeStates.value, nodeId)
  }

  function isClockNode(nodeId: string) {
    return isBoardClockNode({ nodeConfigs: nodeConfigs.value, nodes: nodes.value, nodeId })
  }

  function isClockRunning(nodeId: string) {
    return isBoardClockRunning({ nodeConfigs: nodeConfigs.value, nodes: nodes.value, nodeId })
  }

  function isNodeStopped(nodeId: string) {
    return isBoardNodeStopped(nodeStates.value, nodeId)
  }

  function isNodeRunning(nodeId: string) {
    const id = String(nodeId || '').trim()
    if (!id) return false
    const activeRun = Object.values(nodeRuns.value).some(
      (run) => run.nodeId === id && run.status === 'running' && !run.canceled,
    )
    if (activeRun) return true
    const state = getNodeState(id)
    if (state === 'stop') return false
    const cfg = nodeConfigs.value[id] as any
    const pendingCount = Number(cfg?.pending_count ?? 0)
    return state === 'working' || pendingCount > 0 || !!cfg?.inflight
  }

  function markNodeStopRequested(nodeId: string) {
    const id = String(nodeId || '').trim()
    if (!id) return
    const cfg = nodeConfigs.value[id]
    nodeConfigs.value = {
      ...nodeConfigs.value,
      [id]: {
        ...(cfg || ({ node_id: id, type_id: '' } as NodeInstanceConfig)),
        node_id: id,
        _stop_requested: true,
        state: 'working',
        last_message: 'Stop requested. Cancelling active work.',
      } as NodeInstanceConfig,
    }
    nodeStates.value = { ...nodeStates.value, [id]: 'working' }
    const node = nodes.value.find((item) => item.id === id)
    if (node) node.last_message = 'Stop requested. Cancelling active work.'
  }

  async function stopNodeWork(nodeId: string) {
    const id = String(nodeId || '').trim()
    if (!id) return
    const graphId = currentGraphId.value || 'default'
    if (!isClockNode(id)) markNodeStopRequested(id)
    const activeRuns = Object.values(nodeRuns.value).filter(
      (run) => run.nodeId === id && run.status === 'running' && !run.canceled,
    )
    try {
      if (activeRuns.length) {
        const nextRuns = { ...nodeRuns.value }
        for (const run of activeRuns) {
          nextRuns[run.runId] = { ...run, canceled: true, status: 'stopped' }
        }
        nodeRuns.value = nextRuns
        await Promise.allSettled(activeRuns.map((run) => stopNodeRun(run.runId)))
      }
      if (isClockNode(id)) {
        await toggleNodeStop(id)
        return
      }
      const res = await controlNodeInstance(id, 'stop', graphId)
      nodeStates.value = { ...nodeStates.value, [id]: res.state }
      await refreshNodeConfigsAndMemory().catch(() => null)
    } catch (e: any) {
      lastError.value = String(e?.message || e)
      await refreshNodeConfigsAndMemory().catch(() => null)
      throw e
    }
  }

  async function startClockNode(nodeId: string) {
    if (!isClockNode(nodeId)) return
    const graphId = currentGraphId.value || 'default'
    const res = await controlNodeInstance(nodeId, 'start', graphId)
    nodeStates.value = { ...nodeStates.value, [nodeId]: res.state }
    await startGraphRunner(graphId).catch(() => null)
    await refreshNodeConfigsAndMemory().catch(() => null)
  }

  async function toggleNodeStop(nodeId: string) {
    const graphId = currentGraphId.value || 'default'
    if (isClockNode(nodeId)) {
      const action = getNodeState(nodeId) === 'stop' ? 'start' : 'stop'
      const res = await controlNodeInstance(nodeId, action, graphId)
      nodeStates.value = { ...nodeStates.value, [nodeId]: res.state }
      if (res.state === 'working') await startGraphRunner(graphId).catch(() => null)
      await refreshNodeConfigsAndMemory().catch(() => null)
      return
    }
    const current = getNodeState(nodeId)
    const next: NodeInstanceState = current === 'stop' ? 'idle' : 'stop'
    await setNodeInstanceState(nodeId, next, graphId)
    nodeStates.value = { ...nodeStates.value, [nodeId]: next }
    if (next === 'idle') startGraphRunner(graphId).catch(() => null)
  }

  function requestMemoryRefresh() {
    memoryRefreshRequest.value += 1
  }

  function requestSelectedNodeMemoryRefresh(nodeId: string) {
    if (selectedNodeId.value !== nodeId) return
    if (memoryMode.value !== 'agent') return
    requestMemoryRefresh()
  }

  async function ensureNodeConfig(nodeId: string) {
    const graphId = currentGraphId.value || 'default'
    if (nodeConfigs.value[nodeId]) return
    const node = nodes.value.find((n) => n.id === nodeId)
    if (!node) return
    await createNodeInstance(node.id, node.typeId, node.name, graphId, node.ui).catch(() => null)
    await refreshNodeConfigsAndMemory().catch(() => null)
  }

  async function triggerNode(nodeId: string) {
    const id = String(nodeId || '').trim()
    if (!id || !nodes.value.some((n) => n.id === id)) return
    const graphId = currentGraphId.value || 'default'
    const input = String(nodeTriggerInputs.value[id] || '')
    await startGraphRunner(graphId).catch(() => null)
    await emitGraph(graphId, id, input).catch(() => null)
  }

  async function sendNodeMessage(nodeId: string, message: string | MessageEnvelope, timing?: MessageSendTiming) {
    const id = String(nodeId || '').trim()
    if (!id) return
    const text = messageToText(message)
    const graphId = currentGraphId.value || 'default'
    const typeId = resolveBoardNodeTypeId({ nodeConfigs: nodeConfigs.value, nodes: nodes.value, nodeId: id })
    if (!typeId || (!text && typeof message === 'string')) return
    lastError.value = null
    try {
      const node = nodes.value.find((n) => n.id === id)
      const config = nodeConfigs.value[id] as any
      const remoteEnabled = Boolean(config?.remote_enabled ?? node?.remoteEnabled)
      if (remoteEnabled) {
        const configuredWorkerId = String(config?.remote_worker_id ?? node?.remoteWorkerId ?? '').trim()
        await ensureBoundRemoteWorkerOnline(configuredWorkerId)
      }
      timing?.mark('request')
      await emitGraph(graphId, id, message, undefined, timing?.traceId)
      timing?.mark('acknowledged')
      if ((currentGraphId.value || 'default') === graphId) {
        if (node) node.last_message = text
        requestSelectedNodeMemoryRefresh(id)
        void refreshNodeConfigsAndMemory().catch(error =>
          console.warn('Could not refresh the board after message admission', error),
        )
      }
    } catch (e: any) {
      lastError.value = String(e?.message || e)
      throw e
    }
  }

  async function setNodeFields(nodeId: string, fields: Record<string, unknown>) {
    const graphId = currentGraphId.value || 'default'
    lastError.value = null
    const result = await updateNodeInstanceConfig(nodeId, { fields }, graphId)
    const existing = nodeConfigs.value[nodeId]
    const fallbackNode = nodes.value.find((n) => n.id === nodeId)
    const merged = mergeNodeConfigFields({
      nodeId,
      graphId,
      existing,
      fallbackTypeId: fallbackNode?.typeId || '',
      fallbackName: fallbackNode?.name || '',
      fields,
    })
    nodeConfigs.value = { ...nodeConfigs.value, [nodeId]: merged }
    const node = nodes.value.find((item) => item.id === nodeId)
    if (node) applyNodeFieldPatchToCard(node, merged, fields)
    if (selectedNodeId.value === nodeId) syncSelectedNodeWorkingPath(nodeId)
    await refreshNodeConfigsAndMemory().catch(() => null)
    pruneInvalidLinksForNode(nodeId)
    syncGraphSnapshot()
    await persistGraphConfig('set_node_fields')
    return result
  }

  async function setNodeNote(nodeId: string, note: string) {
    const id = String(nodeId || '').trim()
    if (!id || !nodes.value.some((node) => node.id === id)) return
    const normalizedNote = String(note || '').trim()
    if (String(nodeNotes.value[id] || '') === normalizedNote) return
    nodeNotes.value = updateNodeNoteMap(nodeNotes.value, id, normalizedNote)
    syncGraphSnapshot()
    await persistGraphConfig('set_node_note')
  }

  async function setNodePrivacy(nodeId: string, privateNode: boolean) {
    const id = String(nodeId || '').trim()
    if (!id) return
    const graphId = currentGraphId.value || 'default'
    lastError.value = null
    try {
      const result = await setNodeInstanceVisibility(id, graphId, privateNode)
      const existing = nodeConfigs.value[id]
      if (existing) {
        nodeConfigs.value = { ...nodeConfigs.value, [id]: { ...existing, private: result.private } }
      }
      await refreshNodeConfigsAndMemory()
    } catch (error: any) {
      lastError.value = String(error?.message || error)
      throw error
    }
  }

  async function clearNodeFields(nodeId: string, fields: string[]) {
    const graphId = currentGraphId.value || 'default'
    const clearFields = Array.from(new Set((fields || []).map((item) => String(item || '').trim()).filter(Boolean)))
    if (!nodeId || clearFields.length === 0) return
    lastError.value = null
    const result = await updateNodeInstanceConfig(nodeId, { clear_fields: clearFields }, graphId)
    const existing = nodeConfigs.value[nodeId]
    if (existing) {
      const next = { ...existing }
      for (const field of clearFields) delete (next as any)[field]
      nodeConfigs.value = { ...nodeConfigs.value, [nodeId]: next }
    }
    await refreshNodeConfigsAndMemory().catch(() => null)
    syncGraphSnapshot()
    await persistGraphConfig('clear_node_fields')
    return result
  }

  return {
    triggerNodeDone,
    getNodeState,
    isNodeWorking,
    isClockNode,
    isClockRunning,
    isNodeStopped,
    isNodeRunning,
    stopNodeWork,
    startClockNode,
    toggleNodeStop,
    requestMemoryRefresh,
    ensureNodeConfig,
    triggerNode,
    sendNodeMessage,
    setNodeFields,
    setNodeNote,
    setNodePrivacy,
    clearNodeFields,
  }
}
