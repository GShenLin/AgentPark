<script setup lang="ts">
import type { FileItem } from '../api'
import { computed, inject, ref, watch } from 'vue'
import { t } from '../i18n'
import type { NodeSession } from '../nodeSessionsApi'
import { useGlobalState } from '../composables/useGlobalState'
import { useSessionSidebarWidth } from '../composables/useSessionSidebarWidth'
import { useWorkspaceAgentSidebarSessions } from '../composables/useWorkspaceAgentSidebarSessions'
import { AgentBoardKey } from './agent-board/context'
import ActionButton from './ActionButton.vue'
import FileExplorer from './FileExplorer.vue'
import NodeSessionContextMenu from './NodeSessionContextMenu.vue'
import NodeSessionList from './NodeSessionList.vue'
import NodeSessionListActions from './NodeSessionListActions.vue'
import ProcessingSpinner from './ProcessingSpinner.vue'
import SelectionButton from './SelectionButton.vue'

const props = withDefaults(defineProps<{
  projectName?: string
  graphId: string
  nodeId: string
  nodeName: string
  sessionSupported: boolean
  workingPath?: string
  activeSessionId?: string
  activeFilePath?: string
  activeAgentOpen?: boolean
  readOnly?: boolean
  sessionRequest?: { id: string | null }
}>(), {
  projectName: '',
  activeSessionId: '',
  activeFilePath: '',
  activeAgentOpen: false,
  readOnly: false,
})

const emit = defineEmits<{
  openBoard: []
  sessionsLoaded: [payload: {
    graphId: string
    nodeId: string
    sessions: NodeSession[]
    initialSession: NodeSession | null
    requestedSession: NodeSession | null
    requestError: string
  }]
  sessionsUpdated: [payload: { graphId: string; nodeId: string; sessions: NodeSession[] }]
  openSession: [payload: { graphId: string; nodeId: string; session: NodeSession; requestedReadCompletionId: string | null }]
  openAgent: [payload: { graphId: string; nodeId: string }]
  openFile: [file: FileItem]
}>()

const board = inject(AgentBoardKey, null)
const { currentGraphId, currentGraphWorkingPath } = useGlobalState()

const sidebarView = ref<'sessions' | 'files'>('sessions')
const folderViewMounted = ref(false)
const sidebarRef = ref<HTMLElement | null>(null)
const parentContainerRef = computed<HTMLElement | null>(() => sidebarRef.value?.parentElement ?? null)
const sessionMenu = ref<InstanceType<typeof NodeSessionContextMenu> | null>(null)

const {
  sidebarWidth,
  isResizing,
  startResize,
  resetWidth,
  handleResizeKeydown,
} = useSessionSidebarWidth(parentContainerRef, sidebarRef)

const {
  sessions,
  loading,
  busy,
  error,
  retry,
  renameTitle,
  partitions,
  activeSession,
  selectedIsGroup,
  groupSummaryTitle,
  inlineEditor,
  statusProblem,
  refresh,
  selectFromList,
  addSession: createSession,
  readGroupTasks,
  move,
  clearArchived,
  beginRename,
  cancelRename,
  saveTitle,
  openPreferredSession,
  getSession,
} = useWorkspaceAgentSidebarSessions({
  graphId: () => props.graphId,
  nodeId: () => props.nodeId,
  sessionSupported: () => props.sessionSupported,
  activeSessionId: () => props.activeSessionId,
  readOnly: () => props.readOnly,
  sessionRequest: () => props.sessionRequest,
  onSessionsLoaded: payload => emit('sessionsLoaded', payload),
  onSessionsUpdated: payload => emit('sessionsUpdated', payload),
  onOpenSession: payload => emit('openSession', payload),
  onOpenAgent: payload => emit('openAgent', payload),
  onTargetChanged: () => sessionMenu.value?.close(),
})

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
const selectedFolderPaths = computed(() => props.activeFilePath ? [props.activeFilePath] : [])

watch(() => props.readOnly, readOnly => {
  if (readOnly) sidebarView.value = 'sessions'
})

function setSidebarView(view: 'sessions' | 'files') {
  if (props.readOnly && view === 'files') return
  if (view === 'files') folderViewMounted.value = true
  sidebarView.value = view
}

function addSession() {
  sidebarView.value = 'sessions'
  createSession()
}

function openSessionMenu(event: MouseEvent, item: NodeSession) {
  sessionMenu.value?.openAt(event, item)
}

function openSidebarFile(file: FileItem) {
  if (file.type !== 'file') return
  emit('openFile', file)
}

