import { ref } from 'vue'

type NodeRemovalTarget = { id: string; name: string; graphId: string }

export function useNodeRemoval(options: {
  target: () => NodeRemovalTarget | null
  remove: (id: string, graphId: string) => Promise<void>
}) {
  const busy = ref(false)
  const error = ref('')
  const pending = ref<NodeRemovalTarget | null>(null)

  function request() {
    const target = options.target()
    if (!target || busy.value) return
    pending.value = { ...target }
    error.value = ''
  }

  function cancel() { if (!busy.value) pending.value = null }

  async function confirm() {
    if (busy.value || !pending.value) return false
    const target = pending.value
    const current = options.target()
    if (!current || target.id !== current.id || target.graphId !== current.graphId) {
      pending.value = null
      return false
    }
    busy.value = true
    error.value = ''
    try {
      await options.remove(target.id, target.graphId)
      pending.value = null
      return true
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
      return false
    } finally {
      busy.value = false
    }
  }

  return { busy, error, pending, request, cancel, confirm }
}
