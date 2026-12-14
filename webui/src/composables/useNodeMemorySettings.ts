import { getCurrentScope, onScopeDispose, ref } from 'vue'
import { clearNodeInstanceMemory, listCliSessions } from '../api'
import { t } from '../i18n'
import { useGlobalState } from './useGlobalState'

export function useNodeMemorySettings(getTarget: () => { nodeId: string; graphId: string }) {
  const busy = ref(false)
  const cleared = ref(false)
  const error = ref('')
  const state = useGlobalState()
  let active = true
  if (getCurrentScope()) onScopeDispose(() => { active = false })

  async function clearMemory() {
    if (busy.value) return
    const { nodeId, graphId } = getTarget()
    if (!nodeId || !graphId) return
    busy.value = true
    cleared.value = false
    error.value = ''
    try {
      const session = await listCliSessions(nodeId, graphId)
      // Do not open a confirmation for a settings panel the user has left.
      if (!active || getTarget().nodeId !== nodeId || getTarget().graphId !== graphId) return
      const message = session.supported
        ? t('memory.clearSessionConfirm', { node: nodeId, session: session.session_label })
        : t('memory.clearAllConfirm', { node: nodeId })
      if (!window.confirm(message)) return
      await clearNodeInstanceMemory(nodeId, graphId)
      if (getTarget().nodeId === nodeId && getTarget().graphId === graphId) cleared.value = true
      if (state.selectedNodeId.value === nodeId && state.currentGraphId.value === graphId && state.memoryMode.value === 'agent') {
        state.memoryText.value = ''
        state.memoryMessages.value = []
        state.memoryLiveMessage.value = ''
        state.memoryThinkingMessage.value = ''
        state.memoryActivityMessage.value = ''
        state.memoryActivityBlocks.value = []
        state.memoryLiveResponses.value = {}
        state.memoryRefreshRequest.value += 1
      }
    } catch (cause) {
      error.value = cause instanceof Error ? cause.message : String(cause)
      state.lastError.value = error.value
    } finally {
      busy.value = false
    }
  }

  return { busy, cleared, error, clearMemory }
}
