<script setup lang="ts">
import { computed, defineAsyncComponent, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import VoicePanelOutlet from './voice/VoicePanelOutlet.vue'
import { getActiveApiBase, listProviders, type GraphInfo, type WorkspaceBootstrap } from './api'
import { useGlobalState } from './composables/useGlobalState'
import { useCatalogRefresh } from './composables/useCatalogChanges'
import { useDesktopProjectNavigation } from './composables/useDesktopProjectNavigation'
import { hasBlockingWorkspaceDialog, useDesktopWorkspaceActions } from './composables/useDesktopWorkspaceActions'
import { bindNavigationHistoryShortcuts } from './composables/useNavigationHistory'
import { useWorkAlerts } from './composables/useWorkAlerts'
import AgentBoard from './components/AgentBoard.vue'
const ProjectKnowledgeDialog = defineAsyncComponent(() => import('./components/ProjectKnowledgeDialog.vue'))
import AppErrorToast from './components/AppErrorToast.vue'
import DesktopProjectConversation from './components/DesktopProjectConversation.vue'
const ProjectCreateDialog = defineAsyncComponent(() => import('./components/ProjectCreateDialog.vue'))
import type ScheduledTasksPanelType from './components/ScheduledTasksPanel.vue'
const ScheduledTasksPanel = defineAsyncComponent(() => import('./components/ScheduledTasksPanel.vue'))
import SelectionButton from './components/SelectionButton.vue'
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
import { isPeerBoard, isRemoteBoard } from './portal/environment'
import WorkspaceHome from './components/WorkspaceHome.vue'
import WorkspacePhoneLink from './components/WorkspacePhoneLink.vue'
import { useDesktopNodeDirectory } from './composables/useDesktopNodeDirectory'
import { canSignInToWorkspace } from './workspaceAccountsApi'
import { saveProjectConversationNode } from './projectConversationSelection'
import { SelectionSideChatOpenKey, type SelectionSideChatRequest } from './components/selectionSend'
const SelectionSideChatPanel = defineAsyncComponent(() => import('./components/SelectionSideChatPanel.vue'))
import { useWorkspaceContentTabs, type WorkspaceContentTab } from './composables/useWorkspaceContentTabs'
const StartGroupChatDialog = defineAsyncComponent(() => import('./groups/StartGroupChatDialog.vue'))
const GroupBoardPanel = defineAsyncComponent(() => import('./groups/GroupBoardPanel.vue'))
import type { AgentGroupChat } from './groups/groupApi'
import type { GroupNodeConfig } from './groups/groupMentions'
import { useGroupChats } from './groups/useGroupChats'

const props = defineProps<{ bootstrap: WorkspaceBootstrap }>()
defineEmits<{ switchAccount: [] }>()

const {
  lastError, graphLoadRequest, graphNodeFocusRequest, currentGraphId, currentGraphName,
  currentGraphWorkingPath, selectedNodeId, currentSessionId, nodeSettingsRequest,
  nodeCreationRequest, memoryMode, providers, availableTools,
} = useGlobalState()
const { navigationRequest, completeWorkAlertNavigation } = useWorkAlerts()

const workspaceMounted = ref(false)
const workspaceReady = ref(false)
const projectView = ref<'board' | 'conversation'>('board')
const conversationSettingsOpen = ref(false)
const nodeFocusNonce = ref(0)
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
const projectCatalog = ref(props.bootstrap.graphs)
const groupChatSource = ref<{ graphId: string; nodeId: string } | null>(null)
const activeGroupChat = ref<{ graphId: string; chat: AgentGroupChat } | null>(null)
const workspacePanelOpen = computed(() => !activeFeature.value && !homeOpen.value && !activeGroupChat.value && (projectPanelOpen.value
  || (projectView.value === 'board' && !projectFormOpen.value && memoryMode.value !== 'graph')))
const groupChats = useGroupChats({
  graphId: currentGraphId,
  ready: workspaceReady,
  onError: message => { lastError.value = message },
})
watch([currentGraphId, selectedNodeId], ([graphId, nodeId]) => {
  if (!graphId || !nodeId) return
  try { saveProjectConversationNode(graphId, nodeId) }
  catch (error) { lastError.value = error instanceof Error ? error.message : String(error) }
})
watch([homeOpen, activeFeature, currentGraphId], ([home, feature, graphId]) => {
  if (home || feature || (activeGroupChat.value && graphId !== activeGroupChat.value.graphId)) {
    activeGroupChat.value = null
  }
})
watch([groupChats.chats, groupChats.loading], ([chats, loading]) => {
  const active = activeGroupChat.value
  if (!active || active.graphId !== currentGraphId.value) return
  const latest = chats.find(item => item.id === active.chat.id)
  if (latest) activeGroupChat.value = { graphId: active.graphId, chat: latest }
  else if (!loading) activeGroupChat.value = null
})
async function openGroupChat(graphId: string, chat: AgentGroupChat) {
  groupChatSource.value = null
  if (!nav.openDirectoryFeature()) return
  homeOpen.value = false
  projectPanelOpen.value = false
  if (graphId !== currentGraphId.value) {
    try {
      await nav.openWorkspaceProject(graphId)
    } catch (error) {
      lastError.value = error instanceof Error ? error.message : String(error)
      return
    }
    if (currentGraphId.value !== graphId) return
  }
  groupChats.upsert(graphId, chat)
  activeGroupChat.value = { graphId, chat }
}
async function renameGroupChat(graphId: string, chat: AgentGroupChat, name: string) {
  const updated = await groupChats.rename(graphId, chat, name)
  if (activeGroupChat.value?.graphId === graphId && activeGroupChat.value.chat.id === chat.id) {
    activeGroupChat.value = { graphId, chat: updated }
  }
}
async function dissolveGroupChat(graphId: string, chat: AgentGroupChat) {
  await groupChats.dissolve(graphId, chat)
  if (activeGroupChat.value?.graphId === graphId && activeGroupChat.value.chat.id === chat.id) {
    activeGroupChat.value = null
  }
}

const pairedBoard = isPeerBoard()
const arrangementScope = computed(() => JSON.stringify([pairedBoard ? window.location.pathname : getActiveApiBase(), props.bootstrap.access.client_id, props.bootstrap.access.username]))
const isDeveloper = computed(() => props.bootstrap.access.is_developer === true)
const projectCreateStatus = ref<string | null>(null)
const { creating: creatingProject, createNewGraph, createProjectForNode } = useNewGraph({ graphs: projectCatalog, graphStatus: projectCreateStatus })
watch(() => props.bootstrap.graphs, graphs => { projectCatalog.value = graphs })

const agentBoard = useAgentBoard({
  ready: workspaceReady,
  initialNodes: props.bootstrap.nodes,
  boardLayoutDefaults: props.bootstrap.board_layout,
  onNodeConversationOpened: () => { projectPanelOpen.value = false; projectView.value = 'conversation' },
  clipboardShortcuts: () => !homeOpen.value && !activeGroupChat.value && projectView.value === 'board' && !projectFormOpen.value
    && !workspacePanelOpen.value && !activeFeature.value,
})

const nav = useDesktopProjectNavigation({
  agentBoard, isDeveloper, workspaceReady, homeOpen, activeFeature, projectView,
  projectPanelOpen, projectFormOpen, projectFormExistingId, projectCreateStatus,
  creatingProject, createNewGraph, currentGraphId, currentGraphName, currentGraphWorkingPath,
  selectedNodeId, memoryMode, graphLoadRequest, graphNodeFocusRequest, nodeCreationRequest,
  lastError, featureSettings, scheduledTasks, completeWorkAlertNavigation,
})

provide(NodeCreationProjectsKey, { projects: projectCatalog, create: createProjectForNode, activate: nav.activateDirectoryNodeBoard })
provide(presetProjectKey, {
  graphId: computed(() => workspaceReady.value ? currentGraphId.value : null),
  nodeIds: () => agentBoard.nodes.value.map(node => node.id),
  refreshNodes: agentBoard.refreshNodeConfigsAndMemory,
})

const { directoryNodes, directoryError, renameOtherNode, refresh: refreshDirectoryNodes } = useDesktopNodeDirectory(projectCatalog, currentGraphId, agentBoard.nodes)
const activeGroupChatNodeConfigs = computed<Record<string, GroupNodeConfig>>(() => {
  const active = activeGroupChat.value
  if (!active) return {}
  const configs: Record<string, GroupNodeConfig> = {}
  for (const node of directoryNodes.value[active.graphId] ?? []) {
    configs[node.id] = { name: node.name }
  }
  if (active.graphId === currentGraphId.value) {
    for (const [id, cfg] of Object.entries(agentBoard.nodeConfigs.value)) {
      configs[id] = { ...configs[id], ...cfg }
    }
  }
  return configs
})
const actions = useDesktopWorkspaceActions({
  agentBoard, isDeveloper, workspaceReady, homeOpen, activeFeature, projectView, projectFormOpen,
  projectCatalog, directoryNodes, currentGraphId, currentGraphName, currentGraphWorkingPath,
  selectedNodeId, currentSessionId, graphLoadRequest, graphNodeFocusRequest, lastError,
  featureSettings, scheduledTasks,
  openHome: nav.openHome,
  openDirectoryFeature: nav.openDirectoryFeature,
  openWorkspaceProject: nav.openWorkspaceProject,
  openNodeTarget: nav.openNodeTarget,
})

provide(AgentBoardKey, {
  ...agentBoard,
  canConfigure: isDeveloper,
  startGroupChat(graphId, nodeId) {
    groupChatSource.value = { graphId, nodeId }
  },
  async deleteNodeCard(nodeId, graphId) {
    await agentBoard.deleteNodeCard(nodeId, graphId)
    if (graphId !== currentGraphId.value) await refreshDirectoryNodes()
    actions.pruneNavigationHistory()
  },
  openGraphPanel() {
    homeOpen.value = false
    projectView.value = 'board'
    agentBoard.openGraphPanel()
    projectPanelOpen.value = true
  },
})

function openCardNodeSettings(nodeId: string) {
  if (!isDeveloper.value) return
  if (selectedNodeId.value !== nodeId) {
    agentBoard.selectNode(nodeId)
    conversationSettingsOpen.value = true
  } else {
    conversationSettingsOpen.value = !conversationSettingsOpen.value
  }
  if (conversationSettingsOpen.value) {
    void agentBoard.refreshNodeConfig(nodeId).catch((error: unknown) => {
      lastError.value = error instanceof Error ? error.message : String(error)
    })
  }
}

function renameDirectoryNode(graphId: string, nodeId: string, name: string) {
  return graphId === currentGraphId.value ? agentBoard.renameNodeCard(nodeId, name) : renameOtherNode(graphId, nodeId, name)
}

const isLocalClient = ref(false)
const deviceName = ref('')
watch(() => props.bootstrap.mobile_pcs.find(pc => pc.id === 'local')?.name, name => {
  deviceName.value = name || t('personal.thisDevice')
}, { immediate: true })
function updateDeviceName(name: string) { deviceName.value = name; document.title = name }
const sessionsEnabled = computed(() => isLocalClient.value || (isRemoteBoard() && isDeveloper.value))
let stopWorkspaceNodeRequests: (() => void) | undefined
let stopNavigationShortcuts: (() => void) | undefined

const agentPanelSettings = ref(props.bootstrap.agent_panel)
provide(conversationWindowSettings, agentPanelSettings)
const contentTabs = useWorkspaceContentTabs({
  graphId: currentGraphId,
  onFileOpened: () => {
    if (!activeFeature.value && !homeOpen.value && !activeGroupChat.value && projectView.value !== 'conversation') {
      projectPanelOpen.value = false
      agentBoard.openGraphPanel()
      projectView.value = 'conversation'
    }
  },
})
const splitConversationLayout = computed(() =>
  !activeFeature.value && !homeOpen.value && !activeGroupChat.value && projectView.value === 'conversation',
)

function confirmCloseContentTab(tab: WorkspaceContentTab): boolean {
  return tab.kind !== 'file' || !tab.dirty || window.confirm(t('settings.unsavedConfirm'))
}

function focusContentTab(tabId: string) {
  if (!contentTabs.selectTab(tabId)) return
  const tab = contentTabs.activeTab.value
  if (tab?.kind === 'agent' && tab.nodeId !== selectedNodeId.value) {
    agentBoard.selectNode(tab.nodeId)
  }
}

function closeContentTab(tabId: string) {
  contentTabs.closeTab(tabId, { confirmClose: confirmCloseContentTab })
}

function openDirectoryNodeAndFocus(graphId: string, nodeId: string, settings: boolean) {
  activeGroupChat.value = null
  if (!settings) nodeFocusNonce.value += 1
  nav.openDirectoryNode(graphId, nodeId, settings)
}

async function deleteWorkspaceProject(project: GraphInfo) {
  await actions.deleteDirectoryProject(project)
  contentTabs.clearProjectTabs(project.id)
}

const selectionSideChat = ref<SelectionSideChatRequest | null>(null)
let selectionSideChatNonce = 0
provide(SelectionSideChatOpenKey, request => {
  selectionSideChat.value = { ...request, nonce: ++selectionSideChatNonce }
})
function applyDefaultSettings(value: Record<string, unknown>) {
  agentPanelSettings.value = normalizeAgentPanelSettings(value.agentPanel)
  agentBoard.applyBoardLayoutDefaults(value)
}

let providersRefreshSeq = 0
async function refreshProviders() {
  const seq = ++providersRefreshSeq
  const next = await listProviders()
  if (seq === providersRefreshSeq) providers.value = next
}
useCatalogRefresh('model_list', refreshProviders, {
  onError: (error: unknown) => {
    lastError.value = error instanceof Error ? error.message : String(error)
  },
})

onMounted(async () => {
  workspaceMounted.value = true
  selectedNodeId.value = null
  memoryMode.value = 'graph'
  window.addEventListener('keydown', actions.onWorkspaceKeyDown)
  stopNavigationShortcuts = bindNavigationHistoryShortcuts({
    onBack: actions.navigateBack,
    onForward: actions.navigateForward,
    isBlocked: () => projectFormOpen.value || Boolean(knowledgeProject.value) || Boolean(groupChatSource.value) || hasBlockingWorkspaceDialog(),
  })
  stopWorkspaceNodeRequests = window.agentParkWorkspaceWindow?.onNodeRequested?.(request => {
    void nav.openNodeTarget(request).catch((error: unknown) => {
      lastError.value = error instanceof Error ? error.message : String(error)
    })
  })
  if (navigationRequest.value) nav.consumeWorkAlertNavigation(navigationRequest.value)
  isLocalClient.value = props.bootstrap.remote_status.is_local_client === true
  providers.value = props.bootstrap.providers
  availableTools.value = props.bootstrap.tools
  await nav.initializeStartupGraph(props.bootstrap)
})

watch(navigationRequest, (request) => {
  if (!request || !workspaceMounted.value) return
  nav.consumeWorkAlertNavigation(request)
}, { immediate: true })

onBeforeUnmount(() => {
  workspaceMounted.value = false
  stopWorkspaceNodeRequests?.()
  stopNavigationShortcuts?.()
  window.removeEventListener('keydown', actions.onWorkspaceKeyDown)
})
</script>

<template>
  <div class="desktop-workspace">
    <DesktopTopbar :can-use-device-chat="isDeveloper && !pairedBoard"
      :remote-device="pairedBoard ? deviceName : undefined"
      :show-navigation="true" :can-go-back="actions.canGoBack.value" :can-go-forward="actions.canGoForward.value"
      @navigate-back="actions.navigateBack" @navigate-forward="actions.navigateForward" />
    <div class="content">
      <DesktopWorkspaceDirectory
        ref="directory" :arrangement-scope="arrangementScope" :delete-project="deleteWorkspaceProject"
        :rename-node="renameDirectoryNode" :rename-project="actions.renameDirectoryProject"
        :open-project-folder="actions.openDirectoryProjectFolder" :toggle-project-privacy="actions.toggleDirectoryProjectPrivacy"
        :clear-project-memory="actions.clearDirectoryProjectMemory" :activate-node-board="nav.activateDirectoryNodeBoard"
        :projects="projectCatalog" :current-project-id="currentGraphId" :home="homeOpen" :active-feature="activeFeature"
        :nodes="directoryNodes" :current-node-id="selectedNodeId" :node-notes="agentBoard.nodeNotes.value"
        :node-states="agentBoard.graphSnapshot.value?.id === currentGraphId ? agentBoard.nodeStates.value : {}"
        :node-unread="agentBoard.graphSnapshot.value?.id === currentGraphId ? agentBoard.nodeUnread.value : {}"
        :groups="agentBoard.groups.groups.value" :group-chats="groupChats.chats.value"
        :active-group-chat-id="activeGroupChat?.chat.id ?? null" :active-group-chat-graph-id="activeGroupChat?.graphId ?? null"
        :assign-node-to-group="agentBoard.groups.assignUnder"
        :remove-node-from-group="agentBoard.groups.removeMember" :set-group-leader="agentBoard.groups.setLeader"
        :dissolve-group="agentBoard.groups.dissolve" :rename-group-chat="renameGroupChat" :dissolve-group-chat="dissolveGroupChat"
        :can-manage="isDeveloper"
        :creating-project="projectFormOpen && !projectFormExistingId" :busy="creatingProject"
        @open-home="activeGroupChat = null; nav.openHome()" @new-node="activeGroupChat = null; nav.openNodePalette()"
        @open-node="openDirectoryNodeAndFocus"
        @start-group-chat="(graphId, nodeId) => groupChatSource = { graphId, nodeId }"
        @open-group-chat="openGroupChat"
        @open-project="id => { activeGroupChat = null; nav.openProjectFromDirectory(id) }"
        @open-project-knowledge="knowledgeProject = $event"
        @open-feature="id => { if (nav.openDirectoryFeature(id)) activeGroupChat = null }" @new-project="nav.openProjectForm()">
        <template #footer>
          <WorkspacePersonalMenu :can-manage="isDeveloper && !pairedBoard" :device-name="deviceName"
            :can-switch-account="canSignInToWorkspace()" @switch-account="$emit('switchAccount')" @open-panel="nav.openDirectoryFeature" />
          <WorkspacePhoneLink v-if="bootstrap.access.is_direct_desktop" :can-manage="isDeveloper"
            @open-settings="nav.openDirectoryFeature('peer-network')" />
        </template>
      </DesktopWorkspaceDirectory>
      <div class="center" :class="{ 'is-split-conversation': splitConversationLayout }">
        <ScheduledTasksPanel v-if="activeFeature === 'schedule'" ref="scheduledTasks" :projects="projectCatalog"
          :current-project-id="currentGraphId" :current-node-id="selectedNodeId" @close="activeFeature = undefined" />
        <SettingsPage v-else-if="activeFeature" :key="activeFeature" ref="featureSettings"
          :focused-section="featureSection" :exclude-desktop-shortcuts="activeFeature === 'settings'"
          @back="activeFeature = undefined" @providers-updated="refreshProviders" @device-name-updated="updateDeviceName"
          @tools-updated="availableTools = $event" @defaults-updated="applyDefaultSettings" @open-node="nav.openNodeFromSettings" />
        <WorkspaceHome v-else-if="homeOpen" :can-manage="isDeveloper" :current-project-id="currentGraphId"
          :projects="projectCatalog" :nodes="directoryNodes" :node-directory-error="directoryError"
          @new-project="nav.openProjectForm()" @open-project="nav.openProjectFromDirectory" @open-node="(graphId, nodeId) => openDirectoryNodeAndFocus(graphId, nodeId, false)" />
        <GroupBoardPanel v-else-if="activeGroupChat"
          :key="JSON.stringify([activeGroupChat.graphId, activeGroupChat.chat.id])"
          embedded
          :graph-id="activeGroupChat.graphId" :group="activeGroupChat.chat"
          :node-configs="activeGroupChatNodeConfigs"
          :project-name="projectCatalog.find(project => project.id === activeGroupChat?.graphId)?.name"
          @close="activeGroupChat = null" @updated="groupChats.refresh()" />
        <header v-show="!activeFeature && !homeOpen && !activeGroupChat && projectView === 'board'" class="project-workspace-head">
          <h1 :title="currentGraphName || ''">{{ currentGraphName }}</h1>
          <div class="project-workspace-actions">
            <div class="project-workspace-views" role="group" :aria-label="t('workspace.projectView')">
              <SelectionButton :active="projectView === 'conversation'" @click="nav.switchProjectView('conversation')">{{ t('workspace.projectConversation') }}</SelectionButton>
              <SelectionButton :active="projectView === 'board'" @click="nav.switchProjectView('board')">{{ t('workspace.canvas') }}</SelectionButton>
            </div>
          </div>
        </header>
        <main v-show="!activeFeature && !homeOpen && !activeGroupChat && projectView === 'board'" class="agent-stage">
          <NodeConfigDock v-if="isDeveloper && nodeSettingsRequest && nodeSettingsRequest.id === selectedNodeId"
            :key="JSON.stringify([currentGraphId, nodeSettingsRequest.id])" closable @close="nodeSettingsRequest = null" />
          <AgentBoard v-if="workspaceReady" />
        </main>
        <DesktopProjectConversation
          v-if="!activeFeature && !homeOpen && !activeGroupChat && projectView === 'conversation' && workspaceReady && currentGraphId"
          :key="currentGraphId" :graph-id="currentGraphId" :project-name="currentGraphName || currentGraphId"
          :graphs="projectCatalog" :graph-profiles="props.bootstrap.graph_profiles"
          :can-configure="isDeveloper" :sessions-enabled="sessionsEnabled" :working-path="currentGraphWorkingPath"
          :settings-open="conversationSettingsOpen"
          :content-tabs="contentTabs" :node-focus-nonce="nodeFocusNonce"
          @focus-tab="focusContentTab" @close-tab="closeContentTab" @open-node-settings="openCardNodeSettings"
          @open-board="nav.switchProjectView('board')" @attach-folder="nav.openProjectForm(currentGraphId)" @new-node="nav.openNodePalette(currentGraphId)" />
        <AppErrorToast :message="lastError" placement="desktop" @dismiss="lastError = null" />
        <ConversationWindow v-if="workspacePanelOpen" :size="memoryMode === 'graph' ? 'utility' : 'conversation'"
          :label="t(memoryMode === 'graph' ? 'nodeUi.graph' : memoryMode === 'file' ? 'common.files' : 'common.memory')"
          :data-memory-overlay="memoryMode === 'agent' ? 'true' : undefined" @close="nav.closeMemoryOverlay">
          <WorkspaceConversationContent closable :floating="memoryMode === 'agent'" :graphs="projectCatalog"
            :graph-profiles="props.bootstrap.graph_profiles" :sessions-enabled="sessionsEnabled"
            :skill-selection-enabled="isDeveloper" @graphs-updated="projectCatalog = $event"
            @create-project="nav.openProjectForm()" @close="nav.closeMemoryOverlay" />
        </ConversationWindow>
      </div>
      <SelectionSideChatPanel v-if="selectionSideChat" class="desktop-side-chat" :request="selectionSideChat" @close="selectionSideChat = null" />
      <VoicePanelOutlet />
    </div>
    <ProjectCreateDialog v-if="projectFormOpen" :key="projectFormExistingId || 'new'" :busy="creatingProject" :error="projectCreateStatus"
      :project-name="projectFormExistingId ? currentGraphName || projectFormExistingId : undefined" :initial-folder="currentGraphWorkingPath"
      @create="nav.submitNewProject" @cancel="projectFormOpen = false" />
    <ProjectKnowledgeDialog v-if="knowledgeProject" :project="knowledgeProject" @close="knowledgeProject = null" />
    <StartGroupChatDialog v-if="groupChatSource" :projects="projectCatalog"
      :source-graph-id="groupChatSource.graphId" :source-node-id="groupChatSource.nodeId"
      @open="openGroupChat" @close="groupChatSource = null" />
  </div>
</template>

<style scoped src="./DesktopWorkspace.css"></style>
