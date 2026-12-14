<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { saveFile, type FileItem } from '../api'
import { getNodeInstancePath } from '../nodePathsApi'
import { useDialogGeometry } from '../composables/useDialogGeometry'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { useMemoryFilePreview } from '../composables/useMemoryFilePreview'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import DialogCloseButton from './DialogCloseButton.vue'
import FileExplorer from './FileExplorer.vue'
import MemoryFilePreview from './MemoryFilePreview.vue'

const props = defineProps<{
  graphId: string
  nodeId: string
  nodeName: string
  rootPath?: string
}>()

const emit = defineEmits<{ close: [] }>()

const dialog = ref<HTMLElement | null>(null)
const geometry = useDialogGeometry(dialog)
const preview = useMemoryFilePreview(() => null)
const { path, content, kind, loading, error } = preview

const resolvedPath = ref('')
const loadingPath = ref(false)
const pathError = ref('')
const editing = ref(false)
const draft = ref('')
const saving = ref(false)
const saveError = ref('')
let pathRequestVersion = 0

const dirty = computed(() => editing.value && draft.value !== content.value)

function confirmLeave() {
  return !saving.value && (!dirty.value || window.confirm(t('settings.unsavedConfirm')))
}

function finishEditing() {
  editing.value = false
  saveError.value = ''
}

function selectFile(file: FileItem) {
  if (file.type !== 'file' || file.path === path.value || !confirmLeave()) return
  finishEditing()
  void preview.open(file.path)
}

function close() {
  if (confirmLeave()) emit('close')
}

function startEditing() {
  draft.value = content.value
  editing.value = true
}

async function save() {
  if (saving.value || !dirty.value) return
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

async function resolveRootPath() {
  const version = ++pathRequestVersion
  finishEditing()
  preview.close()
  pathError.value = ''

  const provided = String(props.rootPath || '').trim()
  if (provided) {
    resolvedPath.value = provided
    loadingPath.value = false
    return
  }

  resolvedPath.value = ''
  loadingPath.value = true
  try {
    const result = await getNodeInstancePath(props.nodeId, props.graphId)
    if (version !== pathRequestVersion) return
    resolvedPath.value = String(result.path || '').trim()
    if (!resolvedPath.value) pathError.value = t('nodeUi.openNodeFolderFailed', { error: 'Empty path' })
  } catch (cause) {
    if (version !== pathRequestVersion) return
    pathError.value = t('nodeUi.openNodeFolderFailed', {
      error: cause instanceof Error ? cause.message : String(cause),
    })
  } finally {
    if (version === pathRequestVersion) loadingPath.value = false
  }
}

watch(() => [props.graphId, props.nodeId, props.rootPath] as const, () => {
  void resolveRootPath()
}, { immediate: true })

useDialogLifecycle(dialog, ref(true), close)
</script>

<template>
  <Teleport to="body">
    <div class="node-folder-backdrop" @mousedown.self="close">
      <section
        ref="dialog"
        class="node-folder-dialog"
        role="dialog"
        aria-modal="true"
        :aria-label="t('nodeUi.openNodeFolder')"
        tabindex="-1"
        data-flexible-dialog
        @pointerdown="geometry.onPointerDown"
      >
        <header class="node-folder-head" data-dialog-drag>
          <div class="node-folder-identity">
            <div class="node-folder-title-row">
              <h2>{{ t('nodeUi.openNodeFolder') }}</h2>
              <span class="node-folder-node-pill">{{ nodeName }}</span>
            </div>
            <div v-if="resolvedPath" class="node-folder-path" :title="resolvedPath">{{ resolvedPath }}</div>
          </div>
          <DialogCloseButton :aria-label="t('common.close')" :disabled="saving" @click="close" />
        </header>

        <div v-if="loadingPath" class="node-folder-status" role="status">{{ t('nodeUi.openingNodeFolder') }}</div>
        <div v-else-if="pathError" class="node-folder-status is-error" role="alert">
          <p>{{ pathError }}</p>
          <ActionButton compact @click="resolveRootPath">{{ t('nodeUi.retry') }}</ActionButton>
        </div>
        <div v-else class="node-folder-body">
          <aside class="node-folder-tree">
            <FileExplorer
              :root-path="resolvedPath"
              selectable
              :selected-paths="path ? [path] : []"
              @file-selected="selectFile"
            />
          </aside>
          <div class="node-folder-preview">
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
                <p v-if="saveError" role="alert" class="node-folder-save-error">{{ saveError }}</p>
                <textarea
                  v-model="draft"
                  class="node-folder-editor"
                  :aria-label="t('common.edit')"
                  :disabled="saving"
                  spellcheck="false"
                />
              </template>
            </MemoryFilePreview>
            <p v-else class="node-folder-empty">{{ t('workspace.selectFile') }}</p>
          </div>
        </div>
        <span class="dialog-resize-handle" aria-hidden="true" />
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.node-folder-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1250;
  box-sizing: border-box;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: max(20px, calc(env(titlebar-area-height, 0px) + 12px)) 20px 20px;
  background: var(--ui-dialog-backdrop, rgba(0, 0, 0, 0.55));
  backdrop-filter: blur(4px);
}

