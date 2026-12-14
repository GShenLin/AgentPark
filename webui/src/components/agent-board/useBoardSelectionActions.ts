import { nextTick, type Ref } from 'vue'
import { openNodeInstanceWorkFolder, type NodeInstanceConfig } from '../../api'
import type { GraphNodeFocusRequest } from '../../composables/useGlobalState'
import { t } from '../../i18n'
import { beginNodeOpenTrace, nodeOpenMarker } from '../../nodeOpenDiagnostics'
import type { ConversationSessionRequest, NodeCard, SelectAndFocusNodeOptions } from './context'

export function useBoardSelectionActions(options: {
  currentGraphId: Ref<string | null>
  selectedNodeId: Ref<string | null>
  selectedItemIds: Ref<string[]>
  memoryMode: Ref<string>
  lastError: Ref<string | null>
  nodeSettingsRequest: Ref<{ id: string; nonce: number } | null>
  graphNodeFocusRequest: Ref<GraphNodeFocusRequest | null>
  conversationSessionRequest: Ref<ConversationSessionRequest | null>
  selectedNodeWorkingPath: Ref<string>
  selectedNodeWorkingPathRevision: Ref<number>
  nodes: Ref<NodeCard[]>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  focusNodeInViewport: (nodeId: string) => Promise<boolean>
  refreshNodeConfig: (nodeId: string) => Promise<unknown>
  refreshNodeConfigsAndMemory: () => Promise<unknown>
  onNodeConversationOpened?: () => void
}) {
  const {
    currentGraphId,
    selectedNodeId,
    selectedItemIds,
    memoryMode,
    lastError,
    nodeSettingsRequest,
    graphNodeFocusRequest,
    conversationSessionRequest,
    selectedNodeWorkingPath,
    selectedNodeWorkingPathRevision,
    nodes,
    nodeConfigs,
    focusNodeInViewport,
    refreshNodeConfig,
    refreshNodeConfigsAndMemory,
    onNodeConversationOpened,
  } = options

  let nodePresentationVersion = 0

  function nodeWorkingPath(nodeId: string) {
    const id = String(nodeId || '').trim()
    if (!id) return ''
    const fromConfig = String((nodeConfigs.value as any)?.[id]?.working_path ?? '').trim()
    if (fromConfig) return fromConfig
    return String(nodes.value.find((item) => item.id === id)?.workingPath ?? '').trim()
  }

  function syncSelectedNodeWorkingPath(nodeId = selectedNodeId.value || '') {
    selectedNodeWorkingPath.value = nodeWorkingPath(String(nodeId || ''))
    selectedNodeWorkingPathRevision.value += 1
  }

  function applyNodeSelection(id: string) {
    nodeSettingsRequest.value = null
    conversationSessionRequest.value = null
    beginNodeOpenTrace(currentGraphId.value || 'default', id)
    selectedNodeId.value = id
    selectedItemIds.value = [id]
    syncSelectedNodeWorkingPath(id)
  }

  function selectNode(id: string) {
    nodePresentationVersion += 1
    applyNodeSelection(id)
    memoryMode.value = 'agent'
  }

  const waitForViewportPaint = () =>
    new Promise<void>((resolve) => window.requestAnimationFrame(() => window.requestAnimationFrame(() => resolve())))

  async function selectAndFocusNode(id: string, selection: SelectAndFocusNodeOptions = {}) {
    const nodeId = String(id || '').trim()
    if (!nodeId || !nodes.value.some((node) => node.id === nodeId)) return false
    const presentationVersion = ++nodePresentationVersion
    const selectionGraphId = currentGraphId.value || 'default'
    applyNodeSelection(nodeId)
    const markOpen = nodeOpenMarker(selectionGraphId, nodeId)
    const presentationStarted = performance.now()
    memoryMode.value = 'graph'
    await nextTick()
    markOpen?.('board_selection_flush', { elapsed_ms: performance.now() - presentationStarted })
    const refreshPromise = selection.refreshConfig === true ? refreshNodeConfig(nodeId).catch(() => null) : Promise.resolve()
    const shouldFocus = selection.focusViewport !== false
    const focused = shouldFocus ? await focusNodeInViewport(nodeId) : false
    markOpen?.('board_focus', { elapsed_ms: performance.now() - presentationStarted, focused: Number(focused) })
    if (shouldFocus && focused) await waitForViewportPaint()
    if (
      presentationVersion === nodePresentationVersion &&
      selectedNodeId.value === nodeId &&
      (currentGraphId.value || 'default') === selectionGraphId &&
      memoryMode.value === 'graph'
    ) {
      if (selection.sessionId) conversationSessionRequest.value = { graphId: selectionGraphId, nodeId, id: selection.sessionId }
      memoryMode.value = 'agent'
      onNodeConversationOpened?.()
      markOpen?.('memory_shown', { elapsed_ms: performance.now() - presentationStarted })
    }
    await refreshPromise
    return focused
  }

  function openGraphPanel() {
    nodePresentationVersion += 1
    conversationSessionRequest.value = null
    nodeSettingsRequest.value = null
    memoryMode.value = 'graph'
  }

  function openNodeSettings(id: string) {
    const targetId = String(id || '').trim()
    if (!targetId || !nodes.value.some((node) => node.id === targetId)) return
    openGraphPanel()
    applyNodeSelection(targetId)
    nodeSettingsRequest.value = { id: targetId, nonce: Date.now() }
    void refreshNodeConfig(targetId).catch((error: unknown) => {
      lastError.value = error instanceof Error ? error.message : String(error)
    })
  }

  async function focusGraphNode(request: GraphNodeFocusRequest) {
    const graphId = String(request.graphId || '').trim()
    const nodeId = String(request.nodeId || '').trim()
    if (!graphId || !nodeId || (currentGraphId.value || 'default') !== graphId) return
    if (!nodes.value.some((node) => node.id === nodeId)) await refreshNodeConfigsAndMemory().catch(() => null)
    if (graphNodeFocusRequest.value !== request || (currentGraphId.value || 'default') !== graphId) return
    graphNodeFocusRequest.value = null
    if (!nodes.value.some((node) => node.id === nodeId)) {
      lastError.value = `Node not found in graph "${graphId}": ${nodeId}`
      return
    }
    if (request.settings) {
      openNodeSettings(nodeId)
      await focusNodeInViewport(nodeId)
    } else {
      await selectAndFocusNode(nodeId, { sessionId: request.sessionId })
    }
  }

  async function openWorkFolder(id: string) {
    const targetId = String(id || '').trim()
    if (!targetId || !nodes.value.some((node) => node.id === targetId)) return
    selectNode(targetId)
    lastError.value = null
    try {
      await openNodeInstanceWorkFolder(targetId, currentGraphId.value || 'default')
    } catch (e: any) {
      const message = t('nodeUi.openWorkFolderFailed', { error: String(e?.message || e) })
      lastError.value = message
      throw new Error(message)
    }
  }

  function openEmptyBoardPanel() {
    nodePresentationVersion += 1
    selectedNodeId.value = null
    selectedItemIds.value = []
    memoryMode.value = 'graph'
    selectedNodeWorkingPath.value = ''
    selectedNodeWorkingPathRevision.value += 1
  }

  return {
    syncSelectedNodeWorkingPath,
    selectNode,
    selectAndFocusNode,
    focusGraphNode,
    openGraphPanel,
    openNodeSettings,
    openWorkFolder,
    openEmptyBoardPanel,
  }
}
