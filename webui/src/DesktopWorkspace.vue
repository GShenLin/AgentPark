<script setup lang="ts">
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import {
  getActiveApiBase,
  listGraphs,
  listProviders,
  loadGraph,
  openGraphFolder,
  renameGraph,
  setGraphVisibility,
  setStartupGraphConfig,
  type GraphInfo,
  type WorkspaceBootstrap,
} from './api'
import { useGlobalState, type GraphNodeFocusRequest } from './composables/useGlobalState'
import { useDeletionUndo } from './composables/useDeletionUndo'
import { useWorkAlerts, type WorkAlertNavigationRequest } from './composables/useWorkAlerts'
import AgentBoard from './components/AgentBoard.vue'
const ProjectKnowledgeDialog = defineAsyncComponent(() => import('./components/ProjectKnowledgeDialog.vue'))
import { clearProjectMemory } from './projectMemory'
import AppErrorToast from './components/AppErrorToast.vue'
import DesktopProjectConversation from './components/DesktopProjectConversation.vue'
const ProjectCreateDialog = defineAsyncComponent(() => import('./components/ProjectCreateDialog.vue'))
import type ScheduledTasksPanelType from './components/ScheduledTasksPanel.vue'
const ScheduledTasksPanel = defineAsyncComponent(() => import('./components/ScheduledTasksPanel.vue'))
import SelectionButton from './components/SelectionButton.vue'
import ActionButton from './components/ActionButton.vue'
import { useNewGraph } from './components/graph-browser/useNewGraph'
import WorkspaceConversationContent from './components/WorkspaceConversationContent.vue'
import ConversationWindow from './components/ConversationWindow.vue'
import { conversationWindowSettings } from './components/conversationWindowSettings'
import DesktopTopbar from './components/DesktopTopbar.vue'
import DesktopWorkspaceDirectory from './components/DesktopWorkspaceDirectory.vue'
import { presetProjectKey } from './components/settings/presetProject'
import type SettingsPageType from './components/SettingsPage.vue'
const SettingsPage = defineAsyncComponent(() => import('./components/SettingsPage.vue'))
import WorkspacePersonalMenu from './components/WorkspacePersonalMenu.vue'
import { isDesktopSettingsShortcut, workspaceDirectoryFeatures, type DesktopWorkspacePanelId } from './workspaceDirectoryFeatures'
import { AgentBoardKey } from './components/agent-board/context'
import NodeConfigDock from './components/agent-board/NodeConfigDock.vue'
import { NodeCreationProjectsKey } from './components/agent-board/nodeCreationProjects'
import { useAgentBoard } from './components/agent-board/useAgentBoard'
import { t } from './i18n'
import { normalizeAgentPanelSettings } from './agentPanelSettings'
import { resolveWorkspaceEscapeAction } from './workspaceKeyboard'
import { readWorkspaceNodeLink } from './workspaceNodeLink'
import { isPeerBoard, isRemoteBoard } from './portal/environment'
import WorkspaceHome from './components/WorkspaceHome.vue'
import WorkspacePhoneLink from './components/WorkspacePhoneLink.vue'
import { useDesktopNodeDirectory } from './composables/useDesktopNodeDirectory'
import { canSignInToWorkspace } from './workspaceAccountsApi'
import { canDeleteProject, deleteProjectWithUndo } from './projectDeletion'
import { saveProjectConversationNode } from './projectConversationSelection'
import { SelectionSideChatOpenKey, type SelectionSideChatRequest } from './components/selectionSend'
const SelectionSideChatPanel = defineAsyncComponent(() => import('./components/SelectionSideChatPanel.vue'))
const StartGroupChatDialog = defineAsyncComponent(() => import('./groups/StartGroupChatDialog.vue'))
const GroupBoardPanel = defineAsyncComponent(() => import('./groups/GroupBoardPanel.vue'))
import type { AgentGroupChat } from './groups/groupApi'

const props = defineProps<{ bootstrap: WorkspaceBootstrap }>()
defineEmits<{ switchAccount: [] }>()

const {
  lastError,
  graphLoadRequest,
  graphNodeFocusRequest,
  currentGraphId,
  currentGraphName,
  currentGraphWorkingPath,
  selectedNodeId,
  nodeSettingsRequest,
  nodeCreationRequest,
  memoryMode,
  providers,
  availableTools,
} = useGlobalState()
const { navigationRequest, completeWorkAlertNavigation } = useWorkAlerts()

