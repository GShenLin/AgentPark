<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
import { useTextFileEditor } from '../composables/useTextFileEditor'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import DialogCloseButton from './DialogCloseButton.vue'
import MemoryFilePreview from './MemoryFilePreview.vue'
import MessageSelectionSendHost from './MessageSelectionSendHost.vue'
import WorkspaceSidePane from './WorkspaceSidePane.vue'
import {
  sameWorkspaceFilePath,
  writeFileReferenceDragData,
  type WorkspaceFileTab,
} from './workspaceFileViewer'

const props = defineProps<{
  tabs: readonly WorkspaceFileTab[]
  activePath: string
}>()

const emit = defineEmits<{
  select: [path: string]
  closeTab: [path: string]
  close: []
}>()

const preview = useMemoryFilePreview(() => null)
const editor = useTextFileEditor(preview)
const { path } = preview
const { dirty, saving, plainEditing, plainEditable } = editor

const viewerBody = ref<HTMLElement | null>(null)

const activeTab = computed(() =>
  props.tabs.find(item => sameWorkspaceFilePath(item.path, props.activePath))
  ?? props.tabs[0]
  ?? null,
)

function selectTab(tabPath: string) {
  if (activeTab.value && sameWorkspaceFilePath(activeTab.value.path, tabPath)) return
  if (!editor.confirmLeave()) return
  editor.finishPlainEditing()
  emit('select', tabPath)
}

function closeTab(tabPath: string) {
  const isCurrent = !!activeTab.value && sameWorkspaceFilePath(activeTab.value.path, tabPath)
  if (isCurrent && !editor.confirmLeave()) return
  if (isCurrent) editor.finishPlainEditing()
  emit('closeTab', tabPath)
}

function closePane() {
  if (!editor.confirmLeave()) return
  editor.finishPlainEditing()
  preview.close()
  emit('close')
}

function onTabDragStart(event: DragEvent, tab: WorkspaceFileTab) {
  writeFileReferenceDragData(event.dataTransfer, tab)
}

watch(
  () => activeTab.value ? `${activeTab.value.path}\0${activeTab.value.context?.graphId || ''}\0${activeTab.value.context?.nodeId || ''}` : '',
  () => {
    const tab = activeTab.value
    editor.finishPlainEditing()
    if (!tab) {
      preview.close()
      return
    }
    void preview.open(tab.path, tab.context ?? null)
  },
  { immediate: true },
)
</script>

<template>
  <WorkspaceSidePane
    class="workspace-file-viewer chat-appearance"
    storage-key="agentpark:workspace-file-viewer-width"
    :resize-label="t('workspace.fileViewer.resizePanel')"
    :aria-label="t('workspace.fileViewer.panelTitle')"
  >
    <header class="file-viewer-head">
      <div class="file-viewer-tabs" role="tablist" :aria-label="t('workspace.fileViewer.tabsLabel')">
        <div
          v-for="tab in tabs"
          :key="tab.path"
          class="file-viewer-tab"
          :class="{ active: activeTab && sameWorkspaceFilePath(activeTab.path, tab.path) }"
          role="tab"
          :aria-selected="!!(activeTab && sameWorkspaceFilePath(activeTab.path, tab.path))"
          :title="`${tab.path}\n${t('workspace.fileViewer.dragTabHint')}`"
          draggable="true"
          tabindex="0"
          @click="selectTab(tab.path)"
          @keydown.enter.prevent="selectTab(tab.path)"
          @keydown.space.prevent="selectTab(tab.path)"
          @auxclick.middle.prevent="closeTab(tab.path)"
          @dragstart="onTabDragStart($event, tab)"
        >
          <span class="file-viewer-tab-icon" aria-hidden="true" />
          <span class="file-viewer-tab-name">{{ tab.name }}</span>
          <button
            type="button"
            class="file-viewer-tab-close"
            draggable="false"
            :aria-label="t('workspace.fileViewer.closeTab', { name: tab.name })"
            :title="t('common.close')"
            @click.stop="closeTab(tab.path)"
          >
            <svg viewBox="0 0 12 12" aria-hidden="true">
              <path d="M2.5 2.5l7 7M9.5 2.5l-7 7" />
            </svg>
          </button>
        </div>
      </div>
      <div class="file-viewer-head-actions">
        <DialogCloseButton :aria-label="t('workspace.fileViewer.closePanel')" :disabled="saving" @click="closePane" />
      </div>
    </header>

    <div ref="viewerBody" class="file-viewer-body">
      <MemoryFilePreview v-if="path" :preview="preview" :editor="editor" embedded>
        <template #actions>
          <template v-if="plainEditing">
            <ActionButton compact :disabled="saving" @click="editor.finishPlainEditing">{{ t('common.cancel') }}</ActionButton>
            <ActionButton compact variant="primary" :disabled="saving || !dirty" @click="editor.save">
              {{ t(saving ? 'common.saving' : 'common.save') }}
            </ActionButton>
          </template>
          <ActionButton v-else-if="plainEditable" compact @click="editor.startPlainEditing">
            {{ t('common.edit') }}
          </ActionButton>
        </template>
      </MemoryFilePreview>
      <p v-else class="file-viewer-empty">{{ t('workspace.selectFile') }}</p>
    </div>

    <MessageSelectionSendHost
      :container="viewerBody"
      :graph-id="activeTab?.context?.graphId"
      :node-id="activeTab?.context?.nodeId"
    />
  </WorkspaceSidePane>
</template>

<style scoped src="./workspaceFileViewerPane.css"></style>
