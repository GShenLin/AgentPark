import { computed, onBeforeUnmount, ref } from 'vue'
import {
  listMobileNodes,
  loadGraph,
  type AgentProfile,
  type GraphConfig,
  type MessageEnvelope,
  type MobileGraph,
  type MobileGraphInstance,
  type MobileNode,
  type MobileNodeConversation,
  type MobilePc,
  type NodeInfo,
  type NodeInstanceConfig,
  type ProviderInfo,
} from '../api'
import { useCliSessions } from '../composables/useCliSessions'
import { useGlobalState } from '../composables/useGlobalState'
import { ConversationRequestCoordinator } from '../conversationRequestCoordinator'
import { mergeMobileNodeSnapshot } from '../nodeRuntimeProjection'
import { BoardRequestInterruptedError } from '../portal/boardRequests'
import {
  conversationSelectionKey,
  flattenOutputRoutes,
  normalizeGraphConfig,
  orderNodesForSelectionView,
  type MobileChatSelection,
  type MobileGraphSelection,
  type MobileOutputRouteRow,
  type MobileRuntimeCursors,
  type MobileView,
} from './mobileOutputRoutes'
import { useMobileCatalogAndProfiles } from './useMobileCatalogAndProfiles'
import { useMobileConversation } from './useMobileConversation'
import { useMobileEventSync } from './useMobileEventSync'
import { useMobileNavigation } from './useMobileNavigation'
import { useMobileNodeCrud } from './useMobileNodeCrud'
import { useMobileOutputRoutes } from './useMobileOutputRoutes'

export type { MobileOutputRouteRow, MobileView } from './mobileOutputRoutes'

