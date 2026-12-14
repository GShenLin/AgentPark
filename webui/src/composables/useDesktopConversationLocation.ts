import { onBeforeUnmount, onMounted, watch } from 'vue'
import { saveDesktopConversation } from '../api'
import type { DesktopConversationLocation } from '../apiTypes'
import { t } from '../i18n'
import { useGlobalState } from './useGlobalState'

let pending = Promise.resolve()

export function useDesktopConversationLocation(
  enabled: () => boolean,
  graphId: () => string | null,
  nodeId: () => string | null | undefined,
  sessionId: () => string | null | undefined,
) {
  const { lastError } = useGlobalState()
  let current: DesktopConversationLocation | null = null

  function publish() {
    if (!current) return
    const location = current
    pending = pending.then(() => saveDesktopConversation(location)).catch((cause: unknown) => {
      if (location === current) {
        const error = cause instanceof Error ? cause.message : String(cause)
        lastError.value = t('mobile.saveDesktopConversationFailed', { error })
      }
    })
  }

  watch([enabled, graphId, nodeId, sessionId], ([active, graph, node, session]) => {
    current = active && graph && node && session !== undefined
      ? { graph_id: graph, node_id: node, session_id: session }
      : null
    publish()
  }, { immediate: true, flush: 'post' })
  onMounted(() => window.addEventListener('focus', publish))
  onBeforeUnmount(() => {
    window.removeEventListener('focus', publish)
    current = null
  })
}
