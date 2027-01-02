<script setup lang="ts">
import { beginMessageSend, type MessageSendTiming } from '../messageSendTiming'
import { computed, inject, onScopeDispose, ref, watch } from 'vue'
import { t } from '../i18n'
import { useNodeSessionChat } from '../composables/useNodeSessionChat'
import { useSessionReadReceipt } from '../composables/useSessionReadReceipt'
import { useNodeSessionDraft } from '../composables/useNodeSessionDraft'
import type { SessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { useGlobalState } from '../composables/useGlobalState'
import { useMessageAttachments } from '../composables/useMessageAttachments'
import { useComposerWindowPaste } from '../composables/useComposerWindowPaste'
import { useCliSessions } from '../composables/useCliSessions'
import { useMemoryMessageExport } from '../composables/useMemoryMessageExport'
import { deleteConversationMessages, type ConversationDeletion } from '../composables/deleteConversationMessages'
import { composeMessage } from '../composables/messageAttachments'
import { readLiveResponseState } from '../liveResponses'
import { type NodeSession, type SessionTarget } from '../nodeSessionsApi'
import ConversationHistoryFeed from './ConversationHistoryFeed.vue'
import MemorySaveDialog from './MemorySaveDialog.vue'
import { mobileWorkspaceKey } from '../mobile/mobileWorkspaceContext'
import CliSessionPicker from './CliSessionPicker.vue'
import NodeMessageComposer from './NodeMessageComposer.vue'
import { useAcpSlashCommands } from '../composables/useAcpSlashCommands'
import ActionButton from './ActionButton.vue'
import DangerButton from './DangerButton.vue'
import PersistentGoalBanner from './PersistentGoalBanner.vue'
import { AgentBoardKey } from './agent-board/context'
import { useNodeGoal } from './agent-board/useNodeGoal'
import { useVoiceComposer } from '../voice/voiceComposer'
import { withSkillSelection } from '../skillMentions'
import { fileMentionNodeTypes } from '../fileMentions'
import { workspacePreferences } from '../workspacePreferences'
import type { MessageEnvelope } from '../api'

const props = defineProps<{
  target: SessionTarget
  session: NodeSession
  scrollPosition: SessionScrollPosition
  active: boolean
  requestedReadCompletionId: string | null
  voiceEnabled: boolean
  windowPaste: boolean
  branchDisabled?: boolean
  nodeType?: string
  onHistory?: (target: SessionTarget, session: NodeSession, messages: MessageEnvelope[]) => void
  sendMessage: (sessionId: string, revision: string, timing: MessageSendTiming) => Promise<string>
}>()
const emit = defineEmits<{ completionRead: []; openSession: [id: string]; branchMessage: [messageId: string] }>()
const { lastError } = useGlobalState()
const isDefaultSession = props.session.id === 'default'
const report = (message: string) => { lastError.value = message }
const { messages, renderedCompletionId, live, loading, problem, loadTurnDetails, stop, stopping, invalidateHistory, refresh: refreshChat } = useNodeSessionChat(
  props.target, props.session.id, report, history => props.onHistory?.(props.target, props.session, history),
  () => props.active,
)
watch(() => props.active, active => {
  if (active) refreshChat()
})
const { requestRenderedCompletionRead } = useSessionReadReceipt({
  target: props.target, sessionId: props.session.id, renderedCompletionId,
  requestedCompletionId: () => props.requestedReadCompletionId,
  visible: computed(() => props.active && !loading.value && !problem.value),
  onRead: () => emit('completionRead'), report,
})
const board = inject(AgentBoardKey, null)
const nodeType = computed(() => props.nodeType ?? board?.nodes.value.find(node => node.id === props.target.nodeId)?.typeId)
const skillTarget = computed(() => fileMentionNodeTypes.has(nodeType.value ?? '')
  ? { ...props.target, sessionId: props.session.id } : null)
const goal = isDefaultSession && board ? useNodeGoal(board, () => props.target.nodeId) : null
const isDefaultCodex = isDefaultSession && nodeType.value === 'codex_node'
const mobile = inject(mobileWorkspaceKey, false)
const cliSessionsEnabled = computed(() => isDefaultCodex || (!mobile && nodeType.value === 'acp_agent_node'))
const {
  cliSessionState, cliSessionLoading, refreshCliSessions, chooseCliSession, resetCliSessions,
} = useCliSessions({
  getNodeId: () => props.target.nodeId,
  getGraphId: () => props.target.graphId,
  getSessionId: () => props.session.id,
  isEnabled: () => cliSessionsEnabled.value,
  onAfterSelect: invalidateHistory,
  onNewSession: focusInput,
  onError: error => report(error instanceof Error ? error.message : String(error)),
})
watch(cliSessionsEnabled, enabled => {
  if (enabled) void refreshCliSessions()
  else resetCliSessions()
}, { immediate: true })
onScopeDispose(resetCliSessions)
const {
  saveDialogOpen, saveDialogFilename, saveDialogTargetDir, saveDialogError, saveDialogSaving,
  openSaveMessageDialog, confirmSaveMessageDialog, cancelSaveMessageDialog, copyMessage,
} = useMemoryMessageExport(() => props.target.nodeId)
const { text, attachments: files, skills, sending, submit, ready: draftReady,
  problem: draftProblem, conflicted: draftConflicted, retry: retryDraft } = useNodeSessionDraft(props.target, props.session.id, report)
const attachments = useMessageAttachments({ text, attachments: files,
  context: () => props.session.id, onError: report })
const isAcpNode = computed(() => nodeType.value === 'acp_agent_node')
const showCliSessionPicker = computed(() => props.active && !!cliSessionState.value?.supported)
const cliSessionLabel = computed(() => cliSessionState.value?.session_label
  || (nodeType.value === 'codex_node' ? 'Codex' : 'CLI'))
const showComposer = computed(() => props.active && !props.session.archived)
const canCompose = computed(() => showComposer.value && draftReady.value)
const composer = ref<InstanceType<typeof NodeMessageComposer> | null>(null)
let focusPending = false
function focusInput() {
  if (!props.active || props.session.archived) return
  // A new session's draft may still be loading (composer disabled) when the chat first opens.
  focusPending = !composer.value || !canCompose.value
  if (!focusPending) composer.value?.focusInput()
}
watch([composer, canCompose, () => props.active], ([instance, readyToCompose, active]) => {
  if (!active) focusPending = false
  else if (instance && readyToCompose && focusPending) focusInput()
}, { flush: 'post' })
function insertFileReference(path: string) {
  if (!canCompose.value) return
  attachments.insertFileReference(path)
  focusInput()
}
defineExpose({ focusInput, insertFileReference })

useComposerWindowPaste({ active: () => props.windowPaste && canCompose.value, text, paste: attachments.paste })
useVoiceComposer(() => props.voiceEnabled && canCompose.value ? {
  node: props.target.nodeId, graph: props.target.graphId, conversationId: props.session.id,
  text: text.value, attachments: files.value, uploading: attachments.isUploading.value, locked: sending.value,
} : null, value => { text.value = value })
const running = computed(() => live.value?.node_state === 'working')
const acpSlashCommands = useAcpSlashCommands({
  getTarget: () => props.target,
  getSessionId: () => props.session.id,
  isEnabled: () => canCompose.value && isAcpNode.value,
  isRunning: () => running.value,
  getRefreshKey: () => cliSessionState.value?.active_session_id ?? '',
})
const canSend = computed(() => !draftConflicted.value && !!(text.value.trim() || files.value.length)
  && live.value?.node_state !== 'stop' && !(running.value && workspacePreferences.queueSend === 'wait'))
const activeLive = computed(() => live.value?.active_turn_id ? live.value : null)
const responseState = computed(() => activeLive.value ? readLiveResponseState(activeLive.value) : undefined)
async function sendDraft() {
  if (sending.value || attachments.isUploading.value || !canSend.value || !canCompose.value) return
  const timing = beginMessageSend()
  const sessionId = props.session.id
  lastError.value = null
  try {
    const cleared = await submit(async (draft, revision) => {
      const payload = withSkillSelection(composeMessage(draft.text, draft.attachments, 'node-session'), draft.skills)
      if (goal?.goalActive.value && !running.value) await goal.persistGoalForSend(props.target.nodeId, payload)
      return props.sendMessage(sessionId, revision, timing)
    })
    if (cleared) props.scrollPosition.top = undefined
  } catch (error) {
    timing.mark('failed')
    report(error instanceof Error ? error.message : String(error))
  }
}

const isBranchDisabled = computed(() => !props.active || !!props.branchDisabled || props.session.processing || running.value)
const branchTitle = computed(() => (props.session.processing || running.value)
  ? t('memory.branchDisabledWhileProcessing')
  : t('memory.branchSession'))

function branchMessage(message: MessageEnvelope) {
  const messageId = String(message.id || '').trim()
  if (!messageId || isBranchDisabled.value) return
  emit('branchMessage', messageId)
}

async function deleteMessage(target: ConversationDeletion) {
  if (!props.active) return
  try {
    const ids = new Set(await deleteConversationMessages(props.target, target, props.session.id))
    if (!ids.size) return
    messages.value = messages.value.filter(message => !ids.has(String(message.id || '').trim()))
    invalidateHistory()
  }
  catch (error) { report(error instanceof Error ? error.message : String(error)) }
}
</script>

<template>
  <CliSessionPicker v-if="showCliSessionPicker" :sessions="cliSessionState?.sessions ?? []"
    :session-label="cliSessionLabel" :active-session-id="cliSessionState?.active_session_id ?? ''"
    :is-new-session="cliSessionState?.is_new_session ?? false" :loading="cliSessionLoading"
    @select="chooseCliSession" @refresh="refreshCliSessions" />
  <PersistentGoalBanner
    v-if="goal && goal.goalActive.value"
    :active="goal.goalActive.value"
    :goal-text="goal.goalText.value"
    :status="goal.goalStatus.value"
    :turn-count="goal.goalTurnCount.value"
    :reason="goal.goalReason.value"
    :has-persisted-goal="goal.hasPersistedGoal.value"
    @stop="goal.stopGoal()"
  />
  <ConversationHistoryFeed v-memo="[messages, activeLive, responseState, loading, problem, active, isBranchDisabled, branchTitle]" :history-ready="!loading && !problem && active" :scroll-position="scrollPosition"
    :content="{ messages, loadTurnDetails, markdownPreview: true, nodeId: target.nodeId, graphId: target.graphId,
      canBranch: true, branchDisabled: isBranchDisabled, branchTitle,
      liveMessage: activeLive?.live_message, thinkingMessage: activeLive?.thinking_message,
      activityBlocks: activeLive?.activity_blocks, responseState }"
    @copy="copyMessage" @save="openSaveMessageDialog" @branch="branchMessage" @delete="deleteMessage"
    @pointerdown.capture="requestRenderedCompletionRead" @wheel.passive.capture="requestRenderedCompletionRead"
    @keydown.capture="requestRenderedCompletionRead">
    <p v-if="loading" class="session-note" role="status">正在加载会话…</p>
    <p v-else-if="problem" class="session-note" role="alert">{{ problem }}</p>
    <p v-else-if="!messages.length && !activeLive" class="session-note session-empty">这段会话暂无消息。</p>
  </ConversationHistoryFeed>
  <p v-if="active && !session.archived && draftProblem" class="session-note" role="alert">
    {{ draftProblem }} <ActionButton compact @click="retryDraft().catch(() => {})">{{ draftConflicted ? '用本地草稿覆盖' : '重试同步草稿' }}</ActionButton>
  </p>
  <NodeMessageComposer v-if="showComposer" ref="composer" v-model:input-text="text" v-model:selected-skills="skills"
    :target="{ ...target, sessionId: session.id }" :skill-target="skillTarget" :slash-commands="acpSlashCommands" :attachments="files"
    :can-send="canSend" :disabled="!draftReady" :sending="sending" :uploading="attachments.isUploading.value" :running="running" :voice-enabled="voiceEnabled"
    :goal-enabled="goal?.goalEnabled.value" :goal-active="goal?.goalActive.value" :goal-title="goal?.goalTitle.value"
    @toggle-goal="goal?.toggleGoal()"
    @open-session="emit('openSession', $event)"
    @send="sendDraft" @remove-attachment="attachments.remove" @add-files="attachments.addFiles"
    @drop-input="attachments.drop" @paste-input="attachments.paste">
    <template #stop>
      <DangerButton v-if="activeLive" compact class="stop-btn" :disabled="stopping" @click="stop">
        {{ stopping ? t('nodeUi.stopping') : t('nodeUi.stop') }}
      </DangerButton>
    </template>
  </NodeMessageComposer>
  <MemorySaveDialog v-model:filename="saveDialogFilename" :open="saveDialogOpen" :target-dir="saveDialogTargetDir"
    :error="saveDialogError" :saving="saveDialogSaving" @confirm="confirmSaveMessageDialog" @cancel="cancelSaveMessageDialog" />
</template>

<style scoped>
.session-note { align-self: center; color: var(--text-secondary); padding: 12px; font-size: 13px; }
</style>
