import { onScopeDispose, ref, watch, type Ref } from 'vue'
import { subscribeAppEvents } from '../composables/useAppEventStream'
import { groupApi, type AgentGroupChat } from './groupApi'

export function useGroupChats(options: {
  graphId: Ref<string | null>
  ready?: Ref<boolean>
  onError?: (message: string) => void
}) {
  const chats = ref<AgentGroupChat[]>([])
  const loading = ref(false)
  let epoch = 0
  let fetchVersion = 0
  const connectionReady = () => options.ready?.value !== false

  async function refresh() {
    const graph = options.graphId.value
    if (!graph || !connectionReady()) return
    const version = ++fetchVersion
    const capturedEpoch = epoch
    loading.value = true
    try {
      const result = await groupApi.listChats(graph)
      if (capturedEpoch !== epoch || version !== fetchVersion || graph !== options.graphId.value || !connectionReady()) {
        return
      }
      chats.value = [...result.chats].reverse()
    } finally {
      if (capturedEpoch === epoch && version === fetchVersion) {
        loading.value = false
      }
    }
  }

  function refreshOrReport() {
    void refresh().catch(error => {
      options.onError?.(error instanceof Error ? error.message : String(error))
    })
  }

  function upsert(graphId: string, chat: AgentGroupChat) {
    if (graphId !== options.graphId.value) return
    fetchVersion += 1
    loading.value = false
    const existingIndex = chats.value.findIndex(item => item.id === chat.id)
    if (existingIndex === -1) {
      chats.value = [chat, ...chats.value]
      return
    }
    const next = [...chats.value]
    next[existingIndex] = chat
    chats.value = next
  }

  async function rename(graphId: string, chat: AgentGroupChat, name: string): Promise<AgentGroupChat> {
    const updated = await groupApi.renameChat(graphId, chat.id, {
      expected_revision: chat.revision,
      name,
    })
    upsert(graphId, updated)
    return updated
  }

  async function dissolve(graphId: string, chat: AgentGroupChat): Promise<void> {
    await groupApi.dissolve(graphId, chat.id, chat.revision)
    if (graphId === options.graphId.value) {
      fetchVersion += 1
      loading.value = false
      chats.value = chats.value.filter(item => item.id !== chat.id)
    }
  }

  const unsubscribe = subscribeAppEvents(event => {
    if (
      event.event === 'stream_gap'
      || event.event === 'stream_snapshot'
      || (event.event === 'groups_changed' && event.graph_id === options.graphId.value)
    ) {
      refreshOrReport()
    }
  })

  watch([options.graphId, () => options.ready?.value], ([graph], [previousGraph]) => {
    epoch += 1
    if (graph !== previousGraph) {
      chats.value = []
      loading.value = false
    }
    refreshOrReport()
  }, { immediate: true })

  onScopeDispose(() => {
    epoch += 1
    unsubscribe()
  })

  return {
    chats,
    loading,
    refresh,
    upsert,
    rename,
    dissolve,
  }
}

export type ProjectGroupChats = ReturnType<typeof useGroupChats>