const workspaceMounted = ref(false)
const workspaceReady = ref(false)
const projectView = ref<'board' | 'conversation'>('board')
const conversationSettingsOpen = ref(false)
const conversationActionsTarget = ref<HTMLElement | null>(null)
watch([currentGraphId, selectedNodeId, projectView], () => { conversationSettingsOpen.value = false })
const homeOpen = ref(new URL(window.location.href).searchParams.get('desktop_action') !== 'new-node')
const projectPanelOpen = ref(false)
const knowledgeProject = ref<GraphInfo | null>(null)
const activeFeature = ref<DesktopWorkspacePanelId>()
const featureSettings = ref<InstanceType<typeof SettingsPageType> | null>(null)
const scheduledTasks = ref<InstanceType<typeof ScheduledTasksPanelType> | null>(null)
const featureSection = computed(() => {
  const feature = activeFeature.value
  if (!feature || feature === 'settings') return undefined
  return isDesktopSettingsShortcut(feature) ? feature : workspaceDirectoryFeatures[feature].section ?? undefined
})
const projectFormOpen = ref(false)
const projectFormExistingId = ref<string>()
const workspacePanelOpen = computed(() => !activeFeature.value && !homeOpen.value && (projectPanelOpen.value
  || (projectView.value === 'board' && !projectFormOpen.value && memoryMode.value !== 'graph')))
const projectCatalog = ref(props.bootstrap.graphs)
const groupChatSource = ref<{ graphId: string; nodeId: string } | null>(null)
const activeGroupChat = ref<{ graphId: string; chat: AgentGroupChat } | null>(null)
watch([currentGraphId, selectedNodeId], ([graphId, nodeId]) => {
  if (!graphId || !nodeId) return
  try { saveProjectConversationNode(graphId, nodeId) }
  catch (error) { lastError.value = error instanceof Error ? error.message : String(error) }
})

function openGroupChat(graphId: string, chat: AgentGroupChat) {
  groupChatSource.value = null
  activeGroupChat.value = { graphId, chat }
}
const pairedBoard = isPeerBoard()
const arrangementScope = computed(() => JSON.stringify([pairedBoard ? window.location.pathname : getActiveApiBase(), props.bootstrap.access.client_id, props.bootstrap.access.username]))
const isDeveloper = computed(() => props.bootstrap.access.is_developer === true)
const projectCreateStatus = ref<string | null>(null)
const { creating: creatingProject, createNewGraph, createProjectForNode } = useNewGraph({ graphs: projectCatalog, graphStatus: projectCreateStatus })
provide(NodeCreationProjectsKey, { projects: projectCatalog, create: createProjectForNode, activate: activateDirectoryNodeBoard })
watch(() => props.bootstrap.graphs, graphs => { projectCatalog.value = graphs })
const agentBoard = useAgentBoard({
  ready: workspaceReady,
  initialNodes: props.bootstrap.nodes,
  boardLayoutDefaults: props.bootstrap.board_layout,
  onNodeConversationOpened: () => {
    projectPanelOpen.value = false
    projectView.value = 'conversation'
  },
  clipboardShortcuts: () => !homeOpen.value && projectView.value === 'board' && !projectFormOpen.value
    && !workspacePanelOpen.value && !activeFeature.value,
})
const selectedConversationNode = computed(() => agentBoard.nodes.value.find(node => node.id === selectedNodeId.value))

function toggleConversationSettings() {
  const node = selectedConversationNode.value
  if (!node) return
  conversationSettingsOpen.value = !conversationSettingsOpen.value
  if (conversationSettingsOpen.value) {
    void agentBoard.refreshNodeConfig(node.id).catch((error: unknown) => {
      lastError.value = error instanceof Error ? error.message : String(error)
    })
  }
}