export function useMobileWorkspace(options: {
  initialPcId?: string
  onNewCliSession?: () => void
  ownerFeatures?: boolean
  onHistory?: (history: MessageEnvelope[]) => void
} = {}) {
  const ownerFeatures = options.ownerFeatures !== false
  const { nodeTriggerInputs } = useGlobalState()
  const view = ref<MobileView>('pcs')
  const pcs = ref<MobilePc[]>([])
  const graphInstances = ref<MobileGraphInstance[]>([])
  const nodes = ref<MobileNode[]>([])
  const graphConfig = ref<GraphConfig | null>(null)
  const nodeConfigs = ref<Record<string, NodeInstanceConfig>>({})
  const availableNodeTypes = ref<NodeInfo[]>([])
  const agentProfiles = ref<AgentProfile[]>([])
  const providers = ref<ProviderInfo[]>([])
  const availableTools = ref<string[]>([])
  const conversation = ref<MobileNodeConversation | null>(null)
  const selectedPc = ref<MobilePc | null>(null)
  const selectedGraph = ref<MobileGraph | null>(null)
  const selectedNode = ref<MobileNode | null>(null)
  const sessionRequest = ref<{ id: string | null }>()
  const loading = ref(false)
  const sending = ref(false)
  const error = ref('')
  const conversationRequests = new ConversationRequestCoordinator()

  const cursors: MobileRuntimeCursors = {
    chatLiveStreamKey: '',
    graphEventStreamKey: '',
    chatLiveVersion: 0,
    pendingConversationLiveText: '',
    pendingConversationLiveTraceId: '',
    loadRequestId: 0,
    connectionGeneration: 0,
    graphNodeNavigationVersion: 0,
    transportSuspended: false,
  }

  const flatGraphs = computed(() => graphInstances.value.flatMap((item) => item.graphs))
  const selectedConfig = computed(() => {
    const nodeId = String(selectedNode.value?.id || '').trim()
    return nodeId ? nodeConfigs.value[nodeId] || null : null
  })
  const selectedNodeOutputRoutes = computed<MobileOutputRouteRow[]>(() => {
    const sourceNodeId = String(selectedNode.value?.id || '').trim()
    return sourceNodeId ? flattenOutputRoutes(graphConfig.value?.output_routes || {}, sourceNodeId) : []
  })

  function setError(value: unknown) {
    if (value instanceof BoardRequestInterruptedError && value.isRead) return
    error.value = typeof value === 'string' ? value : String((value as { message?: unknown })?.message || value || '')
  }

  function currentGraphSelection(): MobileGraphSelection | null {
    const pcId = String(selectedPc.value?.id || '').trim()
    const graphId = String(selectedGraph.value?.id || '').trim()
    return pcId && graphId ? { pcId, graphId } : null
  }
  function requireGraphSelection(): MobileGraphSelection {
    const sel = currentGraphSelection()
    if (!sel) throw new Error('PC and Graph selection are required')
    return sel
  }
  function requireChatSelection(): MobileChatSelection {
    const graphSelection = requireGraphSelection()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!nodeId) throw new Error('PC, Graph, and Agent selection are required')
    return { ...graphSelection, nodeId }
  }
  function isCurrentGraphSelection(selection: MobileGraphSelection) {
    return (
      String(selectedPc.value?.id || '').trim() === selection.pcId &&
      String(selectedGraph.value?.id || '').trim() === selection.graphId
    )
  }
  function isCurrentChatSelection(selection: MobileChatSelection) {
    return isCurrentGraphSelection(selection) && String(selectedNode.value?.id || '').trim() === selection.nodeId
  }

  function applyNodes(nextNodes: MobileNode[]) {
    const currentById = new Map(nodes.value.map((node) => [node.id, node]))
    const reconciled = nextNodes.map((nextNode) => {
      const merged = mergeMobileNodeSnapshot(currentById.get(nextNode.id), nextNode)
      if (merged.status === 'invalid') throw new Error(`Invalid runtime projection for node ${nextNode.id}: ${merged.error}`)
      return merged.value
    })
    nodes.value = view.value === 'nodes' ? orderNodesForSelectionView(reconciled) : reconciled
    if (selectedNode.value) {
      const current = nodes.value.find((item) => item.id === selectedNode.value?.id)
      if (current) selectedNode.value = current
    }
  }

  async function refreshNodes() {
    const selection = requireGraphSelection()
    const generation = cursors.connectionGeneration
    const nextNodes = await listMobileNodes(selection.pcId, selection.graphId)
    if (generation !== cursors.connectionGeneration || !isCurrentGraphSelection(selection)) return
    applyNodes(nextNodes)
  }

  async function refreshGraphConfig() {
    const generation = cursors.connectionGeneration
    const graphId = String(selectedGraph.value?.id || '').trim()
    if (!graphId) throw new Error('Graph selection is required')
    const graph = await loadGraph(graphId)
    if (generation !== cursors.connectionGeneration || selectedGraph.value?.id !== graphId) return
    graphConfig.value = normalizeGraphConfig(graph)
  }

  let clearCommitRef: () => void = () => {}
  let refreshAfterSelectRef: (sel: MobileChatSelection) => Promise<void> = async () => {}
  const { cliSessionState, cliSessionLoading, refreshCliSessions, chooseCliSession, resetCliSessions, cliMemoryClearTargetLabel } = useCliSessions({
    getNodeId: () => String(selectedNode.value?.id || ''),
    getGraphId: () => String(selectedGraph.value?.id || 'default'),
    isEnabled: () => view.value === 'chat' && !!String(selectedNode.value?.id || '').trim(),
    onNewSession: options.onNewCliSession,
    onAfterSelect: async () => {
      const selection = requireChatSelection()
      conversationRequests.activate(conversationSelectionKey(selection))
      clearCommitRef()
      conversation.value = null
      await refreshAfterSelectRef(selection)
    },
    onError: (value) => setError(value),
  })

  let logMobileGraphEventRef: (event: string, payload?: Record<string, unknown>) => void = () => {}

  const conv = useMobileConversation({
    cursors, selectedPc, selectedGraph, selectedNode, nodes, conversation, loading, sending,
    conversationRequests, requireChatSelection, isCurrentChatSelection,
    refreshNodes, refreshCliSessions,
    logMobileGraphEvent: (ev, p) => logMobileGraphEventRef(ev, p),
    setError, onHistory: options.onHistory,
  })
  clearCommitRef = conv.clearConversationCommit
  refreshAfterSelectRef = (sel) => conv.refreshConversationForSelection(sel, 'conversation')

  const eventSync = useMobileEventSync({
    cursors, view, selectedPc, selectedGraph, selectedNode, nodes, conversation,
    refreshNodes, refreshGraphConfig, refreshConversation: conv.refreshConversation, refreshCliSessions,
    clearConversationCommit: conv.clearConversationCommit,
    rememberConversationCommit: conv.rememberConversationCommit,
    setConversationLiveMessage: conv.setConversationLiveMessage,
    setConversationThinkingMessage: conv.setConversationThinkingMessage,
    setConversationActivityMessage: conv.setConversationActivityMessage,
    setConversationActivityBlocks: conv.setConversationActivityBlocks,
    setError,
  })
  logMobileGraphEventRef = eventSync.logMobileGraphEvent

  let loadCatalogRef: () => Promise<void> = async () => {}
  const nav = useMobileNavigation({
    cursors, initialPcId: options.initialPcId, ownerFeatures, view, pcs, graphInstances, flatGraphs,
    nodes, graphConfig, nodeConfigs, conversation, selectedPc, selectedGraph, selectedNode,
    sessionRequest, loading, conversationRequests, requireChatSelection,
    loadEditorCatalog: () => loadCatalogRef(),
    refreshNodes, refreshGraphConfig,
    refreshConversation: conv.refreshConversation,
    refreshConversationForSelection: conv.refreshConversationForSelection,
    normalizeConversationAfterRefresh: conv.normalizeConversationAfterRefresh,
    clearConversationCommit: conv.clearConversationCommit,
    clearConversationFullHistoryRequest: conv.clearConversationFullHistoryRequest,
    refreshCliSessions, resetCliSessions,
    startGraphEventStream: eventSync.startGraphEventStream,
    startChatStreams: eventSync.startChatStreams,
    stopChatStreams: eventSync.stopChatStreams,
    stopPolling: eventSync.stopPolling,
    setError, onHistory: options.onHistory,
  })

  const catalog = useMobileCatalogAndProfiles({
    cursors, selectedPc, selectedGraph, selectedNode, flatGraphs, graphInstances,
    nodeConfigs, availableNodeTypes, agentProfiles, providers, availableTools,
    requireChatSelection, refreshDirectory: nav.refreshDirectory, selectGraph: nav.selectGraph,
    backToGraphs: nav.backToGraphs, logMobileGraphEvent: eventSync.logMobileGraphEvent, setError,
  })
  loadCatalogRef = catalog.loadEditorCatalog

  const crud = useMobileNodeCrud({
    selectedGraph, selectedNode, nodes, graphConfig, nodeConfigs, availableNodeTypes,
    nodeTriggerInputs, loading, requireGraphSelection, isCurrentGraphSelection,
    mergeNodeConfig: catalog.mergeNodeConfig, applyNodes, refreshNodes, refreshGraphConfig,
    refreshSelectedNodeConfig: catalog.refreshSelectedNodeConfig,
    refreshConversation: conv.refreshConversation,
    backToNodes: nav.backToNodes, scheduleGraphRefresh: eventSync.scheduleGraphRefresh,
    logMobileGraphEvent: eventSync.logMobileGraphEvent, setError,
  })

  const routes = useMobileOutputRoutes({
    selectedGraph, selectedNode, nodes, graphConfig, refreshGraphConfig,
    logMobileGraphEvent: eventSync.logMobileGraphEvent,
  })

  onBeforeUnmount(nav.suspendConnection)

  return {
    restoreLocation: nav.restoreLocation, suspendConnection: nav.suspendConnection,
    resumeConnection: nav.resumeConnection, activateConnection: nav.activateConnection,
    view, pcs, graphInstances, flatGraphs, nodes, graphConfig,
    availableNodeTypes, agentProfiles, providers, availableTools,
    conversation, selectedPc, selectedGraph, selectedNode, sessionRequest,
    selectedConfig, selectedNodeOutputRoutes,
    cliSessionState, cliSessionLoading, refreshCliSessions, chooseCliSession, cliMemoryClearTargetLabel,
    loading, sending, error,
    loadPcs: nav.loadPcs, selectPc: nav.selectPc, openProject: nav.openProject,
    selectGraph: nav.selectGraph, selectNode: nav.selectNode, openNodeChat: nav.openNodeChat, openGraphNode: nav.openGraphNode,
    sendMessage: conv.sendMessage, stopSelectedNodeWork: conv.stopSelectedNodeWork,
    setSelectedNodeFields: crud.setSelectedNodeFields, setSelectedNodeNote: crud.setSelectedNodeNote,
    clearSelectedNodeFields: crud.clearSelectedNodeFields, renameSelectedNode: crud.renameSelectedNode,
    clearSelectedNodeMemory: conv.clearSelectedNodeMemory,
    deleteSelectedNodeMessage: conv.deleteSelectedNodeMessage,
    deleteSelectedNodeMessages: conv.deleteSelectedNodeMessages,
    deleteSelectedNodeTurn: conv.deleteSelectedNodeTurn,
    refreshGraphConfig,
    addSelectedNodeOutputRoute: routes.addSelectedNodeOutputRoute,
    updateSelectedNodeOutputRoute: routes.updateSelectedNodeOutputRoute,
    removeSelectedNodeOutputRoute: routes.removeSelectedNodeOutputRoute,
    createProject: catalog.createProject, deleteProject: catalog.deleteProject, updateProjectSummary: catalog.updateProjectSummary,
    createNode: crud.createNode, deleteNode: crud.deleteNode, triggerNode: crud.triggerNode, copyNode: crud.copyNode,
    refreshCurrent: nav.refreshCurrent, refreshDirectory: nav.refreshDirectory, refreshNodes,
    loadTurnDetails: conv.loadTurnDetails, refreshSelectedNodeConfig: catalog.refreshSelectedNodeConfig,
    refreshEditorCatalog: catalog.refreshEditorCatalog, refreshAgentProfiles: catalog.refreshAgentProfiles,
    saveSelectedNodeProfile: catalog.saveSelectedNodeProfile, loadSelectedNodeProfile: catalog.loadSelectedNodeProfile,
    backToGraphs: nav.backToGraphs, backToNodes: nav.backToNodes,
  }
}
