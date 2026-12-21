<script setup lang="ts">
import type { DirectoryNodeTreeEntry } from '../composables/directoryNodeTree'
import type { DesktopWorkspacePanelId } from '../workspaceDirectoryFeatures'
import DesktopDirectoryNodeRow, { type DirectoryNodeRowItem } from './DesktopDirectoryNodeRow.vue'

defineOptions({ name: 'DesktopDirectoryNodeTree' })

const props = withDefaults(defineProps<{
  entries: readonly DirectoryNodeTreeEntry<DirectoryNodeRowItem>[]
  nodeKey: (node: { graphId: string; id: string }) => string
  home: boolean
  activeFeature?: DesktopWorkspacePanelId
  currentProjectId: string | null
  currentNodeId: string | null
  busy: boolean
  canManage: boolean
  editingEntry: { kind: 'node' | 'project'; graphId: string; id: string } | null
  nameDraft: string
  savingName: boolean
  renameError: string
  collapsedGroups: ReadonlySet<string>
  depth?: number
}>(), { depth: 0 })

const emit = defineEmits<{
  toggleExpand: [groupId: string]
  open: [graphId: string, nodeId: string]
  rename: [nodeId: string, graphId: string]
  context: [event: MouseEvent | KeyboardEvent, graphId: string, node: DirectoryNodeRowItem]
  'update:nameDraft': [value: string]
  renameKeydown: [event: KeyboardEvent]
  commitRename: []
}>()

function isActive(node: DirectoryNodeRowItem) {
  return !props.home && !props.activeFeature && props.currentProjectId === node.graphId && props.currentNodeId === node.id
}

function isEditing(node: DirectoryNodeRowItem) {
  return props.editingEntry?.kind === 'node' && props.editingEntry.graphId === node.graphId && props.editingEntry.id === node.id
}
</script>

<template>
  <template v-for="entry in entries" :key="entry.kind === 'group' ? `group:${entry.group.id}` : nodeKey(entry.node)">
    <div
      v-if="entry.kind === 'group'"
      class="directory-group-block"
      :data-directory-group-id="entry.group.id"
      :data-directory-depth="depth"
    >
      <DesktopDirectoryNodeRow
        :node="entry.leader"
        :sort-key="nodeKey(entry.leader)"
        :active="isActive(entry.leader)"
        :busy="busy"
        :can-manage="canManage"
        :editing="isEditing(entry.leader)"
        :name-draft="nameDraft"
        :saving-name="savingName"
        :rename-error="renameError"
        is-leader
        :is-member="entry.parentGroup !== null"
        :member-count="entry.members.length"
        :expanded="!collapsedGroups.has(entry.group.id)"
        @toggle-expand="emit('toggleExpand', entry.group.id)"
        @open="emit('open', entry.leader.graphId, entry.leader.id)"
        @rename="emit('rename', entry.leader.id, entry.leader.graphId)"
        @context="emit('context', $event, entry.leader.graphId, entry.leader)"
        @update:name-draft="emit('update:nameDraft', $event)"
        @rename-keydown="emit('renameKeydown', $event)"
        @commit-rename="emit('commitRename')"
      />
      <div
        v-if="!collapsedGroups.has(entry.group.id) && entry.members.length"
        class="directory-group-members"
        :class="{ 'is-nested': depth > 0 }"
      >
        <DesktopDirectoryNodeTree
          :entries="entry.members"
          :node-key="nodeKey"
          :home="home"
          :active-feature="activeFeature"
          :current-project-id="currentProjectId"
          :current-node-id="currentNodeId"
          :busy="busy"
          :can-manage="canManage"
          :editing-entry="editingEntry"
          :name-draft="nameDraft"
          :saving-name="savingName"
          :rename-error="renameError"
          :collapsed-groups="collapsedGroups"
          :depth="depth + 1"
          @toggle-expand="emit('toggleExpand', $event)"
          @open="(graphId, nodeId) => emit('open', graphId, nodeId)"
          @rename="(nodeId, graphId) => emit('rename', nodeId, graphId)"
          @context="(event, graphId, node) => emit('context', event, graphId, node)"
          @update:name-draft="emit('update:nameDraft', $event)"
          @rename-keydown="emit('renameKeydown', $event)"
          @commit-rename="emit('commitRename')"
        />
      </div>
    </div>
    <DesktopDirectoryNodeRow
      v-else
      :node="entry.node"
      :sort-key="nodeKey(entry.node)"
      :active="isActive(entry.node)"
      :busy="busy"
      :can-manage="canManage"
      :editing="isEditing(entry.node)"
      :name-draft="nameDraft"
      :saving-name="savingName"
      :rename-error="renameError"
      :is-member="entry.parentGroup !== null"
      @open="emit('open', entry.node.graphId, entry.node.id)"
      @rename="emit('rename', entry.node.id, entry.node.graphId)"
      @context="emit('context', $event, entry.node.graphId, entry.node)"
      @update:name-draft="emit('update:nameDraft', $event)"
      @rename-keydown="emit('renameKeydown', $event)"
      @commit-rename="emit('commitRename')"
    />
  </template>
</template>

<style scoped>
.directory-group-block {
  display: grid;
  gap: 2px;
  padding: 2px 0;
}
.directory-group-members {
  display: grid;
  gap: 2px;
  margin-left: 10px;
  padding-left: 10px;
  border-left: 1.5px solid color-mix(in srgb, var(--text-accent, #4269c7) 32%, var(--border-subtle));
}
.directory-group-members.is-nested {
  margin-left: 7px;
  padding-left: 7px;
}
</style>