provide(presetProjectKey, {
  graphId: computed(() => workspaceReady.value ? currentGraphId.value : null),
  nodeIds: () => agentBoard.nodes.value.map(node => node.id),
  refreshNodes: agentBoard.refreshNodeConfigsAndMemory,
})
const { directoryNodes, directoryError, renameOtherNode, refresh: refreshDirectoryNodes } = useDesktopNodeDirectory(projectCatalog, currentGraphId, agentBoard.nodes)
provide(AgentBoardKey, {
  ...agentBoard,
  canConfigure: isDeveloper,
  async deleteNodeCard(nodeId, graphId) {
    await agentBoard.deleteNodeCard(nodeId, graphId)
    if (graphId !== currentGraphId.value) await refreshDirectoryNodes()
  },
  openGraphPanel() {
    homeOpen.value = false
    projectView.value = 'board'
    agentBoard.openGraphPanel()
    projectPanelOpen.value = true
  },
})
const { undoLastDeletion } = useDeletionUndo()

const isLocalClient = ref(false)
const deviceName = ref('')
watch(() => props.bootstrap.mobile_pcs.find(pc => pc.id === 'local')?.name, name => {
  deviceName.value = name || t('personal.thisDevice')
}, { immediate: true })

function updateDeviceName(name: string) {
  deviceName.value = name
  document.title = name
}
const sessionsEnabled = computed(() => isLocalClient.value || (isRemoteBoard() && isDeveloper.value))
let graphNavigationVersion = 0
let stopWorkspaceNodeRequests: (() => void) | undefined

const agentPanelSettings = ref(props.bootstrap.agent_panel)
provide(conversationWindowSettings, agentPanelSettings)
const selectionSideChat = ref<SelectionSideChatRequest | null>(null)
let selectionSideChatNonce = 0
provide(SelectionSideChatOpenKey, request => {
  selectionSideChat.value = { ...request, nonce: ++selectionSideChatNonce }
})

function applyDefaultSettings(value: Record<string, unknown>) {
  agentPanelSettings.value = normalizeAgentPanelSettings(value.agentPanel)
  agentBoard.applyBoardLayoutDefaults(value)
}

function isEditableTarget(target: EventTarget | null) {
  return target instanceof HTMLElement && !!target.closest('input, textarea, [contenteditable="true"], select')
}

function onUndoKeyDown(event: KeyboardEvent) {
  if (isEditableTarget(event.target)) return
  if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey) return
  if (event.key.toLowerCase() !== 'z') return
  event.preventDefault()
  lastError.value = null
  void undoLastDeletion()
    .then(async (restored) => {
      if (!restored) return
      const graphId = String(restored.result.graph_id || '').trim()
      if (restored.result.kind === 'delete_graph') {
        currentGraphId.value = graphId || currentGraphId.value
        currentGraphName.value = graphId || currentGraphName.value
        graphLoadRequest.value = await loadGraph(graphId)
        try {
          projectCatalog.value = await listGraphs()
        } catch (error: unknown) {
          lastError.value = error instanceof Error ? error.message : String(error)
        }
      } else if (graphId === (currentGraphId.value || 'default')) {
        await agentBoard.refreshNodeConfigsAndMemory()
        if (restored.result.kind === 'delete_node' && restored.result.node_id) {
          await agentBoard.selectAndFocusNode(restored.result.node_id).catch(() => false)
        }
      }
    })
    .catch((error: any) => {
      lastError.value = `Undo failed: ${String(error?.message || error)}`
    })
}

function hasBlockingDialogForWorkspaceEscape() {
  return Array.from(document.querySelectorAll<HTMLElement>('[role="dialog"][aria-modal="true"], dialog[open], #workspace-personal-menu:popover-open'))
    .some((dialog) => dialog.getClientRects().length > 0)
}

function onWorkspaceKeyDown(event: KeyboardEvent) {
  const escapeAction = resolveWorkspaceEscapeAction(event, {
    activeView: activeFeature.value ? 'settings' : 'board',
    hasBlockingDialog: event.key === 'Escape' && hasBlockingDialogForWorkspaceEscape(),
    isDesktopWindow: !!window.agentParkWorkspaceWindow,
  })
  if (escapeAction === 'settings-back') {
    event.preventDefault()
    const panel = featureSettings.value ?? scheduledTasks.value
    panel?.requestBack()
    return
  }
  if (escapeAction === 'close-window') {
    event.preventDefault()
    window.agentParkWorkspaceWindow!.close()
    return
  }
  if (!activeFeature.value && !projectFormOpen.value) onUndoKeyDown(event)
}

