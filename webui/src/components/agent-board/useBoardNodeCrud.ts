import type { Ref } from 'vue'
import {
  cloneNodeInstance,
  createNodeFromAgentProfile,
  createNodeInstance,
  deleteNodeInstance,
  renameNodeInstance,
  updateNodeInstanceConfig,
  type AgentProfile,
  type NodeInfo,
  type NodeInstanceConfig,
  type NodeInstanceState,
} from '../../api'
import { resolveDroppedPaths } from '../../composables/droppedPaths'
import { recordDeletionUndo } from '../../composables/useDeletionUndo'
import { createUniqueNodeId } from '../../nodeId'
import { removeNodeNote, setNodeNote as updateNodeNoteMap } from '../../nodeNotes'
import { createClonedNodeCard } from './boardClipboard'
import { appendUniqueBoardAttachment, isBoardFileDropEvent } from './boardFiles'
import {
  boardPointToGridPosition,
  findAvailableGridOrigin,
  occupiedGridCellKeys,
  sanitizeNodeGridUi,
  type BoardLayoutDefaults,
  type NodeGridPosition,
  type BoardGridSettings,
} from './boardGrid'
import {
  normalizePortCount,
  normalizeSwitch,
  type BoardNodePlacement,
} from './boardModel'
import { removeBoardNodeRuntimeState, renameBoardNodeDisplayName } from './boardNodeIdentity'
import type { LinkItem, NodeCard, NodeRunState } from './context'

