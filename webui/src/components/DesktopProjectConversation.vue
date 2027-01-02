<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import type { FileItem, GraphInfo, GraphProfile } from '../api'
import { useGlobalState } from '../composables/useGlobalState'
import { useDesktopConversationLocation } from '../composables/useDesktopConversationLocation'
import type {
  WorkspaceAgentTab,
  WorkspaceContentTab,
  WorkspaceContentTabsController,
  WorkspaceSessionTab,
} from '../composables/useWorkspaceContentTabs'
import { t } from '../i18n'
import type { NodeSession } from '../nodeSessionsApi'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { readProjectConversationNode } from '../projectConversationSelection'
import { useWorkAlertPresence } from '../workAlertNodeWindow'
import { AgentBoardKey } from './agent-board/context'
import NodeConfigDock from './agent-board/NodeConfigDock.vue'
import ActionButton from './ActionButton.vue'
import SelectionButton from './SelectionButton.vue'
import WorkspaceAgentSidebar from './WorkspaceAgentSidebar.vue'
import WorkspaceAgentTabPane from './WorkspaceAgentTabPane.vue'
import WorkspaceFileTabPane from './WorkspaceFileTabPane.vue'
import WorkspaceSessionTabPane from './WorkspaceSessionTabPane.vue'

const props = defineProps<{
  graphId: string
  projectName?: string
  graphs: GraphInfo[]
  graphProfiles: GraphProfile[]
  canConfigure: boolean
  sessionsEnabled: boolean
  workingPath: string
  settingsOpen: boolean
  contentTabs: WorkspaceContentTabsController
  nodeFocusNonce?: number
}>()

const emit = defineEmits<{
  openBoard: []
  attachFolder: []
  newNode: []
  focusTab: [tabId: string]
  closeTab: [tabId: string]
  openNodeSettings: [nodeId: string]
}>()

const board = inject(AgentBoardKey)!
const { selectedNodeId, currentSessionId, lastError } = useGlobalState()
const nodes = board.nodes
const selected = computed(() => nodes.value.find(node => node.id === selectedNodeId.value))
const canOpenSession = computed(() => Boolean(selected.value && supportsNodeSessions(selected.value.typeId)))
const sessionRequest = computed(() => {
  const request = board.conversationSessionRequest.value
  return request && request.graphId === props.graphId && request.nodeId === selected.value?.id ? request : undefined
})

const sidebarRef = ref<InstanceType<typeof WorkspaceAgentSidebar> | null>(null)
const sessionPaneRefs = new Map<string, InstanceType<typeof WorkspaceSessionTabPane>>()
const cardElements = new Map<string, HTMLElement>()
const sessionsByNode = ref<Record<string, NodeSession[]>>({})

const tabs = computed(() => props.contentTabs.tabs.value)
const activeTabId = computed(() => props.contentTabs.activeTabId.value)
const activeTab = computed(() => props.contentTabs.activeTab.value)
const activeSessionTab = computed<WorkspaceSessionTab | null>(() => activeTab.value?.kind === 'session' ? activeTab.value : null)
const activeAgentTab = computed<WorkspaceAgentTab | null>(() => activeTab.value?.kind === 'agent' ? activeTab.value : null)

const sidebarActiveSessionId = computed(() =>
  activeSessionTab.value && activeSessionTab.value.nodeId === selected.value?.id
    ? activeSessionTab.value.sessionId
    : '',
)
const sidebarActiveAgentOpen = computed(() =>
  Boolean(activeAgentTab.value && activeAgentTab.value.nodeId === selected.value?.id),
)

function confirmLeaveTab(tab: WorkspaceContentTab): boolean {
  return tab.kind !== 'file' || !tab.dirty || window.confirm(t('settings.unsavedConfirm'))
}

function setSessionPaneRef(tabId: string, instance: unknown) {
  if (instance) sessionPaneRefs.set(tabId, instance as InstanceType<typeof WorkspaceSessionTabPane>)
  else sessionPaneRefs.delete(tabId)
}

function setCardElement(tabId: string, el: unknown) {
  if (el instanceof HTMLElement) cardElements.set(tabId, el)
  else cardElements.delete(tabId)
}

function findNodeName(nodeId: string): string {
  return nodes.value.find(node => node.id === nodeId)?.name || nodeId
}

function findNodeType(nodeId: string): string | undefined {
  return nodes.value.find(node => node.id === nodeId)?.typeId
}

function findCachedSession(nodeId: string, sessionId: string): NodeSession | undefined {
  return sessionsByNode.value[nodeId]?.find(item => item.id === sessionId)
}

