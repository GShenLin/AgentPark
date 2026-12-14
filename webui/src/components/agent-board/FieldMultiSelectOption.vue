<script setup lang="ts">
import { computed } from 'vue'
import type { NodeSchemaOption } from '../../composables/nodeSchemaFields'
import FormCheckbox from '../FormCheckbox.vue'

type DisplayOption = {
  value: string
  title: string
  description: string
  meta: string
  sourceLabel: string
  statusLabel: string
  statusClass: string
  dependencySummary: string
  diagnosticLines: string[]
  nextRunLabel: string
} & Pick<NodeSchemaOption, 'status' | 'default_availability'>

const props = defineProps<{
  option: DisplayOption
  selected: boolean
  diagnosticKeyPrefix: string
}>()

const emit = defineEmits<{
  toggle: [value: string]
}>()

const disabled = computed(() => !!props.option.default_availability || (!props.selected && props.option.status === 'unavailable'))

function toggle() {
  if (disabled.value) return
  emit('toggle', props.option.value)
}
</script>

<template>
  <div
    class="multi-select-option"
    :class="{ 'is-selected': selected, 'is-disabled': disabled }"
    role="checkbox"
    tabindex="0"
    :aria-checked="selected ? 'true' : 'false'"
    :aria-disabled="disabled ? 'true' : 'false'"
    @click="toggle"
    @keydown.enter.prevent="toggle"
    @keydown.space.prevent="toggle"
  >
    <FormCheckbox
      :model-value="selected"
      :disabled="disabled"
      tabindex="-1"
      @click.stop
      @update:model-value="toggle"
    />
    <span class="multi-select-copy">
      <span class="multi-select-title">{{ option.title }}</span>
      <span
        v-if="option.sourceLabel || option.statusLabel || option.nextRunLabel"
        class="multi-select-badges"
      >
        <span v-if="option.sourceLabel" class="multi-select-badge">{{ option.sourceLabel }}</span>
        <span
          v-if="option.statusLabel"
          class="multi-select-badge"
          :class="option.statusClass"
        >{{ option.statusLabel }}</span>
        <span v-if="option.nextRunLabel" class="multi-select-badge is-next-run">{{ option.nextRunLabel }}</span>
      </span>
      <span v-if="option.description" class="multi-select-description">{{ option.description }}</span>
      <span v-if="option.meta" class="multi-select-meta">{{ option.meta }}</span>
      <span v-if="option.dependencySummary" class="multi-select-meta">{{ option.dependencySummary }}</span>
      <span
        v-for="diagnostic in option.diagnosticLines"
        :key="`${diagnosticKeyPrefix}-${option.value}-${diagnostic}`"
        class="multi-select-diagnostic"
      >{{ diagnostic }}</span>
    </span>
  </div>
</template>

<style scoped>
.multi-select-option {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  border: 1px solid var(--theme-panel-node-side-editor-input-border, rgba(148, 163, 184, 0.14));
  border-radius: 8px;
  background: var(--theme-panel-node-side-editor-background-color, rgba(2, 6, 23, 0.2));
  padding: 8px;
  font-size: 12px;
  color: var(--theme-panel-node-side-editor-input-text, rgba(226, 232, 240, 0.95));
  line-height: 1.3;
  cursor: pointer;
}

.multi-select-option:hover,
.multi-select-option:focus-visible {
  border-color: var(--border-medium);
  background: var(--bg-hover);
}

.multi-select-option:focus-visible {
  outline: 2px solid var(--ui-control-focus);
  outline-offset: -2px;
}

.multi-select-option.is-selected {
  border-color: var(--ui-selection-active-border, var(--border-medium));
  background: var(--ui-selection-active-background, var(--bg-active));
}

.multi-select-option.is-disabled {
  cursor: not-allowed;
}

.multi-select-copy {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.multi-select-title {
  color: var(--theme-panel-node-side-editor-text-primary, #f8fafc);
  font-weight: 650;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.multi-select-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
}

.multi-select-badge {
  border: 1px solid var(--border-light);
  border-radius: 6px;
  background: var(--bg-secondary);
  color: var(--text-secondary);
  font-size: 10px;
  line-height: 1.1;
  max-width: 100%;
  overflow: hidden;
  padding: 2px 5px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.multi-select-badge.is-selected-status {
  color: var(--accent-green);
}

.multi-select-badge.is-error,
.multi-select-badge.is-unavailable {
  border-color: var(--ui-danger-border);
  color: var(--ui-danger-text);
}

.multi-select-badge.is-next-run {
  color: var(--accent-amber);
}

.multi-select-description,
.multi-select-meta {
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(203, 213, 225, 0.72));
  display: -webkit-box;
  overflow: hidden;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.multi-select-meta {
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(148, 163, 184, 0.72));
}

.multi-select-diagnostic {
  color: #fecaca;
  display: -webkit-box;
  overflow: hidden;
  overflow-wrap: anywhere;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}
</style>
