<script setup lang="ts">
import { computed } from 'vue'
import type { NodeInfo } from '../../api'
import { t } from '../../i18n'
import { nodeTypeDescription, nodeTypeTitle } from '../../i18n/nodeTypePresentation'
import { groupNodesBySupportMode } from './nodeSupportModeGroups'

const props = defineProps<{
  query: string
  nodes: NodeInfo[]
  choosingNode: boolean
}>()

const emit = defineEmits<{
  'select-node': [node: NodeInfo, supportMode: string]
}>()

const query = computed(() => props.query.trim().toLowerCase())

function matches(...values: (string | undefined)[]) {
  return !query.value || values.some((value) => value?.toLowerCase().includes(query.value))
}

const sortedNodes = computed(() => [...props.nodes].sort((a, b) => nodeTypeTitle(a).localeCompare(nodeTypeTitle(b))))
const groupedNodes = computed(() => groupNodesBySupportMode(sortedNodes.value.filter((node) => matches(
  node.name, node.id, node.description, nodeTypeTitle(node), nodeTypeDescription(node),
))))
</script>

<template>
  <section class="node-types" :aria-label="t('board.nodeTypes')">
    <h3 class="column-title">{{ t('board.nodeTypes') }}</h3>
    <div class="column-list">
      <section v-for="group in groupedNodes" :key="group.id" class="node-group">
        <h4 class="group-title">{{ group.label }}</h4>
        <button
          v-for="node in group.nodes"
          :key="node.id"
          class="node-choice"
          type="button"
          :disabled="choosingNode"
          :title="node.id"
          @click="emit('select-node', node, group.id)"
        >
          <span class="node-name">{{ nodeTypeTitle(node) }}</span>
          <span v-if="nodeTypeDescription(node)" class="node-detail">{{ nodeTypeDescription(node) }}</span>
        </button>
      </section>
      <div v-if="!groupedNodes.length" class="list-message">{{ t('board.noMatchingNodes') }}</div>
    </div>
  </section>
</template>

<style scoped>
.node-types {
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  border: 1px solid var(--border-light);
  border-radius: 10px;
  background: var(--bg-secondary);
}

.column-title {
  flex: none;
  margin: 0;
  padding: 7px 8px;
  border-bottom: 1px solid var(--border-light);
  font-size: 12px;
  color: var(--theme-panel-canvas-context-menu-button-text, rgba(248, 250, 252, 0.96));
}

.column-list,
.node-group {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.column-list {
  min-height: 0;
  overflow: auto;
  overscroll-behavior: contain;
  padding: 6px;
}

.column-list > * {
  flex: none;
}

.group-title {
  margin: 4px 2px 0;
  color: var(--text-secondary);
  font-size: 11px;
  overflow-wrap: anywhere;
}

.node-choice {
  display: grid;
  gap: 2px;
  padding: 8px;
  overflow-wrap: anywhere;
  min-width: 0;
  text-align: left;
  border-radius: 8px;
  border: 1px solid var(--theme-panel-canvas-context-menu-button-border, rgba(148, 163, 184, 0.22));
  background: var(--theme-panel-canvas-context-menu-button-background, rgba(15, 23, 42, 0.7));
  color: var(--theme-panel-canvas-context-menu-button-text, rgba(226, 232, 240, 0.95));
}

.node-choice:hover:not(:disabled) {
  border-color: var(--border-medium);
  background: var(--theme-panel-canvas-context-menu-button-hover-background, var(--bg-hover));
}

.node-choice:disabled {
  opacity: 0.6;
  cursor: wait;
}

.node-name {
  font-size: 12px;
  font-weight: 700;
}

.node-detail,
.list-message {
  color: var(--text-secondary);
  font-size: 11px;
}

.list-message {
  padding: 4px;
  overflow-wrap: anywhere;
}
</style>
