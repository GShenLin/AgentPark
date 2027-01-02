<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { saveFile } from '../api'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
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
const { path, content, kind, loading, error } = preview

const viewerBody = ref<HTMLElement | null>(null)
const editing = ref(false)
const draft = ref('')
const saving = ref(false)
const saveError = ref('')

const dirty = computed(() => editing.value && draft.value !== content.value)

watch(dirty, value => {
  emit('dirtyChange', value)
}, { immediate: true })

function confirmLeave(): boolean {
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

function onHeaderDragStart(event: DragEvent) {
  writeFileReferenceDragData(event.dataTransfer, { name: props.tab.name, path: props.tab.path })
}

watch(
  () => `${props.tab.path}\0${props.tab.context?.graphId || ''}\0${props.tab.context?.nodeId || ''}`,
  () => {
    finishEditing()
    void preview.open(props.tab.path, props.tab.context ?? null)
  },
  { immediate: true },
)

defineExpose({
  confirmLeave,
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
        <template v-if="editing">
          <ActionButton compact :disabled="saving" @click.stop="finishEditing">{{ t('common.cancel') }}</ActionButton>
          <ActionButton compact variant="primary" :disabled="saving || !dirty" @click.stop="save">
            {{ t(saving ? 'common.saving' : 'common.save') }}
          </ActionButton>
        </template>
        <ActionButton v-else-if="kind === 'text' && !loading && !error" compact @click.stop="startEditing">
          {{ t('common.edit') }}
        </ActionButton>
      </template>
    </WorkspacePaneCardHeader>

    <div ref="viewerBody" class="file-tab-body">
      <MemoryFilePreview v-if="path" :preview="preview" embedded :editing="editing">
        <template #editor>
          <p v-if="saveError" role="alert" class="file-tab-save-error">{{ saveError }}</p>
          <textarea
            v-model="draft"
            class="file-tab-editor"
            :aria-label="t('common.edit')"
            :disabled="saving"
            spellcheck="false"
          />
        </template>
      </MemoryFilePreview>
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
