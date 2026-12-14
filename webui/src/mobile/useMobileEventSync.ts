import type { Ref } from 'vue'
import type { MobileGraph, MobileNode, MobileNodeConversation, MobilePc } from '../api'
import { subscribeAppEvents } from '../composables/useAppEventStream'
import { consumeAudioStreamEvents } from '../composables/streamingAudioPlayback'
import { classifyLiveStreamFrame } from '../eventStreamProtocol'
import { formatLiveActivity } from '../liveActivity'
import { isLiveCompletionEvent, resolveLiveCompletionHandoff } from '../liveCompletionHandoff'
import { readLiveResponseState } from '../liveResponses'
import { mergeMobileNodeRuntimeEvent } from '../nodeRuntimeProjection'
import {
  chatConversationGraphEvents,
  chatConversationRefreshEvents,
  chatLightweightGraphEvents,
  chatNodeRefreshGraphEvents,
  graphEventTargetsSelectedNode,
  orderNodesForSelectionView,
  type MobileRuntimeCursors,
  type MobileView,
} from './mobileOutputRoutes'

export function useMobileEventSync(options: {
  cursors: MobileRuntimeCursors
  view: Ref<MobileView>
  selectedPc: Ref<MobilePc | null>
  selectedGraph: Ref<MobileGraph | null>
  selectedNode: Ref<MobileNode | null>
  nodes: Ref<MobileNode[]>
  conversation: Ref<MobileNodeConversation | null>
  refreshNodes: () => Promise<void>
  refreshGraphConfig: () => Promise<void>
  refreshConversation: () => Promise<void>
  refreshCliSessions: () => Promise<void>
  clearConversationCommit: () => void
  rememberConversationCommit: (text: string, traceId: string) => void
  setConversationLiveMessage: (text: string) => void
  setConversationThinkingMessage: (text: string) => void
  setConversationActivityMessage: (text: string) => void
  setConversationActivityBlocks: (blocks: MobileNodeConversation['activity_blocks']) => void
  setError: (value: unknown) => void
}) {
  const {
    cursors,
    view,
    selectedPc,
    selectedGraph,
    selectedNode,
    nodes,
    conversation,
    refreshNodes,
    refreshGraphConfig,
    refreshConversation,
    refreshCliSessions,
    clearConversationCommit,
    rememberConversationCommit,
    setConversationLiveMessage,
    setConversationThinkingMessage,
    setConversationActivityMessage,
    setConversationActivityBlocks,
    setError,
  } = options

  let stopWorkspaceEvents: (() => void) | null = null
  let graphRefreshTimer: number | null = null
  let graphRefreshInFlight = false
  let graphRefreshNeedsConversation = false
  let graphRefreshNeedsGraphConfig = false

  function applyGraphEventRuntimeProjection(payload: Record<string, unknown>) {
    const projection = payload.node_runtime
    if (!projection || typeof projection !== 'object' || Array.isArray(projection)) return
    const runtime = projection as Record<string, unknown>
    const nodeId = String(runtime.node_id || payload.node_instance_id || payload.node_id || '').trim()
    if (!nodeId) return
    let projectionError = ''
    let changed = false
    const nextNodes = nodes.value.map((node) => {
      if (node.id !== nodeId) return node
      const merged = mergeMobileNodeRuntimeEvent(node, runtime)
      if (merged.status === 'invalid') projectionError = merged.error || 'invalid runtime projection'
      if (merged.status === 'applied') changed = true
      return merged.value
    })
    if (projectionError) {
      console.error(`Invalid runtime projection for node ${nodeId}: ${projectionError}`, runtime)
      return
    }
    if (!changed) return
    nodes.value = view.value === 'nodes' ? orderNodesForSelectionView(nextNodes) : nextNodes
    if (selectedNode.value?.id === nodeId) {
      selectedNode.value = nodes.value.find((node) => node.id === nodeId) || selectedNode.value
    }
  }

  function scheduleGraphRefresh(opts: boolean | { includeConversation?: boolean; includeGraphConfig?: boolean }) {
    if (cursors.transportSuspended) return
    const includeConversation = typeof opts === 'boolean' ? opts : !!opts.includeConversation
    const includeGraphConfig = typeof opts === 'boolean' ? true : opts.includeGraphConfig !== false
    graphRefreshNeedsConversation = graphRefreshNeedsConversation || includeConversation
    graphRefreshNeedsGraphConfig = graphRefreshNeedsGraphConfig || includeGraphConfig
    if (graphRefreshTimer != null) return
    graphRefreshTimer = window.setTimeout(async () => {
      graphRefreshTimer = null
      if (graphRefreshInFlight) {
        scheduleGraphRefresh({
          includeConversation: graphRefreshNeedsConversation,
          includeGraphConfig: graphRefreshNeedsGraphConfig,
        })
        return
      }
      if (view.value !== 'nodes' && view.value !== 'sessions' && view.value !== 'chat') return
      graphRefreshInFlight = true
      const generation = cursors.connectionGeneration
      const shouldRefreshConversation = graphRefreshNeedsConversation && view.value === 'chat'
      const shouldRefreshGraphConfig = graphRefreshNeedsGraphConfig
      graphRefreshNeedsConversation = false
      graphRefreshNeedsGraphConfig = false
      try {
        const tasks: Promise<unknown>[] = [refreshNodes()]
        if (shouldRefreshGraphConfig) tasks.push(refreshGraphConfig())
        if (shouldRefreshConversation) tasks.push(refreshConversation())
        await Promise.all(tasks)
        if (shouldRefreshConversation) void refreshCliSessions()
      } catch (e) {
        setError(e)
      } finally {
        if (generation === cursors.connectionGeneration) graphRefreshInFlight = false
      }
    }, 75)
  }

  function handleGraphEventPayload(payload: Record<string, unknown>) {
    applyGraphEventRuntimeProjection(payload)
    const eventName = String(payload?.event || '').trim()
    if (!chatNodeRefreshGraphEvents.has(eventName)) return
    if (view.value === 'nodes' || view.value === 'sessions') {
      scheduleGraphRefresh({
        includeConversation: false,
        includeGraphConfig: !chatLightweightGraphEvents.has(eventName),
      })
      return
    }
    if (view.value !== 'chat') return
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!graphEventTargetsSelectedNode(payload, nodeId)) return
    const includeConversation = chatConversationGraphEvents.has(eventName)
    scheduleGraphRefresh({ includeConversation, includeGraphConfig: !chatLightweightGraphEvents.has(eventName) })
  }

  function logMobileGraphEvent(event: string, payload: Record<string, unknown> = {}) {
    handleGraphEventPayload({
      ...payload,
      event,
      graph_id: String(selectedGraph.value?.id || '').trim(),
    })
  }

  function consumeChatLivePayload(payload: Record<string, any>) {
    const decision = classifyLiveStreamFrame(payload, cursors.chatLiveVersion)
    const { version, streamType } = decision.frame
    if (decision.status === 'stale') return
    if (decision.status === 'gap') {
      void refreshConversation()
      return
    }
    cursors.chatLiveVersion = version
    if (
      streamType === 'snapshot' &&
      payload.committed_message_id &&
      payload.committed_message_id !== conversation.value?.committed_message_id
    ) {
      scheduleGraphRefresh({ includeConversation: true, includeGraphConfig: false })
    }
    if (streamType === 'snapshot' && conversation.value) {
      conversation.value = { ...conversation.value, ...readLiveResponseState(payload) }
    }
    consumeAudioStreamEvents(payload.media_chunks)
    const eventType = String(payload.event_type || payload.event?.type || '').trim()
    if (eventType === 'node_response_started') clearConversationCommit()
    const eventData = payload.event && typeof payload.event === 'object' ? (payload.event as Record<string, unknown>) : null
    const nextLiveMessage = streamType === 'delta'
      ? String(conversation.value?.live_message || '') + String(payload.live_delta || '')
      : String(payload.live_message || '')
    const nextThinkingMessage = streamType === 'delta'
      ? String(conversation.value?.thinking_message || '') + String(payload.thinking_delta || '')
      : String(payload.thinking_message || '')
    const nextActivityMessage = formatLiveActivity(eventType, eventData)
    if (Array.isArray(payload.activity_blocks)) setConversationActivityBlocks(payload.activity_blocks)
    setConversationThinkingMessage(nextThinkingMessage)
    if (isLiveCompletionEvent(eventType)) {
      const handoff = resolveLiveCompletionHandoff(
        Array.isArray(conversation.value?.messages) ? conversation.value.messages : [],
        String(eventData?.text || nextLiveMessage || conversation.value?.live_message || ''),
        String(payload.trace_id || eventData?.trace_id || ''),
      )
      if (handoff.status === 'committed') {
        clearConversationCommit()
        setConversationLiveMessage('')
      } else if (handoff.status === 'pending') {
        rememberConversationCommit(handoff.text, handoff.traceId)
        setConversationLiveMessage(handoff.text)
      }
      setConversationThinkingMessage('')
      setConversationActivityMessage('')
      setConversationActivityBlocks([])
    } else if (nextLiveMessage || !cursors.pendingConversationLiveText) {
      setConversationLiveMessage(nextLiveMessage)
    }
    if (nextActivityMessage !== undefined) setConversationActivityMessage(nextActivityMessage)
    if (chatConversationRefreshEvents.has(eventType)) {
      scheduleGraphRefresh({ includeConversation: true, includeGraphConfig: false })
    }
  }

  function startChatLiveStream() {
    const pcId = String(selectedPc.value?.id || '').trim()
    const graphId = String(selectedGraph.value?.id || '').trim()
    const nodeId = String(selectedNode.value?.id || '').trim()
    if (!pcId || !graphId || !nodeId) {
      stopChatLiveStream()
      return
    }
    const streamKey = `${pcId}:${graphId}:${nodeId}`
    if (cursors.chatLiveStreamKey === streamKey) return
    stopChatLiveStream()
    cursors.chatLiveStreamKey = streamKey
    cursors.chatLiveVersion = Number(conversation.value?.live_version || 0)
  }

  function stopChatLiveStream() {
    cursors.chatLiveStreamKey = ''
    cursors.chatLiveVersion = 0
  }

  function startGraphEventStream() {
    const pcId = String(selectedPc.value?.id || '').trim()
    const graphId = String(selectedGraph.value?.id || '').trim()
    if (!pcId || !graphId) {
      stopGraphEventStream()
      return
    }
    const streamKey = `${pcId}:${graphId}`
    if (stopWorkspaceEvents && cursors.graphEventStreamKey === streamKey) return
    stopGraphEventStream()
    cursors.graphEventStreamKey = streamKey
    stopWorkspaceEvents = subscribeAppEvents((payload) => {
      if (view.value !== 'nodes' && view.value !== 'sessions' && view.value !== 'chat') return
      if (String(selectedPc.value?.id || '').trim() !== pcId) return
      if (String(selectedGraph.value?.id || '').trim() !== graphId) return
      if (String(payload.event || '').trim() === 'stream_gap') {
        cursors.chatLiveVersion = 0
        scheduleGraphRefresh({
          includeConversation: view.value === 'chat',
          includeGraphConfig: payload.reason !== 'connection_restored',
        })
        return
      }
      if (String(payload.graph_id || '').trim() !== graphId) return
      if (String(payload.event || '').trim() === 'node_live') {
        const nodeId = String(selectedNode.value?.id || '').trim()
        if (view.value !== 'chat' || String(payload.node_id || '').trim() !== nodeId) return
        if (payload.live && typeof payload.live === 'object') consumeChatLivePayload(payload.live as Record<string, any>)
        return
      }
      handleGraphEventPayload(payload)
    })
  }

  function startChatStreams() {
    stopChatLiveStream()
    startChatLiveStream()
  }

  function stopChatStreams() {
    stopChatLiveStream()
  }

  function stopGraphEventStream() {
    stopWorkspaceEvents?.()
    stopWorkspaceEvents = null
    cursors.graphEventStreamKey = ''
    if (graphRefreshTimer != null) {
      window.clearTimeout(graphRefreshTimer)
      graphRefreshTimer = null
    }
    graphRefreshInFlight = false
    graphRefreshNeedsConversation = false
    graphRefreshNeedsGraphConfig = false
  }

  function stopPolling() {
    stopChatStreams()
    stopGraphEventStream()
  }

  return {
    logMobileGraphEvent,
    scheduleGraphRefresh,
    startGraphEventStream,
    startChatStreams,
    stopChatStreams,
    stopGraphEventStream,
    stopPolling,
  }
}
