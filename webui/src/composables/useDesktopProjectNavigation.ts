import { nextTick, type ComputedRef, type Ref } from 'vue'
import { loadGraph, setStartupGraphConfig, type GraphConfig, type WorkspaceBootstrap } from '../api'
import type { AgentBoardContext } from '../components/agent-board/context'
import { readWorkspaceNodeLink } from '../workspaceNodeLink'
import type { DesktopWorkspacePanelId } from '../workspaceDirectoryFeatures'
import type { GraphNodeFocusRequest } from './useGlobalState'
import type { WorkAlertNavigationRequest } from './useWorkAlerts'

export function useDesktopProjectNavigation(options: {
  agentBoard: AgentBoardContext
  isDeveloper: ComputedRef<boolean>
  workspaceReady: Ref<boolean>
  homeOpen: Ref<boolean>
  activeFeature: Ref<DesktopWorkspacePanelId | undefined>
  projectView: Ref<'board' | 'conversation'>
  projectPanelOpen: Ref<boolean>
  projectFormOpen: Ref<boolean>
  projectFormExistingId: Ref<string | undefined>
  projectCreateStatus: Ref<string | null>
  creatingProject: Ref<boolean>
  createNewGraph: (name: string, folder: string, existingId?: string) => Promise<{ warning?: string } | null | undefined>
  currentGraphId: Ref<string | null>
  currentGraphName: Ref<string | null>
  currentGraphWorkingPath: Ref<string>
  selectedNodeId: Ref<string | null>
  memoryMode: Ref<'agent' | 'file' | 'graph'>
  graphLoadRequest: Ref<GraphConfig | null>
  graphNodeFocusRequest: Ref<GraphNodeFocusRequest | null>
  nodeCreationRequest: Ref<{ projectId: string | null } | null>
  lastError: Ref<string | null>
  featureSettings: Ref<{ confirmLeave: () => boolean } | null>
  scheduledTasks: Ref<{ confirmLeave: () => boolean } | null>
  completeWorkAlertNavigation: (nonce: number) => void
}) {
  let graphNavigationVersion = 0

  function openDirectoryFeature(next?: DesktopWorkspacePanelId) {
    if (next === options.activeFeature.value) return true
    if (next && !options.isDeveloper.value) return false
    const panel = options.featureSettings.value ?? options.scheduledTasks.value
    if (panel && !panel.confirmLeave()) return false
    options.activeFeature.value = next
    return true
  }

  function switchProjectView(view: 'board' | 'conversation') {
    if (view === options.projectView.value) return
    options.agentBoard.openGraphPanel()
    options.projectView.value = view
    const nodeId = options.selectedNodeId.value
    if (view === 'conversation' && nodeId) options.agentBoard.selectNode(nodeId)
    if (view === 'board') void nextTick(() => options.agentBoard.viewport.fit())
  }

  function openHome() {
    if (!openDirectoryFeature()) return
    options.agentBoard.openGraphPanel()
    options.projectPanelOpen.value = false
    options.homeOpen.value = true
  }

  async function openNodePalette(projectId: string | null = null) {
    if (!options.isDeveloper.value || !options.workspaceReady.value || !openDirectoryFeature()) return
    options.agentBoard.openGraphPanel()
    options.projectPanelOpen.value = false
    options.homeOpen.value = false
    options.projectView.value = 'board'
    await nextTick()
    options.nodeCreationRequest.value = { projectId }
  }

  function openProjectForm(existingId?: string) {
    if (!options.isDeveloper.value || options.creatingProject.value || !openDirectoryFeature()) return
    options.projectPanelOpen.value = false
    options.projectCreateStatus.value = null
    options.projectFormExistingId.value = existingId
    options.projectFormOpen.value = true
  }

  async function submitNewProject(name: string, folder: string) {
    if (options.creatingProject.value) return
    ++graphNavigationVersion
    const result = await options.createNewGraph(name, folder, options.projectFormExistingId.value)
    if (!result) return
    options.workspaceReady.value = true
    options.projectFormOpen.value = false
    options.homeOpen.value = false
    options.projectView.value = 'conversation'
    if (result.warning) options.lastError.value = result.warning
  }

  async function closeMemoryOverlay() {
    if (options.projectPanelOpen.value) {
      options.projectPanelOpen.value = false
      if (options.projectView.value === 'conversation' && options.selectedNodeId.value) {
        options.memoryMode.value = 'agent'
      } else {
        options.agentBoard.openGraphPanel()
      }
      return
    }
    if (options.memoryMode.value === 'graph') return
    const nodeId = String(options.selectedNodeId.value || '').trim()
    options.agentBoard.openGraphPanel()
    if (!nodeId) return
    await nextTick()
    await options.agentBoard.focusNodeInViewport(nodeId)
  }

  async function openWorkspaceProject(
    graphId: string,
    focus?: Omit<GraphNodeFocusRequest, 'nonce'> & { nonce?: number },
    view: 'board' | 'conversation' = focus?.settings ? 'board' : 'conversation',
  ) {
    if (!openDirectoryFeature()) return
    const navigationVersion = ++graphNavigationVersion
    options.lastError.value = null
    options.projectFormOpen.value = false
    options.projectPanelOpen.value = false
    options.homeOpen.value = false
    if (options.workspaceReady.value && options.currentGraphId.value === graphId) {
      if (focus) {
        options.agentBoard.openGraphPanel()
        options.projectView.value = view
        options.graphNodeFocusRequest.value = { ...focus, graphId, nonce: focus.nonce ?? Date.now() }
      } else {
        options.graphNodeFocusRequest.value = null
        switchProjectView(view)
      }
      return
    }
    const targetGraph = await loadGraph(graphId)
    if (navigationVersion !== graphNavigationVersion) return
    const resolvedId = String(targetGraph.id || graphId).trim() || graphId
    options.selectedNodeId.value = null
    options.currentGraphId.value = resolvedId
    options.currentGraphName.value = String(targetGraph.name || resolvedId)
    options.currentGraphWorkingPath.value = String((targetGraph as { working_path?: unknown }).working_path || '').trim()
    options.graphLoadRequest.value = targetGraph
    options.graphNodeFocusRequest.value = focus ? { ...focus, graphId: resolvedId, nonce: focus.nonce ?? Date.now() } : null
    if (!focus) options.agentBoard.openGraphPanel()
    options.projectView.value = view
    options.workspaceReady.value = true
    await setStartupGraphConfig(resolvedId, options.currentGraphName.value || resolvedId).catch(() => null)
  }

  async function openNodeTarget(request: Omit<GraphNodeFocusRequest, 'nonce'> & { nonce?: number }) {
    const graphId = String(request.graphId || '').trim()
    const nodeId = String(request.nodeId || '').trim()
    if (graphId && nodeId) await openWorkspaceProject(graphId, { ...request, nodeId })
  }

  async function activateDirectoryNodeBoard(graphId: string) {
    const navigationVersion = graphNavigationVersion + 1
    await openWorkspaceProject(graphId, undefined, 'board')
    const isCurrent = () => navigationVersion === graphNavigationVersion
      && options.currentGraphId.value === graphId
      && !options.homeOpen.value
      && !options.activeFeature.value
    if (!isCurrent()) return false
    options.agentBoard.openGraphPanel()
    await options.agentBoard.refreshNodeConfigsAndMemory()
    return isCurrent()
  }

  function openDirectoryNode(graphId: string, nodeId: string, settings: boolean) {
    void openNodeTarget({ graphId, nodeId, settings }).catch((error: unknown) => {
      options.lastError.value = error instanceof Error ? error.message : String(error)
    })
  }

  function openProjectFromDirectory(graphId: string) {
    void openWorkspaceProject(graphId).catch((error: unknown) => {
      options.lastError.value = error instanceof Error ? error.message : String(error)
    })
  }

  function openNodeFromSettings(target: Omit<GraphNodeFocusRequest, 'nonce'>) {
    if (!openDirectoryFeature()) return
    void openNodeTarget(target).catch((error: unknown) => {
      options.lastError.value = error instanceof Error ? error.message : String(error)
    })
  }

  function consumeWorkAlertNavigation(request: WorkAlertNavigationRequest) {
    void openNodeTarget(request)
      .catch((error: unknown) => {
        options.lastError.value = String((error as { message?: unknown })?.message || error)
      })
      .finally(() => options.completeWorkAlertNavigation(request.nonce))
  }

  async function initializeStartupGraph(bootstrap: WorkspaceBootstrap) {
    if (graphNavigationVersion !== 0) return
    const startupNavigationVersion = graphNavigationVersion
    try {
      const linkedNode = readWorkspaceNodeLink(window.location.href)
      const targetGraph = linkedNode ? await loadGraph(linkedNode.graphId) : bootstrap.startup_graph
      if (startupNavigationVersion !== graphNavigationVersion) return
      const resolvedId = String(targetGraph?.id || 'default')
      options.currentGraphId.value = resolvedId
      options.currentGraphName.value = String(targetGraph?.name || resolvedId)
      options.currentGraphWorkingPath.value = String((targetGraph as { working_path?: unknown })?.working_path || '').trim()
      options.graphLoadRequest.value = targetGraph
      options.workspaceReady.value = true
      if (linkedNode) {
        options.homeOpen.value = false
        options.projectView.value = 'conversation'
        await nextTick()
        if (startupNavigationVersion !== graphNavigationVersion) return
        options.graphNodeFocusRequest.value = { ...linkedNode, graphId: resolvedId, nonce: Date.now() }
      }
    } catch (error: unknown) {
      options.lastError.value = error instanceof Error ? error.message : String(error)
    }
  }

  return {
    openDirectoryFeature,
    switchProjectView,
    openHome,
    openNodePalette,
    openProjectForm,
    submitNewProject,
    closeMemoryOverlay,
    openWorkspaceProject,
    openNodeTarget,
    activateDirectoryNodeBoard,
    openDirectoryNode,
    openProjectFromDirectory,
    openNodeFromSettings,
    consumeWorkAlertNavigation,
    initializeStartupGraph,
  }
}
