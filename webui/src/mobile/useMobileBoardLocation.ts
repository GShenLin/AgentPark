import { nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { useMobileWorkspace } from './useMobileWorkspace'
import { readWorkspaceNodeLink } from '../workspaceNodeLink'
import type { DesktopConversationLocation } from '../apiTypes'

type Workspace = ReturnType<typeof useMobileWorkspace>
const GRAPH_PARAM = 'mobile_graph'
const NODE_PARAM = 'mobile_node'
const SESSION_PARAM = 'mobile_session'

// The device is already identified by /board/:peerId. Keep only navigation IDs
// in the URL so remounts and browser reloads can fetch fresh device state.
export function useMobileBoardLocation(
  workspace: Workspace, enabled: boolean,
  desktopEntry?: { conversation: DesktopConversationLocation | null; startupGraphId: string },
  selectedSessionId?: () => string | undefined,
) {
  const restoring = ref(true)
  const initialized = ref(false)
  let disposed = false
  const selectionKey = () => JSON.stringify([
    workspace.view.value, workspace.selectedGraph.value?.id, workspace.selectedNode.value?.id,
    workspace.view.value === 'sessions' ? selectedSessionId?.() : undefined,
  ])
  let savedSelection: string | undefined

  function saveLocation() {
    if (!enabled || restoring.value || disposed) return
    const selection = selectionKey()
    if (selection === savedSelection) return
    const url = new URL(window.location.href)
    // Once navigation changes, replace an incoming node link with the live location.
    url.searchParams.delete('graph')
    url.searchParams.delete('node')
    const graphId = workspace.selectedGraph.value?.id
    const nodeId = workspace.selectedNode.value?.id
    if (!graphId || url.searchParams.get(GRAPH_PARAM) !== graphId || nodeId) url.searchParams.delete('mobile_group')
    if (graphId) url.searchParams.set(GRAPH_PARAM, graphId)
    else url.searchParams.delete(GRAPH_PARAM)
    if (graphId && nodeId) url.searchParams.set(NODE_PARAM, nodeId)
    else url.searchParams.delete(NODE_PARAM)
    const sessionId = nodeId && workspace.view.value === 'sessions' ? selectedSessionId?.() : undefined
    if (sessionId) url.searchParams.set(SESSION_PARAM, sessionId)
    else url.searchParams.delete(SESSION_PARAM)
    if (url.href !== window.location.href) window.history.replaceState(window.history.state, '', url)
    savedSelection = selection
  }

  const stopWatching = watch(
    selectionKey,
    saveLocation, { flush: 'post' },
  )
  onBeforeUnmount(() => {
    saveLocation()
    disposed = true
    stopWatching()
  })

  let initialization: Promise<void> | null = null
  function initialize() {
    if (!initialization) initialization = restoreSavedLocation().finally(() => { initialization = null })
    return initialization
  }

  async function restoreSavedLocation() {
    restoring.value = true
    const url = enabled ? new URL(window.location.href) : null
    const graphId = url?.searchParams.get(GRAPH_PARAM)
    const nodeId = url?.searchParams.get(NODE_PARAM)
    const sessionId = url?.searchParams.get(SESSION_PARAM)
    try {
      const linkedNode = readWorkspaceNodeLink(window.location.href)
      if (linkedNode) await workspace.restoreLocation('local', linkedNode.graphId, linkedNode.nodeId)
      else if (sessionId && graphId && nodeId) await workspace.restoreLocation('local', graphId, nodeId, false, sessionId)
      else if (graphId || nodeId) await workspace.restoreLocation('local', graphId || undefined, nodeId || undefined)
      else if (desktopEntry?.conversation) {
        const recent = desktopEntry.conversation
        await workspace.restoreLocation('local', recent.graph_id, recent.node_id, false, recent.session_id ?? undefined)
      }
      else if (desktopEntry) await workspace.restoreLocation('local', desktopEntry.startupGraphId)
      else if (enabled) await workspace.restoreLocation('local')
      else await workspace.loadPcs()
      if (disposed || workspace.error.value) return
      initialized.value = true
      workspace.activateConnection()
    } catch (cause) {
      if (!disposed) workspace.error.value = cause instanceof Error ? cause.message : String(cause)
    } finally {
      // Drain selection watchers while writes are suspended. A failed restore
      // must retain the original destination for the next connection attempt.
      await nextTick()
      savedSelection = selectionKey()
      restoring.value = false
    }
  }

  return { initialize, restoring, initialized }
}
