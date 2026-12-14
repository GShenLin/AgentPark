import { ref } from 'vue'
import {
  listCliSessions,
  selectCliSession,
  type CliSessionListResponse,
} from '../api'

type CliSessionSelectionState = Awaited<ReturnType<typeof selectCliSession>>

export function useCliSessions(options: {
  getNodeId: () => string
  getGraphId: () => string
  getSessionId?: () => string
  isEnabled?: () => boolean
  onAfterSelect?: (state: CliSessionSelectionState) => void | Promise<void>
  onNewSession?: () => void
  onError?: (error: unknown) => void
}) {
  const cliSessionState = ref<CliSessionListResponse | null>(null)
  const cliSessionLoading = ref(false)
  let cliSessionRequestGeneration = 0
  let selecting: { nodeId: string; graphId: string } | null = null

  function currentSelection() {
    return {
      nodeId: String(options.getNodeId() || '').trim(),
      graphId: String(options.getGraphId() || 'default').trim() || 'default',
    }
  }

  function isStillCurrent(nodeId: string, graphId: string) {
    const current = currentSelection()
    return current.nodeId === nodeId && current.graphId === graphId
  }

  function resetCliSessions() {
    cliSessionRequestGeneration += 1
    selecting = null
    cliSessionState.value = null
    cliSessionLoading.value = false
  }

  async function refreshCliSessions() {
    const { nodeId, graphId } = currentSelection()
    // The selection response already includes the updated list for this target.
    if (selecting?.nodeId === nodeId && selecting.graphId === graphId) return
    const generation = ++cliSessionRequestGeneration
    if (!nodeId || (options.isEnabled && !options.isEnabled())) {
      cliSessionState.value = null
      cliSessionLoading.value = false
      return
    }
    cliSessionLoading.value = true
    try {
      const state = await listCliSessions(nodeId, graphId, options.getSessionId?.())
      if (generation !== cliSessionRequestGeneration) return
      if (!isStillCurrent(nodeId, graphId)) return
      cliSessionState.value = state.supported ? state : null
    } catch {
      if (generation === cliSessionRequestGeneration) cliSessionState.value = null
    } finally {
      if (generation === cliSessionRequestGeneration) cliSessionLoading.value = false
    }
  }

  async function chooseCliSession(sessionId: string) {
    const selection = currentSelection()
    const { nodeId, graphId } = selection
    if (!nodeId || cliSessionLoading.value) return
    if (options.isEnabled && !options.isEnabled()) return
    const generation = ++cliSessionRequestGeneration
    selecting = selection
    cliSessionLoading.value = true
    try {
      const state = await selectCliSession(nodeId, sessionId, graphId, options.getSessionId?.())
      if (generation !== cliSessionRequestGeneration || !isStillCurrent(nodeId, graphId)) return
      cliSessionState.value = state
      if (!sessionId && state.ok && state.is_new_session) options.onNewSession?.()
      if (options.onAfterSelect) await options.onAfterSelect(state)
    } catch (error) {
      if (generation === cliSessionRequestGeneration) options.onError?.(error)
    } finally {
      if (selecting === selection) selecting = null
      if (generation === cliSessionRequestGeneration) cliSessionLoading.value = false
    }
  }

  function cliMemoryClearTargetLabel(nodeId: string) {
    const safeNodeId = String(nodeId || '').trim()
    return cliSessionState.value?.supported
      ? `the current ${cliSessionState.value.session_label} Session memory for node "${safeNodeId}"`
      : `all memory for node "${safeNodeId}"`
  }

  return {
    cliSessionState,
    cliSessionLoading,
    refreshCliSessions,
    chooseCliSession,
    resetCliSessions,
    cliMemoryClearTargetLabel,
  }
}
