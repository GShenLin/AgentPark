<script setup lang="ts">
import type { MessageSendTiming } from '../messageSendTiming'
import type { MessageEnvelope } from '../api'
import { computed, nextTick, ref, watch } from 'vue'
import { clearArchivedSessions, copyNodeSession, createNodeSession, listNodeSessions, markGroupTasksRead, moveNodeSession,
  sendSessionDraft, updateNodeSession, type NodeSession, type SessionTarget } from '../nodeSessionsApi'
import { useNodeSessionUpdates } from '../composables/useNodeSessionUpdates'
import { acknowledgeSessionWorkAlerts } from '../composables/useWorkAlerts'
import { useSessionSidebarWidth } from '../composables/useSessionSidebarWidth'
import { getNodeSessionScrollPosition, forgetNodeSessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { isGroupSession, partitionNodeSessions, pickFallbackSession, pickInitialSession, pickNextSessionAfterArchive } from '../composables/nodeSessionPartitions'
import ActionButton from './ActionButton.vue'
import NodeSessionChat from './NodeSessionChat.vue'
import NodeSessionDepositDialog from './NodeSessionDepositDialog.vue'
import NodeSessionList from './NodeSessionList.vue'
import NodeSessionListActions from './NodeSessionListActions.vue'
import ProcessingSpinner from './ProcessingSpinner.vue'

const props = withDefaults(defineProps<{
  graphId: string; nodeId: string; active?: boolean; voiceEnabled?: boolean; windowPaste?: boolean
  mobile?: boolean; scrollScope?: string; nodeType?: string; readOnly?: boolean
  onHistory?: (target: SessionTarget, session: NodeSession, messages: MessageEnvelope[]) => void
  sessionRequest?: { id: string | null }
  sessionActionsTarget?: HTMLElement | null
}>(), {
  active: true, voiceEnabled: false, windowPaste: false, mobile: false,
})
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
const title = ref('')
const renaming = ref(false)
const inlineEditor = computed(() => !props.mobile && renaming.value ? { id: selectedId.value, title: title.value } : null)
const sessionActionsOpen = ref(false)
watch(selectedId, () => {
  sessionActionsOpen.value = false
  renaming.value = false
  requestedReadCompletionId.value = null
}, { flush: 'sync' })
const depositOpen = ref(false)
const retry = ref(0)
const scrollPosition = computed(() => selectedId.value
  ? getNodeSessionScrollPosition(target.value, selectedId.value, props.scrollScope) : undefined)
const chat = ref<InstanceType<typeof NodeSessionChat> | null>(null)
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

watch([target, selectedId], () => { depositOpen.value = false })

async function mutate(action: () => Promise<void>) {
  if (!props.active || props.readOnly || busy.value) return
  busy.value = true
  error.value = ''
  notice.value = ''
  try { await action() }
  catch (cause) { error.value = cause instanceof Error ? cause.message : String(cause); refresh() }
  finally { busy.value = false }
}

async function openNewSession(nodeTarget: SessionTarget, focusInput = false) {
  const selection = selectedId.value
  const result = await createNodeSession(nodeTarget)
  if (target.value !== nodeTarget) return
  sessions.value.unshift(result)
  const opened = selectedId.value === selection && select(result.id)
  refresh()
  if (opened && focusInput) {
    await nextTick()
    if (selectedId.value === result.id) chat.value?.focusInput()
  }
}

function add() {
  void mutate(() => openNewSession(target.value, true))
}

function readGroupTasks(completions: Record<string, string>) {
  const nodeTarget = target.value
  void mutate(async () => {
    const { read_completion_cursors } = await markGroupTasksRead(nodeTarget, completions)
    for (const [id, cursor] of Object.entries(read_completion_cursors)) {
      if (cursor) acknowledgeSessionWorkAlerts(nodeTarget, id, cursor)
    }
    if (nodeTarget === target.value) refresh()
  })
}

async function openSentSession(id: string) {
  const nodeTarget = target.value
  const selection = selectedId.value
  try {
    const result = await listNodeSessions(nodeTarget)
    if (target.value !== nodeTarget) return
    sessions.value = result.sessions
    if (selectedId.value !== selection) return
    if (select(id)) {
      await nextTick()
      chat.value?.focusInput()
    }
  } catch (cause) {
    if (target.value === nodeTarget) error.value = cause instanceof Error ? cause.message : String(cause)
  }
}

function copySelectedSession(upToMessageId?: string) {
  const source = session.value
  if (!source || source.processing || loading.value) return
  const nodeTarget = target.value
  void mutate(async () => {
    const result = upToMessageId
      ? await copyNodeSession(nodeTarget, source.id, upToMessageId)
      : await copyNodeSession(nodeTarget, source.id)
    if (target.value !== nodeTarget) return
    sessions.value = [result, ...sessions.value.filter(row => row.id !== result.id)]
    if (selectedId.value === source.id && select(result.id) && upToMessageId && !props.mobile) {
      await nextTick()
      if (selectedId.value === result.id) chat.value?.focusInput()
    }
    refresh()
  })
}

function move(id: string, anchor: string, position: 'before' | 'after') {
  void mutate(async () => {
    await moveNodeSession(target.value, id, anchor, position)
    applySessions((await listNodeSessions(target.value)).sessions)
  })
}

function clearArchived(rows: NodeSession[]) {
  if (!rows.length || !window.confirm(`永久清除这 ${rows.length} 个已归档会话及其聊天记录？已沉淀的知识库原文会保留。`)) return
  const ids = rows.map(row => row.id)
  void mutate(async () => {
    await clearArchivedSessions(target.value, ids)
    for (const id of ids) forgetNodeSessionScrollPosition(target.value, id, props.scrollScope)
    applySessions((await listNodeSessions(target.value)).sessions)
  })
}

function openDeposit() {
  notice.value = ''
  depositOpen.value = true
}

function beginRename(id: string) {
  if (busy.value || loading.value) return
  const row = sessions.value.find(item => item.id === id)
  if (!row) return
  if (selectedId.value !== id) select(id)
  title.value = row.title
  renaming.value = true
}

function cancelRename() {
  if (!busy.value) renaming.value = false
}

function saveTitle() {
  if (!renaming.value || busy.value) return
  const name = title.value.trim()
  if (!name || name === session.value?.title) cancelRename()
  else update({ title: name })
}

function update(changes: Partial<Pick<NodeSession, 'title' | 'archived'>>) {
  const id = selectedId.value
  const nodeTarget = target.value
  void mutate(async () => {
    const result = await updateNodeSession(nodeTarget, id, changes)
    if (target.value !== nodeTarget) return
    const index = sessions.value.findIndex(row => row.id === id)
    sessions.value = sessions.value.map(row => row.id === result.id ? result : row)
    if (selectedId.value !== id) return
    renaming.value = false
    if (changes.archived !== true || !result.archived) return

    const next = pickNextSessionAfterArchive(sessions.value, index, result)
    if (next) {
      select(next.id)
      return
    }
    selectedId.value = ''
    try {
      if (localStorage.getItem(storageKey.value) === id) localStorage.removeItem(storageKey.value)
    } catch { /* Storage is optional. */ }
    await openNewSession(nodeTarget)
  })
}

async function sendMessage(id: string, revision: string, timing: MessageSendTiming) {
  const { graphId, nodeId } = target.value
  timing.mark('request')
  const result = await sendSessionDraft({ graphId, nodeId }, id, revision, timing.traceId)
  timing.mark('acknowledged')
  if (result.session_title && graphId === props.graphId && nodeId === props.nodeId) {
    const row = sessions.value.find(item => item.id === id)
    if (row && (row.title_source === 'pending' || row.title_source === null)) {
      row.title = result.session_title
      row.title_source = 'automatic'
    }
  }
  return result.draft_revision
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
    <nav v-if="!mobile || !session" ref="sidebarRef" class="session-sidebar" aria-label="会话列表">
      <header class="session-sidebar-header">
        <h2>会话</h2>
        <slot name="list-actions" />
        <NodeSessionListActions v-if="!readOnly" :group="partitions.group" :disabled="!active || loading || busy"
          @read="readGroupTasks" @add="add" />
      </header>
      <div class="session-list">
        <template v-if="mobile">
          <p v-if="loading" class="session-status" role="status">正在加载会话列表…</p>
          <p v-else-if="error" class="session-error" role="alert">{{ error }} <button type="button" @click="retry++">重试</button></p>
          <p v-else-if="!sessions.length" class="session-status">{{ readOnly ? '暂无会话。' : '暂无会话，点击“新建会话”开始。' }}</p>
        </template>
        <NodeSessionList :rows="partitions.regular" :selected-id="selectedId" :disabled="loading || busy" :read-only="readOnly" :can-rename="!mobile && !readOnly"
          :editor="inlineEditor" @select="selectFromList" @move="move" @rename="beginRename" @edit-title="title = $event"
          @save-title="saveTitle" @cancel-rename="cancelRename" />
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
            @save-title="saveTitle" @cancel-rename="cancelRename" />
        </details>
        <details v-if="partitions.archived.length" :open="session?.archived || undefined">
          <summary>已归档 <span class="session-section-meta"><span>{{ partitions.archived.length }}</span></span></summary>
          <NodeSessionList :rows="partitions.archived" :selected-id="selectedId" :disabled="loading || busy" :read-only="readOnly" :can-rename="!mobile && !readOnly"
            :editor="inlineEditor" @select="selectFromList" @move="move" @rename="beginRename" @edit-title="title = $event"
            @save-title="saveTitle" @cancel-rename="cancelRename" />
          <ActionButton v-if="!readOnly" compact :disabled="!active || busy || loading" @click="clearArchived(partitions.archived)">清除全部归档</ActionButton>
        </details>
        <p v-if="statusProblem" class="session-error" role="alert">会话状态更新失败：{{ statusProblem }} <button type="button" @click="refresh()">重试</button></p>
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
    <div v-if="!mobile || session" class="session-main">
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
    </div>
  </section>
</template>

<style scoped>
.node-sessions { display: grid; grid-template-columns: clamp(120px, var(--session-sidebar-width, 160px), min(420px, 50%)) minmax(0, 1fr); flex: 1; min-width: 0; min-height: 0; height: 100%; overflow: hidden; }
.session-sidebar { position: relative; display: flex; flex-direction: column; min-width: 0; min-height: 0; background: var(--bg-secondary); border-right: 1px solid var(--border-color); }
.session-sidebar-resize-handle { position: absolute; z-index: 15; top: 0; right: -5px; bottom: 0; width: 10px; cursor: col-resize; touch-action: none; }
.session-sidebar-resize-handle::before { content: ''; position: absolute; top: 8px; left: 4px; bottom: 8px; width: 2px; border-radius: 1px; background: transparent; transition: background 0.12s ease; }
.session-sidebar-resize-handle:hover::before,
.session-sidebar-resize-handle:focus-visible::before,
.is-resizing-sidebar .session-sidebar-resize-handle::before { background: var(--text-accent, #4269c7); }
.session-sidebar-resize-handle:focus-visible { outline: none; }
.session-sidebar-header { container-type: inline-size; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px; padding: 10px 8px; }
.session-sidebar h2 { margin: 0; font-size: 14px; color: var(--text-primary); }
.session-list { overflow-y: auto; padding: 0 6px 10px; }
.session-list summary:focus-visible { outline: 2px solid var(--text-accent, #4269c7); outline-offset: -2px; }
.session-list summary { cursor: pointer; padding: 10px 7px 5px; color: var(--text-secondary); font-size: 12px; }
.session-section-meta { float: right; display: inline-flex; align-items: center; gap: 6px; }
.session-summary-unread-dot { width: 7px; height: 7px; border-radius: 50%; background: #3b82f6; }
.session-main { display: flex; flex-direction: column; min-width: 0; min-height: 0; overflow: hidden; }
.sessions-toolbar, .session-rename { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; padding: 6px 8px; border-bottom: 1px solid var(--border-color); }
.session-actions { display: flex; justify-content: flex-end; flex-wrap: wrap; gap: 4px; margin-left: auto; }
.sessions-toolbar.is-external { flex: none; padding: 0; border: 0; }
.is-external .session-actions { flex-wrap: nowrap; --ui-control-radius: 999px; --ui-control-height-compact: 30px; }
.session-rename input { flex: 1; min-width: 0; padding: 5px; font: inherit; color: var(--text-primary); background: var(--bg-primary); border: 1px solid var(--border-color); border-radius: 5px; }
.session-error, .session-status { margin: 8px; overflow-wrap: anywhere; }
.session-error { color: var(--danger-color, #b91c1c); }
.mobile-sessions { display: flex; flex-direction: column; }
.mobile-sessions > .session-sidebar, .mobile-sessions > .session-main { flex: 1; }
.mobile-sessions .session-sidebar { border-right: 0; }
.mobile-sessions .session-sidebar-header { padding: 8px 10px; }
.mobile-sessions .session-list :deep(.session-row) { min-height: 48px; padding: 8px 10px; font-size: 14px; font-weight: 400; }
.mobile-sessions .session-actions { flex-basis: 100%; }
</style>
