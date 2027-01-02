<script setup lang="ts">
import { computed, defineAsyncComponent, inject, onBeforeUnmount, provide, ref, watch } from 'vue'
import { t } from '../i18n'
import type { GraphInfo, GraphProfile } from '../api'
import { useGlobalState } from '../composables/useGlobalState'
import { useWorkAlertPresence } from '../workAlertNodeWindow'
import { useDesktopConversationLocation } from '../composables/useDesktopConversationLocation'
import MemoryPanel from './MemoryPanel.vue'
import NodeInputDock from './agent-board/NodeInputDock.vue'
import NodeConfigDock from './agent-board/NodeConfigDock.vue'
import ActionButton from './ActionButton.vue'
import NodeSessionsPanel from './NodeSessionsPanel.vue'
import PersistentGoalBanner from './PersistentGoalBanner.vue'
import { AgentBoardKey } from './agent-board/context'
import { useNodeGoal } from './agent-board/useNodeGoal'
import { SelectionSideChatOpenKey, type SelectionSideChatRequest } from './selectionSend'
import { useWorkspaceFileViewer, WorkspaceFileViewerOpenKey } from './workspaceFileViewer'

const SelectionSideChatPanel = defineAsyncComponent(() => import('./SelectionSideChatPanel.vue'))
const WorkspaceFileViewerPane = defineAsyncComponent(() => import('./WorkspaceFileViewerPane.vue'))

const props = defineProps<{
  graphs: GraphInfo[]
  graphProfiles: GraphProfile[]
  settingsOpen: boolean
  graphId: string
  nodeId: string
  nodeType?: string
  workingPath?: string
  sessionSupported: boolean
  sessionRequest?: { id: string }
  voiceEnabled: boolean
  shareDesktopLocation?: boolean
  sessionActionsTarget?: HTMLElement | null
}>()
defineEmits<{ closeSettings: [] }>()
const sessions = ref<InstanceType<typeof NodeSessionsPanel> | null>(null)
const selectedSessionId = computed(() => sessions.value?.selectedSessionId)
const { currentSessionId } = useGlobalState()
watch(
  [() => props.sessionSupported, selectedSessionId, () => props.settingsOpen],
  ([supported, sessionId, settingsOpen]) => {
    if (settingsOpen) return
    currentSessionId.value = supported ? (sessionId ?? null) : null
  },
  { immediate: true },
)
onBeforeUnmount(() => {
  if (currentSessionId.value === (selectedSessionId.value ?? null)) {
    currentSessionId.value = null
  }
})
useDesktopConversationLocation(() => !!props.shareDesktopLocation && !props.settingsOpen,
  () => props.graphId, () => props.nodeId, () => props.sessionSupported ? selectedSessionId.value : null)
defineExpose({ selectedSessionId })
const inputDock = ref<InstanceType<typeof NodeInputDock> | null>(null)
const board = inject(AgentBoardKey, null)
const goal = board ? useNodeGoal(board, () => props.nodeId) : null
const parentSideChat = inject(SelectionSideChatOpenKey, null)
const localSideChat = ref<SelectionSideChatRequest | null>(null)
let localSideChatNonce = 0
if (!parentSideChat) {
  provide(SelectionSideChatOpenKey, request => {
    localSideChat.value = { ...request, nonce: ++localSideChatNonce }
  })
}
const parentFileViewer = inject(WorkspaceFileViewerOpenKey, null)
const localFileViewer = !parentFileViewer ? useWorkspaceFileViewer() : null
useWorkAlertPresence(() => props.settingsOpen ? null : {
  graphId: props.graphId, nodeId: props.nodeId,
  sessionId: props.sessionSupported ? selectedSessionId.value ?? null : undefined,
})
</script>

<template>
  <section class="node-window-conversation chat-appearance desktop-chat" data-node-window-interactive
    @pointerdown.stop @click.stop @contextmenu.stop @dragover.stop @drop.stop>
    <div class="node-window-conversation-main">
      <NodeSessionsPanel v-if="sessionSupported" ref="sessions" :key="JSON.stringify([graphId, nodeId])"
        :graph-id="graphId" :node-id="nodeId" :node-type="nodeType" :working-path="workingPath" :session-request="sessionRequest"
        :session-actions-target="sessionActionsTarget"
        :active="!settingsOpen" :voice-enabled="voiceEnabled" window-paste />
      <template v-else>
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
        <div class="node-window-memory" aria-label="智能体回复">
          <MemoryPanel :initial-graphs="graphs" :initial-graph-profiles="graphProfiles" hide-header :active="!settingsOpen"
            @new-cli-session="inputDock?.focusInput()" />
        </div>
        <NodeInputDock ref="inputDock" :window-paste="!settingsOpen" />
      </template>
    </div>
    <WorkspaceFileViewerPane
      v-if="localFileViewer && localFileViewer.tabs.value.length"
      :tabs="localFileViewer.tabs.value"
      :active-path="localFileViewer.activePath.value"
      @select="localFileViewer.selectTab"
      @close-tab="localFileViewer.closeTab"
      @close="localFileViewer.closeAll"
    />
    <SelectionSideChatPanel
      v-if="localSideChat"
      :request="localSideChat"
      @close="localSideChat = null"
    />
    <section v-if="settingsOpen" class="node-window-settings" :aria-label="t('nodeUi.nodeSettings')">
      <div class="node-window-settings-toolbar"><ActionButton @click="$emit('closeSettings')">返回对话</ActionButton></div>
      <NodeConfigDock />
    </section>
  </section>
</template>

<style scoped>
.node-window-conversation { position: relative; display: flex; flex-direction: row; flex: 1; min-height: 0; overflow: hidden; border-radius: 0 0 12px 12px; cursor: auto; user-select: text; touch-action: auto; }
.node-window-conversation-main { display: flex; flex-direction: column; flex: 1; min-width: 0; min-height: 0; overflow: hidden; }
.node-window-memory { flex: 1; min-height: 0; overflow: hidden; }
.node-window-memory > :deep(.panel) { height: 100%; border: 0; border-radius: 0; }
.node-window-settings { position: absolute; inset: 0; z-index: 10; display: flex; flex-direction: column; background: var(--bg-primary); }
.node-window-settings-toolbar { flex: 0 0 auto; display: flex; justify-content: flex-end; padding: 6px 12px; }
.node-window-settings > :deep(.node-config-dock) { position: relative; inset: auto; flex: 1; min-height: 0; min-width: 0; width: 100% !important; border: 0; }
.node-window-settings :deep(.config-dock-resize-handle) { display: none; }
</style>
