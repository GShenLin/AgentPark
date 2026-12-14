import { computed, effectScope, onScopeDispose, ref, shallowRef, watch, type EffectScope } from 'vue'
import {
  controlNodeInstance,
  getNodeInstanceMemory,
  type LiveActivityBlock,
  type MessageEnvelope,
} from '../api'
import { appErrorMessage } from '../appErrorMessage'
import { deleteConversationMessages, type ConversationDeletion } from '../composables/deleteConversationMessages'
import { useNodeSessionChat } from '../composables/useNodeSessionChat'
import { readLiveResponseState, type LiveResponseState } from '../liveResponses'
import { supportsNodeSessions } from '../nodeSessionSupport'

export type SideChatTarget = {
  graphId: string
  nodeId: string
  typeId: string
  sessionId: string
}

export function useSideChatFeed(
  target: () => SideChatTarget | null,
  report: (message: string) => void,
) {
  const messages = shallowRef<MessageEnvelope[]>([])
  const liveMessage = ref('')
  const thinkingMessage = ref('')
  const activityMessage = ref('')
  const activityBlocks = shallowRef<LiveActivityBlock[]>([])
  const responseState = shallowRef<LiveResponseState | undefined>(undefined)
  const running = ref(false)
  const loading = ref(false)
  const problem = ref('')
  const stopping = ref(false)
  const hasBoundChat = ref(false)

  let activeScope: EffectScope | null = null
  let stopHandler: (() => Promise<void>) | null = null
  let loadTurnHandler: ((turnId: string) => Promise<MessageEnvelope[]>) | undefined
  let invalidateHandler: (() => void) | null = null

  function resetState() {
    messages.value = []
    liveMessage.value = ''
    thinkingMessage.value = ''
    activityMessage.value = ''
    activityBlocks.value = []
    responseState.value = undefined
    running.value = false
    loading.value = false
    problem.value = ''
    stopping.value = false
    hasBoundChat.value = false
    stopHandler = null
    loadTurnHandler = undefined
    invalidateHandler = null
  }

  function disposeScope() {
    activeScope?.stop()
    activeScope = null
  }

  function bindSessionChat(current: SideChatTarget) {
    hasBoundChat.value = true
    const scope = effectScope()
    activeScope = scope
    scope.run(() => {
      const chat = useNodeSessionChat(
        { graphId: current.graphId, nodeId: current.nodeId },
        current.sessionId,
        report,
      )
      loadTurnHandler = chat.loadTurnDetails
      stopHandler = chat.stop
      invalidateHandler = chat.invalidateHistory

      watch(chat.messages, value => { messages.value = value }, { immediate: true })
      watch(chat.loading, value => { loading.value = value }, { immediate: true })
      watch(chat.problem, value => { problem.value = value }, { immediate: true })
      watch(chat.stopping, value => { stopping.value = value }, { immediate: true })
      watch(chat.live, snapshot => {
        const activeLive = snapshot?.active_turn_id ? snapshot : null
        running.value = snapshot?.node_state === 'working' || !!activeLive
        liveMessage.value = activeLive?.live_message || ''
        thinkingMessage.value = activeLive?.thinking_message || ''
        activityMessage.value = ''
        activityBlocks.value = activeLive?.activity_blocks || []
        responseState.value = activeLive ? readLiveResponseState(activeLive) : undefined
      }, { immediate: true })
    })
  }

  function bindMemoryChat(current: SideChatTarget) {
    hasBoundChat.value = true
    loading.value = true
    const scope = effectScope()
    activeScope = scope
    scope.run(() => {
      const controller = new AbortController()
      let timer: ReturnType<typeof setTimeout> | undefined

      async function poll() {
        const signal = controller.signal
        try {
          const mem = await getNodeInstanceMemory(current.nodeId, 20000, current.graphId, 'recent', { signal })
          if (signal.aborted) return
          const isWorking = mem.state === 'working'
          running.value = isWorking
          liveMessage.value = mem.live_message || ''
          thinkingMessage.value = mem.thinking_message || ''
          activityMessage.value = mem.activity_message || ''
          activityBlocks.value = Array.isArray(mem.activity_blocks) ? mem.activity_blocks : []
          responseState.value = readLiveResponseState(mem)
          messages.value = Array.isArray(mem.messages) ? mem.messages : []
          problem.value = ''
        } catch (error) {
          if (!signal.aborted) problem.value = appErrorMessage(error)
        } finally {
          if (!signal.aborted) {
            loading.value = false
            timer = setTimeout(poll, running.value ? 500 : 1200)
          }
        }
      }

      loadTurnHandler = async (turnId: string) => {
        const mem = await getNodeInstanceMemory(current.nodeId, 20000, current.graphId, 'recent', {
          signal: controller.signal,
          turnId,
        })
        return Array.isArray(mem.messages) ? mem.messages : []
      }
      stopHandler = async () => {
        if (stopping.value) return
        stopping.value = true
        try {
          await controlNodeInstance(current.nodeId, 'stop', current.graphId)
        } catch (error) {
          report(appErrorMessage(error))
        } finally {
          stopping.value = false
        }
      }
      invalidateHandler = () => {
        clearTimeout(timer)
        void poll()
      }

      onScopeDispose(() => {
        controller.abort()
        clearTimeout(timer)
      })
      void poll()
    })
  }

  const targetKey = computed(() => {
    const current = target()
    if (!current || !current.graphId || !current.nodeId) return ''
    return JSON.stringify([current.graphId, current.nodeId, current.typeId, current.sessionId])
  })

  watch(targetKey, () => {
    disposeScope()
    resetState()
    const current = target()
    if (!current || !current.graphId || !current.nodeId) return
    if (supportsNodeSessions(current.typeId)) {
      if (current.sessionId) bindSessionChat(current)
      return
    }
    bindMemoryChat(current)
  }, { immediate: true })

  onScopeDispose(disposeScope)

  async function stop() {
    if (stopHandler) await stopHandler()
  }

  async function deleteMessage(deletion: ConversationDeletion) {
    const current = target()
    if (!current || !current.graphId || !current.nodeId) return
    try {
      const sessionId = supportsNodeSessions(current.typeId) ? current.sessionId || undefined : undefined
      const ids = new Set(await deleteConversationMessages({ graphId: current.graphId, nodeId: current.nodeId }, deletion, sessionId))
      if (!ids.size) return
      messages.value = messages.value.filter(message => !ids.has(String(message.id || '').trim()))
      invalidateHandler?.()
    } catch (error) {
      report(appErrorMessage(error))
    }
  }

  return {
    messages,
    liveMessage,
    thinkingMessage,
    activityMessage,
    activityBlocks,
    responseState,
    running,
    loading,
    problem,
    stopping,
    hasBoundChat,
    stop,
    deleteMessage,
    loadTurnDetails: (turnId: string) => loadTurnHandler ? loadTurnHandler(turnId) : Promise.resolve([]),
  }
}