async function renameDirectoryProject(graphId: string, name: string) {
  const saved = await renameGraph(graphId, name)
  projectCatalog.value = projectCatalog.value.map(project => project.id === graphId ? { ...project, name: saved.name } : project)
  if (currentGraphId.value === graphId) currentGraphName.value = saved.name
}

function openDirectoryProjectFolder(project: GraphInfo) {
  return openGraphFolder(project.id)
}

async function toggleDirectoryProjectPrivacy(project: GraphInfo) {
  const updated = await setGraphVisibility(project.id, !project.private)
  projectCatalog.value = projectCatalog.value.map(item => item.id === project.id ? { ...item, private: updated.private } : item)
}

async function clearDirectoryProjectMemory(project: GraphInfo) {
  try {
    await clearProjectMemory(project.id)
  } finally {
    if (currentGraphId.value === project.id) {
      void agentBoard.refreshNodeConfigsAndMemory().catch(error => {
        lastError.value = error instanceof Error ? error.message : String(error)
      })
    }
  }
}

async function deleteDirectoryProject(project: GraphInfo) {
  if (!isDeveloper.value || !canDeleteProject(project)) return
  await deleteProjectWithUndo(project)
  projectCatalog.value = projectCatalog.value.filter(item => item.id !== project.id)
  if (currentGraphId.value !== project.id) return

  currentGraphId.value = null
  currentGraphName.value = null
  currentGraphWorkingPath.value = ''
  graphLoadRequest.value = null
  graphNodeFocusRequest.value = null
  workspaceReady.value = false
  openHome()
  const next = projectCatalog.value.find(item => item.id === 'default') ?? projectCatalog.value[0]
  if (!next) return
  try { await openWorkspaceProject(next.id) }
  catch (error) {
    homeOpen.value = true
    lastError.value = error instanceof Error ? error.message : String(error)
  }
}

function openDirectoryFeature(next?: DesktopWorkspacePanelId) {
  if (next === activeFeature.value) return true
  if (next && !isDeveloper.value) return false
  const panel = featureSettings.value ?? scheduledTasks.value
  if (panel && !panel.confirmLeave()) return false
  activeFeature.value = next
  return true
}

function switchProjectView(view: 'board' | 'conversation') {
  if (view === projectView.value) return
  agentBoard.openGraphPanel()
  projectView.value = view
  const nodeId = selectedNodeId.value
  if (view === 'conversation' && nodeId) agentBoard.selectNode(nodeId)
  if (view === 'board') void nextTick(() => agentBoard.viewport.fit())
}

function openHome() {
  if (!openDirectoryFeature()) return
  agentBoard.openGraphPanel()
  projectPanelOpen.value = false
  homeOpen.value = true
}

async function openNodePalette(projectId: string | null = null) {
  if (!isDeveloper.value || !workspaceReady.value || !openDirectoryFeature()) return
  agentBoard.openGraphPanel()
  projectPanelOpen.value = false
  homeOpen.value = false
  projectView.value = 'board'
  await nextTick()
  nodeCreationRequest.value = { projectId }
}

function openDirectoryNode(graphId: string, nodeId: string, settings: boolean) {
  void openNodeTarget({ graphId, nodeId, settings }).catch((error: unknown) => {
    lastError.value = error instanceof Error ? error.message : String(error)
  })
}

function renameDirectoryNode(graphId: string, nodeId: string, name: string) {
  return graphId === currentGraphId.value ? agentBoard.renameNodeCard(nodeId, name) : renameOtherNode(graphId, nodeId, name)
}

function openProjectForm(existingId?: string) {
  if (!isDeveloper.value || creatingProject.value || !openDirectoryFeature()) return
  projectPanelOpen.value = false
  projectCreateStatus.value = null
  projectFormExistingId.value = existingId
  projectFormOpen.value = true
}

async function submitNewProject(name: string, folder: string) {
  if (creatingProject.value) return
  ++graphNavigationVersion
  const result = await createNewGraph(name, folder, projectFormExistingId.value)
  if (!result) return
  workspaceReady.value = true
  projectFormOpen.value = false
  homeOpen.value = false
  projectView.value = 'conversation'
  if (result.warning) lastError.value = result.warning
}

