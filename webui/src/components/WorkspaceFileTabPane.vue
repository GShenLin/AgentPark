<script setup lang="ts">
import { ref, watch } from 'vue'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
import { useTextFileEditor } from '../composables/useTextFileEditor'
import type { WorkspaceFileTab } from '../composables/useWorkspaceContentTabs'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import MemoryFilePreview from './MemoryFilePreview.vue'
import MessageSelectionSendHost from './MessageSelectionSendHost.vue'
import WorkspacePaneCardHeader from './WorkspacePaneCardHeader.vue'
import { writeFileReferenceDragData } from './workspaceFileViewer'

const props = defineProps<{
  tab: WorkspaceFileTab
  focused: boolean
}>()

const emit = defineEmits<{
  focus: []
  togglePin: []
  close: []
  dirtyChange: [dirty: boolean]
}>()

const preview = useMemoryFilePreview(() => null)
const editor = useTextFileEditor(preview)
const { path } = preview
const { dirty, saving, plainEditing, plainEditable } = editor

const viewerBody = ref<HTMLElement | null>(null)

watch(dirty, value => {
  emit('dirtyChange', value)
}, { immediate: true })

function onHeaderDragStart(event: DragEvent) {
  writeFileReferenceDragData(event.dataTransfer, { name: props.tab.name, path: props.tab.path })
}

watch(
  () => `${props.tab.path}\0${props.tab.context?.graphId || ''}\0${props.tab.context?.nodeId || ''}`,
  () => {
    editor.finishPlainEditing()
    void preview.open(props.tab.path, props.tab.context ?? null)
  },
  { immediate: true },
)

defineExpose({
  confirmLeave: editor.confirmLeave,
  dirty,
})
</script>

<template>
  <section class="workspace-file-tab-pane" @pointerdown="emit('focus')">
    <WorkspacePaneCardHeader
      :title="tab.name"
      :subtitle="tab.path"
      :pinned="tab.pinned"
      :dirty="dirty"
      draggable
      :close-disabled="saving"
      @toggle-pin="emit('togglePin')"
      @close="emit('close')"
      @dragstart="onHeaderDragStart"
    >
      <template #actions>
        <template v-if="plainEditing">
          <ActionButton compact :disabled="saving" @click.stop="editor.finishPlainEditing">{{ t('common.cancel') }}</ActionButton>
          <ActionButton compact variant="primary" :disabled="saving || !dirty" @click.stop="editor.save">
            {{ t(saving ? 'common.saving' : 'common.save') }}
          </ActionButton>
        </template>
        <ActionButton v-else-if="plainEditable" compact @click.stop="editor.startPlainEditing">
          {{ t('common.edit') }}
        </ActionButton>
      </template>
    </WorkspacePaneCardHeader>

    <div ref="viewerBody" class="file-tab-body">
      <MemoryFilePreview v-if="path" :preview="preview" :editor="editor" embedded />
      <p v-else class="file-tab-empty">{{ t('workspace.selectFile') }}</p>
    </div>

    <MessageSelectionSendHost
      v-if="focused"
      :container="viewerBody"
      :graph-id="tab.context?.graphId"
      :node-id="tab.context?.nodeId"
    />
  </section>
</template>

<style scoped src="./workspaceFileTabPane.css"></style>
