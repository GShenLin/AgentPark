<script setup lang="ts">
import { computed, ref } from 'vue'
import { listFiles, type FileItem } from '../api'
import FileNode from './FileNode.vue'
import type { FileTreeItem } from './fileTree'

const props = defineProps<{
  name: string
  path: string
  type: 'dir' | 'file'
  level?: number
  children?: FileTreeItem[]
  selectable?: boolean
  selectedPaths?: string[]
  contextMenuEnabled?: boolean
}>()

const emit = defineEmits<{
  (e: 'file-selected', file: FileItem): void
  (e: 'folder-dblclick', path: string): void
  (e: 'item-contextmenu', payload: { item: FileItem; x: number; y: number }): void
}>()

const isOpen = ref(false)
const children = ref<FileItem[]>([])
const isLoading = ref(false)
const error = ref<string | null>(null)

const isDir = computed(() => props.type === 'dir')
const isSelected = computed(() => !isDir.value && Boolean(props.selectable) && (props.selectedPaths || []).includes(props.path))
const level = computed(() => Number(props.level || 0))
const rowPaddingLeft = computed(() => `${level.value * 14 + 8}px`)
const visibleChildren = computed(() => props.children ?? children.value)

const sortedChildren = computed(() => {
  return [...visibleChildren.value].sort((a, b) => {
    if (a.type !== b.type) {
      return a.type === 'dir' ? -1 : 1
    }
    return String(a.name || '').localeCompare(String(b.name || ''))
  })
})

function emitFileSelected() {
  emit('file-selected', { name: props.name, path: props.path, type: props.type })
}

function handleRowClick() {
  if (isDir.value) {
    void toggle()
    return
  }
  emitFileSelected()
}

function handleRowDblClick() {
  if (!isDir.value) return
  emit('folder-dblclick', props.path)
}

async function toggle() {
  if (!isDir.value) return
  isOpen.value = !isOpen.value

  if (!isOpen.value) return
  if (props.children !== undefined || children.value.length > 0) return

  isLoading.value = true
  error.value = null
  try {
    const res = await listFiles(props.path)
    children.value = Array.isArray(res.files) ? res.files : []
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    isLoading.value = false
  }
}

function onDragStart(event: DragEvent) {
  if (!event.dataTransfer) return
  event.dataTransfer.setData('text/plain', props.path)
  event.dataTransfer.setData(
    'application/x-agentpark-file',
    JSON.stringify({
      name: props.name,
      path: props.path,
      type: props.type,
    }),
  )
  event.dataTransfer.effectAllowed = 'copy'
}

function onContextMenu(event: MouseEvent) {
  if (props.contextMenuEnabled === false) return
  emit('item-contextmenu', {
    item: {
      name: props.name,
      path: props.path,
      type: props.type,
    },
    x: event.clientX,
    y: event.clientY,
  })
}
</script>

<template>
  <div class="file-node">
    <div
      class="file-row"
      :class="{ 'is-dir': isDir, 'is-open': isOpen, 'is-selected': isSelected }"
      :style="{ paddingLeft: rowPaddingLeft }"
      :draggable="props.type === 'file'"
      @click="handleRowClick"
      @dblclick.stop="handleRowDblClick"
      @dragstart="onDragStart"
      @contextmenu.prevent.stop="onContextMenu"
    >
      <button
        v-if="isDir"
        class="expander"
        type="button"
        @click.stop="toggle"
      >
        {{ isOpen ? '-' : '+' }}
      </button>
      <span v-else class="expander-placeholder"></span>

      <span v-if="selectable && !isDir" class="selection-mark" aria-hidden="true">{{ isSelected ? '✓' : '' }}</span>
      <span class="type-tag" :class="{ dir: isDir, file: !isDir }">
        {{ isDir ? 'DIR' : 'FILE' }}
      </span>
      <span class="name" :title="path">{{ name }}</span>
      <span v-if="isLoading" class="loading">loading...</span>
    </div>

    <div v-if="error" class="error" :style="{ paddingLeft: `${(level + 1) * 14 + 8}px` }">{{ error }}</div>

    <div v-if="isOpen && isDir" class="children">
      <FileNode
        v-for="child in sortedChildren"
        :key="child.path"
        v-bind="child"
        :level="level + 1"
        :selectable="selectable"
        :selected-paths="selectedPaths"
        :context-menu-enabled="contextMenuEnabled"
        @file-selected="(f) => emit('file-selected', f)"
        @folder-dblclick="(p) => emit('folder-dblclick', p)"
        @item-contextmenu="(payload) => emit('item-contextmenu', payload)"
      />
      <div
        v-if="sortedChildren.length === 0 && !isLoading"
        class="empty"
        :style="{ paddingLeft: `${(level + 1) * 14 + 8}px` }"
      >
        (empty)
      </div>
    </div>
  </div>
</template>

<style scoped>
.file-row {
  display: flex;
  align-items: center;
  gap: 6px;
  padding-top: 3px;
  padding-bottom: 3px;
  cursor: pointer;
  color: var(--theme-panel-file-panel-item-text, var(--text-primary));
  border-radius: 6px;
}

.file-row:hover {
  background: var(--theme-panel-file-panel-item-hover-background, var(--bg-hover));
}

.file-row.is-selected {
  background: var(--bg-active);
  color: var(--text-primary);
}

.expander,
.expander-placeholder {
  width: 18px;
  height: 18px;
  flex-shrink: 0;
}

.expander {
  border: 1px solid var(--theme-panel-file-panel-button-border, var(--border-light));
  border-radius: 4px;
  background: var(--theme-panel-file-panel-button-background, var(--bg-primary));
  color: var(--theme-panel-file-panel-button-text, var(--text-primary));
  font-size: 11px;
  line-height: 16px;
  padding: 0;
}

.selection-mark {
  width: 18px;
  height: 18px;
  flex: 0 0 auto;
  display: grid;
  place-items: center;
  border: 1px solid var(--border-light);
  border-radius: 5px;
  color: var(--text-accent, var(--accent-blue));
  font-size: 12px;
}

.file-row.is-selected .selection-mark {
  border-color: var(--accent-blue);
  background: var(--accent-blue-soft, var(--bg-active));
}

.type-tag {
  font-size: 10px;
  letter-spacing: 0.4px;
  border-radius: 4px;
  padding: 1px 4px;
  border: 1px solid var(--border-light);
  color: var(--text-secondary);
}

.type-tag.dir {
  background: var(--accent-blue-soft, var(--bg-tertiary));
  border-color: var(--border-medium);
  color: var(--text-primary);
}

.type-tag.file {
  background: var(--bg-secondary);
}

.name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 12px;
}

.loading {
  margin-left: auto;
  font-size: 10px;
  color: var(--theme-panel-file-panel-text-muted, var(--text-secondary));
}

.error {
  color: var(--ui-danger-text, var(--accent-red));
  font-size: 11px;
  padding-top: 2px;
  padding-bottom: 2px;
}

.empty {
  color: var(--theme-panel-file-panel-text-muted, var(--text-secondary));
  font-size: 11px;
  padding-top: 3px;
  padding-bottom: 3px;
}
</style>
