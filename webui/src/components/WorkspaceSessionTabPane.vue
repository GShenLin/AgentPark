<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { t } from '../i18n'
import type { MessageSendTiming } from '../messageSendTiming'
import {
  clearArchivedSessions,
  copyNodeSession,
  listNodeSessions,
  sendSessionDraft,
  updateNodeSession,
  type NodeSession,
  type SessionTarget,
} from '../nodeSessionsApi'
import {
  forgetNodeSessionScrollPosition,
  getNodeSessionScrollPosition,
} from '../composables/nodeSessionScrollPositions'
import type { WorkspaceSessionTab } from '../composables/useWorkspaceContentTabs'
import ActionButton from './ActionButton.vue'
import NodeSessionChat from './NodeSessionChat.vue'
import NodeSessionDepositDialog from './NodeSessionDepositDialog.vue'
import TurnCheckpointsModal from './TurnCheckpointsModal.vue'
import WorkspacePaneCardHeader from './WorkspacePaneCardHeader.vue'
import {
  hasFileReferenceDragData,
  readFileReferenceDragData,
} from './workspaceFileViewer'

const props = defineProps<{
  tab: WorkspaceSessionTab
  sessionData?: NodeSession
  focused: boolean
  canConfigure?: boolean
  settingsOpen?: boolean
  readOnly?: boolean
}>()

const emit = defineEmits<{
  focus: []
  togglePin: []
  close: []
  openSettings: []
  sessionUpdated: [payload: { graphId: string; nodeId: string; session: NodeSession }]
  sessionCreated: [payload: { graphId: string; nodeId: string; session: NodeSession; focusInput: boolean }]
  sessionDeleted: [payload: { graphId: string; nodeId: string; sessionId: string }]
  openSessionById: [payload: { graphId: string; nodeId: string; sessionId: string }]
  refreshSessions: [payload: { graphId: string; nodeId: string }]
}>()

const target = computed<SessionTarget>(() => ({
  graphId: props.tab.graphId,
  nodeId: props.tab.nodeId,
}))
const voiceEnabled = computed(() => props.tab.nodeType === 'agent_node' && props.focused)
const session = computed<NodeSession>(() => props.sessionData ?? {
  id: props.tab.sessionId,
  title: props.tab.title,
  created_at: '',
  archived: props.tab.archived,
  title_source: null,
  processing: props.tab.processing,
  unread_completion_id: props.tab.unread ? props.tab.requestedReadCompletionId : null,
  read_completion_cursor: null,
})
const scrollPosition = computed(() => getNodeSessionScrollPosition(target.value, props.tab.sessionId))

const chat = ref<InstanceType<typeof NodeSessionChat> | null>(null)
const busy = ref(false)
const error = ref('')
const notice = ref('')
const depositOpen = ref(false)
const checkpointsOpen = ref(false)
const fileTabDragOver = ref(false)

watch(() => props.focused, focused => {
  if (!focused) fileTabDragOver.value = false
})

function hasDroppableFile(dataTransfer: DataTransfer | null | undefined): boolean {
  if (!dataTransfer?.types) return false
  if (hasFileReferenceDragData(dataTransfer)) return true
  return Array.from(dataTransfer.types).includes('application/x-agentpark-file')
}

function readDroppableFile(dataTransfer: DataTransfer | null | undefined): { path: string } | null {
  const fromTab = readFileReferenceDragData(dataTransfer)
  if (fromTab) return fromTab
  const raw = dataTransfer?.getData('application/x-agentpark-file')
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as Record<string, unknown>
    if (parsed?.type && parsed.type !== 'file') return null
    const path = String(parsed?.path || '').trim()
    return path ? { path } : null
  } catch {
    return null
  }
}

function canDropFileReference(event: DragEvent) {
  return !props.readOnly && !session.value.archived && hasDroppableFile(event.dataTransfer)
}

function onDragOver(event: DragEvent) {
  if (!canDropFileReference(event)) return
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
  fileTabDragOver.value = true
}

