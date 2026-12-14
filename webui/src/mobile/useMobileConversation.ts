import type { Ref } from 'vue'
import {
  clearNodeInstanceMemory,
  controlNodeInstance,
  deleteMobileNodeMessages,
  deleteMobileNodeTurn,
  getMobileNodeConversation,
  sendMobileNodeMessage,
  type MemoryHistoryMode,
  type MessageEnvelope,
  type MobileGraph,
  type MobileNode,
  type MobileNodeConversation,
  type MobilePc,
} from '../api'
import type { ConversationRequestCoordinator, ConversationRequestToken } from '../conversationRequestCoordinator'
import { reconcileLiveStreamVersion } from '../eventStreamProtocol'
import { resolveLiveCompletionHandoff } from '../liveCompletionHandoff'
import { readLiveResponseState } from '../liveResponses'
import type { MessageSendTiming } from '../messageSendTiming'
import {
  conversationSelectionKey,
  type ConversationRefreshPolicy,
  type MobileChatSelection,
  type MobileRuntimeCursors,
} from './mobileOutputRoutes'

export function useMobileConversation(options: {
  cursors: MobileRuntimeCursors
  selectedPc: Ref<MobilePc | null>
  selectedGraph: Ref<MobileGraph | null>
  selectedNode: Ref<MobileNode | null>
  nodes: Ref<MobileNode[]>
  conversation: Ref<MobileNodeConversation | null>
  loading: Ref<boolean>
  sending: Ref<boolean>
  conversationRequests: ConversationRequestCoordinator
  requireChatSelection: () => MobileChatSelection
  isCurrentChatSelection: (selection: MobileChatSelection) => boolean
  refreshNodes: () => Promise<void>
  refreshCliSessions: () => Promise<void>
  logMobileGraphEvent: (event: string, payload?: Record<string, unknown>) => void
  setError: (value: unknown) => void
  onHistory?: (history: MessageEnvelope[]) => void
}) {
  const {
    cursors,
    selectedPc,
    selectedGraph,
    selectedNode,
    nodes,
    conversation,
    loading,
    sending,
    conversationRequests,
    requireChatSelection,
    isCurrentChatSelection,
    refreshNodes,
    refreshCliSessions,
    logMobileGraphEvent,
    setError,
    onHistory,
  } = options

  let conversationFullHistoryRequest: { token: ConversationRequestToken; promise: Promise<void> } | null = null

  function clearConversationFullHistoryRequest() {
    conversationFullHistoryRequest = null
  }

  function rememberConversationCommit(text: string, traceId: string) {
    const safeText = String(text || '').trim()
    if (!safeText) return
    cursors.pendingConversationLiveText = safeText
    cursors.pendingConversationLiveTraceId = String(traceId || '').trim()
  }

  function clearConversationCommit() {
    cursors.pendingConversationLiveText = ''
    cursors.pendingConversationLiveTraceId = ''
  }

  function normalizeConversationAfterRefresh(nextConversation: MobileNodeConversation) {
    if (conversation.value && Number(nextConversation.live_version || 0) < cursors.chatLiveVersion) {
      return {
        ...nextConversation,
        ...readLiveResponseState(conversation.value),
        live_message: conversation.value.live_message,
        thinking_message: conversation.value.thinking_message,
        activity_message: conversation.value.activity_message,
        activity_blocks: conversation.value.activity_blocks,
        live_version: cursors.chatLiveVersion,
      }
    }
    const messages = Array.isArray(nextConversation.messages) ? nextConversation.messages : []
    const committedLive = resolveLiveCompletionHandoff(
      messages,
      cursors.pendingConversationLiveText,
      cursors.pendingConversationLiveTraceId,
    )
    if (committedLive.status === 'committed') {
      clearConversationCommit()
      return { ...nextConversation, live_message: '', thinking_message: '', activity_message: '' }
    }
    if (cursors.pendingConversationLiveText && !String(nextConversation.live_message || '').trim()) {
      return { ...nextConversation, live_message: cursors.pendingConversationLiveText }
    }
    return nextConversation
  }

  async function refreshConversationForSelection(
    selection: MobileChatSelection,
    historyMode?: MemoryHistoryMode,
    refreshPolicy: ConversationRefreshPolicy = 'preserve_history_depth',
  ) {
    const requestedMode = historyMode || 'conversation'
    const selectionKey = conversationSelectionKey(selection)
    let token: ConversationRequestToken
    if (refreshPolicy === 'replace_history_depth') {
      token = conversationRequests.beginReplacement(selectionKey, requestedMode)
    } else {
      const resolvedMode = conversationRequests.resolveHistoryMode(selectionKey, requestedMode)
      const activeFullHistoryRequest = conversationFullHistoryRequest
      if (
        resolvedMode === 'conversation' &&
        activeFullHistoryRequest &&
        conversationRequests.canCommit(activeFullHistoryRequest.token)
      ) {
        await activeFullHistoryRequest.promise
        return
      }
      token = conversationRequests.begin(selectionKey, resolvedMode)
    }
    const request = (async () => {
      const nextConversation = await getMobileNodeConversation(
        selection.pcId,
        selection.graphId,
        selection.nodeId,
        token.historyMode,
      )
      if (!isCurrentChatSelection(selection) || !conversationRequests.canCommit(token)) return
      conversation.value = normalizeConversationAfterRefresh(nextConversation)
      if (token.historyMode === 'conversation' && nextConversation.history_complete) {
        onHistory?.(nextConversation.messages)
      }
      const streamKey = `${selection.pcId}:${selection.graphId}:${selection.nodeId}`
      if (cursors.chatLiveStreamKey === streamKey) {
        cursors.chatLiveVersion = reconcileLiveStreamVersion(cursors.chatLiveVersion, nextConversation.live_version)
      }
    })()
    if (token.historyMode === 'conversation') {
      conversationFullHistoryRequest = { token, promise: request }
    }
    try {
      await request
    } finally {
      if (conversationFullHistoryRequest?.promise === request) {
        conversationFullHistoryRequest = null
      }
    }
  }

  function applySentMessageSnapshot(
    selection: MobileChatSelection,
    snapshot: { node?: MobileNode; conversation?: MobileNodeConversation },
  ) {
    if (!isCurrentChatSelection(selection)) return
    const nextNode = snapshot.node
    if (nextNode) {
      const index = nodes.value.findIndex((item) => item.id === nextNode.id)
      if (index >= 0) nodes.value.splice(index, 1, nextNode)
      else nodes.value.push(nextNode)
      if (selectedNode.value?.id === nextNode.id) selectedNode.value = nextNode
    }
    if (snapshot.conversation) {
      conversation.value = normalizeConversationAfterRefresh(snapshot.conversation)
      if (snapshot.conversation.history_complete) onHistory?.(snapshot.conversation.messages)
    }
  }

  async function refreshConversation() {
    await refreshConversationForSelection(requireChatSelection())
  }

  async function loadTurnDetails(turnId: string): Promise<MessageEnvelope[]> {
    const selection = requireChatSelection()
    const response = await getMobileNodeConversation(
      selection.pcId,
      selection.graphId,
      selection.nodeId,
      'turn_details',
      turnId,
    )
    return response.messages
  }

  function setConversationLiveMessage(text: string) {
    if (conversation.value) conversation.value = { ...conversation.value, live_message: text }
  }

  function setConversationThinkingMessage(text: string) {
    if (conversation.value) conversation.value = { ...conversation.value, thinking_message: text }
  }

  function setConversationActivityMessage(text: string) {
    if (conversation.value) conversation.value = { ...conversation.value, activity_message: text }
  }

  function setConversationActivityBlocks(blocks: MobileNodeConversation['activity_blocks']) {
    if (conversation.value) {
      conversation.value = { ...conversation.value, activity_blocks: Array.isArray(blocks) ? blocks : [] }
    }
  }

  async function sendMessage(message: string | MessageEnvelope, timing?: MessageSendTiming) {
    const selection = requireChatSelection()
    const token = conversationRequests.begin(conversationSelectionKey(selection), 'conversation')
    sending.value = true
    options.setError('')
    try {
      timing?.mark('request')
      const response = await sendMobileNodeMessage(
        selection.pcId,
        selection.graphId,
        selection.nodeId,
        message,
        token.historyMode,
        timing?.traceId,
      )
      timing?.mark('acknowledged')
      if (conversationRequests.canCommit(token)) applySentMessageSnapshot(selection, response)
      return response
    } catch (e) {
      setError(e)
      throw e
    } finally {
      sending.value = false
    }
  }

  async function stopSelectedNodeWork() {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    options.setError('')
    const nextNodes = nodes.value.map((node) =>
      node.id !== nodeId
        ? node
        : { ...node, state: 'working' as const, has_inflight: true, stop_requested: true, last_message: 'Stop requested. Cancelling active work.' },
    )
    nodes.value = nextNodes
    if (selectedNode.value?.id === nodeId) {
      selectedNode.value = nextNodes.find((node) => node.id === nodeId) || selectedNode.value
    }
    try {
      const response = await controlNodeInstance(nodeId, 'stop', graphId)
      const updated = nodes.value.map((node) =>
        node.id !== nodeId ? node : { ...node, state: response.state, has_inflight: false, stop_requested: false },
      )
      nodes.value = updated
      if (selectedNode.value?.id === nodeId) {
        selectedNode.value = updated.find((node) => node.id === nodeId) || selectedNode.value
      }
      await Promise.all([refreshNodes(), refreshConversation()])
    } catch (e) {
      setError(e)
      await Promise.allSettled([refreshNodes(), refreshConversation()])
      throw e
    }
  }

  async function clearSelectedNodeMemory() {
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphId || !nodeId) throw new Error('Graph and Agent selection are required')
    options.setError('')
    loading.value = true
    try {
      await clearNodeInstanceMemory(nodeId, graphId)
      conversation.value = null
      logMobileGraphEvent('node_memory_cleared', { node_id: nodeId, node_instance_id: nodeId })
      await Promise.all([refreshNodes(), refreshConversation()])
      void refreshCliSessions()
    } catch (e) {
      setError(e)
    } finally {
      loading.value = false
    }
  }

  async function deleteSelectedNodeMessages(messageIds: string[]) {
    const pcId = String(selectedPc.value?.id || '').trim()
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    const safeMessageIds = Array.from(new Set(messageIds.map((id) => String(id || '').trim()).filter(Boolean)))
    if (!pcId || !graphId || !nodeId || safeMessageIds.length === 0) {
      throw new Error('PC, Graph, Agent, and Message selection are required')
    }
    options.setError('')
    try {
      const result = await deleteMobileNodeMessages(pcId, graphId, nodeId, safeMessageIds)
      if (!isCurrentChatSelection({ pcId, graphId, nodeId })) return result
      if (conversation.value?.messages) {
        const deletedIds = new Set(safeMessageIds)
        conversation.value = {
          ...conversation.value,
          messages: conversation.value.messages.filter((item) => !deletedIds.has(String((item as any)?.id || ''))),
        }
      }
      await refreshConversation()
      return result
    } catch (e) {
      setError(e)
      throw e
    }
  }

  async function deleteSelectedNodeTurn(userMessageId: string) {
    const pcId = String(selectedPc.value?.id || '').trim()
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    const safeUserMessageId = String(userMessageId || '').trim()
    if (!pcId || !graphId || !nodeId || !safeUserMessageId) {
      throw new Error('PC, Graph, Agent, and Turn selection are required')
    }
    options.setError('')
    try {
      const result = await deleteMobileNodeTurn(pcId, graphId, nodeId, safeUserMessageId)
      if (!isCurrentChatSelection({ pcId, graphId, nodeId })) return result
      if (conversation.value?.messages) {
        const deletedIds = new Set(result.message_ids)
        conversation.value = {
          ...conversation.value,
          messages: conversation.value.messages.filter((item) => !deletedIds.has(String((item as any)?.id || ''))),
        }
      }
      await refreshConversationForSelection(requireChatSelection(), 'conversation', 'replace_history_depth')
      return result
    } catch (e) {
      setError(e)
      throw e
    }
  }

  async function deleteSelectedNodeMessage(messageId: string) {
    await deleteSelectedNodeMessages([messageId])
  }

  return {
    clearConversationFullHistoryRequest,
    rememberConversationCommit,
    clearConversationCommit,
    normalizeConversationAfterRefresh,
    refreshConversationForSelection,
    refreshConversation,
    loadTurnDetails,
    setConversationLiveMessage,
    setConversationThinkingMessage,
    setConversationActivityMessage,
    setConversationActivityBlocks,
    sendMessage,
    stopSelectedNodeWork,
    clearSelectedNodeMemory,
    deleteSelectedNodeMessages,
    deleteSelectedNodeTurn,
    deleteSelectedNodeMessage,
  }
}
