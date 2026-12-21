import { computed, onBeforeUnmount, onMounted, ref, watch, type Ref } from 'vue'
import {
  listNodes,
  loadGraph,
  saveGraph,
  startGraphRunner,
  type GraphConfig,
  type NodeInfo,
  type NodeInstanceConfig,
  type NodeInstanceState,
} from '../../api'
import { useGlobalState } from '../../composables/useGlobalState'
import { useBoardGroups } from '../../groups/useBoardGroups'
import { normalizeNodeNotes } from '../../nodeNotes'
import type { BoardPosition } from './boardDragState'
import { createBoardGraphPersistence } from './boardGraphPersistence'
import { boardGridSettingsFromDefaults, normalizeBoardLayoutDefaults, type BoardLayoutDefaults } from './boardGrid'
import { NODE_CARD_DEFAULT_HEIGHT, NODE_CARD_DEFAULT_WIDTH, normalizeGraphLinks, previewMessage } from './boardModel'
import { createBoardNodeConfigRefresh } from './boardNodeConfigRefresh'
import { createBoardRuntimeRefresh } from './boardRuntimeRefresh'
import type {
  AgentBoardContext,
  ConversationSessionRequest,
  DragSession,
  LinkItem,
  LinkSession,
  NodeCard,
  NodeRunState,
} from './context'
import { useBoardClipboard } from './useBoardClipboard'
import { useBoardGraphLinks } from './useBoardGraphLinks'
import { useBoardNodeCrud } from './useBoardNodeCrud'
import { useBoardNodeExecution } from './useBoardNodeExecution'
import { useBoardSelectionActions } from './useBoardSelectionActions'
import { useBoardSelectionAndDrag } from './useBoardSelectionAndDrag'
import { useBoardViewport } from './useBoardViewport'

