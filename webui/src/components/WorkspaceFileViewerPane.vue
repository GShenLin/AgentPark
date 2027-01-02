<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { saveFile } from '../api'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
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
const { path, content, kind, loading, error } = preview

const viewerBody = ref<HTMLElement | null>(null)
const editing = ref(false)
const draft = ref('')
const saving = ref(false)
const saveError = ref('')

const activeTab = computed(() =>
  props.tabs.find(item => sameWorkspaceFilePath(item.path, props.activePath))
  ?? props.tabs[0]
  ?? null,
)
const dirty = computed(() => editing.value && draft.value !== content.value)

function confirmLeave() {
  return !saving.value && (!dirty.value || window.confirm(t('settings.unsavedConfirm')))
}

function finishEditing() {
  editing.value = false
  saveError.value = ''
}

function startEditing() {
  draft.value = content.value
  editing.value = true
}

async function save() {
  if (saving.value || !dirty.value || !path.value) return
  saving.value = true
  saveError.value = ''
  try {
    await saveFile(path.value, draft.value)
    content.value = draft.value
    finishEditing()
  } catch (cause) {
    saveError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    saving.value = false
  }
}

function selectTab(tabPath: string) {
  if (activeTab.value && sameWorkspaceFilePath(activeTab.value.path, tabPath)) return
  if (!confirmLeave()) return
  finishEditing()
  emit('select', tabPath)
}

function closeTab(tabPath: string) {
  const isCurrent = !!activeTab.value && sameWorkspaceFilePath(activeTab.value.path, tabPath)
  if (isCurrent && !confirmLeave()) return
  if (isCurrent) finishEditing()
  emit('closeTab', tabPath)
}

function closePane() {
  if (!confirmLeave()) return
  finishEditing()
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
    finishEditing()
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
      <MemoryFilePreview v-if="path" :preview="preview" embedded :editing="editing">
        <template #actions>
          <template v-if="editing">
            <ActionButton compact :disabled="saving" @click="finishEditing">{{ t('common.cancel') }}</ActionButton>
            <ActionButton compact variant="primary" :disabled="saving || !dirty" @click="save">
              {{ t(saving ? 'common.saving' : 'common.save') }}
            </ActionButton>
          </template>
          <ActionButton v-else-if="kind === 'text' && !loading && !error" compact @click="startEditing">
            {{ t('common.edit') }}
          </ActionButton>
        </template>
        <template #editor>
          <p v-if="saveError" role="alert" class="file-viewer-save-error">{{ saveError }}</p>
          <textarea
            v-model="draft"
            class="file-viewer-editor"
            :aria-label="t('common.edit')"
            :disabled="saving"
            spellcheck="false"
          />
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
