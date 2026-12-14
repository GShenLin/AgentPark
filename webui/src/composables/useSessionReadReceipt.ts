import { computed, onScopeDispose, ref, watch, type Ref } from 'vue'
import { acknowledgeSessionCompletion, type SessionTarget } from '../nodeSessionsApi'
import { acknowledgeSessionWorkAlerts } from './useWorkAlerts'

export function useSessionReadReceipt(options: {
  target: SessionTarget
  sessionId: string
  renderedCompletionId: Ref<string | null>
  requestedCompletionId: () => string | null
  visible: Ref<boolean>
  onRead: () => void
  report: (message: string) => void
}) {
  const { target, sessionId, renderedCompletionId, requestedCompletionId, visible, onRead, report } = options
  const interactedCompletionId = ref<string | null>(null)
  // Focus and rendering can both happen automatically. A read request applies only to the completion the user opened or interacted with.
  const requestedRenderedCompletion = computed(() => {
    const receipt = renderedCompletionId.value
    return receipt === requestedCompletionId() || receipt === interactedCompletionId.value ? receipt : null
  })
  const focused = ref(false)
  const updateFocus = () => { focused.value = document.visibilityState === 'visible' && document.hasFocus() }
  updateFocus()
  window.addEventListener('focus', updateFocus)
  window.addEventListener('blur', updateFocus)
  document.addEventListener('visibilitychange', updateFocus)
  onScopeDispose(() => {
    window.removeEventListener('focus', updateFocus)
    window.removeEventListener('blur', updateFocus)
    document.removeEventListener('visibilitychange', updateFocus)
  })

  let acknowledged: string | null = null
  watch([requestedRenderedCompletion, visible, focused], async ([receipt, shown, hasFocus], _, onCleanup) => {
    if (!receipt || receipt === acknowledged || !shown || !hasFocus) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    try {
      const result = await acknowledgeSessionCompletion(target, sessionId, receipt, controller.signal)
      if (!controller.signal.aborted) {
        if (result.read_completion_cursor) acknowledgeSessionWorkAlerts(target, sessionId, result.read_completion_cursor)
        acknowledged = receipt
        onRead()
      }
    } catch (error) {
      if (!controller.signal.aborted) report(error instanceof Error ? error.message : String(error))
    }
  }, { flush: 'post' })
  return {
    requestRenderedCompletionRead() {
      if (visible.value) interactedCompletionId.value = renderedCompletionId.value
    },
  }
}
