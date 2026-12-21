import { computed, onScopeDispose, ref, watch } from 'vue'
import { changeQueuedMessage, readMessageQueue, type MessageQueue, type QueueAction, type QueueTarget } from '../queuedMessagesApi'
import { subscribeAppEvents } from './useAppEventStream'

const ACTIVE_QUEUE_POLL_MS = 1500
const IDLE_QUEUE_POLL_MS = 6000
const QUEUE_WAKE_EVENTS = new Set([
  'emit_enqueued',
  'node_session_enqueued',
  'node_dequeue',
  'node_input_committed',
  'executor_task_finished',
  'stream_gap',
])

export function useQueuedMessages(target: () => QueueTarget, refreshKey: () => unknown,
  onCreatedSession?: (id: string) => void) {
  const queue = ref<MessageQueue | null>(null)
  const actionError = ref('')
  const readError = ref('')
  const error = computed(() => actionError.value || readError.value)
  const busyId = ref('')
  let epoch = 0
  let revision = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  let disposed = false

  const isDocumentHidden = () =>
    typeof document !== 'undefined' && (document.hidden === true || document.visibilityState === 'hidden')

  function nextDelay(): number {
    const current = queue.value
    if (current && (current.items.length > 0 || current.state === 'working')) {
      return ACTIVE_QUEUE_POLL_MS
    }
    return IDLE_QUEUE_POLL_MS
  }

  async function refresh() {
    const selection = target(), generation = epoch, version = ++revision
    if (!selection.node || !selection.graph) return
    try {
      const result = await readMessageQueue(selection)
      if (!disposed && epoch === generation && version === revision) {
        queue.value = result
        readError.value = ''
      }
    } catch (cause) {
      if (!disposed && epoch === generation && version === revision) readError.value = String(cause instanceof Error ? cause.message : cause)
    }
  }
  async function poll() {
    if (disposed || isDocumentHidden()) return
    const generation = epoch
    await refresh()
    if (!disposed && epoch === generation && !isDocumentHidden()) {
      timer = setTimeout(poll, nextDelay())
    }
  }
  const onVisibilityChange = () => {
    if (isDocumentHidden()) {
      clearTimeout(timer)
      timer = undefined
      return
    }
    clearTimeout(timer)
    void poll()
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }
  const unsubscribe = subscribeAppEvents(event => {
    if (disposed || isDocumentHidden()) return
    const eventName = String(event.event || '').trim()
    if (!QUEUE_WAKE_EVENTS.has(eventName)) return
    const selection = target()
    if (eventName !== 'stream_gap' && (event.graph_id !== selection.graph || event.node_instance_id !== selection.node)) return
    clearTimeout(timer)
    void poll()
  })
  async function act(id: string, action: QueueAction): Promise<boolean> {
    if (busyId.value) return false
    const selection = target(), generation = epoch
    busyId.value = id
    actionError.value = ''
    ++revision // Ignore any read started before this command.
    try {
      const result = await changeQueuedMessage(selection, id, action)
      if (!disposed && epoch === generation) {
        ++revision
        queue.value = result
        if (result.created_session_id) onCreatedSession?.(result.created_session_id)
        return true
      }
    } catch (cause) {
      if (!disposed && epoch === generation) {
        actionError.value = String(cause instanceof Error ? cause.message : cause)
        await refresh()
      }
    } finally {
      if (epoch === generation) busyId.value = ''
    }
    return false
  }
  watch(() => JSON.stringify(target()), () => {
    ++epoch
    ++revision
    clearTimeout(timer)
    queue.value = null
    actionError.value = ''
    readError.value = ''
    busyId.value = ''
    void poll()
  }, { immediate: true })
  watch(refreshKey, () => { void refresh() })
  onScopeDispose(() => {
    disposed = true
    ++epoch
    clearTimeout(timer)
    unsubscribe()
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
  })
  return { queue, error, busyId, act, refresh }
}