defineExpose({
  refresh,
  getSession,
  openPreferredSession,
  sidebarWidth,
  isResizing,
})
</script>

<template>
  <nav
    ref="sidebarRef"
    class="workspace-agent-sidebar"
    :class="{ 'is-resizing-sidebar': isResizing }"
    :style="{ width: `${sidebarWidth}px` }"
    :aria-label="sidebarView === 'files' ? t('workspace.folderView') : '会话列表'"
  >
    <div v-if="projectName" class="sidebar-project-head">
      <h1 :title="projectName">{{ projectName }}</h1>
      <div class="sidebar-project-views" role="group" :aria-label="t('workspace.projectView')">
        <SelectionButton :active="true">{{ t('workspace.projectConversation') }}</SelectionButton>
        <SelectionButton :active="false" @click="emit('openBoard')">{{ t('workspace.canvas') }}</SelectionButton>
      </div>
    </div>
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
      <NodeSessionListActions
        v-if="!readOnly && sessionSupported"
        :group="partitions.group"
        :disabled="loading || busy"
        @read="readGroupTasks"
        @add="addSession"
      />
    </header>

    <div class="session-list" :hidden="sidebarView !== 'sessions'">
      <template v-if="sessionSupported">
        <p v-if="loading && !sessions.length" class="session-status" role="status">正在加载会话列表…</p>
        <p v-else-if="error && !sessions.length" class="session-error" role="alert">
          {{ error }} <button type="button" @click="retry++">重试</button>
        </p>
        <NodeSessionList
          :rows="partitions.regular"
          :selected-id="activeSessionId"
          :disabled="loading || busy"
          :read-only="readOnly"
          :can-rename="!readOnly"
          :editor="inlineEditor"
          @select="selectFromList"
          @move="move"
          @rename="beginRename"
          @edit-title="renameTitle = $event"
          @save-title="saveTitle"
          @cancel-rename="cancelRename"
          @contextmenu="openSessionMenu"
        />
        <details v-if="partitions.group.length" class="session-group-section" :open="selectedIsGroup || undefined">
          <summary :title="groupSummaryTitle">
            组消息
            <span class="session-section-meta">
              <ProcessingSpinner v-if="partitions.groupProcessing" aria-hidden="true" />
              <span v-else-if="partitions.groupUnreadCount" class="session-summary-unread-dot" aria-hidden="true" />
              <span>{{ partitions.group.length }}</span>
            </span>
          </summary>
          <NodeSessionList
            :rows="partitions.group"
            :selected-id="activeSessionId"
            :disabled="loading || busy"
            :read-only="readOnly"
            :can-rename="!readOnly"
            :editor="inlineEditor"
            @select="selectFromList"
            @move="move"
            @rename="beginRename"
            @edit-title="renameTitle = $event"
            @save-title="saveTitle"
            @cancel-rename="cancelRename"
            @contextmenu="openSessionMenu"
          />
        </details>
        <details v-if="partitions.archived.length" :open="activeSession?.archived || undefined">
          <summary>已归档 <span class="session-section-meta"><span>{{ partitions.archived.length }}</span></span></summary>
          <NodeSessionList
            :rows="partitions.archived"
            :selected-id="activeSessionId"
            :disabled="loading || busy"
            :read-only="readOnly"
            :can-rename="!readOnly"
            :editor="inlineEditor"
            @select="selectFromList"
            @move="move"
            @rename="beginRename"
            @edit-title="renameTitle = $event"
            @save-title="saveTitle"
            @cancel-rename="cancelRename"
            @contextmenu="openSessionMenu"
          />
          <ActionButton v-if="!readOnly" compact :disabled="busy || loading" @click="clearArchived(partitions.archived)">
            清除全部归档
          </ActionButton>
        </details>
        <p v-if="error && sessions.length" class="session-error" role="alert">{{ error }}</p>
        <p v-if="statusProblem" class="session-error" role="alert">
          会话状态更新失败：{{ statusProblem }} <button type="button" @click="refresh()">重试</button>
        </p>
      </template>
      <div v-else class="agent-page-entry">
        <button
          type="button"
          class="agent-page-button"
          :aria-current="activeAgentOpen ? 'true' : undefined"
          @click="emit('openAgent', { graphId, nodeId })"
        >
          <span class="agent-page-name">{{ nodeName }}</span>
          <span class="agent-page-meta">{{ t('workspace.tabs.agentPage') }}</span>
        </button>
      </div>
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
    <NodeSessionContextMenu ref="sessionMenu" />
  </nav>
</template>

<style scoped src="./workspaceAgentSidebar.css"></style>
