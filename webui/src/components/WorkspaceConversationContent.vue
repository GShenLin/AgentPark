<script setup lang="ts">
import { computed, inject, ref } from 'vue'
import VoicePanelOutlet from '../voice/VoicePanelOutlet.vue'
import type { GraphInfo, GraphProfile } from '../api'
import { useGlobalState } from '../composables/useGlobalState'
import { useWorkAlertPresence } from '../workAlertNodeWindow'
import { useDesktopConversationLocation } from '../composables/useDesktopConversationLocation'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { AgentBoardKey } from './agent-board/context'
import { useNodeGoal } from './agent-board/useNodeGoal'
import MemoryPanel from './MemoryPanel.vue'
import NodeInputDock from './agent-board/NodeInputDock.vue'
import NodeSessionsPanel from './NodeSessionsPanel.vue'
import PersistentGoalBanner from './PersistentGoalBanner.vue'
import ActionButton from './ActionButton.vue'

const props = defineProps<{ floating: boolean; closable?: boolean; graphs: GraphInfo[]; graphProfiles: GraphProfile[]; sessionsEnabled?: boolean; skillSelectionEnabled?: boolean }>()
defineEmits<{ close: []; graphsUpdated: [graphs: GraphInfo[]]; createProject: [] }>()
const inputDock = ref<InstanceType<typeof NodeInputDock> | null>(null)
const sessionsPanel = ref<InstanceType<typeof NodeSessionsPanel> | null>(null)
const board = inject(AgentBoardKey, null)
const { selectedNodeId, currentGraphId, currentGraphWorkingPath, memoryMode } = useGlobalState()
const visibleNode = computed(() => props.floating && memoryMode.value === 'agent'
  ? board?.nodes.value.find(item => item.id === selectedNodeId.value)
  : undefined)
const visibleNodeId = computed(() => visibleNode.value?.id)
const goal = board ? useNodeGoal(board, () => visibleNodeId.value ?? null) : null
const sessionTarget = computed(() => {
  if (!currentGraphId.value) return null
  const node = visibleNode.value
  if (!node || !supportsNodeSessions(node.typeId)) return null
  return { graphId: currentGraphId.value, nodeId: node.id, nodeType: node.typeId, voiceEnabled: node.typeId === 'agent_node' }
})
useWorkAlertPresence(() => {
  const nodeId = visibleNodeId.value
  const graphId = currentGraphId.value
  if (!nodeId || !graphId) return null
  if (sessionTarget.value && props.sessionsEnabled) return { graphId, nodeId, sessionId: sessionsPanel.value?.selectedSessionId ?? null }
  return { graphId, nodeId }
})
const sessionRequest = computed(() => {
  const request = board?.conversationSessionRequest.value
  const target = sessionTarget.value
  return request && target && request.graphId === target.graphId && request.nodeId === target.nodeId ? request : undefined
})
useDesktopConversationLocation(() => !!props.skillSelectionEnabled && (!sessionTarget.value || !!props.sessionsEnabled),
  () => currentGraphId.value, () => visibleNodeId.value,
  () => sessionTarget.value ? sessionsPanel.value?.selectedSessionId : null)
</script>

<template>
  <div class="workspace-conversation-content" :class="{ 'desktop-chat': floating }">
    <div class="workspace-conversation-main">
      <NodeSessionsPanel v-if="sessionTarget && sessionsEnabled" :key="JSON.stringify(sessionTarget)" ref="sessionsPanel"
        window-paste
        :graph-id="sessionTarget.graphId" :node-id="sessionTarget.nodeId" :node-type="sessionTarget.nodeType" :voice-enabled="sessionTarget.voiceEnabled"
        :working-path="visibleNode?.workingPath || currentGraphWorkingPath"
        :session-request="sessionRequest">
        <template #actions>
          <ActionButton compact @click="$emit('close')">关闭</ActionButton>
        </template>
      </NodeSessionsPanel>
      <p v-else-if="sessionRequest" role="alert">当前访问身份无权查看此落盘会话。</p>
      <template v-else>
        <PersistentGoalBanner
          v-if="floating && goal && goal.goalActive.value"
          :active="goal.goalActive.value"
          :goal-text="goal.goalText.value"
          :status="goal.goalStatus.value"
          :turn-count="goal.goalTurnCount.value"
          :reason="goal.goalReason.value"
          :has-persisted-goal="goal.hasPersistedGoal.value"
          @stop="goal.stopGoal()"
        />
        <div class="memory-panel-content">
          <MemoryPanel :initial-graphs="graphs" :initial-graph-profiles="graphProfiles" :closable="closable || floating"
            create-project-in-workspace
            @close="$emit('close')" @new-cli-session="floating && inputDock?.focusInput()"
            @graphs-updated="$emit('graphsUpdated', $event)" @create-project="$emit('createProject')" />
        </div>
        <NodeInputDock v-show="floating" ref="inputDock" :window-paste="floating" :skill-selection-enabled="skillSelectionEnabled" />
      </template>
    </div>
    <VoicePanelOutlet v-if="floating" conversation />
  </div>
</template>

<style scoped>
.workspace-conversation-content { display: flex; flex: 1; min-width: 0; min-height: 0; overflow: hidden; }
.workspace-conversation-main { display: flex; flex-direction: column; flex: 1; min-width: 0; min-height: 0; }
.memory-panel-content { flex: 1; min-height: 0; overflow: hidden; }
</style>
