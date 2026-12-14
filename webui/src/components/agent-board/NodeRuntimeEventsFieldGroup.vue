<script setup lang="ts">
import { t } from '../../i18n'
import { ref, watch } from 'vue'
import NodeRuntimeEventsSection from './NodeRuntimeEventsSection.vue'
import type { NodeCard } from './context'

const props = defineProps<{
  node: Pick<NodeCard, 'id'>
  graphId: string
}>()

const emit = defineEmits<{
  error: [message: string]
}>()

const expanded = ref(false)

function onToggle(event: Event) {
  const target = event.currentTarget
  if (!(target instanceof HTMLDetailsElement)) return
  expanded.value = target.open
}

watch(
  () => [props.graphId, props.node.id],
  () => {
    expanded.value = false
  },
  { immediate: true },
)
</script>

<template>
  <details class="runtime-events-field-group config-field-group" :open="expanded" @toggle="onToggle">
    <summary class="config-field-group-summary">{{ t('nodeUi.eventsTitle') }}</summary>
    <div class="runtime-events-field-group-content">
      <NodeRuntimeEventsSection
        v-if="expanded"
        :node="node"
        :graph-id="graphId"
        @error="emit('error', $event)"
      />
    </div>
  </details>
</template>

<style scoped>
.runtime-events-field-group {
  flex: 0 0 auto;
}

.runtime-events-field-group-content {
  padding: 12px;
}

.runtime-events-field-group-content :deep(.runtime-events-section) {
  border-top: 0;
  padding-top: 0;
}
</style>
