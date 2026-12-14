<script setup lang="ts">
import type { GraphInfo, NodeInstanceConfig } from '../api'
import { t } from '../i18n'
import FormSelect from './FormSelect.vue'

defineProps<{
  projects: GraphInfo[]
  nodes: NodeInstanceConfig[]
  graphId: string
  nodeId: string
  loading: boolean
  locked: boolean
  error: string
}>()
const emit = defineEmits<{
  'update:graphId': [id: string]
  'update:nodeId': [id: string]
}>()
</script>

<template>
  <section class="scheduled-context">
    <div class="scheduled-target">
      <label>
        <span>{{ t('nodeUi.graph') }}</span>
        <FormSelect :model-value="graphId" :disabled="locked" @update:model-value="emit('update:graphId', $event)">
          <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name || project.id }}</option>
        </FormSelect>
      </label>
      <label>
        <span>{{ t('workspace.conversationNode') }}</span>
        <FormSelect :model-value="nodeId" :disabled="loading || locked || !nodes.length" @update:model-value="emit('update:nodeId', $event)">
          <option value="" disabled>{{ t('workspace.scheduleSelectAgent') }}</option>
          <option v-for="node in nodes" :key="node.node_id" :value="node.node_id">{{ node.DisplayName || node.node_id }}</option>
        </FormSelect>
      </label>
    </div>
    <p v-if="error" class="scheduled-error" role="alert">{{ error }}</p>
    <p v-if="loading" class="scheduled-hint" role="status">{{ t('common.loading') }}</p>
    <p v-else-if="!nodes.length && !error" class="scheduled-hint">{{ t('workspace.scheduleNoAgent') }}</p>
  </section>
</template>

<style scoped>
.scheduled-context {
  display: grid; align-items: start; gap: 8px;
  padding: 12px; border: 1px solid var(--border-subtle); border-radius: 12px; background: var(--bg-secondary);
}
.scheduled-target { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.scheduled-target label { display: grid; gap: 5px; min-width: 0; font-size: 13px; }
.scheduled-hint, .scheduled-error { margin: 0; font-size: 12px; overflow-wrap: anywhere; }
.scheduled-hint { color: var(--text-secondary); }
.scheduled-error { color: var(--ui-danger-text, var(--accent-red)); }
</style>
