<script setup lang="ts">
import { inject, ref } from 'vue'
import type { GraphInfo, GraphProfile } from '../api'
import type { WorkspaceAgentTab } from '../composables/useWorkspaceContentTabs'
import { t } from '../i18n'
import { AgentBoardKey } from './agent-board/context'
import { useNodeGoal } from './agent-board/useNodeGoal'
import NodeInputDock from './agent-board/NodeInputDock.vue'
import ActionButton from './ActionButton.vue'
import MemoryPanel from './MemoryPanel.vue'
import PersistentGoalBanner from './PersistentGoalBanner.vue'
import WorkspacePaneCardHeader from './WorkspacePaneCardHeader.vue'

const props = defineProps<{
  tab: WorkspaceAgentTab
  graphs: GraphInfo[]
  graphProfiles: GraphProfile[]
  focused: boolean
  canConfigure?: boolean
  settingsOpen?: boolean
}>()

const emit = defineEmits<{
  focus: []
  togglePin: []
  close: []
  openSettings: []
}>()

const inputDock = ref<InstanceType<typeof NodeInputDock> | null>(null)
const board = inject(AgentBoardKey, null)
const goal = board ? useNodeGoal(board, () => props.tab.nodeId) : null
</script>

<template>
  <section class="workspace-agent-tab-pane" @pointerdown="emit('focus')">
    <WorkspacePaneCardHeader
      :title="tab.nodeName"
      :subtitle="t('workspace.tabs.agentPage')"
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
    <div class="workspace-agent-memory" aria-label="智能体回复">
      <MemoryPanel
        :initial-graphs="graphs"
        :initial-graph-profiles="graphProfiles"
        hide-header
        :active="focused"
        @new-cli-session="inputDock?.focusInput()"
      />
    </div>
    <NodeInputDock ref="inputDock" :window-paste="focused" />
  </section>
</template>

<style scoped>
.workspace-agent-tab-pane {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow: hidden;
}

.workspace-agent-memory {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}

.workspace-agent-memory > :deep(.panel) {
  height: 100%;
  border: 0;
  border-radius: 0;
}
</style>