async function closeMemoryOverlay() {
  if (projectPanelOpen.value) {
    projectPanelOpen.value = false
    if (projectView.value === 'conversation' && selectedNodeId.value) memoryMode.value = 'agent'
    else agentBoard.openGraphPanel()
    return
  }
  if (memoryMode.value === 'graph') {
    return
  }
  const nodeId = String(selectedNodeId.value || '').trim()
  agentBoard.openGraphPanel()
  if (!nodeId) return
  await nextTick()
  await agentBoard.focusNodeInViewport(nodeId)
}

async function refreshProviders() {
  providers.value = await listProviders()
}

async function openNodeTarget(request: Omit<GraphNodeFocusRequest, 'nonce'> & { nonce?: number }) {
  const graphId = String(request.graphId || '').trim()
  const nodeId = String(request.nodeId || '').trim()
  if (graphId && nodeId) await openWorkspaceProject(graphId, { ...request, nodeId })
}

async function openWorkspaceProject(
  graphId: string,
  focus?: Omit<GraphNodeFocusRequest, 'nonce'> & { nonce?: number },
  view: 'board' | 'conversation' = focus?.settings ? 'board' : 'conversation',
) {
  if (!openDirectoryFeature()) return
  const navigationVersion = ++graphNavigationVersion
  lastError.value = null
  projectFormOpen.value = false
  projectPanelOpen.value = false
  homeOpen.value = false
  if (workspaceReady.value && currentGraphId.value === graphId) {
    if (focus) {
      agentBoard.openGraphPanel()
      projectView.value = view
      graphNodeFocusRequest.value = { ...focus, graphId, nonce: focus.nonce ?? Date.now() }
    } else {
      graphNodeFocusRequest.value = null
      switchProjectView(view)
    }
    return
  }
  const targetGraph = await loadGraph(graphId)
  if (navigationVersion !== graphNavigationVersion) return

  const resolvedId = String(targetGraph.id || graphId).trim() || graphId
  selectedNodeId.value = null
  currentGraphId.value = resolvedId
  currentGraphName.value = String(targetGraph.name || resolvedId)
  currentGraphWorkingPath.value = String((targetGraph as { working_path?: unknown }).working_path || '').trim()
  graphLoadRequest.value = targetGraph
  graphNodeFocusRequest.value = focus
    ? { ...focus, graphId: resolvedId, nonce: focus.nonce ?? Date.now() }
    : null
  if (!focus) agentBoard.openGraphPanel()
  projectView.value = view
  workspaceReady.value = true
  await setStartupGraphConfig(resolvedId, currentGraphName.value || resolvedId).catch(() => null)
}

async function activateDirectoryNodeBoard(graphId: string) {
  const navigationVersion = graphNavigationVersion + 1
  await openWorkspaceProject(graphId, undefined, 'board')
  const isCurrent = () => navigationVersion === graphNavigationVersion && currentGraphId.value === graphId
    && !homeOpen.value && !activeFeature.value
  if (!isCurrent()) return false
  agentBoard.openGraphPanel()
  await agentBoard.refreshNodeConfigsAndMemory()
  return isCurrent()
}

function openProjectFromDirectory(graphId: string) {
  void openWorkspaceProject(graphId).catch((error: unknown) => {
    lastError.value = error instanceof Error ? error.message : String(error)
  })
}

function openNodeFromSettings(target: Omit<GraphNodeFocusRequest, 'nonce'>) {
  if (!openDirectoryFeature()) return
  void openNodeTarget(target).catch((error: unknown) => {
    lastError.value = error instanceof Error ? error.message : String(error)
  })
}

function consumeWorkAlertNavigation(request: WorkAlertNavigationRequest) {
  void openNodeTarget(request)
    .catch((error: unknown) => {
      lastError.value = String((error as { message?: unknown })?.message || error)
    })
    .finally(() => completeWorkAlertNavigation(request.nonce))
}

