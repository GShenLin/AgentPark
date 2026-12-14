import type { Ref } from 'vue'
import {
  type GraphConfig,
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
import { loadMobileLocationSnapshot } from './mobileLocationSnapshot'
import { conversationSelectionKey, type MobileRuntimeCursors, type MobileView } from './mobileOutputRoutes'

export function useMobileConnectionLifecycle(options: {
  cursors: MobileRuntimeCursors
  initialPcId?: string
  ownerFeatures: boolean
  view: Ref<MobileView>
  pcs: Ref<MobilePc[]>
  graphInstances: Ref<MobileGraphInstance[]>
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
  normalizeConversationAfterRefresh: (nextConversation: MobileNodeConversation) => MobileNodeConversation
  clearConversationCommit: () => void
  clearConversationFullHistoryRequest: () => void
  refreshCliSessions: () => Promise<void>
  resetCliSessions: () => void
  startGraphEventStream: () => void
  startChatStreams: () => void
  stopPolling: () => void
  loadPcs: () => Promise<void>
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
    normalizeConversationAfterRefresh,
    clearConversationCommit,
    clearConversationFullHistoryRequest,
    refreshCliSessions,
    resetCliSessions,
    startGraphEventStream,
    startChatStreams,
    stopPolling,
    loadPcs,
    setError,
    onHistory,
  } = options

  function suspendConnection() {
    cursors.transportSuspended = true
    cursors.connectionGeneration += 1
    cursors.loadRequestId += 1
    cursors.graphNodeNavigationVersion += 1
    conversationRequests.deactivate()
    clearConversationFullHistoryRequest()
    stopPolling()
    resetCliSessions()
  }

  function locationKey() {
    return JSON.stringify([view.value, selectedPc.value?.id, selectedGraph.value?.id, selectedNode.value?.id])
  }

  function activateConnection() {
    if (view.value === 'chat' || view.value === 'sessions' || view.value === 'nodes') startGraphEventStream()
    if (view.value === 'chat') {
      startChatStreams()
      if (ownerFeatures) void refreshCliSessions()
    }
  }

  async function restoreLocation(
    pcId: string,
    graphId?: string,
    nodeId?: string,
    background = false,
    sessionId?: string,
    openLatest = false,
  ) {
    const requestId = ++cursors.loadRequestId
    const generation = cursors.connectionGeneration
    const navigationVersion = cursors.graphNodeNavigationVersion
    const retainedPage = !!selectedPc.value && cursors.transportSuspended
    const destination = locationKey()
    const isCurrent = () =>
      requestId === cursors.loadRequestId &&
      generation === cursors.connectionGeneration &&
      (!background || destination === locationKey()) &&
      (!openLatest || (navigationVersion === cursors.graphNodeNavigationVersion && destination === locationKey()))
    if (!background) loading.value = true
    try {
      const resumeNodeChat = background && view.value === 'chat'
      const snapshot = await loadMobileLocationSnapshot(pcId, graphId, nodeId, isCurrent, openLatest, resumeNodeChat)
      if (!isCurrent()) return false
      if (openLatest) {
        stopPolling()
        conversationRequests.deactivate()
        clearConversationCommit()
        resetCliSessions()
      }
      pcs.value = snapshot.pcs
      selectedPc.value = snapshot.pc
      graphInstances.value = snapshot.graphs
      selectedGraph.value = snapshot.graph
      selectedNode.value = snapshot.node
      nodes.value = snapshot.nodes
      if (!background) {
        graphConfig.value = null
        nodeConfigs.value = {}
        const requestedSession = snapshot.sessionId ?? sessionId
        sessionRequest.value = requestedSession ? { id: requestedSession } : undefined
      }
      if (snapshot.node && snapshot.graph) {
        conversationRequests.activate(conversationSelectionKey({ pcId, graphId: snapshot.graph.id, nodeId: snapshot.node.id }))
      }
      conversation.value = snapshot.conversation ? normalizeConversationAfterRefresh(snapshot.conversation) : null
      if (snapshot.conversation?.history_complete) onHistory?.(snapshot.conversation.messages)
      view.value = snapshot.node
        ? !resumeNodeChat && supportsNodeSessions(snapshot.node.type_id)
          ? 'sessions'
          : 'chat'
        : snapshot.graph
          ? 'nodes'
          : 'graphs'
      if (!retainedPage) options.setError('')
      cursors.transportSuspended = false
      return true
    } catch (cause) {
      if (openLatest && !isCurrent()) return false
      throw cause
    } finally {
      if (!background && requestId === cursors.loadRequestId) loading.value = false
    }
  }

  async function openProject(graph: MobileGraph) {
    const pcId = selectedPc.value?.id
    if (!pcId) return
    const navigationVersion = ++cursors.graphNodeNavigationVersion
    options.setError('')
    try {
      const opened = await restoreLocation(pcId, graph.id, undefined, false, undefined, true)
      if (opened && navigationVersion === cursors.graphNodeNavigationVersion) activateConnection()
    } catch (cause) {
      if (navigationVersion === cursors.graphNodeNavigationVersion) setError(cause)
    }
  }

  async function resumeConnection() {
    const generation = cursors.connectionGeneration
    while (generation === cursors.connectionGeneration) {
      const destination = locationKey()
      const pcId = selectedPc.value?.id || initialPcId
      if (!pcId) {
        cursors.transportSuspended = false
        await loadPcs()
        return
      }
      try {
        await restoreLocation(pcId, selectedGraph.value?.id, selectedNode.value?.id, true)
        return
      } catch (cause) {
        if (
          !(cause instanceof DOMException && cause.name === 'AbortError') ||
          destination === locationKey() ||
          generation !== cursors.connectionGeneration
        ) {
          throw cause
        }
      }
    }
  }

  return {
    suspendConnection,
    restoreLocation,
    activateConnection,
    openProject,
    resumeConnection,
  }
}
