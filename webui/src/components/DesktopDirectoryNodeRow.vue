<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { t } from '../i18n'
import FormTextInput from './FormTextInput.vue'
import ProcessingSpinner from './ProcessingSpinner.vue'
import SelectionButton from './SelectionButton.vue'

export interface DirectoryNodeRowItem {
  id: string
  name: string
  graphId: string
  note: string
  working: boolean
  unread?: boolean
  label: string
  readonly?: boolean
}

const props = defineProps<{
  node: DirectoryNodeRowItem
  sortKey: string
  active: boolean
  busy: boolean
  canManage: boolean
  editing: boolean
  nameDraft: string
  savingName: boolean
  renameError: string
  isLeader?: boolean
  isMember?: boolean
  parentGroupId?: string | null
  memberCount?: number
  expanded?: boolean
}>()

const emit = defineEmits<{
  open: []
  rename: []
  context: [event: MouseEvent | KeyboardEvent]
  toggleExpand: []
  'update:nameDraft': [value: string]
  renameKeydown: [event: KeyboardEvent]
  commitRename: []
}>()

const renameInput = ref<InstanceType<typeof FormTextInput> | null>(null)
const canRename = computed(() => props.canManage && !props.busy && !props.node.readonly)

function requestRename(event: MouseEvent | KeyboardEvent) {
  if (!canRename.value) return
  if ('button' in event && event.button !== 0) return
  event.preventDefault()
  emit('rename')
}

watch(() => props.editing, async editing => {
  if (!editing) return
  await nextTick()
  renameInput.value?.focus()
  renameInput.value?.select()
})
</script>

<template>
  <div
    class="directory-node-row"
    :class="{ 'is-group-leader': isLeader, 'is-group-member': isMember }"
    data-directory-sort-branch="nodes"
    :data-directory-sort-key="sortKey"
    :data-directory-parent-group-id="parentGroupId || undefined"
    :data-group-drop-hint="t('workspace.groupDropInto')"
  >
    <button
      v-if="isLeader"
      type="button"
      class="directory-group-toggle"
      data-directory-no-drag
      :aria-expanded="expanded"
      :aria-label="t(expanded ? 'workspace.groupCollapse' : 'workspace.groupExpand')"
      :title="t(expanded ? 'workspace.groupCollapse' : 'workspace.groupExpand')"
      @click.stop="emit('toggleExpand')"
    >
      <svg viewBox="0 0 16 16" aria-hidden="true">
        <path :d="expanded ? 'M4 6l4 4 4-4' : 'M6 4l4 4-4 4'" />
      </svg>
    </button>
    <div v-if="editing" class="directory-rename-editor">
      <FormTextInput
        ref="renameInput"
        :model-value="nameDraft"
        :readonly="savingName"
        :aria-label="t('board.renameNode')"
        :aria-invalid="!!renameError"
        @update:model-value="emit('update:nameDraft', $event)"
        @keydown="emit('renameKeydown', $event)"
        @blur="emit('commitRename')"
      />
      <p v-if="renameError" class="directory-error" role="alert">{{ renameError }}</p>
    </div>
    <SelectionButton
      v-else
      class="directory-link"
      :disabled="busy"
      :stacked="!!node.note"
      :active="active"
      :aria-label="node.label"
      :aria-keyshortcuts="canRename ? 'F2' : undefined"
      :title="canManage && !node.readonly ? `${node.label} · ${t('workspace.nodeRenameHint')} · ${t('workspace.nodeSettingsContext')}` : node.label"
      @click="emit('open')"
      @dblclick="requestRename"
      @keydown.f2="requestRename"
      @contextmenu="emit('context', $event)"
      @keydown.shift.f10="emit('context', $event)"
    >
      <span class="directory-label">{{ node.name }}</span>
      <span v-if="isLeader" class="directory-leader-badge" :title="t('workspace.groupMemberCount', { count: memberCount ?? 0 })">
        {{ t('workspace.groupLeader') }}<template v-if="memberCount"> · {{ memberCount }}</template>
      </span>
      <span v-if="node.unread || node.working" class="directory-node-indicator" aria-hidden="true">
        <span v-if="node.unread" class="session-unread-dot" />
        <ProcessingSpinner v-else-if="node.working" />
      </span>
      <template v-if="node.note" #detail>{{ node.note }}</template>
    </SelectionButton>
  </div>
</template>

<style scoped>
.directory-node-row {
  position: relative;
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 2px;
  border-radius: var(--desktop-control-radius);
  transition: background-color 120ms ease, box-shadow 120ms ease;
}
.directory-node-row > .directory-link {
  flex: 1;
  min-width: 0;
  --ui-selection-height: 31px;
  --ui-selection-label-weight: 400;
}
.directory-node-row :deep(.selection-button__label) {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.directory-node-row .directory-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.directory-node-indicator {
  flex: 0 0 14px;
  display: grid;
  place-items: center;
  color: var(--text-secondary);
}
.directory-node-indicator .session-unread-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: #3b82f6;
}
.directory-node-row :deep(.session-spinner) { color: var(--text-secondary); }
.directory-group-toggle {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 18px;
  height: 24px;
  padding: 0;
  border: 0;
  border-radius: 5px;
  color: var(--text-secondary);
  background: transparent;
  cursor: pointer;
}
.directory-group-toggle:hover { color: var(--text-primary); background: var(--bg-hover); }
.directory-group-toggle svg {
  width: 12px;
  height: 12px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.directory-leader-badge {
  flex: none;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 1.5;
  font-weight: 600;
  color: var(--text-accent, #4269c7);
  background: color-mix(in srgb, var(--text-accent, #4269c7) 12%, transparent);
}
.directory-rename-editor { flex: 1; min-width: 0; --ui-control-height: 31px; }
.directory-rename-editor .form-text-input { padding-block: 4px; }
.directory-error { margin: 6px 10px; font-size: 12px; color: var(--ui-danger-text); overflow-wrap: anywhere; }
.directory-node-row[data-directory-drop='into'] {
  box-shadow: inset 0 0 0 2px var(--text-accent, #4269c7);
  background: color-mix(in srgb, var(--text-accent, #4269c7) 10%, transparent);
}
.directory-node-row[data-directory-drop='into']::after {
  content: attr(data-group-drop-hint);
  position: absolute;
  right: 8px;
  top: 50%;
  transform: translateY(-50%);
  padding: 2px 7px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  color: var(--bg-primary);
  background: var(--text-accent, #4269c7);
  pointer-events: none;
}
</style>