function upsertCachedSession(nodeId: string, session: NodeSession) {
  const existing = sessionsByNode.value[nodeId] ?? []
  const found = existing.some(item => item.id === session.id)
  const next = found
    ? existing.map(item => item.id === session.id ? session : item)
    : [session, ...existing]
  sessionsByNode.value = { ...sessionsByNode.value, [nodeId]: next }
}

function removeCachedSession(nodeId: string, sessionId: string) {
  const existing = sessionsByNode.value[nodeId]
  if (!existing) return
  sessionsByNode.value = {
    ...sessionsByNode.value,
    [nodeId]: existing.filter(item => item.id !== sessionId),
  }
}

function selectNode(id: string) {
  board.selectNode(id)
}

watch(activeTabId, tabId => {
  if (!tabId) return
  void nextTick(() => {
    const el = cardElements.get(tabId)
    if (el && typeof el.scrollIntoView === 'function') {
      el.scrollIntoView({ behavior: 'smooth', inline: 'nearest', block: 'nearest' })
    }
  })
})

watch([nodes, () => props.graphId, () => board.graphSnapshot.value?.id], () => {
  if (board.graphSnapshot.value?.id !== props.graphId) return
  props.contentTabs.syncProjectNodes(
    props.graphId,
    nodes.value.map(node => ({ id: node.id, name: node.name, typeId: node.typeId })),
  )
  if (selected.value) return

  let rememberedId = ''
  try { rememberedId = readProjectConversationNode(props.graphId) || '' }
  catch (error) { lastError.value = error instanceof Error ? error.message : String(error) }
  if (rememberedId && nodes.value.some(node => node.id === rememberedId)) {
    selectNode(rememberedId)
  } else if (nodes.value.length === 1 && nodes.value[0]) {
    selectNode(nodes.value[0].id)
  }
}, { immediate: true })

watch(
  [() => selected.value?.id, canOpenSession, () => props.sessionsEnabled],
  ([nodeId, sessionSupported]) => {
    if (!nodeId || sessionSupported) return
    const node = selected.value
    if (!node) return
    props.contentTabs.openAgentTab(
      { graphId: props.graphId, nodeId: node.id, nodeName: node.name, nodeType: node.typeId },
      { confirmReplace: confirmLeaveTab },
    )
  },
  { immediate: true },
)

watch(() => props.nodeFocusNonce, (nonce, prev) => {
  if (!nonce || nonce === prev || !selected.value) return
  const node = selected.value
  if (canOpenSession.value && !props.sessionsEnabled) return
  if (!canOpenSession.value) {
    props.contentTabs.openAgentTab(
      { graphId: props.graphId, nodeId: node.id, nodeName: node.name, nodeType: node.typeId },
      { confirmReplace: confirmLeaveTab },
    )
    return
  }
  if (activeSessionTab.value?.nodeId === node.id && !sessionRequest.value) return
  sidebarRef.value?.openPreferredSession()
})

watch(
  [activeSessionTab, () => props.settingsOpen],
  ([tab, settingsOpen]) => {
    if (settingsOpen) return
    currentSessionId.value = tab?.sessionId ?? null
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  if (currentSessionId.value === (activeSessionTab.value?.sessionId ?? null)) {
    currentSessionId.value = null
  }
})

useDesktopConversationLocation(
  () => props.canConfigure && !props.settingsOpen && Boolean(activeSessionTab.value || activeAgentTab.value),
  () => activeSessionTab.value?.graphId ?? activeAgentTab.value?.graphId ?? props.graphId,
  () => activeSessionTab.value?.nodeId ?? activeAgentTab.value?.nodeId ?? null,
  () => activeSessionTab.value?.sessionId ?? null,
)

useWorkAlertPresence(() => {
  if (props.settingsOpen) return null
  if (activeSessionTab.value) {
    return {
      graphId: activeSessionTab.value.graphId,
      nodeId: activeSessionTab.value.nodeId,
      sessionId: activeSessionTab.value.sessionId,
    }
  }
  if (activeAgentTab.value) {
    return {
      graphId: activeAgentTab.value.graphId,
      nodeId: activeAgentTab.value.nodeId,
    }
  }
  return null
})

