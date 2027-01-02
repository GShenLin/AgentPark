<script setup lang="ts">
import type { FileItem, MessageEnvelope } from '../api'
import { computed, inject, ref, watch } from 'vue'
import { t } from '../i18n'
import { listNodeSessions, type NodeSession, type SessionTarget } from '../nodeSessionsApi'
import { useGlobalState } from '../composables/useGlobalState'
import { memoryFilePreviewKey } from '../composables/useMemoryFilePreview'
import { useNodeSessionUpdates } from '../composables/useNodeSessionUpdates'
import { useNodeSessionsActions } from '../composables/useNodeSessionsActions'
import { useSessionSidebarWidth } from '../composables/useSessionSidebarWidth'
import { getNodeSessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { isGroupSession, partitionNodeSessions, pickFallbackSession, pickInitialSession } from '../composables/nodeSessionPartitions'
import { AgentBoardKey } from './agent-board/context'
import ActionButton from './ActionButton.vue'
import FileExplorer from './FileExplorer.vue'
import NodeSessionChat from './NodeSessionChat.vue'
import NodeSessionContextMenu from './NodeSessionContextMenu.vue'
import NodeSessionDepositDialog from './NodeSessionDepositDialog.vue'
import NodeSessionList from './NodeSessionList.vue'
import NodeSessionListActions from './NodeSessionListActions.vue'
import ProcessingSpinner from './ProcessingSpinner.vue'
import SelectionButton from './SelectionButton.vue'
import TurnCheckpointsModal from './TurnCheckpointsModal.vue'
import {
  hasFileReferenceDragData,
  readFileReferenceDragData,
  WorkspaceFileViewerActivePathKey,
  WorkspaceFileViewerOpenKey,
} from './workspaceFileViewer'

const props = withDefaults(defineProps<{
  graphId: string; nodeId: string; active?: boolean; voiceEnabled?: boolean; windowPaste?: boolean
  mobile?: boolean; scrollScope?: string; nodeType?: string; readOnly?: boolean; workingPath?: string
  onHistory?: (target: SessionTarget, session: NodeSession, messages: MessageEnvelope[]) => void
  sessionRequest?: { id: string | null }
  sessionActionsTarget?: HTMLElement | null
}>(), {
  active: true, voiceEnabled: false, windowPaste: false, mobile: false,
})
const board = inject(AgentBoardKey, null)
const { currentGraphId, currentGraphWorkingPath } = useGlobalState()
const openWorkspaceFileViewer = inject(WorkspaceFileViewerOpenKey, null)
const activeViewerPath = inject(WorkspaceFileViewerActivePathKey, null)
const openMemoryFilePreview = inject(memoryFilePreviewKey, null)
const sidebarView = ref<'sessions' | 'files'>('sessions')
const folderViewMounted = ref(false)
const fileTabDragOver = ref(false)
const folderRootPath = computed(() => {
  const fromConfig = String((board?.nodeConfigs.value?.[props.nodeId] as Record<string, unknown> | undefined)?.working_path ?? '').trim()
  if (fromConfig) return fromConfig
  const fromNode = String(board?.nodes.value.find(item => item.id === props.nodeId)?.workingPath ?? '').trim()
  if (fromNode) return fromNode
  const direct = String(props.workingPath || '').trim()
  if (direct) return direct
  if (currentGraphId.value === props.graphId) {
    const fromGraph = String(currentGraphWorkingPath.value || '').trim()
    if (fromGraph) return fromGraph
  }
  return ''
})
const selectedFolderPaths = computed(() => activeViewerPath?.value ? [activeViewerPath.value] : [])
const target = computed(() => ({ graphId: props.graphId, nodeId: props.nodeId }))
const storageKey = computed(() => `agentpark:last-session:${JSON.stringify([props.graphId, props.nodeId])}`)
const sessions = ref<NodeSession[]>([])
const selectedId = ref('')
const requestedReadCompletionId = ref<string | null>(null)
const session = computed(() => sessions.value.find(item => item.id === selectedId.value))
const canCopySession = computed(() => true)
const selectedSessionTitle = computed(() => session.value?.title || '')
const partitions = computed(() => partitionNodeSessions(sessions.value))
const selectedIsGroup = computed(() => Boolean(session.value && !session.value.archived && isGroupSession(session.value)))
const groupSummaryTitle = computed(() => partitions.value.groupProcessing
  ? '组消息中有正在处理的会话'
  : partitions.value.groupUnreadCount ? `组消息中有 ${partitions.value.groupUnreadCount} 条未读` : undefined)
const error = ref('')
const notice = ref('')
const loading = ref(true)
const busy = ref(false)
const sessionActionsOpen = ref(false)
const depositOpen = ref(false)
const checkpointsOpen = ref(false)
const retry = ref(0)
const scrollPosition = computed(() => selectedId.value
  ? getNodeSessionScrollPosition(target.value, selectedId.value, props.scrollScope) : undefined)
const chat = ref<InstanceType<typeof NodeSessionChat> | null>(null)
const sessionMenu = ref<InstanceType<typeof NodeSessionContextMenu> | null>(null)
const containerRef = ref<HTMLElement | null>(null)
const sidebarRef = ref<HTMLElement | null>(null)
const {
  sidebarWidth,
  isResizing,
  startResize,
  resetWidth,
  handleResizeKeydown,
} = useSessionSidebarWidth(containerRef, sidebarRef)
const { refresh, problem: statusProblem } = useNodeSessionUpdates(
  target, () => !loading.value && !busy.value, applySessions,
)
const {
  title,
  renaming,
  add,
  readGroupTasks,
  openSentSession,
  copySelectedSession,
  move,
  clearArchived,
  beginRename,
  cancelRename,
  saveTitle,
  update,
  sendMessage,
} = useNodeSessionsActions({
  target,
  storageKey,
  sessions,
  selectedId,
  session,
  loading,
  busy,
  error,
  notice,
  isActive: () => props.active,
  isReadOnly: () => Boolean(props.readOnly),
  isMobile: () => props.mobile,
  getScrollScope: () => props.scrollScope,
  getGraphId: () => props.graphId,
  getNodeId: () => props.nodeId,
  select,
  applySessions,
  refresh,
  focusChatInput: () => chat.value?.focusInput(),
})
const inlineEditor = computed(() => !props.mobile && renaming.value ? { id: selectedId.value, title: title.value } : null)
watch(selectedId, () => {
  sessionActionsOpen.value = false
  renaming.value = false
  requestedReadCompletionId.value = null
}, { flush: 'sync' })

function applySessions(rows: NodeSession[]) {
  sessions.value = rows
  if (!session.value) {
    const requested = props.sessionRequest?.id
    if (requested === selectedId.value) error.value = '落盘结果对应的会话已不可用。'
    if (props.mobile || (requested && (!selectedId.value || selectedId.value === requested))) {
      selectedId.value = ''
      return
    }
    const next = pickFallbackSession(sessions.value)
    if (next) select(next.id)
    else selectedId.value = ''
  }
}

function backToList() {
  if (!props.mobile || !selectedId.value) return false
  selectedId.value = ''
  renaming.value = false
  notice.value = ''
  return true
}
function toggleSessionActions() {
  if (props.readOnly || !props.mobile || !session.value) return false
  sessionActionsOpen.value = !sessionActionsOpen.value
  if (!sessionActionsOpen.value) renaming.value = false
  return true
}
const selectedSessionId = computed(() => session.value?.id)
defineExpose({ backToList, selectedSessionId, selectedSessionTitle, toggleSessionActions, sessionActionsOpen })

function select(id: string, remember = true) {
  if (!sessions.value.some(item => item.id === id)) return false
  selectedId.value = id
  notice.value = ''
  renaming.value = false
  if (remember) {
    error.value = ''
    try { localStorage.setItem(storageKey.value, id) } catch { /* Storage is optional. */ }
  }
  return true
}

function selectFromList(id: string) {
  if (select(id)) requestedReadCompletionId.value = session.value?.unread_completion_id ?? null
}

watch([target, retry, () => props.sessionRequest], async ([nodeTarget, , request], _, onCleanup) => {
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  if (request && selectedId.value !== request.id) selectedId.value = ''
  loading.value = true
  error.value = ''
  try {
    const result = await listNodeSessions(nodeTarget, controller.signal)
    if (controller.signal.aborted) return
    sessions.value = result.sessions
    if (request?.id != null) {
      if (!select(request.id, false)) {
        selectedId.value = ''
        error.value = '落盘结果对应的会话已不可用。'
      }
      return
    }
    // Mobile entry always presents the authoritative list before opening history.
    if (props.mobile) { selectedId.value = ''; return }
    let last = ''
    try { last = localStorage.getItem(storageKey.value) || '' } catch { /* Storage is optional. */ }
    const initial = pickInitialSession(sessions.value, last)
    if (initial) select(initial.id)
    else selectedId.value = ''
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally { if (!controller.signal.aborted) loading.value = false }
}, { immediate: true })

watch(target, () => { sessionMenu.value?.close() })
watch([target, selectedId], () => { depositOpen.value = false; checkpointsOpen.value = false; fileTabDragOver.value = false })
watch(() => props.readOnly, readOnly => { if (readOnly) sidebarView.value = 'sessions' })

function setSidebarView(view: 'sessions' | 'files') {
  if (props.readOnly && view === 'files') return
  if (view === 'files') folderViewMounted.value = true
  sidebarView.value = view
}

function addSession() {
  sidebarView.value = 'sessions'
  return add()
}

function openSidebarFile(file: FileItem) {
  if (file.type !== 'file') return
  const context = { graphId: props.graphId, nodeId: props.nodeId }
  if (!props.mobile && openWorkspaceFileViewer) {
    openWorkspaceFileViewer({ path: file.path, name: file.name, context })
    return
  }
  if (openMemoryFilePreview) void openMemoryFilePreview(file.path, context)
}

function canDropFileReference(event: DragEvent) {
  return !props.readOnly && props.active && !!session.value && !session.value.archived
    && hasFileReferenceDragData(event.dataTransfer)
}

function onMainDragOver(event: DragEvent) {
  if (!canDropFileReference(event)) return
  event.preventDefault()
  if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy'
  fileTabDragOver.value = true
}

function onMainDragLeave(event: DragEvent) {
  const current = event.currentTarget as HTMLElement | null
  const related = event.relatedTarget as Node | null
  if (current && related && current.contains(related)) return
  fileTabDragOver.value = false
}

function onMainDrop(event: DragEvent) {
  fileTabDragOver.value = false
  if (!canDropFileReference(event)) return
  const file = readFileReferenceDragData(event.dataTransfer)
  if (!file) return
  event.preventDefault()
  event.stopPropagation()
  chat.value?.insertFileReference(file.path)
}

function openSessionMenu(event: MouseEvent, item: NodeSession) {
  sessionMenu.value?.openAt(event, item)
}

function openDeposit() {
  notice.value = ''
  depositOpen.value = true
}

function openCheckpoints() {
  notice.value = ''
  checkpointsOpen.value = true
}
</script>

<template>
  <section
    ref="containerRef"
    class="node-sessions"
    :class="{ 'mobile-sessions': mobile, 'is-resizing-sidebar': isResizing }"
    :style="mobile ? undefined : { '--session-sidebar-width': `${sidebarWidth}px` }"
    aria-label="智能体会话"
  >
    <nav v-if="!mobile || !session" ref="sidebarRef" class="session-sidebar" :aria-label="sidebarView === 'files' ? t('workspace.folderView') : '会话列表'">
      <header class="session-sidebar-header">
        <div v-if="!readOnly" class="session-sidebar-views" role="group" :aria-label="t('workspace.sidebarView')">
          <SelectionButton :active="sidebarView === 'sessions'" @click="setSidebarView('sessions')">
            {{ t('workspace.sessionsView') }}
          </SelectionButton>
          <SelectionButton :active="sidebarView === 'files'" @click="setSidebarView('files')">
            {{ t('workspace.folderView') }}
          </SelectionButton>
        </div>
        <h2 v-else>{{ t('workspace.sessionsView') }}</h2>
        <slot name="list-actions" />
        <NodeSessionListActions v-if="!readOnly" :group="partitions.group" :disabled="!active || loading || busy"
          @read="readGroupTasks" @add="addSession" />
      </header>
      <div class="session-list" :hidden="sidebarView !== 'sessions'">
        <template v-if="mobile">
          <p v-if="loading" class="session-status" role="status">正在加载会话列表…</p>
          <p v-else-if="error" class="session-error" role="alert">{{ error }} <button type="button" @click="retry++">重试</button></p>
          <p v-else-if="!sessions.length" class="session-status">{{ readOnly ? '暂无会话。' : '暂无会话，点击“新建会话”开始。' }}</p>
        </template>
        <NodeSessionList :rows="partitions.regular" :selected-id="selectedId" :disabled="loading || busy" :read-only="readOnly" :can-rename="!mobile && !readOnly"
          :editor="inlineEditor" @select="selectFromList" @move="move" @rename="beginRename" @edit-title="title = $event"
          @save-title="saveTitle" @cancel-rename="cancelRename" @contextmenu="openSessionMenu" />
        <details v-if="partitions.group.length" class="session-group-section" :open="selectedIsGroup || undefined">
          <summary :title="groupSummaryTitle">
            组消息
            <span class="session-section-meta">
              <ProcessingSpinner v-if="partitions.groupProcessing" aria-hidden="true" />
              <span v-else-if="partitions.groupUnreadCount" class="session-summary-unread-dot" aria-hidden="true" />
              <span>{{ partitions.group.length }}</span>
            </span>
          </summary>
          <NodeSessionList :rows="partitions.group" :selected-id="selectedId" :disabled="loading || busy" :read-only="readOnly" :can-rename="!mobile && !readOnly"
            :editor="inlineEditor" @select="selectFromList" @move="move" @rename="beginRename" @edit-title="title = $event"
            @save-title="saveTitle" @cancel-rename="cancelRename" @contextmenu="openSessionMenu" />
        </details>
        <details v-if="partitions.archived.length" :open="session?.archived || undefined">
          <summary>已归档 <span class="session-section-meta"><span>{{ partitions.archived.length }}</span></span></summary>
          <NodeSessionList :rows="partitions.archived" :selected-id="selectedId" :disabled="loading || busy" :read-only="readOnly" :can-rename="!mobile && !readOnly"
            :editor="inlineEditor" @select="selectFromList" @move="move" @rename="beginRename" @edit-title="title = $event"
            @save-title="saveTitle" @cancel-rename="cancelRename" @contextmenu="openSessionMenu" />
          <ActionButton v-if="!readOnly" compact :disabled="!active || busy || loading" @click="clearArchived(partitions.archived)">清除全部归档</ActionButton>
        </details>
        <p v-if="statusProblem" class="session-error" role="alert">会话状态更新失败：{{ statusProblem }} <button type="button" @click="refresh()">重试</button></p>
      </div>
      <div v-if="!readOnly && folderViewMounted" class="session-folder-view" :hidden="sidebarView !== 'files'">
        <FileExplorer
          :root-path="folderRootPath"
          selectable
          :selected-paths="selectedFolderPaths"
          @file-selected="openSidebarFile"
        />
      </div>
      <div
        v-if="!mobile"
        class="session-sidebar-resize-handle"
        role="separator"
        aria-orientation="vertical"
        aria-label="调整会话列表宽度"
        :aria-valuemin="120"
        :aria-valuemax="420"
        :aria-valuenow="sidebarWidth"
        tabindex="0"
        title="左右拖动调整会话列表宽度（双击恢复默认）"
        @pointerdown="startResize"
        @dblclick.prevent.stop="resetWidth"
        @keydown="handleResizeKeydown"
      />
    </nav>
    <div
      v-if="!mobile || session"
      class="session-main"
      :class="{ 'is-file-reference-drop': fileTabDragOver }"
      @dragover="onMainDragOver"
      @dragleave="onMainDragLeave"
      @drop="onMainDrop"
    >
      <div v-if="fileTabDragOver" class="session-file-drop-hint" aria-hidden="true">
        {{ t('workspace.fileViewer.dropToReference') }}
      </div>
      <Teleport :to="sessionActionsTarget || 'body'" :disabled="mobile || !sessionActionsTarget">
      <div v-if="!readOnly && (!mobile || (sessionActionsOpen && active))" class="sessions-toolbar" :class="{ 'is-external': !mobile && sessionActionsTarget }">
        <div class="session-actions">
          <ActionButton v-if="session && mobile" compact :disabled="loading || busy" @click="openDeposit">沉淀到知识库</ActionButton>
          <ActionButton v-if="session && mobile" compact :disabled="busy" @click="renaming ? cancelRename() : beginRename(session.id)">重命名</ActionButton>
          <ActionButton v-if="session" compact :disabled="busy" @click="update({ archived: !session.archived })">
            {{ session.archived ? '恢复' : '归档' }}
          </ActionButton>
          <ActionButton v-if="!mobile && session && canCopySession" compact :disabled="loading || busy || session.processing"
            :title="session.processing ? '请等当前会话处理结束后再复制' : '复制对话历史并打开新会话'"
            @click="copySelectedSession()">复制会话</ActionButton>
          <ActionButton v-if="session && !mobile" compact :disabled="loading || busy" @click="openCheckpoints">{{ t('checkpoints.button') }}</ActionButton>
          <ActionButton v-if="session && !mobile" compact :disabled="loading || busy" @click="openDeposit">沉淀到知识库</ActionButton>
          <ActionButton v-if="!mobile && session?.archived" compact :disabled="busy" @click="clearArchived([session])">清除此会话</ActionButton>
          <slot v-if="!mobile" name="actions" />
        </div>
      </div>
      </Teleport>
      <form v-if="mobile && renaming && active" class="session-rename" @submit.prevent="saveTitle">
        <input v-model="title" aria-label="会话名称" maxlength="120" required />
        <ActionButton type="submit" :disabled="busy || !title.trim()">保存</ActionButton>
      </form>
      <p v-if="error" class="session-error" role="alert">{{ error }} <button v-if="!session" @click="retry++">重试</button></p>
      <p v-if="loading" class="session-status" role="status">正在加载会话列表…</p>
      <p v-if="notice" class="session-status" role="status">{{ notice }}</p>
      <slot v-if="readOnly && session && scrollPosition" name="history" :scroll-position="scrollPosition" :target="target" :session="session" :active="active" />
      <NodeSessionChat v-else-if="session && scrollPosition" :key="`${session.id}/${session.archived}`" ref="chat" :target="target" :session="session" :scroll-position="scrollPosition"
        :requested-read-completion-id="requestedReadCompletionId" :branch-disabled="busy || loading"
        :active="active" :voice-enabled="voiceEnabled" :window-paste="windowPaste" :node-type="nodeType" :send-message="sendMessage" :on-history="onHistory"
        @completion-read="refresh()" @open-session="openSentSession" @branch-message="copySelectedSession($event)" />
      <NodeSessionDepositDialog v-if="active && depositOpen && session" :target="target" :session="session"
        @saved="notice = $event" @close="depositOpen = false" />
      <TurnCheckpointsModal v-if="active && checkpointsOpen && session" :graph-id="target.graphId" :node-id="target.nodeId"
        :session-id="session.id" :node-busy="session.processing" @restored="notice = $event" @close="checkpointsOpen = false" />
    </div>
    <NodeSessionContextMenu ref="sessionMenu" />
  </section>
</template>

<style scoped src="./NodeSessionsPanel.css"></style>
