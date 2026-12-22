import { onScopeDispose, ref, watch, type Ref } from 'vue'
import { getAcpSessionState, type AcpSlashCommand } from '../acpSessionApi'
import type { SessionTarget } from '../nodeSessionsApi'

export function useAcpSlashCommands(options: {
  getTarget: () => SessionTarget
  getSessionId: () => string
  isEnabled: () => boolean
  isRunning: () => boolean
  getRefreshKey?: () => string
}): Ref<AcpSlashCommand[]> {
  const commands = ref<AcpSlashCommand[]>([])
  let controller: AbortController | null = null
  let requestSeq = 0

  function abortPending() {
    controller?.abort()
    controller = null
  }

  async function refresh() {
    abortPending()
    if (!options.isEnabled()) {
      commands.value = []
      return
    }
    const currentController = new AbortController()
    controller = currentController
    const seq = ++requestSeq
    try {
      const state = await getAcpSessionState(options.getTarget(), options.getSessionId(), {
        refresh: true,
        signal: currentController.signal,
      })
      if (seq !== requestSeq || currentController.signal.aborted) return
      commands.value = Array.isArray(state.commands) ? state.commands : []
    } catch {
      // Passive fetch stays silent if target binary or session state is not ready yet.
    }
  }

  watch(
    () => [
      options.isEnabled(),
      options.getTarget().graphId,
      options.getTarget().nodeId,
      options.getSessionId(),
      options.getRefreshKey?.() ?? '',
    ] as const,
    ([enabled, graphId, nodeId, sessionId], prev) => {
      if (!enabled) {
        abortPending()
        commands.value = []
        return
      }
      if (!prev || prev[1] !== graphId || prev[2] !== nodeId || prev[3] !== sessionId) {
        commands.value = []
      }
      void refresh()
    },
    { immediate: true },
  )

  watch(
    () => options.isRunning(),
    (running, wasRunning) => {
      if (wasRunning && !running && options.isEnabled()) {
        void refresh()
      }
    },
  )

  onScopeDispose(abortPending)
  return commands
}