function onSidebarSessionsLoaded(payload: {
  graphId: string
  nodeId: string
  sessions: NodeSession[]
  initialSession: NodeSession | null
  requestedSession: NodeSession | null
  requestError: string
}) {
  const nodeName = findNodeName(payload.nodeId)
  sessionsByNode.value = { ...sessionsByNode.value, [payload.nodeId]: payload.sessions }
  props.contentTabs.syncNodeSessions(payload.graphId, payload.nodeId, nodeName, payload.sessions)

  if (payload.requestedSession) {
    props.contentTabs.openSessionTab(
      {
        graphId: payload.graphId,
        nodeId: payload.nodeId,
        nodeName,
        nodeType: findNodeType(payload.nodeId),
        session: payload.requestedSession,
        requestedReadCompletionId: payload.requestedSession.unread_completion_id ?? null,
      },
      { confirmReplace: confirmLeaveTab },
    )
    return
  }

  if (payload.requestError) return
  if (activeSessionTab.value && activeSessionTab.value.graphId === payload.graphId && activeSessionTab.value.nodeId === payload.nodeId) {
    return
  }
  if (payload.initialSession) {
    props.contentTabs.openSessionTab(
      {
        graphId: payload.graphId,
        nodeId: payload.nodeId,
        nodeName,
        nodeType: findNodeType(payload.nodeId),
        session: payload.initialSession,
      },
      { confirmReplace: confirmLeaveTab },
    )
  }
}

function onSidebarSessionsUpdated(payload: { graphId: string; nodeId: string; sessions: NodeSession[] }) {
  sessionsByNode.value = { ...sessionsByNode.value, [payload.nodeId]: payload.sessions }
  props.contentTabs.syncNodeSessions(payload.graphId, payload.nodeId, findNodeName(payload.nodeId), payload.sessions)
}

function onSidebarOpenSession(payload: {
  graphId: string
  nodeId: string
  session: NodeSession
  requestedReadCompletionId: string | null
}) {
  upsertCachedSession(payload.nodeId, payload.session)
  props.contentTabs.openSessionTab(
    {
      graphId: payload.graphId,
      nodeId: payload.nodeId,
      nodeName: findNodeName(payload.nodeId),
      nodeType: findNodeType(payload.nodeId),
      session: payload.session,
      requestedReadCompletionId: payload.requestedReadCompletionId,
    },
    { confirmReplace: confirmLeaveTab },
  )
}

function onSidebarOpenAgent(payload: { graphId: string; nodeId: string }) {
  props.contentTabs.openAgentTab(
    {
      graphId: payload.graphId,
      nodeId: payload.nodeId,
      nodeName: findNodeName(payload.nodeId),
      nodeType: findNodeType(payload.nodeId),
    },
    { confirmReplace: confirmLeaveTab },
  )
}

function onSidebarOpenFile(file: FileItem) {
  if (file.type !== 'file') return
  const context = selected.value ? { graphId: props.graphId, nodeId: selected.value.id } : null
  props.contentTabs.openFileTab(
    { path: file.path, name: file.name, context },
    { confirmReplace: confirmLeaveTab },
  )
}

function onPaneSessionUpdated(payload: { graphId: string; nodeId: string; session: NodeSession }) {
  upsertCachedSession(payload.nodeId, payload.session)
  props.contentTabs.updateSessionTab(payload.graphId, payload.nodeId, payload.session, findNodeName(payload.nodeId))
}

function onPaneSessionCreated(payload: { graphId: string; nodeId: string; session: NodeSession; focusInput: boolean }) {
  upsertCachedSession(payload.nodeId, payload.session)
  const opened = props.contentTabs.openSessionTab(
    {
      graphId: payload.graphId,
      nodeId: payload.nodeId,
      nodeName: findNodeName(payload.nodeId),
      nodeType: findNodeType(payload.nodeId),
      session: payload.session,
    },
    { confirmReplace: confirmLeaveTab },
  )
  if (opened && payload.focusInput) {
    void nextTick(() => sessionPaneRefs.get(opened.id)?.focusInput())
  }
}

function onPaneSessionDeleted(payload: { graphId: string; nodeId: string; sessionId: string }) {
  removeCachedSession(payload.nodeId, payload.sessionId)
  const tab = tabs.value.find(item =>
    item.kind === 'session'
    && item.graphId === payload.graphId
    && item.nodeId === payload.nodeId
    && item.sessionId === payload.sessionId,
  )
  if (tab) props.contentTabs.closeTab(tab.id)
}

function onPaneRefreshSessions(payload: { graphId: string; nodeId: string }) {
  if (payload.graphId === props.graphId && payload.nodeId === selected.value?.id) {
    sidebarRef.value?.refresh()
  }
}
</script>

