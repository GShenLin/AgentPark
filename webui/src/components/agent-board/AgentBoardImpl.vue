<script setup lang="ts">
import { computed, inject, provide } from 'vue'
import { AgentBoardKey } from './context'
import { useAgentBoard } from './useAgentBoard'
import BoardCanvas from './BoardCanvas.vue'
import GroupBoardPanel from '../../groups/GroupBoardPanel.vue'
import type { GroupNodeConfig } from '../../groups/groupMentions'

const injected = inject(AgentBoardKey, null)
const ctx = injected ?? useAgentBoard()
provide(AgentBoardKey, ctx)

const groupNodeConfigs = computed<Record<string, GroupNodeConfig>>(() => {
  const configs: Record<string, GroupNodeConfig> = {}
  for (const node of ctx.nodes.value) {
    configs[node.id] = { name: node.name }
  }
  for (const [id, cfg] of Object.entries(ctx.nodeConfigs.value)) {
    configs[id] = { ...configs[id], ...cfg }
  }
  return configs
})
</script>

<template>
  <div class="agent-board-wrapper">
    <BoardCanvas />
    <GroupBoardPanel :group="ctx.groups.active.value" @close="ctx.groups.activeId.value = null" @updated="ctx.groups.refresh()" :graph-id="ctx.currentGraphId.value || 'default'" :node-configs="groupNodeConfigs" :ready="ctx.groups.ready.value" />
  </div>
</template>

<style scoped>
.agent-board-wrapper {
  flex: 1;
  min-height: 0;
  display: flex;
  position: relative;
  overflow: hidden;
}
</style>