onMounted(async () => {
  workspaceMounted.value = true
  selectedNodeId.value = null
  memoryMode.value = 'graph'

  window.addEventListener('keydown', onWorkspaceKeyDown)

  stopWorkspaceNodeRequests = window.agentParkWorkspaceWindow?.onNodeRequested?.(request => {
    void openNodeTarget(request).catch((error: unknown) => {
      lastError.value = error instanceof Error ? error.message : String(error)
    })
  })
  if (navigationRequest.value) consumeWorkAlertNavigation(navigationRequest.value)

  isLocalClient.value = props.bootstrap.remote_status.is_local_client === true
  providers.value = props.bootstrap.providers
  availableTools.value = props.bootstrap.tools
  if (graphNavigationVersion !== 0) return
  const startupNavigationVersion = graphNavigationVersion
  try {
    const linkedNode = readWorkspaceNodeLink(window.location.href)
    const targetGraph = linkedNode ? await loadGraph(linkedNode.graphId) : props.bootstrap.startup_graph
    if (startupNavigationVersion !== graphNavigationVersion) return

    const resolvedId = String(targetGraph?.id || 'default')
    currentGraphId.value = resolvedId
    currentGraphName.value = String(targetGraph?.name || resolvedId)
    currentGraphWorkingPath.value = String((targetGraph as any)?.working_path || '').trim()
    graphLoadRequest.value = targetGraph
    workspaceReady.value = true
    if (linkedNode) {
      homeOpen.value = false
      projectView.value = 'conversation'
      await nextTick()
      if (startupNavigationVersion !== graphNavigationVersion) return
      graphNodeFocusRequest.value = { ...linkedNode, graphId: resolvedId, nonce: Date.now() }
    }
  } catch (e: any) {
    lastError.value = String(e?.message || e)
  }
})

watch(
  navigationRequest,
  (request) => {
    if (!request || !workspaceMounted.value) return
    consumeWorkAlertNavigation(request)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  workspaceMounted.value = false
  stopWorkspaceNodeRequests?.()
  window.removeEventListener('keydown', onWorkspaceKeyDown)
})

</script>

