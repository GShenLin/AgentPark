import { computed, onScopeDispose, ref, watch } from 'vue'
import { changeQueuedMessage, readMessageQueue, type MessageQueue, type QueueAction, type QueueTarget } from '../queuedMessagesApi'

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
    const generation = epoch
    await refresh()
    if (!disposed && epoch === generation) timer = setTimeout(poll, 1500)
  }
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
  onScopeDispose(() => { disposed = true; ++epoch; clearTimeout(timer) })
  return { queue, error, busyId, act, refresh }
}