.node-folder-dialog {
  position: relative;
  display: flex;
  flex-direction: column;
  width: min(1120px, 94vw);
  height: min(82vh, 780px);
  height: min(82dvh, 780px);
  overflow: hidden;
  border: 1px solid var(--ui-dialog-border, var(--border-light));
  border-radius: var(--ui-dialog-radius, 14px);
  background: var(--ui-dialog-background, var(--bg-primary));
  color: var(--ui-dialog-text, var(--text-primary));
  box-shadow: var(--ui-dialog-shadow, 0 24px 64px rgba(0, 0, 0, 0.45));
  outline: none;
}

.node-folder-head {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 16px;
  border-bottom: 1px solid var(--ui-dialog-divider, var(--border-subtle));
  background: var(--ui-dialog-background, var(--bg-primary));
}

.node-folder-identity {
  display: flex;
  flex-direction: column;
  gap: 3px;
  min-width: 0;
  flex: 1;
}

.node-folder-title-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.node-folder-title-row h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 600;
  line-height: 1.3;
}

.node-folder-node-pill {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg-tertiary);
  color: var(--text-primary);
  font-size: 12px;
  line-height: 1.4;
}

.node-folder-path {
  overflow: hidden;
  color: var(--text-secondary);
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.node-folder-status {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 24px;
  color: var(--text-secondary);
  text-align: center;
}

.node-folder-status p {
  margin: 0;
  overflow-wrap: anywhere;
}

.node-folder-status.is-error {
  color: var(--ui-danger-text, var(--accent-red));
}

.node-folder-body {
  display: flex;
  flex: 1;
  min-height: 0;
  min-width: 0;
}

.node-folder-tree {
  flex: 0 0 clamp(250px, 32%, 360px);
  min-height: 0;
  min-width: 0;
  border-inline-end: 1px solid var(--ui-dialog-divider, var(--border-subtle));
  background: var(--bg-secondary);
}

.node-folder-preview {
  display: flex;
  flex: 1;
  min-height: 0;
  min-width: 0;
}

.node-folder-empty {
  align-self: center;
  margin: auto;
  padding: 16px;
  color: var(--text-secondary);
}

.node-folder-editor {
  flex: 1;
  min-height: 0;
  width: 100%;
  box-sizing: border-box;
  resize: none;
  padding: 12px;
  border: 1px solid var(--border-subtle);
  border-radius: 8px;
  background: var(--bg-primary);
  color: var(--text-primary);
  font: inherit;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}

.node-folder-save-error {
  margin: 0 0 10px;
  color: var(--ui-danger-text, var(--accent-red));
}

@media (max-width: 720px) {
  .node-folder-backdrop {
    padding: max(env(safe-area-inset-top, 0px), env(titlebar-area-height, 0px)) 0 0;
  }

  .node-folder-dialog {
    width: 100%;
    height: 100%;
    border: 0;
    border-radius: 0;
  }

  .node-folder-body {
    flex-direction: column;
  }

  .node-folder-tree {
    flex: 0 0 42%;
    border-inline-end: 0;
    border-bottom: 1px solid var(--ui-dialog-divider, var(--border-subtle));
  }
}
</style>