<template>
  <div class="desktop-workspace">
    <DesktopTopbar :can-use-device-chat="isDeveloper && !pairedBoard"
      :remote-device="pairedBoard ? deviceName : undefined" />

    <div class="content">
      <DesktopWorkspaceDirectory
        ref="directory" :arrangement-scope="arrangementScope" :delete-project="deleteDirectoryProject"
        :rename-node="renameDirectoryNode" :rename-project="renameDirectoryProject"
        :open-project-folder="openDirectoryProjectFolder" :toggle-project-privacy="toggleDirectoryProjectPrivacy"
        :clear-project-memory="clearDirectoryProjectMemory"
        :activate-node-board="activateDirectoryNodeBoard"
        :projects="projectCatalog" :current-project-id="currentGraphId"
        :home="homeOpen" :active-feature="activeFeature" :nodes="directoryNodes" :current-node-id="selectedNodeId"
        :node-notes="agentBoard.nodeNotes.value"
        :node-states="agentBoard.graphSnapshot.value?.id === currentGraphId ? agentBoard.nodeStates.value : {}"
        :node-unread="agentBoard.graphSnapshot.value?.id === currentGraphId ? agentBoard.nodeUnread.value : {}"
        :groups="agentBoard.groups.groups.value"
        :assign-node-to-group="agentBoard.groups.assignUnder"
        :remove-node-from-group="agentBoard.groups.removeMember"
        :set-group-leader="agentBoard.groups.setLeader"
        :dissolve-group="agentBoard.groups.dissolve"
        :can-manage="isDeveloper" :creating-project="projectFormOpen && !projectFormExistingId" :busy="creatingProject"
        @open-home="openHome" @new-node="openNodePalette()" @open-node="openDirectoryNode"
        @start-group-chat="(graphId, nodeId) => groupChatSource = { graphId, nodeId }"
        @open-project="openProjectFromDirectory" @open-project-knowledge="knowledgeProject = $event"
        @open-feature="openDirectoryFeature" @new-project="openProjectForm()"
      >
        <template #footer>
          <WorkspacePersonalMenu :can-manage="isDeveloper && !pairedBoard" :device-name="deviceName"
            :can-switch-account="canSignInToWorkspace()" @switch-account="$emit('switchAccount')"
            @open-panel="openDirectoryFeature" />
          <WorkspacePhoneLink v-if="bootstrap.access.is_direct_desktop" :can-manage="isDeveloper"
            @open-settings="openDirectoryFeature('peer-network')" />
        </template>
      </DesktopWorkspaceDirectory>

      <div class="center">
        <ScheduledTasksPanel v-if="activeFeature === 'schedule'" ref="scheduledTasks" :projects="projectCatalog"
          :current-project-id="currentGraphId" :current-node-id="selectedNodeId" @close="activeFeature = undefined" />
        <SettingsPage v-else-if="activeFeature" :key="activeFeature" ref="featureSettings"
          :focused-section="featureSection" :exclude-desktop-shortcuts="activeFeature === 'settings'"
          @back="activeFeature = undefined" @providers-updated="refreshProviders" @device-name-updated="updateDeviceName"
          @tools-updated="availableTools = $event" @defaults-updated="applyDefaultSettings" @open-node="openNodeFromSettings" />
        <WorkspaceHome v-else-if="homeOpen" :can-manage="isDeveloper" :current-project-id="currentGraphId"
          :projects="projectCatalog" :nodes="directoryNodes" :node-directory-error="directoryError"
          @new-project="openProjectForm()"
          @open-project="openProjectFromDirectory" @open-node="(graphId, nodeId) => openDirectoryNode(graphId, nodeId, false)" />
        <header v-show="!activeFeature && !homeOpen" class="project-workspace-head">
          <h1 :title="currentGraphName || ''">{{ currentGraphName }}</h1>
          <div class="project-workspace-actions">
            <div class="project-workspace-views" role="group" :aria-label="t('workspace.projectView')">
              <SelectionButton :active="projectView === 'conversation'" @click="switchProjectView('conversation')">{{ t('workspace.projectConversation') }}</SelectionButton>
              <SelectionButton :active="projectView === 'board'" @click="switchProjectView('board')">{{ t('workspace.canvas') }}</SelectionButton>
            </div>
            <div ref="conversationActionsTarget" class="project-session-actions" />
            <ActionButton v-if="projectView === 'conversation' && isDeveloper && workspaceReady && selectedConversationNode"
              compact class="project-settings-button" :aria-expanded="conversationSettingsOpen"
              @click="toggleConversationSettings">{{ t('nodeUi.nodeSettings') }}</ActionButton>
          </div>
        </header>
        <main v-show="!activeFeature && !homeOpen && projectView === 'board'" class="agent-stage">
          <NodeConfigDock v-if="isDeveloper && nodeSettingsRequest && nodeSettingsRequest.id === selectedNodeId"
            :key="JSON.stringify([currentGraphId, nodeSettingsRequest.id])" closable @close="nodeSettingsRequest = null" />
          <AgentBoard v-if="workspaceReady" />
        </main>
        <DesktopProjectConversation
          v-if="!activeFeature && !homeOpen && projectView === 'conversation' && workspaceReady && currentGraphId"
          :key="currentGraphId" :graph-id="currentGraphId" :graphs="projectCatalog" :graph-profiles="props.bootstrap.graph_profiles"
          :can-configure="isDeveloper" :sessions-enabled="sessionsEnabled" :working-path="currentGraphWorkingPath"
          :settings-open="conversationSettingsOpen"
          :session-actions-target="conversationActionsTarget"
          @open-board="switchProjectView('board')" @attach-folder="openProjectForm(currentGraphId)" @new-node="openNodePalette(currentGraphId)"
        />
        <AppErrorToast :message="lastError" placement="desktop" @dismiss="lastError = null" />
        <ConversationWindow
          v-if="workspacePanelOpen"
          :size="memoryMode === 'graph' ? 'utility' : 'conversation'"
          :label="t(memoryMode === 'graph' ? 'nodeUi.graph' : memoryMode === 'file' ? 'common.files' : 'common.memory')"
          :data-memory-overlay="memoryMode === 'agent' ? 'true' : undefined"
          @close="closeMemoryOverlay"
        >
          <WorkspaceConversationContent closable
            :floating="memoryMode === 'agent'" :graphs="projectCatalog" :graph-profiles="props.bootstrap.graph_profiles"
            :sessions-enabled="sessionsEnabled"
            :skill-selection-enabled="isDeveloper"
            @graphs-updated="projectCatalog = $event"
            @create-project="openProjectForm()"
            @close="closeMemoryOverlay" />
        </ConversationWindow>
      </div>
      <SelectionSideChatPanel
        v-if="selectionSideChat"
        class="desktop-side-chat"
        :request="selectionSideChat"
        @close="selectionSideChat = null"
      />
    </div>
    <ProjectCreateDialog v-if="projectFormOpen" :key="projectFormExistingId || 'new'" :busy="creatingProject" :error="projectCreateStatus"
      :project-name="projectFormExistingId ? currentGraphName || projectFormExistingId : undefined" :initial-folder="currentGraphWorkingPath"
      @create="submitNewProject" @cancel="projectFormOpen = false" />
    <ProjectKnowledgeDialog v-if="knowledgeProject" :project="knowledgeProject" @close="knowledgeProject = null" />
    <StartGroupChatDialog v-if="groupChatSource" :projects="projectCatalog"
      :source-graph-id="groupChatSource.graphId" :source-node-id="groupChatSource.nodeId"
      @open="openGroupChat" @close="groupChatSource = null" />
    <GroupBoardPanel v-if="activeGroupChat" :graph-id="activeGroupChat.graphId" :group="activeGroupChat.chat"
      :project-name="projectCatalog.find(project => project.id === activeGroupChat?.graphId)?.name"
      @close="activeGroupChat = null" />
  </div>
