<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { beginMessageSend } from '../messageSendTiming'
import { computed, defineAsyncComponent, inject, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import type { MessageEnvelope, MobileGraph, MobileNode, WorkspaceBootstrap } from '../api'
import { getActiveApiBase, restartServer } from '../api'
import { canDeleteProject } from '../projectDeletion'
import { clearProjectMemory } from '../projectMemory'
import { cloudBoardRestart } from '../portal/restartContext'
import { cloudBoardSession } from '../portal/boardSession'
import { cloudBoardControls } from '../portal/boardControls'
import PortalDisconnectAction from '../portal/PortalDisconnectAction.vue'
import { mobileOfflineHistory } from '../portal/offlineHistory'
import type { NodeSession, SessionTarget } from '../nodeSessionsApi'
const restartConnectedServer = inject(cloudBoardRestart, restartServer)
import { composeMessage, type MessageAttachment } from '../composables/messageAttachments'
import { useMessageAttachments } from '../composables/useMessageAttachments'
import FileOpenLink from '../components/FileOpenLink.vue'
import MemorySaveDialog from '../components/MemorySaveDialog.vue'
import ConversationHistoryFeed from '../components/ConversationHistoryFeed.vue'
import { getNodeSessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { memoryDeleteDisabled } from '../components/memoryActionPolicy'
import NodeSessionsPanel from '../components/NodeSessionsPanel.vue'
import DeviceChatInbox from '../components/device-chat/DeviceChatInbox.vue'

import CliSessionPicker from '../components/CliSessionPicker.vue'
import AppErrorToast from '../components/AppErrorToast.vue'
import ActionButton from '../components/ActionButton.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import WorkspaceDirectoryIcon from '../components/WorkspaceDirectoryIcon.vue'
import QueuedMessages from '../components/QueuedMessages.vue'
import DangerButton from '../components/DangerButton.vue'
import ProjectCreateDialog from '../components/ProjectCreateDialog.vue'
import MobileNodeCreateDialog from './MobileNodeCreateDialog.vue'
import MobileNodeConfigDialog from './MobileNodeConfigDialog.vue'
import MobileNodeListItem from './MobileNodeListItem.vue'
import MobileGroups from './MobileGroups.vue'
import MobileWorkspaceTabs from './MobileWorkspaceTabs.vue'
import MobileWorkspaceDirectory from './MobileWorkspaceDirectory.vue'
import MobileDirectoryNodeActions from './MobileDirectoryNodeActions.vue'
import MobileProjectActions from './MobileProjectActions.vue'
import MobileWorkspaceSections from './MobileWorkspaceSections.vue'
import ScheduledTasksPanel from '../components/ScheduledTasksPanel.vue'
import { presetProjectKey } from '../components/settings/presetProject'
import SettingsPage from '../components/SettingsPage.vue'
import type { FocusedSettingsSection } from '../components/settings/settingsSections'
import { useMemoryMessageExport } from '../composables/useMemoryMessageExport'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
import MemoryFilePreview from '../components/MemoryFilePreview.vue'
import { recordDeletionUndo } from '../composables/useDeletionUndo'
import VoiceCallButton from '../voice/VoiceCallButton.vue'
import { useWorkAlerts, type WorkAlertNavigationRequest } from '../composables/useWorkAlerts'
import { useWorkAlertPresence } from '../workAlertNodeWindow'
import { useMobileWorkspace } from './useMobileWorkspace'
import { useMobileBoardLocation } from './useMobileBoardLocation'
import { t } from '../i18n'
import { isRemoteBoard } from '../portal/environment'
import { phoneDeviceDirectoryPath } from '../portal/portalLocation'
import { downloadMarkdown } from './downloadMarkdown'
import { useVoiceComposer } from '../voice/voiceComposer'
import MessageComposerLayout from '../components/MessageComposerLayout.vue'
import { mobileWorkspaceKey } from './mobileWorkspaceContext'
import MentionPicker from '../components/MentionPicker.vue'
import MentionTextInput from '../components/MentionTextInput.vue'
import { withSkillSelection } from '../skillMentions'
import { fileMentionNodeTypes } from '../fileMentions'
import { workspacePreferences } from '../workspacePreferences'
import { useAndroidPageBack } from './androidBackNavigation'
import { supportsNodeSessions } from '../nodeSessionSupport'
import MobileSessionHistory from './MobileSessionHistory.vue'
import GroupBoardPanel from '../groups/GroupBoardPanel.vue'
import type { AgentGroupChat } from '../groups/groupApi'
import { useGroupChats } from '../groups/useGroupChats'
const NodeGitDialog = defineAsyncComponent(() => import('../components/git/NodeGitDialog.vue'))

const props = defineProps<{ bootstrap: WorkspaceBootstrap }>()
const emit = defineEmits<{ switchAccount: [] }>()
provide(mobileWorkspaceKey, true)
const cloudBoard = isRemoteBoard()
const offlineHistory = inject(mobileOfflineHistory, null)
const workspace = useMobileWorkspace({
  onNewCliSession: focusChatInput,
  ownerFeatures: props.bootstrap.access.is_developer,
  onHistory: offlineHistory ? rememberNodeHistory : undefined,
})

function rememberNodeHistory(messages: MessageEnvelope[]) {
  const node = workspace.selectedNode.value
  const graph = workspace.selectedGraph.value
  if (!node || !graph) return
  rememberHistory({ graphId: graph.id, nodeId: node.id }, '', node.name, messages)
}

function rememberSessionHistory(target: SessionTarget, session: NodeSession, messages: MessageEnvelope[]) {
  rememberHistory(target, session.id, session.title, messages)
}

function rememberHistory(target: SessionTarget, sessionId: string, title: string, messages: MessageEnvelope[]) {
  const node = workspace.selectedNode.value
  const graph = workspace.selectedGraph.value
  if (!offlineHistory?.access.value || workspace.selectedPc.value?.id !== 'local'
    || !node || node.id !== target.nodeId || !graph || graph.id !== target.graphId) return
  offlineHistory.save({ ...target, sessionId, title, node: node.name, graph: graph.name }, messages)
}
provide(presetProjectKey, {
  graphId: computed(() => workspace.selectedGraph.value?.id ?? null),
  nodeIds: () => workspace.nodes.value.map(node => node.id),
  refreshNodes: workspace.refreshNodes,
})
const sessionsPanel = ref<InstanceType<typeof NodeSessionsPanel> | null>(null)
function backFromNode() {
  const node = workspace.selectedNode.value
  if (workspace.view.value === 'chat' && node && supportsNodeSessions(node.type_id)) {
    void workspace.selectNode(node)
    return
  }
  if (!sessionsPanel.value?.backToList()) workspace.backToNodes()
}
const filePreview = useMemoryFilePreview(() => ({
  nodeId: workspace.selectedNode.value?.id || '', graphId: workspace.selectedGraph.value?.id || '',
}))
const boardLocation = useMobileBoardLocation(workspace, true, {
  conversation: props.bootstrap.desktop_conversation,
  startupGraphId: props.bootstrap.startup_graph.id,
}, () => sessionsPanel.value?.selectedSessionId)
const boardSession = inject(cloudBoardSession, null)
const boardControls = inject(cloudBoardControls, null)
const unregisterBoardSession = boardSession?.register({
  suspend: workspace.suspendConnection,
  async restore() {
    if (boardLocation.initialized.value) await workspace.resumeConnection()
    else {
      await boardLocation.initialize()
      if (!boardLocation.initialized.value) throw new Error(workspace.error.value || t('nodeUi.restorePageFailed'))
    }
  },
  activate: workspace.activateConnection,
})
const { navigationRequest, completeWorkAlertNavigation } = useWorkAlerts()
const {
  saveDialogOpen,
  saveDialogFilename,
  saveDialogTargetDir,
  saveDialogError,
  saveDialogSaving,
  openSaveMessageDialog,
  confirmSaveMessageDialog,
  cancelSaveMessageDialog,
  copyMessage,
} = useMemoryMessageExport()
const draft = ref('')
const selectedSkills = ref<string[]>([])
const chatHistory = ref<InstanceType<typeof ConversationHistoryFeed> | null>(null)
provide(memoryDeleteDisabled, computed(() => !!props.bootstrap.access.device_read_only))
const scrollScope = computed(() => JSON.stringify([
  cloudBoard ? window.location.pathname : getActiveApiBase(), workspace.selectedPc.value?.id,
  props.bootstrap.access.username,
]))
const chatTarget = computed(() => {
  const graphId = workspace.selectedGraph.value?.id
  const nodeId = workspace.selectedNode.value?.id
  return graphId && nodeId ? { graphId, nodeId } : null
})
const chatPosition = computed(() => chatTarget.value
  ? getNodeSessionScrollPosition(chatTarget.value, 'default', scrollScope.value) : null)
const chatInput = ref<InstanceType<typeof MentionTextInput> | null>(null)
const fileInputRef = ref<HTMLInputElement | null>(null)
const attachments = ref<MessageAttachment[]>([])
const { isUploading: uploadingFiles, addFiles, remove: removeAttachment, paste } = useMessageAttachments({
  text: draft, attachments, context: () => JSON.stringify([scrollScope.value, chatTarget.value]),
  onError: message => { workspace.error.value = message },
})
useVoiceComposer(() => workspace.view.value === 'chat' && workspace.selectedNode.value && workspace.selectedGraph.value ? {
  node: workspace.selectedNode.value.id, graph: workspace.selectedGraph.value.id,
  text: draft.value, attachments: attachments.value, uploading: uploadingFiles.value, locked: composerLocked.value,
} : null, text => { draft.value = text })
const submittingDraft = ref(false)
const configOpen = ref(false)
const createNodeOpen = ref(false)
const settingsView = ref<FocusedSettingsSection | 'schedule' | 'catalog'>()
const settingsOpen = computed(() => settingsView.value !== undefined)
const settingsPage = ref<InstanceType<typeof SettingsPage> | null>(null)
const scheduledTasks = ref<InstanceType<typeof ScheduledTasksPanel> | null>(null)
const activeTab = ref<'projects' | 'discover' | 'personal'>('projects')
const directoryOpen = ref(false)
const directoryNodeActions = ref<MobileNode | null>(null)
const gitNodeTarget = ref<MobileNode | null>(null)
const projectCatalog = computed(() => workspace.graphInstances.value.flatMap(instance =>
  instance.graphs.map(graph => ({ id: graph.id, name: graph.name }))))
const workspaceActionsOpen = ref(false)
const manageProjectsOpen = ref(false)
const projectActions = ref<MobileGraph | null>(null)

function showProjectActions(graph: MobileGraph) {
  if (!isDeveloper.value) return
  projectActions.value = graph
}
const isDeveloper = computed(() => props.bootstrap.access.is_developer)
const canUseDeviceChat = computed(() => isDeveloper.value && workspace.selectedPc.value?.id === 'local')
const projectActionsReady = computed(() => !boardSession || boardSession.phase.value === 'ready')
const mobileGroupChats = useGroupChats({
  graphId: computed(() => workspace.selectedGraph.value?.id ?? null),
  ready: projectActionsReady,
  onError: message => { workspace.error.value = message },
})
const activeGroupChat = ref<{ graphId: string; chat: AgentGroupChat } | null>(null)
const activeGroupChatNodes = computed(() => Object.fromEntries(workspace.nodes.value.map(node => [node.id, node])))
function openDirectoryGroupChat(chat: AgentGroupChat) {
  const graphId = workspace.selectedGraph.value?.id
  if (!graphId) return
  activeGroupChat.value = { graphId, chat }
}
const deviceName = computed(() => workspace.pcs.value.find(pc => pc.id === 'local')?.name
  || workspace.selectedPc.value?.name || t('personal.thisDevice'))
const graphStatus = ref('')
const graphSaving = ref(false)
const goalArmedByNode = ref<Record<string, boolean>>({})
const workspaceMounted = ref(false)

const headerTitle = computed(() => {
  if (activeTab.value === 'discover') return t('mobile.discover')
  if (activeTab.value === 'personal') return t('personal.title')
  if (workspace.view.value === 'pcs') return t('mobile.selectDevice')
  if (workspace.view.value === 'graphs') return workspace.selectedPc.value?.name || t('mobile.selectGraph')
  if (workspace.view.value === 'nodes') return workspace.selectedGraph.value?.name || t('mobile.selectNode')
  if (workspace.view.value === 'sessions' && sessionsPanel.value?.selectedSessionTitle) return sessionsPanel.value.selectedSessionTitle
  return workspace.selectedNode.value?.name || workspace.selectedNode.value?.id || t('mobile.nodeMessages')
})
const isNodeChatView = computed(() => workspace.view.value === 'chat' || workspace.view.value === 'sessions')
useWorkAlertPresence(() => {
  if (!boardLocation.initialized.value || boardLocation.restoring.value || activeTab.value !== 'projects'
    || !isNodeChatView.value || settingsOpen.value || configOpen.value
    || workspace.selectedPc.value?.id !== 'local') return null
  const graphId = workspace.selectedGraph.value?.id
  const nodeId = workspace.selectedNode.value?.id
  if (!graphId || !nodeId) return null
  return workspace.view.value === 'sessions'
    ? { graphId, nodeId, sessionId: sessionsPanel.value?.selectedSessionId ?? null }
    : { graphId, nodeId }
})

function saveMessage(text: string) {
  if (cloudBoard) downloadMarkdown(text)
  else void openSaveMessageDialog(text)
}

const messages = computed(() => workspace.conversation.value?.messages || [])
const liveMessage = computed(() => String(workspace.conversation.value?.live_message || ''))
const thinkingMessage = computed(() => String(workspace.conversation.value?.thinking_message || ''))
const activityMessage = computed(() => String(workspace.conversation.value?.activity_message || ''))
const activityBlocks = computed(() => workspace.conversation.value?.activity_blocks || [])
const selectedGoalState = computed(() => {
  const state = workspace.selectedNode.value?.goal_state
  return state && typeof state === 'object' ? state as Record<string, unknown> : null
})
const selectedGoalText = computed(() => String(workspace.selectedNode.value?.goal || '').trim())
const hasPersistedGoal = computed(() => !!(selectedGoalText.value || selectedGoalState.value))
const isAgentNode = computed(() => workspace.selectedNode.value?.type_id === 'agent_node')
const audioInputEnabled = computed(() => isAgentNode.value)
const goalEnabled = computed(() => isAgentNode.value || hasPersistedGoal.value)
const goalActive = computed(() => {
  const id = String(workspace.selectedNode.value?.id || '').trim()
  return goalEnabled.value && (!!(id && goalArmedByNode.value[id]) || hasPersistedGoal.value)
})
const goalTitle = computed(() => {
  const status = String(selectedGoalState.value?.status || '').trim()
  const reason = String(selectedGoalState.value?.reason || '').trim()
  if (selectedGoalText.value) {
    return reason
      ? t('goal.statusReason', { status: status || 'set', reason })
      : t('goal.status', { status: status || 'set' })
  }
  if (!isAgentNode.value) return t('goal.availableAgentOnly')
  return goalActive.value ? t('goal.disable') : t('goal.enable')
})
const selectedNodeRunning = computed(() => {
  const node = workspace.selectedNode.value
  if (!node) return false
  const state = String(node.state || 'idle')
  const pendingCount = Number(node.pending_count ?? 0)
  return state === 'working' || pendingCount > 0 || !!node.has_inflight || !!node.stop_requested
})
const selectedNodeStopRequested = computed(() => !!workspace.selectedNode.value?.stop_requested)
const composerBusy = computed(() => submittingDraft.value || workspace.sending.value)
const composerLocked = computed(() => !projectActionsReady.value || composerBusy.value)
const runningNode = computed(() => workspace.selectedNode.value?.state === 'working')
const waitingToSend = computed(() => runningNode.value && workspacePreferences.queueSend === 'wait')
const canSendDraft = computed(() => !composerLocked.value && !waitingToSend.value && (!!draft.value.trim() || attachments.value.length > 0))
const draftSendAction = computed(() => !projectActionsReady.value ? 'mobile.offlineCannotSend' : composerBusy.value ? 'mobile.sending'
  : waitingToSend.value ? 'preferences.queue.waiting' : runningNode.value ? 'nodeUi.queue' : 'mobile.send')
const skillTarget = computed(() => {
  const graph = workspace.selectedGraph.value
  const node = workspace.selectedNode.value
  return isDeveloper.value && graph && node && fileMentionNodeTypes.has(node.type_id) ? { graphId: graph.id, nodeId: node.id } : null
})
watch(() => skillTarget.value && JSON.stringify(skillTarget.value), () => { selectedSkills.value = [] })

type DraftSnapshot = {
  text: string
  attachments: MessageAttachment[]
}

function canEditGraph(graph: MobileGraph | null) {
  if (!graph || !isDeveloper.value || !projectActionsReady.value) return false
  if (typeof graph.editable === 'boolean') return graph.editable
  return !graph.readonly
}

function canConfigureNode(node: MobileNode) {
  return projectActionsReady.value && isDeveloper.value && !node.readonly
}

async function sendDraft() {
  if (!canSendDraft.value) return
  const text = draft.value.trim()
  if (!text && attachments.value.length === 0) return
  const timing = beginMessageSend()
  const snapshot = takeDraftSnapshot()
  const payload = withSkillSelection(composeMessage(text, snapshot.attachments, 'mobile_chat'), selectedSkills.value)
  submittingDraft.value = true
  let sent = false
  try {
    if (workspace.selectedNode.value?.state !== 'working') await persistGoalForSend(payload)
    await workspace.sendMessage(payload, timing)
    sent = true
    clearDraftComposer()
    await nextTick()
    chatHistory.value?.scrollToBottom()
  } catch (e: any) {
    if (!sent) {
      timing.mark('failed')
      restoreDraftSnapshot(snapshot)
    }
    workspace.error.value = String(e?.message || e)
  } finally {
    submittingDraft.value = false
  }
}

function takeDraftSnapshot(): DraftSnapshot {
  return {
    text: draft.value,
    attachments: [...attachments.value],
  }
}

function restoreDraftSnapshot(snapshot: DraftSnapshot) {
  draft.value = snapshot.text
  attachments.value = [...snapshot.attachments]
}

function clearDraftComposer() {
  draft.value = ''
  attachments.value = []
  selectedSkills.value = []
}

function openFilePicker() {
  fileInputRef.value?.click()
}

async function onFileSelected(event: Event) {
  const input = event.target as HTMLInputElement
  const files = Array.from(input.files || []).filter((file) => file instanceof File)
  input.value = ''
  if (!files.length) return
  workspace.error.value = ''
  await addFiles(files)
}

function clearAttachments() {
  attachments.value = []
}

function payloadGoalText(payload: string | MessageEnvelope) {
  if (typeof payload === 'string') return payload.trim()
  const parts = Array.isArray(payload?.parts) ? payload.parts : []
  const texts: string[] = []
  for (const part of parts) {
    if (!part || typeof part !== 'object') continue
    if (part.type === 'text') {
      const text = String((part as any).text || '').trim()
      if (text) texts.push(text)
    } else if (part.type === 'resource') {
      const resource = (part as any).resource
      const uri = String(resource?.uri || '').trim()
      if (uri) texts.push(`[${String(resource?.kind || 'file')}] ${uri}`)
    } else if (part.type === 'structured') {
      texts.push(JSON.stringify((part as any).data))
    }
  }
  return texts.join('\n').trim()
}

async function persistGoalForSend(payload: string | MessageEnvelope) {
  if (!goalActive.value || !isAgentNode.value) return
  const objective = payloadGoalText(payload)
  if (!objective) {
    throw new Error('Goal mode requires non-empty input.')
  }
  await workspace.setSelectedNodeFields(
    {
      goal: objective,
      goal_state: {
        status: 'active',
        reason: 'Goal started from mobile input.',
        turn_count: 0,
        updated_at: new Date().toISOString(),
      },
    },
    { emitEvent: false },
  )
}

async function toggleGoal() {
  const nodeId = String(workspace.selectedNode.value?.id || '').trim()
  if (!nodeId || !goalEnabled.value) return
  workspace.error.value = ''
  try {
    if (goalActive.value) {
      goalArmedByNode.value = { ...goalArmedByNode.value, [nodeId]: false }
      await workspace.clearSelectedNodeFields(['goal', 'goal_state'])
    } else {
      goalArmedByNode.value = { ...goalArmedByNode.value, [nodeId]: true }
    }
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function stopSelectedNode() {
  if (!selectedNodeRunning.value) return
  try {
    await workspace.stopSelectedNodeWork()
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

function refreshNodeEditor() {
  return Promise.all([
    workspace.refreshNodes(),
    workspace.refreshEditorCatalog(),
    workspace.refreshGraphConfig(),
    workspace.refreshSelectedNodeConfig(),
    workspace.refreshAgentProfiles(),
  ])
}

async function openConfig() {
  const node = workspace.selectedNode.value
  if (!isNodeChatView.value || !node || !canConfigureNode(node)) return
  configOpen.value = true
  await refreshNodeEditor().catch((e: any) => {
    workspace.error.value = String(e?.message || e)
  })
}

function openSessionOptions() {
  if (!sessionsPanel.value?.toggleSessionActions()) void openConfig()
}

function openSettings(section?: FocusedSettingsSection | 'schedule') {
  if (!isDeveloper.value) return
  settingsView.value = section ?? 'catalog'
}

function closeSettings() {
  settingsView.value = undefined
}

useAndroidPageBack(() => {
  if (settingsOpen.value) {
    const panel = settingsPage.value ?? scheduledTasks.value
    if (panel) panel.requestBack()
    else closeSettings()
    return true
  }
  if (activeTab.value !== 'projects') {
    activeTab.value = 'projects'
    return true
  }
  if (isNodeChatView.value) {
    backFromNode()
    return true
  }
  if (workspace.view.value !== 'nodes') return false
  workspace.backToGraphs()
  return true
})

async function configureDirectoryNode(node: MobileNode) {
  directoryNodeActions.value = null
  if (!canConfigureNode(node) || workspace.selectedGraph.value?.id !== node.graph_id) return
  if (workspace.selectedNode.value?.id !== node.id) await workspace.selectNode(node)
  if (workspace.selectedNode.value?.id === node.id && workspace.selectedGraph.value?.id === node.graph_id) await openConfig()
}

async function renameDirectoryNode(node: MobileNode, name: string) {
  if (!canConfigureNode(node) || workspace.selectedGraph.value?.id !== node.graph_id) {
    throw new Error(t('nodeUi.locationMissingNode', { id: node.id }))
  }
  if (workspace.selectedNode.value?.id !== node.id) await workspace.selectNode(node)
  if (workspace.selectedNode.value?.id !== node.id || workspace.selectedGraph.value?.id !== node.graph_id) {
    throw new Error(t('nodeUi.locationMissingNode', { id: node.id }))
  }
  await workspace.renameSelectedNode(name)
}

function openCreateProject() {
  if (!isDeveloper.value || !workspace.selectedPc.value) return
  graphStatus.value = ''
  manageProjectsOpen.value = true
}

async function clearMobileProjectMemory(projectId: string) {
  try {
    await clearProjectMemory(projectId)
  } finally {
    if (workspace.selectedGraph.value?.id === projectId) {
      await workspace.refreshCurrent().catch((cause: unknown) => {
        workspace.error.value = cause instanceof Error ? cause.message : String(cause)
      })
    }
  }
}

async function saveMobileGraph(name: string, folder: string) {
  if (graphSaving.value) return
  graphSaving.value = true
  graphStatus.value = ''
  try {
    await workspace.createProject(name, folder)
    manageProjectsOpen.value = false
  } catch (cause) {
    graphStatus.value = appErrorMessage(cause, '无法保存项目，请重试。')
  } finally {
    graphSaving.value = false
  }
}

async function deleteMobileProject(project: MobileGraph) {
  await workspace.deleteProject(project)
  graphStatus.value = t('mobile.graphDeleted', { name: project.name })
}

async function openCreateNode() {
  const graph = workspace.selectedGraph.value
  if (!graph || !canEditGraph(graph)) return
  try {
    await workspace.refreshEditorCatalog()
    if (workspace.selectedGraph.value?.id === graph.id) createNodeOpen.value = true
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function createMobileNode(payload: { typeId: string; nodeName: string; fields: Record<string, unknown> }) {
  try {
    await workspace.createNode(payload.typeId, payload.nodeName, payload.fields)
    createNodeOpen.value = false
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function deleteMobileNode(node: MobileNode) {
  const nodeId = String(node.id || '').trim()
  if (!nodeId) return
  const ok = window.confirm(t('mobile.deleteNodeConfirm', { name: nodeId }))
  if (!ok) return
  try {
    await workspace.deleteNode(node)
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function triggerMobileNode(node: MobileNode) {
  try {
    await workspace.triggerNode(node)
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function duplicateMobileNode(node: MobileNode) {
  try {
    await workspace.copyNode(node)
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function onChooseCliSession(sessionId: string) {
  await workspace.chooseCliSession(sessionId)
  await nextTick()
  chatHistory.value?.scrollToBottom()
}

function focusChatInput() {
  if (activeTab.value === 'projects' && !configOpen.value && !settingsOpen.value && workspace.view.value === 'chat') {
    chatInput.value?.focus({ preventScroll: true })
  }
}

async function clearMemory() {
  if (workspace.view.value !== 'chat' || !workspace.selectedNode.value) return
  const nodeId = String(workspace.selectedNode.value.id || '').trim()
  const targetLabel = workspace.cliMemoryClearTargetLabel(nodeId)
  const ok = window.confirm(t('mobile.clearTargetConfirm', { target: targetLabel }))
  if (!ok) return
  await workspace.clearSelectedNodeMemory()
  await nextTick()
  chatHistory.value?.scrollToBottom()
}

async function deleteMobileMessages(target: MessageEnvelope | MessageEnvelope[] | { kind: 'turn'; userMessage: MessageEnvelope }) {
  if (props.bootstrap.access.device_read_only || !projectActionsReady.value) return
  if (!Array.isArray(target) && (target as any)?.kind === 'turn') {
    const userMessage = (target as { kind: 'turn'; userMessage: MessageEnvelope }).userMessage
    const userMessageId = String((userMessage as any)?.id || '').trim()
    if (!userMessageId) return
    const ok = window.confirm(t('mobile.deleteTurnConfirm'))
    if (!ok) return
    try {
      const result = await workspace.deleteSelectedNodeTurn(userMessageId)
      recordDeletionUndo(result.undo_token ? {
        token: result.undo_token,
        kind: 'delete_dialogue',
        label: t('mobile.conversationTurn'),
      } : null)
    } catch (e: any) {
      workspace.error.value = String(e?.message || e)
    }
    return
  }
  const messagesToDelete = Array.isArray(target) ? target : [target]
  const messageIds = Array.from(new Set(
    messagesToDelete.map((message) => String((message as any)?.id || '').trim()).filter(Boolean),
  ))
  if (messageIds.length === 0) return
  const label = messageIds.length === 1
    ? t('mobile.conversationEntry')
    : t('mobile.conversationEntries', { count: messageIds.length })
  const ok = window.confirm(t('mobile.deleteEntryConfirm', { label }))
  if (!ok) return
  try {
    const result = await workspace.deleteSelectedNodeMessages(messageIds)
    recordDeletionUndo(result.undo_token ? {
      token: result.undo_token,
      kind: 'delete_dialogue',
      label: messageIds.length === 1 ? 'conversation entry' : `${messageIds.length} conversation entries`,
    } : null)
  } catch (e: any) {
    workspace.error.value = String(e?.message || e)
  }
}

async function onConfigSaved() {
  await workspace.refreshCurrent().catch((e: any) => {
    workspace.error.value = String(e?.message || e)
  })
}

async function openNodeTarget(request: { graphId: string; nodeId: string; sessionId?: string }) {
  closeSettings()
  activeTab.value = 'projects'
  directoryOpen.value = false
  try { await workspace.openGraphNode(request.graphId, request.nodeId, request.sessionId) }
  catch (error: unknown) { workspace.error.value = String((error as { message?: unknown })?.message || error) }
}

function consumeWorkAlertNavigation(request: WorkAlertNavigationRequest) {
  const panel = settingsPage.value ?? scheduledTasks.value
  if (panel && !panel.confirmLeave()) {
    completeWorkAlertNavigation(request.nonce)
    return
  }
  void openNodeTarget(request).finally(() => completeWorkAlertNavigation(request.nonce))
}

watch(
  navigationRequest,
  (request) => {
    if (!request || !workspaceMounted.value) return
    consumeWorkAlertNavigation(request)
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  unregisterBoardSession?.()
  workspaceMounted.value = false
})

onMounted(async () => {
  await boardLocation.initialize()
  workspaceMounted.value = true
  if (navigationRequest.value) consumeWorkAlertNavigation(navigationRequest.value)
})
</script>

<template>
  <div v-if="boardLocation.restoring.value" class="mobile-shell restoring-chat" role="status">{{ t('nodeUi.restorePage') }}</div>
  <div v-else-if="!boardLocation.initialized.value && workspace.error.value" class="mobile-shell restoring-chat" role="alert">
    <p>{{ appErrorMessage(workspace.error.value, '无法恢复工作台，请重新连接。') }}</p>
    <button type="button" @click="boardLocation.initialize">{{ t('nodeUi.retry') }}</button>
    <a v-if="cloudBoard && !boardControls?.boundDeviceId.value" :href="phoneDeviceDirectoryPath">{{ t('mobile.backToPc') }}</a>
  </div>
  <div v-else class="mobile-shell" :class="{ 'chat-appearance': activeTab === 'projects' && isNodeChatView && !settingsOpen }">
    <header v-show="!settingsOpen" class="mobile-header" :class="{ 'has-directory': activeTab === 'projects' }">
      <ActionButton v-if="activeTab === 'projects'" icon class="icon-btn" :aria-label="t('workspace.directory')"
        :aria-expanded="directoryOpen" :aria-controls="directoryOpen ? 'mobile-workspace-directory' : undefined"
        @click="directoryOpen = !directoryOpen">
        <svg viewBox="0 0 20 20" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">
          <rect x="2.5" y="4" width="15" height="12" rx="2" /><path d="M7.5 4v12" />
        </svg>
      </ActionButton>
      <h1 class="header-title">{{ headerTitle }}</h1>
      <div v-if="activeTab === 'projects' || canUseDeviceChat" class="header-actions">
        <template v-if="activeTab === 'projects'">
          <ActionButton v-if="workspace.view.value === 'nodes'" icon class="icon-btn" :aria-label="t('mobile.backToGraph')" @click="workspace.backToGraphs">‹</ActionButton>
          <ActionButton v-else-if="isNodeChatView" icon class="icon-btn" :aria-label="t('common.back')" @click="backFromNode">‹</ActionButton>
        </template>
        <DeviceChatInbox v-if="canUseDeviceChat" icon-only />
        <template v-if="activeTab === 'projects'">
          <ActionButton v-if="workspace.view.value === 'chat' && !workspace.selectedNode.value?.readonly" icon class="icon-btn more"
            :aria-label="t('mobile.moreActions')" @click="workspaceActionsOpen = true">···</ActionButton>
          <ActionButton v-else-if="workspace.view.value === 'sessions' && isDeveloper && !workspace.selectedNode.value?.readonly" icon class="icon-btn more"
            :aria-label="sessionsPanel?.selectedSessionTitle ? '会话配置' : t('mobile.openNodeConfig')"
            :aria-expanded="sessionsPanel?.selectedSessionTitle ? sessionsPanel.sessionActionsOpen : undefined" @click="openSessionOptions">···</ActionButton>
        </template>
      </div>
    </header>

    <main v-if="settingsOpen" class="mobile-main mobile-settings-main">
      <ScheduledTasksPanel v-if="settingsView === 'schedule'" ref="scheduledTasks" :projects="projectCatalog"
        :current-project-id="workspace.selectedGraph.value?.id ?? null" :current-node-id="workspace.selectedNode.value?.id ?? null"
        :back-label="t('common.back')" @close="closeSettings" />
      <SettingsPage v-else ref="settingsPage"
        :focused-section="settingsView === 'catalog' ? undefined : settingsView"
        :exclude-peer-network="!!boardControls"
        phone-skin
        :back-label="t('common.back')"
        @back="closeSettings"
        @open-node="openNodeTarget"
        @providers-updated="workspace.refreshEditorCatalog"
        @tools-updated="workspace.availableTools.value = $event"
      >
        <template v-if="boardControls" #device-network-actions>
          <PortalDisconnectAction :logout="boardControls.logout" />
        </template>
      </SettingsPage>
    </main>
    <main v-show="!settingsOpen && activeTab === 'projects'" class="mobile-main">
        <AppErrorToast
          :message="workspace.error.value"
          placement="mobile"
          @dismiss="workspace.error.value = ''"
        />
        <div v-if="workspace.loading.value" class="loading-line" role="status" aria-live="polite">{{ t('common.loading') }}</div>

        <section v-if="workspace.view.value === 'pcs'" class="mobile-list">
        <button v-for="pc in workspace.pcs.value" :key="pc.id" class="list-row pc-row" type="button" @click="workspace.selectPc(pc)">
          <span class="row-main">{{ pc.name }}</span>
          <span class="row-arrow" aria-hidden="true">›</span>
        </button>
      </section>

      <section v-else-if="workspace.view.value === 'graphs'" class="mobile-list">
        <div class="project-list-header">
          <h2>{{ t('workspace.projectManagement') }}</h2>
          <ActionButton v-if="isDeveloper" variant="primary" @click="openCreateProject">{{ t('mobile.newGraph') }}</ActionButton>
        </div>
        <p v-if="graphStatus && !manageProjectsOpen" class="graph-status" role="status">{{ graphStatus }}</p>
        <div v-for="instance in workspace.graphInstances.value" :key="instance.id" class="instance-group">
          <h3 v-if="workspace.graphInstances.value.length > 1" class="instance-head">{{ instance.name }}</h3>
          <div v-for="graph in instance.graphs" :key="graph.id" class="graph-row-wrap">
            <button class="list-row graph-row" type="button" @click="workspace.openProject(graph)">
              <span class="row-main">{{ graph.name }}</span>
              <span class="row-arrow" aria-hidden="true">›</span>
            </button>
            <ActionButton v-if="isDeveloper" icon class="project-more" aria-haspopup="dialog"
              :aria-label="t('workspace.projectSettings', { name: graph.name })" @click="showProjectActions(graph)">
              <WorkspaceDirectoryIcon kind="settings" />
            </ActionButton>
          </div>
        </div>
      </section>

      <section v-else-if="workspace.view.value === 'nodes'" class="node-list-page">
        <div class="mobile-list node-list">
          <MobileGroups v-if="workspace.selectedGraph.value && workspace.selectedPc.value" :graph-id="workspace.selectedGraph.value.id" :pc-id="workspace.selectedPc.value.id" />
          <MobileNodeListItem
            v-for="node in workspace.nodes.value"
            :key="node.id"
            :node="node"
            :graph-id="workspace.selectedGraph.value!.id"
            :can-open-git="isDeveloper && !node.readonly"
            @select="workspace.selectNode"
            @delete="deleteMobileNode"
            @trigger="triggerMobileNode"
            @duplicate="duplicateMobileNode"
            @git="gitNodeTarget = $event"
          />
        </div>
        <footer v-if="canEditGraph(workspace.selectedGraph.value)" class="node-list-footer">
          <ActionButton variant="primary" block class="add-node-btn" @click="openCreateNode">{{ t('mobile.addNode') }}</ActionButton>
        </footer>
      </section>

      <NodeSessionsPanel v-else-if="workspace.view.value === 'sessions' && workspace.selectedGraph.value && workspace.selectedNode.value"
        :key="JSON.stringify([workspace.selectedPc.value?.id, workspace.selectedGraph.value.id, workspace.selectedNode.value.id])"
        ref="sessionsPanel" mobile :scroll-scope="scrollScope" :read-only="!isDeveloper" :graph-id="workspace.selectedGraph.value.id" :node-id="workspace.selectedNode.value.id"
        :working-path="String(workspace.selectedConfig.value?.working_path || workspace.graphConfig.value?.working_path || '')"
        :session-request="workspace.sessionRequest.value"
        :node-type="workspace.selectedNode.value.type_id" :voice-enabled="audioInputEnabled"
        :on-history="offlineHistory ? rememberSessionHistory : undefined"
        :active="activeTab === 'projects' && !settingsOpen && !configOpen && (!boardSession || boardSession.phase.value === 'ready')">
        <template #list-actions>
          <ActionButton v-if="!isDeveloper && !bootstrap.access.device_read_only" compact @click="workspace.openNodeChat">与智能体对话</ActionButton>
        </template>
        <template #history="{ target, session, active, scrollPosition }">
          <MobileSessionHistory :key="JSON.stringify([target.graphId, target.nodeId, session.id])" :scroll-position="scrollPosition" :target="target" :session="session" :active="active" :read-only="bootstrap.access.device_read_only"
            @copy="copyMessage" @save="downloadMarkdown" />
        </template>
      </NodeSessionsPanel>

      <section v-else class="chat-view">
        <CliSessionPicker
          v-if="workspace.selectedNode.value?.type_id !== 'acp_agent_node' && workspace.cliSessionState.value?.supported"
          :sessions="workspace.cliSessionState.value.sessions"
          :session-label="workspace.cliSessionState.value.session_label"
          :active-session-id="workspace.cliSessionState.value.active_session_id"
          :is-new-session="workspace.cliSessionState.value.is_new_session"
          :loading="workspace.cliSessionLoading.value"
          @select="onChooseCliSession"
          @refresh="workspace.refreshCliSessions"
        />
        <ConversationHistoryFeed v-if="chatTarget && chatPosition" :key="JSON.stringify([scrollScope, chatTarget])" ref="chatHistory"
          :scroll-position="chatPosition"
          :content="{ messages, loadTurnDetails: workspace.loadTurnDetails, markdownPreview: true, compact: true,
            liveMessage, thinkingMessage, activityMessage, activityBlocks, responseState: workspace.conversation.value ?? undefined,
            nodeId: chatTarget.nodeId, graphId: chatTarget.graphId }"
          :history-ready="!!workspace.conversation.value && activeTab === 'projects' && !settingsOpen"
          @save="saveMessage" @copy="copyMessage" @delete="deleteMobileMessages">
          <div v-if="messages.length === 0 && !liveMessage && !thinkingMessage && !activityMessage && activityBlocks.length === 0" class="empty-chat">{{ t('mobile.emptyChat') }}</div>
        </ConversationHistoryFeed>

        <p v-if="bootstrap.access.device_read_only">{{ t('deviceAccess.readOnly') }}</p>
        <form v-else class="mobile-chat-form" @submit.prevent="sendDraft">
          <QueuedMessages v-if="workspace.selectedNode.value && workspace.selectedGraph.value"
            :graph-id="workspace.selectedGraph.value.id" :node-id="workspace.selectedNode.value.id" :refresh-key="submittingDraft" />
          <MessageComposerLayout mobile submit :send-label="t(draftSendAction)" :send-icon="draftSendAction === 'mobile.send'" :send-disabled="!canSendDraft">
            <template #tools>
              <ActionButton class="attach-btn" compact :disabled="uploadingFiles || composerLocked" @click="openFilePicker">
                {{ uploadingFiles ? t('mobile.uploading') : t('mobile.addAttachment') }}
              </ActionButton>
              <DangerButton v-if="attachments.length > 0" class="clear-attachments-btn" compact :disabled="composerLocked" @click="clearAttachments">{{ t('mobile.clearAttachments') }}</DangerButton>
              <VoiceCallButton v-if="audioInputEnabled" :node-id="workspace.selectedNode.value!.id" :graph-id="workspace.selectedGraph.value!.id"
                :disabled="uploadingFiles || composerLocked" />
              <button
                v-if="!workspace.selectedNode.value?.readonly"
                class="goal-toggle-btn"
                type="button"
                :class="{ active: goalActive }"
                :title="goalTitle"
                :disabled="!goalEnabled || composerLocked"
                @click="toggleGoal"
              >
                Goal
              </button>
              <input ref="fileInputRef" class="hidden-file-input" type="file" multiple @change="onFileSelected" />
            </template>
            <template #attachments>
              <div v-if="attachments.length > 0" class="mobile-attachments">
                <span v-for="(file, index) in attachments" :key="file.path" class="mobile-attachment-chip">
                  <FileOpenLink class="attachment-label" :href="file.path">{{ file.name || file.path }}</FileOpenLink>
                  <DangerButton icon compact :disabled="composerLocked" :aria-label="t('mobile.removeAttachment')" @click="removeAttachment(index)">×</DangerButton>
                </span>
              </div>
            </template>
            <template #default>
              <MentionPicker v-slot="inputAttrs" v-model:text="draft" v-model:skills="selectedSkills"
                :target="skillTarget" :disabled="composerLocked">
                <MentionTextInput ref="chatInput" v-bind="inputAttrs" v-model="draft" @paste="!composerLocked && paste($event)" :placeholder="t('mobile.messagePlaceholder')" :disabled="composerLocked" />
              </MentionPicker>
            </template>
            <template #submit-actions>
              <DangerButton
                v-if="selectedNodeRunning"
                class="stop-node-btn"
                compact
                :disabled="!projectActionsReady || selectedNodeStopRequested"
                :title="selectedNodeStopRequested ? t('mobile.stopRequested') : t('mobile.stopCurrentWork')"
                @click="stopSelectedNode"
              >
                {{ selectedNodeStopRequested ? t('common.stopping') : t('common.stop') }}
              </DangerButton>
            </template>
          </MessageComposerLayout>
        </form>
        </section>
    </main>
    <main v-if="!settingsOpen && activeTab !== 'projects'" class="mobile-main">
      <MobileWorkspaceSections :tab="activeTab" :access="bootstrap.access" :device-name="deviceName"
        :restart="restartConnectedServer"
        @open-settings="openSettings" @schedule="openSettings('schedule')" @switch-account="emit('switchAccount')" />
    </main>
    <MobileWorkspaceTabs v-if="!settingsOpen" v-model="activeTab" />
    <MobileWorkspaceDirectory v-model:open="directoryOpen"
      :projects="workspace.graphInstances.value" :graph="workspace.selectedGraph.value"
      :nodes="workspace.nodes.value" :group-chats="mobileGroupChats.chats.value" :node-types="bootstrap.nodes" :node-id="workspace.selectedNode.value?.id"
      :can-create-node="canEditGraph(workspace.selectedGraph.value)" :can-create-project="isDeveloper && !!workspace.selectedPc.value"
      :can-configure-node="canConfigureNode" :can-manage-projects="isDeveloper"
      @project="workspace.openProject" @node="workspace.selectNode" @open-group-chat="openDirectoryGroupChat" @create-node="openCreateNode"
      @node-actions="directoryNodeActions = $event" @create-project="openCreateProject" @project-actions="showProjectActions" />
    <MobileDirectoryNodeActions v-if="directoryNodeActions && canConfigureNode(directoryNodeActions)" :node="directoryNodeActions"
      :projects="projectCatalog" :node-configs="activeGroupChatNodes" :ready="!boardSession || boardSession.phase.value === 'ready'"
      :rename="renameDirectoryNode" :duplicate="workspace.copyNode" :remove="workspace.deleteNode" :refresh="workspace.refreshNodes"
      @configure="configureDirectoryNode" @group-chat-opened="mobileGroupChats.upsert" @close="directoryNodeActions = null" />
    <GroupBoardPanel v-if="activeGroupChat" :group="activeGroupChat.chat" :graph-id="activeGroupChat.graphId"
      :node-configs="activeGroupChat.graphId === workspace.selectedGraph.value?.id ? activeGroupChatNodes : undefined"
      :ready="projectActionsReady" chat-only
      :project-name="projectCatalog.find(project => project.id === activeGroupChat?.graphId)?.name"
      @close="activeGroupChat = null" @updated="mobileGroupChats.refresh()" />

    <MobileActionSheet v-model:open="workspaceActionsOpen" :title="t('mobile.moreActions')">
      <template v-if="workspace.view.value === 'chat'">
        <ActionButton v-if="isDeveloper && workspace.selectedNode.value && !workspace.selectedNode.value.readonly" block
          @click="workspaceActionsOpen = false; gitNodeTarget = workspace.selectedNode.value">{{ t('git.openGitView') }}</ActionButton>
        <ActionButton v-if="isDeveloper && !workspace.selectedNode.value?.readonly" block
          @click="workspaceActionsOpen = false; openConfig()">{{ t('mobile.openNodeConfig') }}</ActionButton>
        <DangerButton v-if="!workspace.selectedNode.value?.readonly"
          @click="workspaceActionsOpen = false; clearMemory()">{{ t('mobile.clearMemory') }}</DangerButton>
      </template>
    </MobileActionSheet>
    <ProjectCreateDialog v-if="manageProjectsOpen" :busy="graphSaving" :error="graphStatus"
      :initial-folder="workspace.graphConfig.value?.working_path" @create="saveMobileGraph" @cancel="manageProjectsOpen = false" />
    <MobileProjectActions v-if="projectActions" :key="projectActions.id" :project="projectActions"
      :deletable="canDeleteProject(projectActions)" :ready="projectActionsReady"
      :clear-memory="clearMobileProjectMemory" :delete-project="deleteMobileProject"
      @close="projectActions = null" @updated="workspace.updateProjectSummary" />
    <MobileNodeConfigDialog
      :open="configOpen"
      :node="workspace.selectedNode.value"
      :config="workspace.selectedConfig.value"
      :providers="workspace.providers.value"
      :available-tools="workspace.availableTools.value"
      :agent-profiles="workspace.agentProfiles.value"
      :graph-id="workspace.selectedGraph.value?.id || ''"
      :nodes="workspace.nodes.value"
      :output-routes="workspace.selectedNodeOutputRoutes.value"
      :refresh-config="refreshNodeEditor"
      :save-fields="workspace.setSelectedNodeFields"
      :save-note="workspace.setSelectedNodeNote"
      :rename-node="workspace.renameSelectedNode"
      :save-profile="workspace.saveSelectedNodeProfile"
      :load-profile="workspace.loadSelectedNodeProfile"
      :add-output-route="workspace.addSelectedNodeOutputRoute"
      :update-output-route="workspace.updateSelectedNodeOutputRoute"
      :remove-output-route="workspace.removeSelectedNodeOutputRoute"
      @close="configOpen = false"
      @saved="onConfigSaved"
      @error="workspace.error.value = $event"
    />
    <MobileNodeCreateDialog
      :open="createNodeOpen"
      :node-types="workspace.availableNodeTypes.value"
      :providers="workspace.providers.value"
      :available-tools="workspace.availableTools.value"
      @close="createNodeOpen = false"
      @create="createMobileNode"
      @error="workspace.error.value = $event"
    />
    <MemorySaveDialog
      v-model:filename="saveDialogFilename"
      :open="saveDialogOpen"
      :target-dir="saveDialogTargetDir"
      :error="appErrorMessage(saveDialogError, '保存失败，请检查目录和文件权限。')"
      :saving="saveDialogSaving"
      @confirm="confirmSaveMessageDialog"
      @cancel="cancelSaveMessageDialog"
    />
  </div>
  <MemoryFilePreview :preview="filePreview" />
  <NodeGitDialog
    v-if="gitNodeTarget"
    :graph-id="gitNodeTarget.graph_id || workspace.selectedGraph.value?.id || ''"
    :node-id="gitNodeTarget.id"
    :node-name="gitNodeTarget.name || gitNodeTarget.id"
    @close="gitNodeTarget = null"
  />
</template>

<style scoped src="./mobileWorkspace.css"></style>