function onDragLeave(event: DragEvent) {
  const current = event.currentTarget as HTMLElement | null
  const related = event.relatedTarget as Node | null
  if (current && related && current.contains(related)) return
  fileTabDragOver.value = false
}

function onDrop(event: DragEvent) {
  fileTabDragOver.value = false
  if (!canDropFileReference(event)) return
  const file = readDroppableFile(event.dataTransfer)
  if (!file) return
  event.preventDefault()
  event.stopPropagation()
  emit('focus')
  chat.value?.insertFileReference(file.path)
}

async function mutate(action: () => Promise<void>) {
  if (props.readOnly || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try {
    await action()
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}

function toggleArchive() {
  const nodeTarget = target.value
  const current = session.value
  void mutate(async () => {
    const updated = await updateNodeSession(nodeTarget, current.id, { archived: !current.archived })
    emit('sessionUpdated', { graphId: nodeTarget.graphId, nodeId: nodeTarget.nodeId, session: updated })
    emit('refreshSessions', nodeTarget)
  })
}

function copySession(upToMessageId?: string) {
  const current = session.value
  if (current.processing) return
  const nodeTarget = target.value
  void mutate(async () => {
    const created = upToMessageId
      ? await copyNodeSession(nodeTarget, current.id, upToMessageId)
      : await copyNodeSession(nodeTarget, current.id)
    emit('sessionCreated', {
      graphId: nodeTarget.graphId,
      nodeId: nodeTarget.nodeId,
      session: created,
      focusInput: Boolean(upToMessageId),
    })
    emit('refreshSessions', nodeTarget)
  })
}

function deleteArchivedSession() {
  const current = session.value
  if (!current.archived) return
  if (!window.confirm('永久清除这 1 个已归档会话及其聊天记录？已沉淀的知识库原文会保留。')) return
  const nodeTarget = target.value
  void mutate(async () => {
    await clearArchivedSessions(nodeTarget, [current.id])
    forgetNodeSessionScrollPosition(nodeTarget, current.id)
    emit('sessionDeleted', { graphId: nodeTarget.graphId, nodeId: nodeTarget.nodeId, sessionId: current.id })
    emit('refreshSessions', nodeTarget)
  })
}

async function sendMessage(sessionId: string, revision: string, timing: MessageSendTiming) {
  const nodeTarget = target.value
  timing.mark('request')
  const result = await sendSessionDraft(nodeTarget, sessionId, revision, timing.traceId)
  timing.mark('acknowledged')
  if (result.session_title) {
    emit('sessionUpdated', {
      graphId: nodeTarget.graphId,
      nodeId: nodeTarget.nodeId,
      session: {
        ...session.value,
        title: result.session_title,
        title_source: 'automatic',
      },
    })
  }
  emit('refreshSessions', nodeTarget)
  return result.draft_revision
}

async function openSentSession(sessionId: string) {
  const nodeTarget = target.value
  try {
    const result = await listNodeSessions(nodeTarget)
    const found = result.sessions.find(item => item.id === sessionId)
    if (found) {
      emit('sessionCreated', {
        graphId: nodeTarget.graphId,
        nodeId: nodeTarget.nodeId,
        session: found,
        focusInput: true,
      })
    } else {
      emit('openSessionById', { graphId: nodeTarget.graphId, nodeId: nodeTarget.nodeId, sessionId })
    }
    emit('refreshSessions', nodeTarget)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  }
}

function focusInput() {
  void nextTick(() => chat.value?.focusInput())
}

defineExpose({ focusInput })
</script>

<template>
  <section
    class="workspace-session-tab-pane"
    :class="{ 'is-file-reference-drop': fileTabDragOver }"
    @pointerdown="emit('focus')"
    @dragover="onDragOver"
    @dragleave="onDragLeave"
    @drop="onDrop"
  >
    <WorkspacePaneCardHeader
      :title="session.title"
      :subtitle="tab.nodeName"
      :pinned="tab.pinned"
      @toggle-pin="emit('togglePin')"
      @close="emit('close')"
    >
      <template v-if="canConfigure" #actions>
        <ActionButton compact :aria-expanded="settingsOpen" @click.stop="emit('openSettings')">
          {{ t('nodeUi.nodeSettings') }}
        </ActionButton>
      </template>
    </WorkspacePaneCardHeader>

    <div v-if="!readOnly" class="sessions-toolbar">
      <div class="session-actions">
        <ActionButton compact :disabled="busy" @click="toggleArchive">
          {{ session.archived ? '恢复' : '归档' }}
        </ActionButton>
        <ActionButton
          compact
          :disabled="busy || session.processing"
          :title="session.processing ? '请等当前会话处理结束后再复制' : '复制对话历史并打开新会话'"
          @click="copySession()"
        >
          复制会话
        </ActionButton>
        <ActionButton compact :disabled="busy" @click="notice = ''; checkpointsOpen = true">
          {{ t('checkpoints.button') }}
        </ActionButton>
        <ActionButton compact :disabled="busy" @click="notice = ''; depositOpen = true">
          沉淀到知识库
        </ActionButton>
        <ActionButton v-if="session.archived" compact :disabled="busy" @click="deleteArchivedSession">
          清除此会话
        </ActionButton>
      </div>
    </div>

    <div v-if="fileTabDragOver" class="session-file-drop-hint" aria-hidden="true">
      {{ t('workspace.fileViewer.dropToReference') }}
    </div>
    <p v-if="error" class="pane-error" role="alert">{{ error }}</p>
    <p v-if="notice" class="pane-notice" role="status">{{ notice }}</p>

    <div class="workspace-session-chat-body">
      <NodeSessionChat
        :key="`${tab.sessionId}/${session.archived}`"
        ref="chat"
        :target="target"
        :session="session"
        :scroll-position="scrollPosition"
        :requested-read-completion-id="tab.requestedReadCompletionId"
        :branch-disabled="busy"
        :active="true"
        :voice-enabled="voiceEnabled"
        :window-paste="focused"
        :node-type="tab.nodeType"
        :send-message="sendMessage"
        @completion-read="emit('refreshSessions', target)"
        @open-session="openSentSession"
        @branch-message="copySession($event)"
      />
    </div>

    <NodeSessionDepositDialog
      v-if="depositOpen"
      :target="target"
      :session="session"
      @saved="notice = $event"
      @close="depositOpen = false"
    />
    <TurnCheckpointsModal
      v-if="checkpointsOpen"
      :graph-id="target.graphId"
      :node-id="target.nodeId"
      :session-id="session.id"
      :node-busy="session.processing"
      @restored="notice = $event"
      @close="checkpointsOpen = false"
    />
  </section>
</template>

<style scoped>
.workspace-session-tab-pane {
  position: relative;
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

.workspace-session-tab-pane.is-file-reference-drop {
  outline: 2px dashed var(--text-accent, #3b82f6);
  outline-offset: -4px;
}

.session-file-drop-hint {
  position: absolute;
  z-index: 20;
  top: 52px;
  left: 50%;
  transform: translateX(-50%);
  pointer-events: none;
  padding: 6px 14px;
  border-radius: 999px;
  background: var(--bg-primary);
  border: 1px solid var(--text-accent, #3b82f6);
  color: var(--text-primary);
  font-size: 12.5px;
  font-weight: 600;
  box-shadow: var(--shadow-md, 0 6px 18px rgb(0 0 0 / 16%));
}

.sessions-toolbar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  padding: 5px 10px;
  border-bottom: 1px solid var(--border-subtle);
}

.session-actions {
  display: flex;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 4px;
  margin-left: auto;
  --ui-control-radius: 999px;
  --ui-control-height-compact: 28px;
}

.workspace-session-chat-body {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

.pane-error,
.pane-notice {
  margin: 6px 12px 0;
  font-size: 12.5px;
  overflow-wrap: anywhere;
}

.pane-error {
  color: var(--danger-color, #b91c1c);
}

.pane-notice {
  color: var(--text-secondary);
}
</style>