<template>
  <section class="project-conversation chat-appearance" :aria-label="t('workspace.projectConversation')">
    <div v-if="selected && (!canOpenSession || sessionsEnabled)" class="project-conversation-split">
      <WorkspaceAgentSidebar
        ref="sidebarRef"
        :project-name="projectName"
        :graph-id="graphId"
        :node-id="selected.id"
        :node-name="selected.name"
        :session-supported="canOpenSession"
        :working-path="selected.workingPath || workingPath"
        :active-session-id="sidebarActiveSessionId"
        :active-file-path="contentTabs.activeFilePath.value"
        :active-agent-open="sidebarActiveAgentOpen"
        :session-request="sessionRequest"
        @open-board="emit('openBoard')"
        @sessions-loaded="onSidebarSessionsLoaded"
        @sessions-updated="onSidebarSessionsUpdated"
        @open-session="onSidebarOpenSession"
        @open-agent="onSidebarOpenAgent"
        @open-file="onSidebarOpenFile"
      />

      <div class="workspace-panes-deck" :aria-label="t('workspace.tabs.label')">
        <article
          v-for="tab in tabs"
          :key="tab.id"
          :ref="el => setCardElement(tab.id, el)"
          class="workspace-pane-card desktop-chat"
          :class="{
            'is-focused': tab.id === activeTabId,
            'is-pinned': tab.pinned,
            [`kind-${tab.kind}`]: true,
          }"
        >
          <WorkspaceSessionTabPane
            v-if="tab.kind === 'session'"
            :ref="el => setSessionPaneRef(tab.id, el)"
            :tab="tab"
            :session-data="findCachedSession(tab.nodeId, tab.sessionId)"
            :focused="tab.id === activeTabId && !settingsOpen"
            :can-configure="canConfigure"
            :settings-open="settingsOpen && selected?.id === tab.nodeId"
            @focus="emit('focusTab', tab.id)"
            @toggle-pin="contentTabs.togglePinTab(tab.id)"
            @close="emit('closeTab', tab.id)"
            @open-settings="emit('openNodeSettings', tab.nodeId)"
            @session-updated="onPaneSessionUpdated"
            @session-created="onPaneSessionCreated"
            @session-deleted="onPaneSessionDeleted"
            @refresh-sessions="onPaneRefreshSessions"
          />

          <WorkspaceFileTabPane
            v-else-if="tab.kind === 'file'"
            :tab="tab"
            :focused="tab.id === activeTabId"
            @focus="emit('focusTab', tab.id)"
            @toggle-pin="contentTabs.togglePinTab(tab.id)"
            @close="emit('closeTab', tab.id)"
            @dirty-change="contentTabs.setFileTabDirty(tab.id, $event)"
          />

          <WorkspaceAgentTabPane
            v-else
            :tab="tab"
            :graphs="graphs"
            :graph-profiles="graphProfiles"
            :focused="tab.id === activeTabId && !settingsOpen"
            :can-configure="canConfigure"
            :settings-open="settingsOpen && selected?.id === tab.nodeId"
            @focus="emit('focusTab', tab.id)"
            @toggle-pin="contentTabs.togglePinTab(tab.id)"
            @close="emit('closeTab', tab.id)"
            @open-settings="emit('openNodeSettings', tab.nodeId)"
          />
        </article>

        <div v-if="!tabs.length" class="workspace-pane-card workspace-content-empty-card">
          <div class="workspace-content-empty">
            <h3>{{ t('workspace.tabs.emptyTitle') }}</h3>
            <p>{{ t('workspace.tabs.emptyHint') }}</p>
          </div>
        </div>
      </div>

      <section v-if="settingsOpen && selected" class="project-node-settings" :aria-label="t('nodeUi.nodeSettings')">
        <NodeConfigDock />
      </section>
    </div>

    <div v-else class="project-conversation-empty-card">
      <header class="empty-card-head">
        <h1 :title="projectName || ''">{{ projectName }}</h1>
        <div class="workspace-card-views" role="group" :aria-label="t('workspace.projectView')">
          <SelectionButton :active="true">{{ t('workspace.projectConversation') }}</SelectionButton>
          <SelectionButton :active="false" @click="emit('openBoard')">{{ t('workspace.canvas') }}</SelectionButton>
        </div>
      </header>
      <div class="project-conversation-empty">
        <p v-if="selected">{{ t('workspace.conversationUnavailable') }}</p>
        <p v-else-if="nodes.length">{{ t('workspace.selectConversationNode') }}</p>
        <template v-else>
          <p>{{ t('workspace.emptyProjectConversation') }}</p>
          <p v-if="canConfigure && workingPath" class="project-linked-folder" :title="workingPath">
            {{ t('workspace.linkedProjectFolder', { path: workingPath }) }}
          </p>
          <div class="project-empty-actions">
            <ActionButton v-if="canConfigure && workingPath" compact variant="primary" @click="emit('newNode')">{{ t('workspace.newNode') }}</ActionButton>
            <ActionButton v-else-if="canConfigure" compact variant="primary" @click="emit('attachFolder')">{{ t('workspace.attachProjectFolder') }}</ActionButton>
            <ActionButton compact @click="emit('openBoard')">{{ t('workspace.openBoard') }}</ActionButton>
          </div>
        </template>
      </div>
    </div>
  </section>
</template>

<style scoped src="./desktopProjectConversation.css"></style>
