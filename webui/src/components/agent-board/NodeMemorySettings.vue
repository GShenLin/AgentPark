<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { ref, watch } from 'vue'
import ActionButton from '../ActionButton.vue'
import ConversationImportDialog from '../ConversationImportDialog.vue'
import DangerButton from '../DangerButton.vue'
import { t } from '../../i18n'
import { useNodeMemorySettings } from '../../composables/useNodeMemorySettings'

const props = defineProps<{ nodeId: string; graphId: string }>()
const importing = ref(false)
const { busy, cleared, error, clearMemory } = useNodeMemorySettings(() => props)
watch(() => [props.nodeId, props.graphId], () => {
  cleared.value = false
  error.value = ''
})
</script>

<template>
  <details :key="`${graphId}:${nodeId}`" class="memory-settings">
    <summary>{{ t('memory.management') }}<span aria-hidden="true">›</span></summary>
    <div class="memory-settings-body">
      <ActionButton compact :disabled="busy" @click="importing = true">{{ t('import.title') }}</ActionButton>
      <p>{{ t('memory.clearHint') }}</p>
      <DangerButton compact :disabled="busy" @click="clearMemory">
        {{ busy ? t('memory.clearing') : t('memory.clear') }}
      </DangerButton>
      <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
      <p v-else-if="cleared" role="status">{{ t('memory.cleared') }}</p>
    </div>
  </details>
  <ConversationImportDialog v-if="importing" :key="`${graphId}:${nodeId}`" :graph-id="graphId" :node-id="nodeId" @close="importing = false" />
</template>

<style scoped>
.memory-settings {
  flex: 0 0 auto;
  margin-bottom: 12px;
  border: 1px solid var(--theme-panel-node-side-editor-input-border, rgba(148, 163, 184, 0.18));
  border-radius: 10px;
  background: var(--theme-panel-node-side-editor-input-background, rgba(15, 23, 42, 0.4));
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(226, 232, 240, 0.96));
  overflow: hidden;
}
summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 10px 12px;
  list-style: none;
  cursor: pointer;
  font-size: 12px;
  font-weight: 700;
}
summary::-webkit-details-marker { display: none; }
summary:hover { background: rgba(148, 163, 184, 0.08); }
summary span { font-size: 18px; line-height: 1; }
details[open] > summary span { transform: rotate(90deg); }
.memory-settings-body { padding: 2px 12px 12px; }
p { font-size: 12px; line-height: 1.5; overflow-wrap: anywhere; }
[role="alert"] { color: #ef4444; }
</style>
