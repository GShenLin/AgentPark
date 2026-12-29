import { watch, type ComputedRef, type Ref } from 'vue'
import {
  listGraphs,
  loadGraph,
  openGraphFolder,
  renameGraph,
  setGraphVisibility,
  type GraphConfig,
  type GraphInfo,
} from '../api'
import type { AgentBoardContext } from '../components/agent-board/context'
import { clearProjectMemory } from '../projectMemory'
import { canDeleteProject, deleteProjectWithUndo } from '../projectDeletion'
import type { DesktopWorkspacePanelId } from '../workspaceDirectoryFeatures'
import { resolveWorkspaceEscapeAction } from '../workspaceKeyboard'
import { useDeletionUndo } from './useDeletionUndo'
import type { GraphNodeFocusRequest } from './useGlobalState'
import {
  areNavigationEntriesEqual,
  isEditableNavigationTarget,
  normalizeNavigationEntry,
  useNavigationHistory,
  type NavigationHistoryEntry,
} from './useNavigationHistory'

export function hasBlockingWorkspaceDialog() {
  return Array.from(
    document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"], dialog[open], #workspace-personal-menu:popover-open'),
  ).some((dialog) => dialog.getClientRects().length > 0)
}

export function useDesktopWorkspaceActions(options: {
  agentBoard: AgentBoardContext
  isDeveloper: ComputedRef<boolean>
  workspaceReady: Ref<boolean>
  homeOpen: Ref<boolean>
  activeFeature: Ref<DesktopWorkspacePanelId | undefined>
  projectView: Ref<'board' | 'conversation'>
  projectFormOpen: Ref<boolean>
  projectCatalog: Ref<GraphInfo[]>
  directoryNodes: ComputedRef<Record<string, readonly { id: string }[]>>
  currentGraphId: Ref<string | null>
  currentGraphName: Ref<string | null>
  currentGraphWorkingPath: Ref<string>
  selectedNodeId: Ref<string | null>
  currentSessionId: Ref<string | null>
  graphLoadRequest: Ref<GraphConfig | null>
  graphNodeFocusRequest: Ref<GraphNodeFocusRequest | null>
  lastError: Ref<string | null>
  featureSettings: Ref<{ requestBack: () => void; confirmLeave: () => boolean } | null>
  scheduledTasks: Ref<{ requestBack: () => void; confirmLeave: () => boolean } | null>
  openHome: () => void
  openDirectoryFeature: (next?: DesktopWorkspacePanelId) => boolean
  openWorkspaceProject: (
    graphId: string,
    focus?: Omit<GraphNodeFocusRequest, 'nonce'> & { nonce?: number },
    view?: 'board' | 'conversation',
  ) => Promise<void>
  openNodeTarget: (request: Omit<GraphNodeFocusRequest, 'nonce'> & { nonce?: number }) => Promise<void>
}) {
  const { undoLastDeletion } = useDeletionUndo()
  const navigationHistory = useNavigationHistory({ maxEntries: 100 })
  let pendingTarget: NavigationHistoryEntry | null = null
  let pendingTimer: ReturnType<typeof setTimeout> | null = null

  function clearPendingTarget() {
    pendingTarget = null
    if (pendingTimer !== null) {
      clearTimeout(pendingTimer)
      pendingTimer = null
    }
  }

  function setPendingTarget(entry: NavigationHistoryEntry) {
    clearPendingTarget()
    pendingTarget = normalizeNavigationEntry(entry)
    pendingTimer = setTimeout(() => {
      pendingTarget = null
      pendingTimer = null
    }, 1500)
  }

  function currentNavigationEntry(): NavigationHistoryEntry | null {
    if (!options.workspaceReady.value) return null
    if (options.activeFeature.value) {
      return {
        graphId: options.currentGraphId.value,
        nodeId: null,
        sessionId: null,
        viewMode: options.activeFeature.value,
      }
    }
    if (options.homeOpen.value) {
      return { graphId: null, nodeId: null, sessionId: null, viewMode: 'home' }
    }
    const graphId = options.currentGraphId.value
    if (!graphId) return null
    if (options.projectView.value === 'conversation') {
      return {
        graphId,
        nodeId: options.selectedNodeId.value,
        sessionId: options.currentSessionId.value,
        viewMode: 'conversation',
      }
    }
    return {
      graphId,
      nodeId: options.selectedNodeId.value,
      sessionId: null,
      viewMode: 'board',
    }
  }

  watch(
    [
      options.workspaceReady,
      options.homeOpen,
      options.activeFeature,
      options.currentGraphId,
      options.selectedNodeId,
      options.currentSessionId,
      options.projectView,
    ],
    () => {
      const entry = currentNavigationEntry()
      if (!entry) return
      const normalized = normalizeNavigationEntry(entry)
      if (pendingTarget) {
        if (
          areNavigationEntriesEqual(normalized, pendingTarget)
          || (pendingTarget.viewMode === 'conversation'
            && normalized.viewMode === 'conversation'
            && normalized.graphId === pendingTarget.graphId
            && normalized.nodeId === pendingTarget.nodeId
            && pendingTarget.sessionId === null
            && normalized.sessionId !== null)
        ) {
          clearPendingTarget()
        }
        return
      }
      const prev = navigationHistory.current.value
      if (
        prev
        && prev.viewMode === 'conversation'
        && normalized.viewMode === 'conversation'
        && prev.graphId === normalized.graphId
        && prev.nodeId === normalized.nodeId
        && prev.sessionId === null
        && normalized.sessionId !== null
      ) {
        navigationHistory.replaceCurrent(normalized)
        return
      }
      navigationHistory.push(normalized)
    },
  )

  function navigationEntryExists(entry: NavigationHistoryEntry): boolean {
    if (entry.viewMode === 'home') return true
    if (entry.viewMode !== 'board' && entry.viewMode !== 'conversation') {
      return options.isDeveloper.value
    }
    if (!entry.graphId) return false
    if (!options.projectCatalog.value.some((project) => project.id === entry.graphId)) return false
    if (!entry.nodeId) return true
    if (entry.graphId === options.currentGraphId.value) {
      return options.agentBoard.nodes.value.some((node) => node.id === entry.nodeId)
    }
    const nodes = options.directoryNodes.value[entry.graphId]
    // A missing project directory may still be loading. An empty list is authoritative.
    return nodes === undefined || nodes.some(node => node.id === entry.nodeId)
  }

  async function applyNavigationEntry(entry: NavigationHistoryEntry) {
    setPendingTarget(entry)
    await navigationHistory.runWithoutRecording(async () => {
      if (entry.viewMode === 'home') {
        options.openHome()
        return
      }
      if (entry.viewMode !== 'board' && entry.viewMode !== 'conversation') {
        options.openDirectoryFeature(entry.viewMode)
        return
      }
      if (!entry.graphId) return
      if (entry.viewMode === 'conversation' && entry.nodeId) {
        await options.openNodeTarget({
          graphId: entry.graphId,
          nodeId: entry.nodeId,
          sessionId: entry.sessionId ?? undefined,
        })
        return
      }
      await options.openWorkspaceProject(entry.graphId, undefined, entry.viewMode)
    })
  }

  function navigateHistory(direction: 'back' | 'forward') {
    const activePanel = options.featureSettings.value ?? options.scheduledTasks.value
    if (activePanel && !activePanel.confirmLeave()) return
    const target = direction === 'back'
      ? navigationHistory.back(navigationEntryExists)
      : navigationHistory.forward(navigationEntryExists)
    if (!target) return
    void applyNavigationEntry(target).catch((error: unknown) => {
      clearPendingTarget()
      options.lastError.value = error instanceof Error ? error.message : String(error)
    })
  }

  function onUndoKeyDown(event: KeyboardEvent) {
    if (isEditableNavigationTarget(event.target)) return
    if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return
    if (event.key.toLowerCase() !== 'z') return
    event.preventDefault()
    options.lastError.value = null
    void undoLastDeletion()
      .then(async (restored) => {
        if (!restored) return
        const graphId = String(restored.result.graph_id || '').trim()
        if (restored.result.kind === 'delete_graph') {
          options.currentGraphId.value = graphId || options.currentGraphId.value
          options.currentGraphName.value = graphId || options.currentGraphName.value
          options.graphLoadRequest.value = await loadGraph(graphId)
          try {
            options.projectCatalog.value = await listGraphs()
          } catch (error: unknown) {
            options.lastError.value = error instanceof Error ? error.message : String(error)
          }
        } else if (graphId === (options.currentGraphId.value || 'default')) {
          await options.agentBoard.refreshNodeConfigsAndMemory()
          if (restored.result.kind === 'delete_node' && restored.result.node_id) {
            await options.agentBoard.selectAndFocusNode(restored.result.node_id).catch(() => false)
          }
        }
      })
      .catch((error: any) => {
        options.lastError.value = `Undo failed: ${String(error?.message || error)}`
      })
  }

  function onWorkspaceKeyDown(event: KeyboardEvent) {
    const escapeAction = resolveWorkspaceEscapeAction(event, {
      activeView: options.activeFeature.value ? 'settings' : 'board',
      hasBlockingDialog: event.key === 'Escape' && hasBlockingWorkspaceDialog(),
      isDesktopWindow: !!window.agentParkWorkspaceWindow,
    })
    if (escapeAction === 'settings-back') {
      event.preventDefault()
      const panel = options.featureSettings.value ?? options.scheduledTasks.value
      panel?.requestBack()
      return
    }
    if (escapeAction === 'close-window') {
      event.preventDefault()
      window.agentParkWorkspaceWindow!.close()
      return
    }
    if (!options.activeFeature.value && !options.projectFormOpen.value) onUndoKeyDown(event)
  }

  async function renameDirectoryProject(graphId: string, name: string) {
    const saved = await renameGraph(graphId, name)
    options.projectCatalog.value = options.projectCatalog.value.map(project =>
      project.id === graphId ? { ...project, name: saved.name } : project)
    if (options.currentGraphId.value === graphId) options.currentGraphName.value = saved.name
  }

  function openDirectoryProjectFolder(project: GraphInfo) {
    return openGraphFolder(project.id)
  }

  async function toggleDirectoryProjectPrivacy(project: GraphInfo) {
    const updated = await setGraphVisibility(project.id, !project.private)
    options.projectCatalog.value = options.projectCatalog.value.map(item =>
      item.id === project.id ? { ...item, private: updated.private } : item)
  }

  async function clearDirectoryProjectMemory(project: GraphInfo) {
    try {
      await clearProjectMemory(project.id)
    } finally {
      if (options.currentGraphId.value === project.id) {
        void options.agentBoard.refreshNodeConfigsAndMemory().catch(error => {
          options.lastError.value = error instanceof Error ? error.message : String(error)
        })
      }
    }
  }

  async function deleteDirectoryProject(project: GraphInfo) {
    if (!options.isDeveloper.value || !canDeleteProject(project)) return
    await deleteProjectWithUndo(project)
    options.projectCatalog.value = options.projectCatalog.value.filter(item => item.id !== project.id)
    navigationHistory.pruneMissing(navigationEntryExists)
    if (options.currentGraphId.value !== project.id) return

    options.currentGraphId.value = null
    options.currentGraphName.value = null
    options.currentGraphWorkingPath.value = ''
    options.graphLoadRequest.value = null
    options.graphNodeFocusRequest.value = null
    options.workspaceReady.value = false
    options.openHome()
    const next = options.projectCatalog.value.find(item => item.id === 'default') ?? options.projectCatalog.value[0]
    if (!next) return
    try { await options.openWorkspaceProject(next.id) }
    catch (error) {
      options.homeOpen.value = true
      options.lastError.value = error instanceof Error ? error.message : String(error)
    }
  }

  return {
    canGoBack: navigationHistory.canGoBack,
    canGoForward: navigationHistory.canGoForward,
    navigateBack: () => navigateHistory('back'),
    navigateForward: () => navigateHistory('forward'),
    pruneNavigationHistory: () => navigationHistory.pruneMissing(navigationEntryExists),
    onWorkspaceKeyDown,
    renameDirectoryProject,
    openDirectoryProjectFolder,
    toggleDirectoryProjectPrivacy,
    clearDirectoryProjectMemory,
    deleteDirectoryProject,
  }
}
