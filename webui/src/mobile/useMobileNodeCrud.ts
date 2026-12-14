import type { Ref } from 'vue'
import {
  cloneNodeInstance,
  createNodeInstance,
  deleteNodeInstance,
  emitGraph,
  listMobileNodes,
  loadGraph,
  renameNodeInstance,
  saveGraph,
  startGraphRunner,
  updateNodeInstanceConfig,
  type GraphConfig,
  type MobileNode,
  type MobileGraph,
  type NodeInfo,
  type NodeInstanceConfig,
} from '../api'
import { createUniqueNodeId } from '../nodeId'
import { normalizeNodeNotes, removeNodeNote, setNodeNote } from '../nodeNotes'
import { renameMobileNodeDisplayName } from './mobileNodeIdentity'
import {
  normalizeGraphConfig,
  pruneOutputRoutesForNode,
  sleep,
  type MobileGraphSelection,
} from './mobileOutputRoutes'

export function useMobileNodeCrud(options: {
  selectedGraph: Ref<MobileGraph | null>
  selectedNode: Ref<MobileNode | null>
  nodes: Ref<MobileNode[]>
  graphConfig: Ref<GraphConfig | null>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  availableNodeTypes: Ref<NodeInfo[]>
  nodeTriggerInputs: Ref<Record<string, string>>
  loading: Ref<boolean>
  requireGraphSelection: () => MobileGraphSelection
  isCurrentGraphSelection: (selection: MobileGraphSelection) => boolean
  mergeNodeConfig: (nodeId: string, patch: Record<string, unknown>) => void
  applyNodes: (nextNodes: MobileNode[]) => void
  refreshNodes: () => Promise<void>
  refreshGraphConfig: () => Promise<void>
  refreshSelectedNodeConfig: () => Promise<void>
  refreshConversation: () => Promise<void>
  backToNodes: () => void
  scheduleGraphRefresh: (opts: boolean | { includeConversation?: boolean; includeGraphConfig?: boolean }) => void
  logMobileGraphEvent: (event: string, payload?: Record<string, unknown>) => void
  setError: (value: unknown) => void
}) {
  const {
    selectedGraph,
    selectedNode,
    nodes,
    graphConfig,
    nodeConfigs,
    availableNodeTypes,
    nodeTriggerInputs,
    loading,
    requireGraphSelection,
    isCurrentGraphSelection,
    mergeNodeConfig,
    applyNodes,
    refreshNodes,
    refreshGraphConfig,
    refreshSelectedNodeConfig,
    refreshConversation,
    backToNodes,
    scheduleGraphRefresh,
    logMobileGraphEvent,
    setError,
  } = options

  function mergeMobileNodeSummary(nodeId: string, patch: Partial<MobileNode>) {
    const safeNodeId = String(nodeId || '').trim()
    if (!safeNodeId) return
    nodes.value = nodes.value.map((node) => (node.id === safeNodeId ? { ...node, ...patch } : node))
    if (selectedNode.value?.id === safeNodeId) selectedNode.value = { ...selectedNode.value, ...patch }
  }

  function makeUniqueNodeId(base: string) {
    return createUniqueNodeId(base, nodes.value.map((node) => node.id))
  }

  async function persistGraphNodeList(graphId: string, mutate: (graph: GraphConfig) => GraphConfig) {
    const graph = await loadGraph(graphId)
    const next = mutate({
      ...graph,
      nodes: Array.isArray(graph.nodes) ? graph.nodes : [],
      output_routes: graph.output_routes && typeof graph.output_routes === 'object' ? graph.output_routes : {},
    })
    await saveGraph(graphId, next, { saveReason: 'mobile_node_list_change' })
    graphConfig.value = normalizeGraphConfig(next)
  }

  async function createNode(typeId: string, nodeName: string, fields: Record<string, unknown>) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const safeTypeId = String(typeId || '').trim()
    if (!graphId || !safeTypeId) throw new Error('Graph and agent type are required')
    const nodeId = makeUniqueNodeId(String(nodeName || safeTypeId).trim() || safeTypeId)
    const ui = { grid_x: nodes.value.length % 4, grid_y: Math.floor(nodes.value.length / 4) }
    setError('')
    loading.value = true
    try {
      const created = await createNodeInstance(nodeId, safeTypeId, nodeId, graphId, ui)
      const createdNodeId = String(created?.node_id || nodeId).trim() || nodeId
      if (Object.keys(fields).length) await updateNodeInstanceConfig(createdNodeId, { fields }, graphId)
      const typeInfo = availableNodeTypes.value.find((item) => item.id === safeTypeId)
      await persistGraphNodeList(graphId, (graph) => ({
        ...graph,
        nodes: [
          ...(graph.nodes || []).filter((node) => node.id !== createdNodeId),
          {
            id: createdNodeId, typeId: safeTypeId, name: createdNodeId,
            input_num: Number(typeInfo?.input_num ?? 1), output_num: Number(typeInfo?.output_num ?? 1), ui: created.ui,
            providerId: String((fields as any)?.provider_id ?? '').trim(), mode: String((fields as any)?.mode ?? '').trim(),
            web_search: (fields as any)?.web_search as any, thinking: (fields as any)?.thinking as any,
            reasoning_effort: String((fields as any)?.reasoning_effort ?? ''),
            instruction: String((fields as any)?.instruction ?? ''), systemPrompt: String((fields as any)?.system_prompt ?? ''),
            plugins: Array.isArray((fields as any)?.plugins) ? (fields as any).plugins.map(String).filter(Boolean) : [],
            tools: Array.isArray((fields as any)?.tools) ? (fields as any).tools.map(String).filter(Boolean) : [],
            mcpServers: Array.isArray((fields as any)?.mcp_servers) ? (fields as any).mcp_servers.map(String).filter(Boolean) : [],
            workingPath: String((fields as any)?.working_path ?? '').trim(),
            remoteEnabled: Boolean((fields as any)?.remote_enabled), remoteWorkerId: String((fields as any)?.remote_worker_id ?? '').trim(),
          },
        ],
      }))
      logMobileGraphEvent('node_created', { node_id: createdNodeId, node_instance_id: createdNodeId, node_type_id: safeTypeId })
      await refreshNodes()
      return createdNodeId
    } catch (e) { setError(e); throw e }
    finally { loading.value = false }
  }

  async function deleteNode(node: MobileNode) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(node?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    if (node.graph_id !== graphId) throw new Error('The agent belongs to a different project.')
    setError('')
    loading.value = true
    try {
      await deleteNodeInstance(nodeId, graphId)
      await persistGraphNodeList(graphId, (graph) => ({
        ...graph,
        nodes: (graph.nodes || []).filter((item) => item.id !== nodeId),
        node_notes: removeNodeNote(normalizeNodeNotes(graph.node_notes), nodeId),
        output_routes: pruneOutputRoutesForNode(graph.output_routes || {}, nodeId),
      }))
      logMobileGraphEvent('node_deleted', { node_id: nodeId, node_instance_id: nodeId, node_type_id: node.type_id })
      if (selectedNode.value?.id === nodeId) backToNodes()
      await refreshNodes()
    } catch (e) { setError(e); throw e }
    finally { loading.value = false }
  }

  async function waitForNodeOutputFromSummary(
    selection: MobileGraphSelection,
    nodeId: string,
    prevRunAt: string | null,
    prevMessage: string | null,
  ) {
    const deadline = Date.now() + 60_000
    while (Date.now() < deadline) {
      const nextNodes = await listMobileNodes(selection.pcId, selection.graphId)
      if (!isCurrentGraphSelection(selection)) return { status: 'deadline' as const, message: '' }
      applyNodes(nextNodes)
      const current = nextNodes.find((item) => String(item.id || '') === nodeId)
      if (!current) { await sleep(250); continue }
      const state = String(current.state || 'idle')
      if (state === 'stop') return { status: 'stopped' as const, message: '' }
      const runAt = String(current.last_run_at ?? '')
      const message = String(current.last_message ?? '')
      const busy = state === 'working' || Number(current.pending_count ?? 0) > 0
      if ((runAt && (!prevRunAt || runAt !== prevRunAt)) || (!runAt && !busy && message.trim() && message !== String(prevMessage ?? ''))) {
        return { status: 'completed' as const, message }
      }
      await sleep(250)
    }
    return { status: 'deadline' as const, message: '' }
  }

  async function triggerNode(node: MobileNode) {
    const selection = requireGraphSelection()
    const graphId = selection.graphId
    const nodeId = String(node?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    setError('')
    try {
      const input = String(nodeTriggerInputs.value[nodeId] || '')
      const prevRunAt = String(node.last_run_at ?? '')
      const prevMessage = String(node.last_message ?? '')
      await startGraphRunner(graphId).catch(() => null)
      await emitGraph(graphId, nodeId, input).catch(() => null)
      scheduleGraphRefresh(selectedNode.value?.id === nodeId)
      const waited = await waitForNodeOutputFromSummary(selection, nodeId, prevRunAt || null, prevMessage || null)
      if (waited.status === 'completed') {
        const current = nodes.value.find((item) => item.id === nodeId)
        if (current) current.last_message = waited.message
        if (selectedNode.value?.id === nodeId) selectedNode.value = { ...selectedNode.value, last_message: waited.message }
      }
      const tasks: Promise<unknown>[] = [refreshNodes(), refreshGraphConfig()]
      if (selectedNode.value?.id === nodeId) tasks.push(refreshConversation())
      await Promise.all(tasks)
    } catch (e) { setError(e); throw e }
  }

  async function copyNode(node: MobileNode) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const sourceNodeId = String(node?.id || '').trim()
    if (!graphId || !sourceNodeId) throw new Error('Graph and Agent selection are required')
    if (node.graph_id !== graphId) throw new Error('The agent belongs to a different project.')
    const newNodeId = makeUniqueNodeId(`${String(node.name || sourceNodeId).trim() || 'node'}1`)
    setError('')
    loading.value = true
    try {
      const cloned = await cloneNodeInstance(sourceNodeId, graphId, newNodeId, newNodeId, undefined, graphId)
      const clonedNodeId = String(cloned?.node_id || newNodeId).trim() || newNodeId
      const graphNode = (graphConfig.value?.nodes || []).find((item) => item.id === node.id)
      await persistGraphNodeList(graphId, (graph) => ({
        ...graph,
        node_notes: setNodeNote(normalizeNodeNotes(graph.node_notes), clonedNodeId, String(node.note || '')),
        nodes: [
          ...(graph.nodes || []).filter((item) => item.id !== clonedNodeId),
          {
            id: clonedNodeId, typeId: String(node.type_id || graphNode?.typeId || '').trim(), name: clonedNodeId,
            input_num: Number(node.input_num ?? graphNode?.input_num ?? 1), output_num: Number(node.output_num ?? graphNode?.output_num ?? 1),
            ui: cloned.ui, providerId: String(graphNode?.providerId ?? '').trim(), mode: String(graphNode?.mode ?? '').trim(),
            web_search: graphNode?.web_search, thinking: graphNode?.thinking, reasoning_effort: String(graphNode?.reasoning_effort ?? ''),
            instruction: String(graphNode?.instruction ?? ''), systemPrompt: String(graphNode?.systemPrompt ?? ''),
            plugins: Array.isArray(graphNode?.plugins) ? graphNode.plugins.map(String).filter(Boolean) : [],
            tools: Array.isArray(graphNode?.tools) ? graphNode.tools.map(String).filter(Boolean) : [],
            mcpServers: Array.isArray(graphNode?.mcpServers) ? graphNode.mcpServers.map(String).filter(Boolean) : [],
            workingPath: String(graphNode?.workingPath ?? '').trim(),
            remoteEnabled: Boolean(graphNode?.remoteEnabled), remoteWorkerId: String(graphNode?.remoteWorkerId ?? '').trim(),
          },
        ],
      }))
      logMobileGraphEvent('node_cloned', { source_node_id: sourceNodeId, node_id: clonedNodeId, node_instance_id: clonedNodeId, node_type_id: node.type_id })
      await Promise.all([refreshNodes(), refreshGraphConfig()])
      return clonedNodeId
    } catch (e) { setError(e); throw e }
    finally { loading.value = false }
  }

  async function setSelectedNodeFields(fields: Record<string, unknown>, opts: { emitEvent?: boolean } = {}) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    const result = await updateNodeInstanceConfig(nodeId, { fields }, graphId)
    if (result?.after && typeof result.after === 'object') mergeNodeConfig(nodeId, result.after)
    const summaryPatch: Partial<MobileNode> = {}
    if (Object.prototype.hasOwnProperty.call(fields, 'goal')) summaryPatch.goal = String(fields.goal || '')
    if (Object.prototype.hasOwnProperty.call(fields, 'goal_state')) {
      summaryPatch.goal_state = fields.goal_state && typeof fields.goal_state === 'object' ? (fields.goal_state as Record<string, unknown>) : null
    }
    if (Object.keys(summaryPatch).length) mergeMobileNodeSummary(nodeId, summaryPatch)
    if (opts.emitEvent !== false) {
      logMobileGraphEvent('node_config_updated', { node_id: nodeId, node_instance_id: nodeId, changed_fields: Object.keys(fields || {}) })
    }
  }

  async function setSelectedNodeNote(note: string) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    if (selectedNode.value?.readonly) throw new Error('Readonly agents cannot be modified')
    const graph = graphConfig.value || normalizeGraphConfig(await loadGraph(graphId))
    const notes = normalizeNodeNotes(graph.node_notes)
    const nextNote = String(note || '').trim()
    if (String(notes[nodeId] || '').trim() === nextNote) { mergeMobileNodeSummary(nodeId, { note: nextNote }); return }
    const next = normalizeGraphConfig({ ...graph, node_notes: setNodeNote(notes, nodeId, nextNote) })
    await saveGraph(graphId, next, { saveReason: 'mobile_set_node_note' })
    graphConfig.value = next
    mergeMobileNodeSummary(nodeId, { note: nextNote })
    logMobileGraphEvent('graph_save_api', { reason: 'mobile_set_node_note', node_id: nodeId, node_instance_id: nodeId })
  }

  async function clearSelectedNodeFields(fields: string[]) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    await updateNodeInstanceConfig(nodeId, { clear_fields: fields }, graphId)
    const existing = nodeConfigs.value[nodeId]
    if (existing) {
      const next = { ...existing }
      for (const field of fields) delete (next as any)[field]
      nodeConfigs.value = { ...nodeConfigs.value, [nodeId]: next }
    }
    const summaryPatch: Partial<MobileNode> = {}
    if (fields.includes('goal')) summaryPatch.goal = ''
    if (fields.includes('goal_state')) summaryPatch.goal_state = null
    if (Object.keys(summaryPatch).length) mergeMobileNodeSummary(nodeId, summaryPatch)
    logMobileGraphEvent('node_config_updated', { node_id: nodeId, node_instance_id: nodeId, cleared_fields: fields })
  }

  async function renameSelectedNode(name: string) {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    const nextName = String(name || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    if (!nextName) throw new Error('Agent name is required')
    if (String(selectedNode.value?.name || nodeId).trim() === nextName) return
    const result = await renameNodeInstance(nodeId, graphId, nextName)
    if (selectedGraph.value?.id !== graphId) return
    const renamed = renameMobileNodeDisplayName(
      { nodes: nodes.value, selectedNode: selectedNode.value, nodeConfigs: nodeConfigs.value, graphConfig: graphConfig.value },
      nodeId,
      result.DisplayName,
    )
    nodes.value = renamed.nodes
    selectedNode.value = renamed.selectedNode
    nodeConfigs.value = renamed.nodeConfigs
    graphConfig.value = renamed.graphConfig
    await Promise.all([refreshNodes(), refreshSelectedNodeConfig()])
  }

  return {
    createNode,
    deleteNode,
    triggerNode,
    copyNode,
    setSelectedNodeFields,
    setSelectedNodeNote,
    clearSelectedNodeFields,
    renameSelectedNode,
  }
}