export function useAgentBoard(options: {
  ready?: Ref<boolean>
  initialNodes?: NodeInfo[]
  boardLayoutDefaults?: unknown
  onNodeConversationOpened?: () => void
  /** Only the active Board, with no conversation open, owns node clipboard shortcuts. */
  clipboardShortcuts?: boolean | (() => boolean)
} = {}): AgentBoardContext {
  const {
    selectedNodeId, lastError, memoryMode, memoryRefreshRequest, graphSnapshot, graphLoadRequest,
    graphNodeFocusRequest, currentGraphId, currentGraphName, currentGraphWorkingPath, nodeSettingsRequest,
    nodeEditorAttachments, nodeTriggerInputs, nodeGraphDrag, nodeGraphDropTargetId, nodeGraphMoveRequest, nodeGraphMoveInProgress,
  } = useGlobalState()

  const boardRef = ref<HTMLElement | null>(null)
  const renamingNodeId = ref<string | null>(null)
  const boardLayoutDefaults = ref<BoardLayoutDefaults>(normalizeBoardLayoutDefaults(options.boardLayoutDefaults))
  const gridSettings = ref(boardGridSettingsFromDefaults(boardLayoutDefaults.value))
  const selectionRect = ref<{ x: number; y: number; width: number; height: number } | null>(null)
  const suppressClickUntil = ref(0)
  const selectedItemIds = ref<string[]>([])
  const conversationSessionRequest = ref<ConversationSessionRequest | null>(null)
  const activeDragItemIds = new Set<string>()
  const pendingUiPositions = new Map<string, BoardPosition>()

  const availableNodes = ref<NodeInfo[]>([])
  const nodes = ref<NodeCard[]>([])
  const links = ref<LinkItem[]>([])
  const nodeNotes = ref<Record<string, string>>({})
  const nodeConfigs = ref<Record<string, NodeInstanceConfig>>({})
  const groups = useBoardGroups({
    graphId: currentGraphId, nodes, selectedIds: selectedItemIds, grid: gridSettings, ready: options.ready, lastError, board: boardRef,
  })
  const viewport = useBoardViewport({
    board: boardRef, nodes, grid: gridSettings,
    groupBounds: () => groups.groups.value.flatMap(group => group.bounds ? [group.bounds] : []),
  })
  const linkSession = ref<LinkSession | null>(null)
  const dragSession = ref<DragSession>(null)
  const dragHoverTargetId = ref<string | null>(null)
  const nodeRuns = ref<Record<string, NodeRunState>>({})
  const nodeStates = ref<Record<string, NodeInstanceState>>({})
  const nodeUnread = computed<Record<string, boolean>>(() => {
    const result: Record<string, boolean> = {}
    for (const [nodeId, cfg] of Object.entries(nodeConfigs.value)) {
      if (cfg?.has_unread_session) result[nodeId] = true
    }
    return result
  })
  const nodeDonePulse = ref<Record<string, number>>({})
  const selectedNodeWorkingPath = ref('')
  const selectedNodeWorkingPathRevision = ref(0)
  const linkFlows = ref<{ id: string; linkId: string }[]>([])
  const LINK_FLOW_DURATION_MS = 1200
  const LINK_FLOW_BUBBLES = [0, 0.14, 0.28, 0.42, 0.56]

  const graphPersistence = createBoardGraphPersistence({
    graphSnapshot, lastError, currentGraphId, currentGraphName, currentGraphWorkingPath,
    nodes, nodeNotes, links, gridSettings, saveGraph,
  })
  const syncGraphSnapshot = () => graphPersistence.syncSnapshot()
  const persistGraphConfig = (reason = 'unknown') => graphPersistence.persist(reason)
  const getItemPosition = (id: string) => {
    const node = nodes.value.find((n) => n.id === id)
    return node?.ui ? { grid_x: node.ui.grid_x, grid_y: node.ui.grid_y } : null
  }

  let clearPendingUiPositionRef: (itemId: string, reason: string) => void = () => {}
  let triggerNodeDoneRef: (nodeId: string) => void = () => {}
  let requestMemoryRefreshRef: () => void = () => {}
  let syncWorkingPathRef: (nodeId?: string) => void = () => {}

  const nodeConfigRefresh = createBoardNodeConfigRefresh({
    currentGraphId, selectedNodeId, nodes, nodeConfigs, nodeStates, nodeRuns, activeDragItemIds, pendingUiPositions,
    getItemPosition,
    clearPendingUiPosition: (itemId, reason) => clearPendingUiPositionRef(itemId, reason),
    triggerNodeDone: (nodeId) => triggerNodeDoneRef(nodeId),
    syncSelectedNodeWorkingPath: (id) => syncWorkingPathRef(id),
    requestMemoryRefresh: () => requestMemoryRefreshRef(),
  })
  const { applyNodeRuntimeEvent, refreshNodeConfig, refreshNodeConfigs, refreshNodeConfigsAndMemory, resetNodeConfigWatermark } = nodeConfigRefresh

  async function refreshGraphLinks() {
    const graphId = currentGraphId.value || 'default'
    const config = await loadGraph(graphId)
    if ((currentGraphId.value || 'default') !== graphId || !config || config.unchanged) return
    links.value = normalizeGraphLinks(config.output_routes || {})
    nodeNotes.value = normalizeNodeNotes(config.node_notes)
    syncGraphSnapshot()
    if (graphSnapshot.value && Number(config.version || 0) > 0) {
      graphSnapshot.value = { ...graphSnapshot.value, version: Number(config.version || 0) }
    }
  }

  const { startGraphEventStream, stopGraphEventStream } = createBoardRuntimeRefresh({
    currentGraphId, applyNodeRuntimeEvent, refreshNodeConfigs, refreshGraphLinks,
  })

  const selectionActions = useBoardSelectionActions({
    currentGraphId, selectedNodeId, selectedItemIds, memoryMode, lastError,
    nodeSettingsRequest, graphNodeFocusRequest, conversationSessionRequest,
    selectedNodeWorkingPath, selectedNodeWorkingPathRevision, nodes, nodeConfigs,
    focusNodeInViewport: viewport.focusNode, refreshNodeConfig, refreshNodeConfigsAndMemory,
    onNodeConversationOpened: options.onNodeConversationOpened,
  })
  syncWorkingPathRef = selectionActions.syncSelectedNodeWorkingPath

  const graphLinks = useBoardGraphLinks({
    nodes, links, linkSession, gridSettings, lastError,
    getCanvasPoint: (event) => viewport.pointAt(event.clientX, event.clientY),
    syncGraphSnapshot, persistGraphConfig,
  })

  const execution = useBoardNodeExecution({
    currentGraphId, selectedNodeId, memoryMode, memoryRefreshRequest, nodeTriggerInputs, lastError,
    nodes, nodeNotes, nodeConfigs, nodeStates, nodeRuns, nodeDonePulse,
    syncSelectedNodeWorkingPath: selectionActions.syncSelectedNodeWorkingPath,
    refreshNodeConfigsAndMemory,
    pruneInvalidLinksForNode: graphLinks.pruneInvalidLinksForNode,
    syncGraphSnapshot, persistGraphConfig,
  })
  triggerNodeDoneRef = execution.triggerNodeDone
  requestMemoryRefreshRef = execution.requestMemoryRefresh

  const selectionAndDrag = useBoardSelectionAndDrag({
    cardWidth: NODE_CARD_DEFAULT_WIDTH, cardHeight: NODE_CARD_DEFAULT_HEIGHT,
    currentGraphId, selectedNodeId, selectedItemIds, selectionRect, suppressClickUntil, lastError,
    nodes, nodeConfigs, dragSession, dragHoverTargetId, boardLayoutDefaults, gridSettings, canvasScale: viewport.scale,
    activeDragItemIds, pendingUiPositions, nodeGraphDrag, nodeGraphDropTargetId, nodeGraphMoveRequest, nodeGraphMoveInProgress,
    startPan: viewport.startPan,
    getCanvasPoint: (event) => viewport.pointAt(event.clientX, event.clientY),
    cancelBoardViewportScroll: viewport.cancelScroll,
    openGroupAt: (point) => groups.openAt(point),
    afterGroupNodeDrop: (itemIds) => groups.afterNodeDrop(itemIds),
    syncGraphSnapshot, persistGraphConfig,
    detachLinks: graphLinks.detachLinks,
    openEmptyBoardPanel: selectionActions.openEmptyBoardPanel,
    selectNode: selectionActions.selectNode,
    selectAndFocusNode: selectionActions.selectAndFocusNode,
    sendNodeMessage: execution.sendNodeMessage,
  })
  clearPendingUiPositionRef = selectionAndDrag.clearPendingUiPosition

  const crud = useBoardNodeCrud({
    currentGraphId, selectedNodeId, selectedItemIds, memoryMode, lastError,
    availableNodes, nodes, links, nodeNotes, nodeConfigs, nodeStates, nodeRuns, nodeDonePulse,
    nodeEditorAttachments, renamingNodeId, dragHoverTargetId, gridSettings, boardLayoutDefaults,
    getItemPosition, selectNode: selectionActions.selectNode,
    ensureNodeConfig: execution.ensureNodeConfig,
    refreshNodeConfig, refreshNodeConfigsAndMemory, refreshGraphLinks, resetNodeConfigWatermark,
    refreshGroups: () => groups.refresh(),
    syncGraphSnapshot, persistGraphConfig, onNodeConversationOpened: options.onNodeConversationOpened,
  })

  const clipboard = useBoardClipboard({
    currentGraphId, nodes, links, nodeNotes, gridSettings, selectedItemIds, lastError,
    clipboardShortcuts: options.clipboardShortcuts,
    viewportPointAt: (x, y) => viewport.pointAt(x, y),
    makeUniqueId: crud.makeUniqueId, createNodeOnBoard: crud.createNodeOnBoard,
    selectNode: selectionActions.selectNode, focusNodeInViewport: viewport.focusNode,
    sendNodeMessage: execution.sendNodeMessage, syncGraphSnapshot, persistGraphConfig, refreshNodeConfigsAndMemory,
  })

  let boardMounted = false
  let boardInitialized = false
  let graphLoadVersion = 0

  async function loadBoardGraph(config: GraphConfig) {
    const version = ++graphLoadVersion
    const graphId = currentGraphId.value
    viewport.resetForGraph()
    graphSnapshot.value = { ...config }
    gridSettings.value = boardGridSettingsFromDefaults(boardLayoutDefaults.value)
    currentGraphWorkingPath.value = String((config as any)?.working_path || '').trim()
    nodeNotes.value = normalizeNodeNotes(config.node_notes)
    activeDragItemIds.clear()
    pendingUiPositions.clear()
    conversationSessionRequest.value = null
    selectedNodeId.value = null
    selectedNodeWorkingPath.value = ''
    selectedNodeWorkingPathRevision.value += 1
    nodes.value = []
    nodeConfigs.value = {}
    nodeStates.value = {}
    resetNodeConfigWatermark()
    void startGraphRunner(currentGraphId.value || config.id || 'default').catch(() => null)
    links.value = normalizeGraphLinks(config.output_routes || {})
    syncGraphSnapshot()
    if (graphSnapshot.value && Number(config.version || 0) > 0) graphSnapshot.value = { ...graphSnapshot.value, version: Number(config.version || 0) }
    graphLoadRequest.value = null
    selectedItemIds.value = []
    startGraphEventStream()
    try {
      await refreshNodeConfigsAndMemory()
      if (!boardMounted || version !== graphLoadVersion || currentGraphId.value !== graphId) return
      const request = graphNodeFocusRequest.value
      if (request?.graphId === graphId) await selectionActions.focusGraphNode(request)
      else viewport.requestInitialFit()
    } catch (error) {
      lastError.value = error instanceof Error ? error.message : String(error)
    }
  }

  function initializeBoard() {
    if (!boardMounted || boardInitialized || options.ready?.value === false) return
    boardInitialized = true
    if (options.clipboardShortcuts !== false) {
      window.addEventListener('copy', clipboard.onWindowCopy)
      window.addEventListener('paste', clipboard.onWindowPaste)
    }
    if (options.initialNodes) availableNodes.value = options.initialNodes
    else listNodes().then(items => { availableNodes.value = items }).catch((e: any) => { lastError.value = String(e?.message || e) })
    syncGraphSnapshot()
    const loadedGraph = graphLoadRequest.value
    if (loadedGraph) void loadBoardGraph(loadedGraph)
    else {
      const graphId = currentGraphId.value
      void refreshNodeConfigs().then(() => {
        if (boardMounted && graphLoadVersion === 0 && currentGraphId.value === graphId) viewport.requestInitialFit()
      }).catch(error => { lastError.value = error instanceof Error ? error.message : String(error) })
      startGraphEventStream()
    }
  }

  watch(() => nodes.value.length, selectionAndDrag.reselectExistingItems)
  onMounted(() => { boardMounted = true; initializeBoard() })
  watch(() => options.ready?.value, initializeBoard)
  onBeforeUnmount(() => {
    boardMounted = false
    stopGraphEventStream()
    activeDragItemIds.clear()
    pendingUiPositions.clear()
    window.removeEventListener('copy', clipboard.onWindowCopy)
    window.removeEventListener('paste', clipboard.onWindowPaste)
    selectionAndDrag.stopNodeMoveDrag()
    graphLinks.stopLinkListeners()
  })
  watch(() => graphLoadRequest.value, (config) => { if (config && boardInitialized) void loadBoardGraph(config) })
  watch(() => graphNodeFocusRequest.value, async (request) => { if (request && boardInitialized && !graphLoadRequest.value) await selectionActions.focusGraphNode(request) })
  watch(() => currentGraphId.value, () => startGraphEventStream())
  watch(() => currentGraphWorkingPath.value, () => syncGraphSnapshot())

  return {
    selectedNodeId, groups, renamingNodeId, lastError, memoryMode, conversationSessionRequest,
    graphSnapshot, graphLoadRequest, currentGraphId, currentGraphName, currentGraphWorkingPath,
    availableNodes, nodes, links, nodeNotes, nodeConfigs,
    viewport, canvasScale: viewport.scale, gridSettings, applyBoardLayoutDefaults: selectionAndDrag.applyBoardLayoutDefaults,
    selectionRect, suppressClickUntil, dragSession, dragHoverTargetId, linkSession,
    nodeStates, nodeUnread, nodeDonePulse, nodeRuns, selectedNodeWorkingPath, selectedNodeWorkingPathRevision,
    selectNode: selectionActions.selectNode, selectAndFocusNode: selectionActions.selectAndFocusNode,
    focusNodeInViewport: viewport.focusNode, cancelBoardViewportScroll: viewport.cancelScroll,
    openNodeSettings: selectionActions.openNodeSettings,
    openWorkFolder: selectionActions.openWorkFolder, setNodePrivacy: execution.setNodePrivacy,
    openGraphPanel: selectionActions.openGraphPanel, triggerNode: execution.triggerNode, startClockNode: execution.startClockNode,
    sendNodeMessage: execution.sendNodeMessage, createNodeFromPalette: crud.createNodeFromPalette,
    createNodeAtPosition: crud.createNodeAtPosition, previewMessage, onNodePaletteDragStart: crud.onNodePaletteDragStart,
    renameNodeCard: crud.renameNodeCard, startNodeRename: crud.startNodeRename, finishNodeRename: crud.finishNodeRename,
    duplicateNodeCard: crud.duplicateNodeCard, setNodeNote: execution.setNodeNote, deleteNodeCard: crud.deleteNodeCard,
    refreshNodeConfigsAndMemory, ensureNodeConfig: execution.ensureNodeConfig, refreshNodeConfig,
    setNodeFields: execution.setNodeFields, clearNodeFields: execution.clearNodeFields,
    isDragging: selectionAndDrag.isDragging, isNodeSelected: selectionAndDrag.isNodeSelected,
    itemStyle: selectionAndDrag.itemStyle, resizeNodeCard: selectionAndDrag.resizeNodeCard,
    onItemClick: selectionAndDrag.onItemClick, onItemPointerDown: selectionAndDrag.onItemPointerDown,
    onBoardPointerMove: clipboard.onBoardPointerMove, onBoardPointerLeave: clipboard.onBoardPointerLeave,
    onBoardMouseDownCapture: selectionAndDrag.onBoardMouseDownCapture, onBoardDragOver: crud.onBoardDragOver,
    onBoardDrop: crud.onBoardDrop, onNodeCardDragOver: crud.onNodeCardDragOver, onNodeCardDrop: crud.onNodeCardDrop,
    startLink: graphLinks.startLink, completeLink: graphLinks.completeLink,
    linkPath: graphLinks.linkPath, activeLinkPath: graphLinks.activeLinkPath,
    detachLinks: graphLinks.detachLinks, addOutputRoute: graphLinks.addOutputRoute,
    updateOutputRoute: graphLinks.updateOutputRoute, removeOutputRoute: graphLinks.removeOutputRoute,
    linkFlows, LINK_FLOW_DURATION_MS, LINK_FLOW_BUBBLES,
    isNodeRunning: execution.isNodeRunning, isNodeWorking: execution.isNodeWorking,
    isClockNode: execution.isClockNode, isClockRunning: execution.isClockRunning,
    isNodeStopped: execution.isNodeStopped, toggleNodeStop: execution.toggleNodeStop, stopNodeWork: execution.stopNodeWork,
  }
}