</template>

<style scoped>
.desktop-workspace {
  --desktop-workspace-gutter: clamp(10px, 1.2vw, 18px);
  --desktop-workspace-top-inset: clamp(10px, 2vh, 20px);
  --desktop-workspace-panel-shadow: 0 2px 5px rgb(0 0 0 / 8%), 0 12px 28px -8px rgb(0 0 0 / 20%);
  height: 100%;
  width: 100%;
  display: flex;
  flex-direction: column;
}

.content {
  position: relative;
  gap: var(--desktop-workspace-gutter);
  padding: var(--desktop-workspace-top-inset) var(--desktop-workspace-gutter) var(--desktop-workspace-gutter);
  background:
    linear-gradient(to bottom, color-mix(in srgb, var(--text-primary) 5%, transparent), transparent 112px),
    radial-gradient(ellipse at 17% 0%, var(--bg-secondary), transparent 64%),
    var(--theme-panel-app-background-image, none) center / cover no-repeat,
    var(--theme-panel-app-background-color, var(--desktop-workspace-background, var(--bg-tertiary)));
}

.center {
  position: relative;
  overflow: hidden;
  border: 1px solid var(--border-subtle);
  border-radius: var(--desktop-panel-radius);
  background: var(--bg-primary);
  box-shadow: var(--desktop-workspace-panel-shadow);
}

.desktop-side-chat {
  border: 1px solid var(--border-subtle);
  border-radius: var(--desktop-panel-radius);
  box-shadow: var(--desktop-workspace-panel-shadow);
}

.project-workspace-head {
  display: flex; flex: none; align-items: center; justify-content: space-between; gap: 12px;
  min-height: 48px; padding: 6px clamp(14px, 2vw, 24px); border-bottom: 1px solid var(--border-subtle);
  background: linear-gradient(to bottom, var(--bg-primary), color-mix(in srgb, var(--bg-secondary) 70%, var(--bg-primary)));
}
.project-workspace-head h1 {
  margin: 0; min-width: 0; font-size: 17px; line-height: 1.3; font-weight: var(--desktop-title-weight);
  letter-spacing: -.02em; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.project-workspace-actions { display: flex; flex: none; align-items: center; justify-content: flex-end; gap: 10px; margin-inline-start: auto; }
.project-session-actions { display: flex; align-items: center; min-width: 0; }
.project-session-actions:empty { display: none; }
.project-workspace-views {
  display: flex; gap: 2px; padding: 3px; border-radius: var(--desktop-control-radius);
  background: var(--bg-tertiary);
  --ui-selection-radius: 7px;
  --ui-selection-height: 28px;
  --ui-selection-hover-background: var(--bg-hover);
  --ui-selection-hover-border: transparent;
  --ui-selection-active-background: var(--bg-primary);
  --ui-selection-active-border: transparent;
  --ui-selection-active-text: var(--text-primary);
}
.project-workspace-views button { width: auto; white-space: nowrap; }
.project-workspace-views button:focus:not(:focus-visible) { outline: none; }
.project-workspace-views .active { box-shadow: var(--shadow-sm); }
.project-settings-button {
  --ui-control-radius: var(--desktop-control-radius);
  --ui-control-height-compact: 34px;
  color: var(--text-primary); font-weight: 700; white-space: nowrap;
}
@media (max-width: 760px) {
  .project-workspace-head { flex-wrap: wrap; gap: 8px; }
  .project-workspace-actions { max-width: 100%; flex-wrap: wrap; gap: 6px; }
}
</style>
