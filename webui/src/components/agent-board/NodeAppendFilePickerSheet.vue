<script setup lang="ts">
import { t } from '../../i18n'

import { computed } from 'vue'
import type { FileItem, NodeInstanceFile } from '../../api'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import DialogCloseButton from '../DialogCloseButton.vue'
import FileExplorer from '../FileExplorer.vue'
import FormTextInput from '../FormTextInput.vue'
import { buildFileTree } from '../fileTree'

const props = defineProps<{
  files: NodeInstanceFile[]
  loading: boolean
  saving: boolean
}>()

const selectedPaths = defineModel<string[]>('selectedPaths', { required: true })
const customPath = defineModel<string>('customPath', { required: true })

const emit = defineEmits<{
  close: []
  confirm: []
}>()

const treeItems = computed(() => buildFileTree(props.files.map((file): FileItem => ({
  name: file.name,
  path: file.path,
  type: 'file',
}))))

function removePath(path: string) {
  selectedPaths.value = selectedPaths.value.filter((item) => item !== path)
}
</script>

<template>
  <Teleport to="body">
    <div class="append-file-picker-backdrop" @click.self="emit('close')">
      <section class="append-file-picker" role="dialog" aria-modal="true" :aria-label="t('nodeUi.selectNodeFiles')">
        <div class="append-file-picker-head">
          <div>
            <div class="append-file-picker-title">{{ t('nodeUi.selectNodeFilesMultiple') }}</div>
            <div class="append-file-picker-subtitle">{{ t('nodeUi.appendHelp') }}</div>
          </div>
          <DialogCloseButton :aria-label="t('nodeUi.closeFilePicker')" @click="emit('close')" />
        </div>

        <label class="append-file-picker-input-wrap">
          <span>{{ t('nodeUi.newFilename') }}</span>
          <FormTextInput
            v-model="customPath"
            inputmode="text"
            autocomplete="off"
            :placeholder="t('nodeUi.filenameExample')"
          />
        </label>

        <div v-if="selectedPaths.length" class="append-file-picker-selected">
          <span class="append-file-picker-selected-title">{{ t('nodeUi.selectedCount', { count: selectedPaths.length }) }}</span>
          <div class="append-file-picker-chips">
            <span v-for="path in selectedPaths" :key="path" class="append-file-picker-chip">
              <span>{{ path }}</span>
              <DangerButton icon compact :aria-label="t('nodeUi.removePath', { path })" @click="removePath(path)">×</DangerButton>
            </span>
          </div>
        </div>

        <div class="append-file-picker-list">
          <div v-if="loading" class="empty-hint">{{ t('nodeUi.readingDirectory') }}</div>
          <FileExplorer
            v-else-if="treeItems.length"
            v-model:selected-paths="selectedPaths"
            :items="treeItems"
            :show-header="false"
            :context-menu-enabled="false"
            selectable
          />
          <div v-else class="empty-hint">{{ t('nodeUi.noNodeFiles') }}</div>
        </div>

        <div class="append-file-picker-actions">
          <ActionButton compact :disabled="saving" @click="emit('close')">{{ t('nodeUi.cancel') }}</ActionButton>
          <ActionButton variant="primary" compact :disabled="saving || (!selectedPaths.length && !customPath.trim())" @click="emit('confirm')">
            {{ saving ? t('nodeUi.saving') : t('nodeUi.confirm') }}
          </ActionButton>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.append-file-picker-backdrop { position: fixed; inset: 0; z-index: 1000; display: flex; align-items: center; justify-content: center; background: var(--ui-dialog-backdrop); padding: 20px; }
.append-file-picker { width: min(720px, 100%); max-height: min(78vh, 680px); display: flex; flex-direction: column; gap: 12px; border: 1px solid var(--ui-dialog-border); border-radius: var(--ui-dialog-radius); background: var(--ui-dialog-background); color: var(--ui-dialog-text); box-shadow: var(--ui-dialog-shadow); padding: 14px; }
.append-file-picker-head, .append-file-picker-actions { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.append-file-picker-title { color: var(--text-primary); font-size: 15px; font-weight: 700; }
.append-file-picker-subtitle { margin-top: 3px; color: var(--text-secondary); font-size: 11px; }
.append-file-picker-input-wrap { display: flex; flex-direction: column; gap: 5px; color: var(--text-secondary); font-size: 11px; }
.append-file-picker-selected { display: flex; flex-direction: column; gap: 6px; }
.append-file-picker-selected-title { color: var(--text-secondary); font-size: 11px; }
.append-file-picker-chips { display: flex; flex-wrap: wrap; gap: 6px; }
.append-file-picker-chip { max-width: 100%; display: flex; align-items: center; gap: 7px; border: 1px solid var(--border-light); border-radius: 999px; background: var(--bg-secondary); color: var(--text-primary); padding: 3px 3px 3px 9px; }
.append-file-picker-chip span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.append-file-picker-list { min-height: 160px; flex: 1 1 280px; overflow: hidden; border: 1px solid var(--border-light); border-radius: 9px; background: var(--bg-secondary); }
.append-file-picker-list > .empty-hint { padding: 14px 10px; }
.append-file-picker-list :deep(.file-list) { overscroll-behavior: contain; -webkit-overflow-scrolling: touch; padding: 6px; }
.append-file-picker-list :deep(button) { backdrop-filter: none; -webkit-backdrop-filter: none; transform: none; transition: background-color 0.12s ease, border-color 0.12s ease, color 0.12s ease; }
.append-file-picker-actions { justify-content: flex-end; border-top: 1px solid var(--border-light); padding-top: 12px; }
.empty-hint { margin-top: 2px; color: var(--text-secondary); font-size: 11px; }
@media (max-width: 760px) {
  .append-file-picker-backdrop { align-items: flex-end; padding: 0; }
  .append-file-picker { width: 100%; border-width: 1px 0 0; border-radius: 0; }
}
</style>