export function useBoardNodeCrud(options: {
  currentGraphId: Ref<string | null>
  selectedNodeId: Ref<string | null>
  selectedItemIds: Ref<string[]>
  memoryMode: Ref<string>
  lastError: Ref<string | null>
  availableNodes: Ref<NodeInfo[]>
  nodes: Ref<NodeCard[]>
  links: Ref<LinkItem[]>
  nodeNotes: Ref<Record<string, string>>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  nodeStates: Ref<Record<string, NodeInstanceState>>
  nodeRuns: Ref<Record<string, NodeRunState>>
  nodeDonePulse: Ref<Record<string, number>>
  nodeEditorAttachments: Ref<Array<{ path: string; name: string }>>
  renamingNodeId: Ref<string | null>
  dragHoverTargetId: Ref<string | null>
  gridSettings: Ref<BoardGridSettings>
  boardLayoutDefaults: Ref<BoardLayoutDefaults>
  getItemPosition: (id: string) => NodeGridPosition | null
  selectNode: (id: string) => void
  ensureNodeConfig: (nodeId: string) => Promise<void>
  refreshNodeConfig: (nodeId: string) => Promise<unknown>
  refreshNodeConfigsAndMemory: () => Promise<unknown>
  refreshGraphLinks: () => Promise<void>
  resetNodeConfigWatermark: () => void
  refreshGroups: () => Promise<void>
  syncGraphSnapshot: () => void
  persistGraphConfig: (reason: string) => Promise<void>
  onNodeConversationOpened?: () => void
}) {
  const {
    currentGraphId,
    selectedNodeId,
    selectedItemIds,
    memoryMode,
    lastError,
    availableNodes,
    nodes,
    links,
    nodeNotes,
    nodeConfigs,
    nodeStates,
    nodeRuns,
    nodeDonePulse,
    nodeEditorAttachments,
    renamingNodeId,
    dragHoverTargetId,
    gridSettings,
    boardLayoutDefaults,
    getItemPosition,
    selectNode,
    ensureNodeConfig,
    refreshNodeConfig,
    refreshNodeConfigsAndMemory,
    refreshGraphLinks,
    resetNodeConfigWatermark,
    refreshGroups,
    syncGraphSnapshot,
    persistGraphConfig,
    onNodeConversationOpened,
  } = options

  function makeUniqueId(base: string, excludeId = '') {
    return createUniqueNodeId(base, nodes.value.map((node) => node.id), excludeId)
  }

  function resolveNodePlacement(placement: BoardNodePlacement) {
    const preferred = placement.kind === 'fixed'
      ? boardPointToGridPosition(placement.point, gridSettings.value)
      : selectedItemIds.value
          .map((id) => getItemPosition(id))
          .find((position): position is NodeGridPosition => !!position)
    const desired = placement.kind === 'selection-anchor' && preferred
      ? { grid_x: preferred.grid_x + 1, grid_y: preferred.grid_y }
      : preferred
    return findAvailableGridOrigin(
      occupiedGridCellKeys(nodes.value, gridSettings.value),
      { width: boardLayoutDefaults.value.nodeWidth, height: boardLayoutDefaults.value.nodeHeight },
      gridSettings.value,
      desired,
    )
  }

  async function createNodeOnBoard(
    typeId: string,
    nodeName: string,
    fields: Record<string, unknown> | undefined,
    placement: BoardNodePlacement,
    profile?: AgentProfile,
  ) {
    const safeTypeId = String(typeId || '').trim()
    if (!safeTypeId) return null
    const requestedNodeId = makeUniqueId(String(nodeName || safeTypeId).trim() || safeTypeId)
    const graphId = currentGraphId.value || 'default'
    const requestedUi = sanitizeNodeGridUi({
      ...resolveNodePlacement(placement),
      width: boardLayoutDefaults.value.nodeWidth,
      height: boardLayoutDefaults.value.nodeHeight,
    })
    const created = profile
      ? await createNodeFromAgentProfile(profile.id, {
          graph_id: graphId,
          node_id: requestedNodeId,
          name: requestedNodeId,
          ui: requestedUi,
        })
      : await createNodeInstance(requestedNodeId, safeTypeId, requestedNodeId, graphId, requestedUi)
    const ui = sanitizeNodeGridUi(created.ui)
    const nodeId = String(created?.node_id || requestedNodeId).trim() || requestedNodeId
    if (nodeId !== requestedNodeId && nodes.value.some((node) => node.id === nodeId)) {
      const message = `Node id collision after creation: ${nodeId}`
      lastError.value = message
      throw new Error(message)
    }
    if (!profile && fields && Object.keys(fields).length) {
      await updateNodeInstanceConfig(nodeId, { fields }, graphId)
    }
    const available = availableNodes.value.find((item) => item.id === safeTypeId)
    nodes.value.push({
      id: nodeId,
      typeId: safeTypeId,
      name: nodeId,
      inputNum: normalizePortCount((available as any)?.input_num, 1),
      outputNum: normalizePortCount((available as any)?.output_num, 1),
      ui,
      last_message: null,
      lastRuntimeEvent: null,
      runtimeEvents: [],
      providerId: String((fields as any)?.provider_id ?? '').trim(),
      mode: String((fields as any)?.mode ?? '').trim(),
      webSearch: normalizeSwitch((fields as any)?.web_search, 'disabled'),
      thinking: normalizeSwitch((fields as any)?.thinking, 'disabled'),
      reasoningEffort: (fields as any)?.reasoning_effort ?? 'high',
      instruction: String((fields as any)?.instruction ?? ''),
      systemPrompt: String((fields as any)?.system_prompt ?? ''),
      plugins: Array.isArray((fields as any)?.plugins) ? (fields as any).plugins.map(String).filter(Boolean) : [],
      tools: Array.isArray((fields as any)?.tools) ? (fields as any).tools.map(String).filter(Boolean) : [],
      mcpServers: Array.isArray((fields as any)?.mcp_servers) ? (fields as any).mcp_servers.map(String).filter(Boolean) : [],
      workingPath: String((fields as any)?.working_path ?? '').trim(),
      remoteEnabled: Boolean((fields as any)?.remote_enabled),
      remoteWorkerId: String((fields as any)?.remote_worker_id ?? '').trim(),
    })
    selectedItemIds.value = [nodeId]
    selectedNodeId.value = nodeId
    syncGraphSnapshot()
    await persistGraphConfig('create_node_from_palette')
    refreshNodeConfigsAndMemory().catch(() => null)
    ensureNodeConfig(nodeId).catch(() => null)
    return nodeId
  }

  async function createNodeFromType(
    typeId: string,
    name: string,
    fields: Record<string, unknown> | undefined,
    placement: BoardNodePlacement,
  ) {
    const graphId = currentGraphId.value || 'default'
    const nodeId = await createNodeOnBoard(typeId, name, fields, placement)
    if (nodeId && (currentGraphId.value || 'default') === graphId && selectedNodeId.value === nodeId) {
      memoryMode.value = 'agent'
      onNodeConversationOpened?.()
    }
    return nodeId
  }

  async function createNodeFromPalette(typeId: string, nodeName: string, fields?: Record<string, unknown>) {
    return createNodeFromType(typeId, nodeName, fields, { kind: 'selection-anchor' })
  }

  async function createNodeAtPosition(
    typeId: string,
    nodeName: string,
    point: { x: number; y: number },
    fields?: Record<string, unknown>,
  ) {
    return createNodeFromType(typeId, nodeName, fields, { kind: 'fixed', point })
  }

  async function renameNodeCard(itemId: string, nextName: string) {
    const displayName = nextName.trim()
    if (!displayName || !nodes.value.some((item) => item.id === itemId)) return
    const graphId = currentGraphId.value || 'default'
    lastError.value = null
    try {
      const result = await renameNodeInstance(itemId, graphId, displayName)
      if ((currentGraphId.value || 'default') !== graphId) return
      renameBoardNodeDisplayName({ nodeId: itemId, displayName: result.DisplayName, nodes, nodeConfigs })
      syncGraphSnapshot()
    } catch (error) {
      lastError.value = error instanceof Error ? error.message : String(error)
      throw error
    }
  }

  async function duplicateNodeCard(nodeId: string) {
    const sourceNodeId = String(nodeId || '').trim()
    const sourceNode = nodes.value.find((node) => node.id === sourceNodeId)
    if (!sourceNode) return null
    lastError.value = null
    try {
      const targetGraphId = currentGraphId.value || 'default'
      const targetId = makeUniqueId(`${String(sourceNode.name || sourceNodeId).trim()}1`)
      const cloned = await cloneNodeInstance(sourceNodeId, targetGraphId, targetId, sourceNode.name, undefined, targetGraphId)
      const targetNode = createClonedNodeCard(sourceNode, targetId, cloned.ui)
      nodes.value.push(targetNode)
      nodeNotes.value = updateNodeNoteMap(nodeNotes.value, targetId, nodeNotes.value[sourceNodeId] || '')
      syncGraphSnapshot()
      await persistGraphConfig('duplicate_node_card')
      refreshNodeConfigsAndMemory().catch(() => null)
      return targetId
    } catch (error: any) {
      lastError.value = String(error?.message || error)
      throw error
    }
  }

  function startNodeRename(nodeId: string) {
    const safeNodeId = String(nodeId || '').trim()
    if (safeNodeId && nodes.value.some((item) => item.id === safeNodeId)) renamingNodeId.value = safeNodeId
  }

  function finishNodeRename(nodeId: string) {
    if (renamingNodeId.value === nodeId) renamingNodeId.value = null
  }

  async function deleteNodeCard(nodeId: string, graphId: string) {
    lastError.value = null
    try {
      const result = await deleteNodeInstance(nodeId, graphId)
      recordDeletionUndo(result.undo_token ? { token: result.undo_token, kind: 'delete_node', label: `node ${nodeId}` } : null)
    } catch (e: any) {
      lastError.value = String(e?.message || e)
      if ((currentGraphId.value || 'default') === graphId) await refreshNodeConfigsAndMemory().catch(() => null)
      throw e
    }
    if ((currentGraphId.value || 'default') !== graphId) return
    resetNodeConfigWatermark()
    links.value = links.value.filter((link) => link.from.node !== nodeId && link.to.node !== nodeId)
    const nextConfigs = { ...nodeConfigs.value }
    delete nextConfigs[nodeId]
    nodeConfigs.value = nextConfigs
    const confirmedIndex = nodes.value.findIndex((node) => node.id === nodeId)
    if (confirmedIndex !== -1) nodes.value.splice(confirmedIndex, 1)
    nodeNotes.value = removeNodeNote(nodeNotes.value, nodeId)
    selectedItemIds.value = selectedItemIds.value.filter((id) => id !== nodeId)
    if (selectedNodeId.value === nodeId) selectedNodeId.value = null
    removeBoardNodeRuntimeState({ nodeId, nodeStates, nodeDonePulse, nodeRuns })
    syncGraphSnapshot()
    await Promise.all([refreshNodeConfigsAndMemory(), refreshGraphLinks(), refreshGroups()])
  }

  function appendNodeEditorAttachment(path: string, name = '') {
    appendUniqueBoardAttachment(nodeEditorAttachments.value, path, name)
  }

  function onNodePaletteDragStart(_node: NodeInfo, event: DragEvent) {
    if (event.dataTransfer) event.dataTransfer.effectAllowed = 'none'
  }

  function onBoardDragOver(event: DragEvent) {
    event.preventDefault()
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
    if (isBoardFileDropEvent(event)) dragHoverTargetId.value = null
  }

  function onNodeCardDragOver(id: string, event: DragEvent) {
    if (!isBoardFileDropEvent(event)) return
    event.preventDefault()
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
    dragHoverTargetId.value = String(id || '').trim() || null
  }

  async function onNodeCardDrop(nodeId: string, event: DragEvent) {
    const id = String(nodeId || '').trim()
    dragHoverTargetId.value = null
    if (!id || !isBoardFileDropEvent(event)) return
    event.preventDefault()
    lastError.value = null
    try {
      const droppedItems = await resolveDroppedPaths(event, `board-node-drop-${id}-${Date.now()}`)
      if (!droppedItems.length) return
      for (const item of droppedItems) appendNodeEditorAttachment(item.path, item.name)
      if (nodes.value.some((node) => node.id === id)) {
        selectNode(id)
        refreshNodeConfig(id).catch(() => null)
      }
    } catch (e: any) {
      lastError.value = String(e?.message || e)
    }
  }

  function onBoardDrop(_event: DragEvent) {
    dragHoverTargetId.value = null
  }

  return {
    makeUniqueId,
    createNodeOnBoard,
    createNodeFromPalette,
    createNodeAtPosition,
    renameNodeCard,
    duplicateNodeCard,
    startNodeRename,
    finishNodeRename,
    deleteNodeCard,
    onNodePaletteDragStart,
    onBoardDragOver,
    onNodeCardDragOver,
    onNodeCardDrop,
    onBoardDrop,
  }
}
