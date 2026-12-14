<script setup lang="ts">
import { computed, inject, watch } from 'vue'
import type { GraphInfo, GraphProfile } from '../api'
import { useGlobalState } from '../composables/useGlobalState'
import { t } from '../i18n'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { readProjectConversationNode } from '../projectConversationSelection'
import { AgentBoardKey } from './agent-board/context'
import NodeConfigDock from './agent-board/NodeConfigDock.vue'
import ActionButton from './ActionButton.vue'
import NodeWindowConversation from './NodeWindowConversation.vue'

const props = defineProps<{
  graphId: string
  graphs: GraphInfo[]
  graphProfiles: GraphProfile[]
  canConfigure: boolean
  sessionsEnabled: boolean
  workingPath: string
  settingsOpen: boolean
  sessionActionsTarget?: HTMLElement | null
}>()
const emit = defineEmits<{ openBoard: []; attachFolder: []; newNode: [] }>()
const board = inject(AgentBoardKey)!
const { selectedNodeId, lastError } = useGlobalState()
const nodes = board.nodes
const selected = computed(() => nodes.value.find(node => node.id === selectedNodeId.value))
const sessionRequest = computed(() => {
  const request = board.conversationSessionRequest.value
  return request && request.graphId === props.graphId && request.nodeId === selected.value?.id ? request : undefined
})
const canOpenSession = computed(() => selected.value && supportsNodeSessions(selected.value.typeId))

function selectNode(id: string) {
  board.selectNode(id)
}

watch([nodes, () => props.graphId, () => board.graphSnapshot.value?.id], () => {
  if (board.graphSnapshot.value?.id !== props.graphId) return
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
</script>

<template>
  <section class="project-conversation chat-appearance" :aria-label="t('workspace.projectConversation')">
    <div class="project-conversation-body">
      <NodeWindowConversation
        v-if="selected && (!canOpenSession || sessionsEnabled)"
        :key="JSON.stringify([graphId, selected.id])"
        :graph-id="graphId" :node-id="selected.id" :node-type="selected.typeId" :graphs="graphs" :graph-profiles="graphProfiles"
        :session-supported="!!canOpenSession" :session-request="sessionRequest"
        :session-actions-target="sessionActionsTarget"
        :share-desktop-location="canConfigure"
        :voice-enabled="selected.typeId === 'agent_node'" :settings-open="false"
      />
      <div v-else class="project-conversation-empty">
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
      <section v-if="settingsOpen && selected" class="project-node-settings" :aria-label="t('nodeUi.nodeSettings')">
        <NodeConfigDock />
      </section>
    </div>
  </section>
</template>

<style scoped>
.project-conversation { display: flex; flex: 1; flex-direction: column; min-height: 0; background: var(--bg-primary); }
.project-conversation-body { position: relative; display: flex; flex: 1; min-height: 0; }
.project-conversation-body > :deep(.node-window-conversation) { min-width: 0; }
.project-node-settings { position: relative; flex: 0 0 clamp(300px, 38%, 400px); }
.project-node-settings :deep(.node-config-dock) { min-width: 0; width: 100% !important; }
.project-node-settings :deep(.config-dock-resize-handle) { display: none; }
@media (max-width: 960px) {
  .project-node-settings { position: absolute; inset: 0 0 0 auto; width: min(360px, 100%); z-index: 90; }
}
.project-conversation-empty { display: grid; flex: 1; align-content: center; justify-items: center; gap: 12px; padding: 24px; text-align: center; }
.project-conversation-empty p { margin: 0; color: var(--text-secondary); }
.project-linked-folder { max-width: min(100%, 56ch); overflow-wrap: anywhere; }
.project-empty-actions { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; }
</style>
