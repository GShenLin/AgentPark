import type { ComputedRef, Ref } from 'vue'
import {
  listMobileGraphs,
  listMobilePcs,
  type GraphConfig,
  type MemoryHistoryMode,
  type MessageEnvelope,
  type MobileGraph,
  type MobileGraphInstance,
  type MobileNode,
  type MobileNodeConversation,
  type MobilePc,
  type NodeInstanceConfig,
} from '../api'
import type { ConversationRequestCoordinator } from '../conversationRequestCoordinator'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { BoardRequestInterruptedError } from '../portal/boardRequests'
import { resolveMobileGraphTarget } from './mobileGraphTarget'
import {
  conversationSelectionKey,
  orderNodesForSelectionView,
  type ConversationRefreshPolicy,
  type MobileChatSelection,
  type MobileRuntimeCursors,
  type MobileView,
} from './mobileOutputRoutes'
import { useMobileConnectionLifecycle } from './useMobileConnectionLifecycle'

export function useMobileNavigation(options: {
  cursors: MobileRuntimeCursors
  initialPcId?: string
  ownerFeatures: boolean
  view: Ref<MobileView>
  pcs: Ref<MobilePc[]>
  graphInstances: Ref<MobileGraphInstance[]>
  flatGraphs: ComputedRef<MobileGraph[]>
  nodes: Ref<MobileNode[]>
  graphConfig: Ref<GraphConfig | null>
  nodeConfigs: Ref<Record<string, NodeInstanceConfig>>
  conversation: Ref<MobileNodeConversation | null>
  selectedPc: Ref<MobilePc | null>
  selectedGraph: Ref<MobileGraph | null>
  selectedNode: Ref<MobileNode | null>
  sessionRequest: Ref<{ id: string | null } | undefined>
  loading: Ref<boolean>
  conversationRequests: ConversationRequestCoordinator
  requireChatSelection: () => MobileChatSelection
  loadEditorCatalog: () => Promise<void>
  refreshNodes: () => Promise<void>
  refreshGraphConfig: () => Promise<void>
  refreshConversation: () => Promise<void>
  refreshConversationForSelection: (
    selection: MobileChatSelection,
    historyMode?: MemoryHistoryMode,
    refreshPolicy?: ConversationRefreshPolicy,
  ) => Promise<void>
  normalizeConversationAfterRefresh: (nextConversation: MobileNodeConversation) => MobileNodeConversation
  clearConversationCommit: () => void
  clearConversationFullHistoryRequest: () => void
  refreshCliSessions: () => Promise<void>
  resetCliSessions: () => void
  startGraphEventStream: () => void
  startChatStreams: () => void
  stopChatStreams: () => void
  stopPolling: () => void
  setError: (value: unknown) => void
  onHistory?: (history: MessageEnvelope[]) => void
}) {
  const {
    cursors,
    initialPcId,
    ownerFeatures,
    view,
    pcs,
    graphInstances,
    flatGraphs,
    nodes,
    graphConfig,
    nodeConfigs,
    conversation,
    selectedPc,
    selectedGraph,
    selectedNode,
    sessionRequest,
    loading,
    conversationRequests,
    requireChatSelection,
    loadEditorCatalog,
    refreshNodes,
    refreshGraphConfig,
    refreshConversation,
    refreshConversationForSelection,
    normalizeConversationAfterRefresh,
    clearConversationCommit,
    clearConversationFullHistoryRequest,
    refreshCliSessions,
    resetCliSessions,
    startGraphEventStream,
    startChatStreams,
    stopChatStreams,
    stopPolling,
    setError,
    onHistory,
  } = options

  async function selectPc(pc: MobilePc) {
    const requestId = ++cursors.loadRequestId
    const pcId = String(pc.id || '').trim()
    if (!pcId) throw new Error('PC id is required')
    stopPolling()
    selectedPc.value = pc
    selectedGraph.value = null
    selectedNode.value = null
    nodes.value = []
    graphConfig.value = null
    nodeConfigs.value = {}
    conversation.value = null
    view.value = 'graphs'
    setError('')
    loading.value = true
    try {
      const nextGraphInstances = await listMobileGraphs(pcId)
      if (requestId !== cursors.loadRequestId) return
      graphInstances.value = nextGraphInstances
    } catch (e) {
      if (requestId !== cursors.loadRequestId) return
      setError(e)
    } finally {
      if (requestId === cursors.loadRequestId) loading.value = false
    }
  }

  async function loadPcs() {
    const requestId = ++cursors.loadRequestId
    stopPolling()
    view.value = 'pcs'
    selectedPc.value = null
    selectedGraph.value = null
    selectedNode.value = null
    graphInstances.value = []
    nodes.value = []
    graphConfig.value = null
    nodeConfigs.value = {}
    conversation.value = null
    setError('')
    loading.value = true
    try {
      const nextPcs = await listMobilePcs()
      if (requestId !== cursors.loadRequestId) return
      pcs.value = nextPcs
      if (initialPcId) {
        const pc = nextPcs.find((item) => item.id === initialPcId)
        if (!pc) throw new Error(`PC not found: ${initialPcId}`)
        await selectPc(pc)
      }
    } catch (e) {
      if (requestId !== cursors.loadRequestId) return
      setError(e)
    } finally {
      if (requestId === cursors.loadRequestId) loading.value = false
    }
  }

  const lifecycle = useMobileConnectionLifecycle({
    cursors, initialPcId, ownerFeatures, view, pcs, graphInstances, nodes, graphConfig, nodeConfigs,
    conversation, selectedPc, selectedGraph, selectedNode, sessionRequest, loading, conversationRequests,
    normalizeConversationAfterRefresh, clearConversationCommit, clearConversationFullHistoryRequest,
    refreshCliSessions, resetCliSessions, startGraphEventStream, startChatStreams, stopPolling, loadPcs, setError, onHistory,
  })

  async function selectGraph(graph: MobileGraph) {
    const graphId = String(graph.id || '').trim()
    if (!graphId) throw new Error('Graph id is required')
    selectedGraph.value = graph
    selectedNode.value = null
    sessionRequest.value = undefined
    nodes.value = []
    nodeConfigs.value = {}
    conversation.value = null
    view.value = 'nodes'
    setError('')
    loading.value = true
    try {
      await Promise.all([loadEditorCatalog(), refreshNodes(), refreshGraphConfig()])
      nodes.value = orderNodesForSelectionView(nodes.value)
      startGraphEventStream()
    } catch (e) {
      setError(e)
    } finally {
      loading.value = false
    }
  }

  async function selectNode(node: MobileNode, requestedSessionId?: string) {
    const nodeId = String(node.id || '').trim()
    if (!nodeId) throw new Error('Agent id is required')
    ++cursors.graphNodeNavigationVersion
    stopChatStreams()
    resetCliSessions()
    conversationRequests.deactivate()
    conversation.value = null
    sessionRequest.value = undefined
    selectedNode.value = node
    if (supportsNodeSessions(node.type_id)) {
      // A new list request also navigates an already mounted panel for this node.
      sessionRequest.value = { id: requestedSessionId ?? null }
      view.value = 'sessions'
      setError('')
      clearConversationCommit()
      startGraphEventStream()
      return
    }
    await openNodeChat()
  }

  async function openNodeChat() {
    const selection = requireChatSelection()
    conversationRequests.activate(conversationSelectionKey(selection))
    view.value = 'chat'
    setError('')
    clearConversationCommit()
    loading.value = true
    try {
      await refreshConversationForSelection(selection, 'conversation')
      if (ownerFeatures) void refreshCliSessions()
      startChatStreams()
    } catch (e) {
      setError(e)
    } finally {
      loading.value = false
    }
  }

  async function openGraphNode(graphId: string, nodeId: string, sessionId?: string) {
    const targetNodeId = String(nodeId || '').trim()
    if (!targetNodeId) throw new Error('Agent id is required')
    const navigationVersion = ++cursors.graphNodeNavigationVersion
    setError('')
    const target = await resolveMobileGraphTarget(graphId, {
      knownPcs: pcs.value,
      selectedPcId: selectedPc.value?.id,
      selectedGraphInstances: graphInstances.value,
    })
    if (navigationVersion !== cursors.graphNodeNavigationVersion) return
    pcs.value = target.pcs
    if (selectedPc.value?.id !== target.pc.id) await selectPc(target.pc)
    else graphInstances.value = target.graphInstances
    if (navigationVersion !== cursors.graphNodeNavigationVersion) return
    const graph = flatGraphs.value.find((item) => item.id === target.graph.id) || target.graph
    await selectGraph(graph)
    if (navigationVersion !== cursors.graphNodeNavigationVersion) return
    const node =
      nodes.value.find((item) => item.id === targetNodeId) ||
      nodes.value.find((item) => item.id.toLowerCase() === targetNodeId.toLowerCase())
    if (!node) throw new Error(`Node not found in graph "${graph.id}": ${targetNodeId}`)
    await selectNode(node, sessionId)
  }

  async function refreshCurrent() {
    if (view.value === 'pcs') { await loadPcs(); return }
    if (view.value === 'graphs') {
      const pc = selectedPc.value
      if (!pc) throw new Error('PC selection is required')
      graphInstances.value = await listMobileGraphs(pc.id)
      return
    }
    if (view.value === 'nodes' || view.value === 'sessions') {
      await Promise.all([refreshNodes(), refreshGraphConfig()])
      return
    }
    await Promise.all([refreshNodes(), refreshGraphConfig(), refreshConversation()])
  }

  async function refreshDirectory() {
    const pc = selectedPc.value
    const generation = cursors.connectionGeneration
    const [nextPcs, nextGraphs] = await Promise.all([listMobilePcs(), pc ? listMobileGraphs(pc.id) : Promise.resolve(null)])
    if (generation !== cursors.connectionGeneration) throw new BoardRequestInterruptedError(true)
    pcs.value = nextPcs
    if (pc && nextGraphs && selectedPc.value?.id === pc.id) {
      const refreshed = nextPcs.find(item => item.id === pc.id)
      if (!refreshed) throw new Error(`PC not found: ${pc.id}`)
      selectedPc.value = refreshed
      graphInstances.value = nextGraphs
      const currentGraph = selectedGraph.value
      if (currentGraph) {
        const refreshedGraph = flatGraphs.value.find(graph => graph.id === currentGraph.id)
        if (refreshedGraph) selectedGraph.value = refreshedGraph
      }
    }
  }

  function backToGraphs() {
    stopPolling()
    selectedGraph.value = null
    selectedNode.value = null
    nodes.value = []
    graphConfig.value = null
    nodeConfigs.value = {}
    conversation.value = null
    resetCliSessions()
    view.value = 'graphs'
  }

  function backToNodes() {
    stopChatStreams()
    selectedNode.value = null
    conversation.value = null
    resetCliSessions()
    nodes.value = orderNodesForSelectionView(nodes.value)
    view.value = 'nodes'
    startGraphEventStream()
  }

  return {
    ...lifecycle,
    loadPcs,
    selectPc,
    selectGraph,
    selectNode,
    openNodeChat,
    openGraphNode,
    refreshCurrent,
    refreshDirectory,
    backToGraphs,
    backToNodes,
  }
}
