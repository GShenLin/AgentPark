<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, ref, watch } from 'vue'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import FormCheckbox from '../FormCheckbox.vue'
import ApiKeyAliasField from './ApiKeyAliasField.vue'
import WebFolderPickerDialog from '../WebFolderPickerDialog.vue'
import { emptyKnowledgeConfig, knowledgeIndexWillChange, saveKnowledge, type KnowledgeLibrary } from '../../knowledgeApi'

const props = defineProps<{ library: KnowledgeLibrary | null; applicationOnly?: boolean }>()
const emit = defineEmits<{ saved: [library: KnowledgeLibrary]; cancel: [] }>()
const form = ref(emptyKnowledgeConfig())
const busy = ref(false)
const folderPickerOpen = ref(false)
const error = ref('')
const newIndex = computed(() => !!props.library && knowledgeIndexWillChange(props.library, form.value))
const endpoint = computed(() => {
  const url = form.value.embedding_url.trim().replace(/\/+$/, '')
  return url ? (/\/embeddings(?:\/multimodal)?$/.test(url) ? url : `${url}/embeddings`) : ''
})
watch(() => props.library, library => {
  const defaults = emptyKnowledgeConfig()
  if (props.applicationOnly) { defaults.source_mode = 'application'; defaults.folder = ''; defaults.embedding_url = ''; defaults.allow_mcp = false }
  if (library) {
    for (const field of Object.keys(defaults) as (keyof typeof defaults)[]) {
      Object.assign(defaults, { [field]: library[field] })
    }
  }
  form.value = defaults
  error.value = ''
}, { immediate: true })
async function save() {
  busy.value = true; error.value = ''
  try {
    const library = await saveKnowledge(form.value, props.library?.id)
    emit('saved', library)
  } catch (e) { error.value = String(e instanceof Error ? e.message : e) }
  finally { busy.value = false }
}
</script>

<template>
  <form class="knowledge-form" @submit.prevent="save">
    <p v-if="form.source_mode === 'application'">{{ t('knowledge.applicationHint') }}</p>
    <template v-else><p>{{ t('settingsContent.knowledge.folderFormats') }}</p>
    <p>{{ t('settingsContent.knowledge.officeHelp') }}</p></template>
    <label>{{ t('settingsContent.knowledge.libraryName') }}<FormTextInput v-model="form.name" required maxlength="120" /></label>
    <label v-if="form.source_mode !== 'application'">{{ t('settingsContent.knowledge.sourceFolder') }}
      <div class="knowledge-actions"><FormTextInput v-model="form.folder" required placeholder="D:\Notes" />
        <ActionButton @click="folderPickerOpen = true">{{ t('settingsContent.knowledge.chooseFolder') }}</ActionButton></div>
    </label>
    <label>{{ t('settingsDetail.embeddingAddress') }}<FormTextInput v-model="form.embedding_url" :required="form.source_mode === 'directory' || !!form.embedding_model" type="url" /></label>
    <small>{{ t('settingsDetail.embeddingAddressHint') }}</small>
    <small v-if="library">{{ t('settingsContent.knowledge.endpointHelp') }}</small>
    <small v-if="endpoint">{{ t('settingsContent.knowledge.requestUrl') }}{{ endpoint }}</small>
    <div class="knowledge-grid">
      <label>{{ t('settingsDetail.embeddingModel') }}<FormTextInput v-model="form.embedding_model" :required="form.source_mode === 'directory' || !!form.embedding_url" /></label>
      <div>{{ t('settingsContent.knowledge.detectDimensions') }}<small v-if="library">{{ t('settingsContent.knowledge.currentConfig') }} {{ library.dimensions }} {{ t('settingsContent.knowledge.dimensionCorrection') }}</small></div>
    </div>
    <ApiKeyAliasField v-model="form.api_key_alias" />
    <small>{{ t('settingsDetail.embeddingKeyHint') }}</small>
    <label class="knowledge-check"><FormCheckbox v-model="form.allow_mcp" />{{ t('settingsContent.knowledge.allowMcp') }}</label>
    <details><summary>{{ t('settingsContent.knowledge.processing') }}</summary>
      <div class="knowledge-grid">
        <label>{{ t('settingsDetail.embeddingBatch') }}<FormTextInput :model-value="form.batch_size" type="number" min="1" max="128" @update:model-value="form.batch_size = Number($event)" /></label>
        <label>{{ t('settingsContent.knowledge.timeout') }}<FormTextInput :model-value="form.request_timeout" type="number" min="5" max="300" @update:model-value="form.request_timeout = Number($event)" /></label>
        <label>{{ t('settingsContent.knowledge.retryWait') }}<FormTextInput :model-value="form.retry_interval_seconds" type="number" min="1" max="300" step="1" @update:model-value="form.retry_interval_seconds = Number($event)" /><small>{{ t('settingsContent.knowledge.retryHelp') }}</small></label>
        <label>{{ t('settingsContent.knowledge.chunkSize') }}<FormTextInput :model-value="form.chunk_size" type="number" min="256" max="8000" @update:model-value="form.chunk_size = Number($event)" /></label>
        <label>{{ t('settingsContent.knowledge.overlap') }}<FormTextInput :model-value="form.chunk_overlap" type="number" min="0" max="1000" @update:model-value="form.chunk_overlap = Number($event)" /></label>
        <label>{{ t('settingsContent.knowledge.fileLimit') }}<FormTextInput :model-value="form.max_file_mb" type="number" min="1" max="4096" @update:model-value="form.max_file_mb = Number($event)" /></label>
        <label>{{ t('settingsContent.knowledge.pageLimit') }}<FormTextInput :model-value="form.max_page_chars" type="number" min="10000" max="2000000" @update:model-value="form.max_page_chars = Number($event)" /></label>
        <label>{{ t('settingsContent.knowledge.excelHeaders') }}<FormTextInput :model-value="form.spreadsheet_header_row" type="number" min="0" max="1048576" step="1" @update:model-value="form.spreadsheet_header_row = Number($event)" /><small>{{ t('settingsContent.knowledge.excelHelp') }}</small></label>
      </div>
    </details>
    <p>{{ t('settingsContent.knowledge.editHelp') }}</p>
    <p v-if="newIndex" role="status">{{ t('settingsContent.knowledge.newIndex') }}{{ form.source_mode === 'application' ? t('settingsContent.knowledge.reindexInfo') : t('settingsContent.knowledge.startScanInfo') }}{{ t('settingsContent.knowledge.keepOldIndex') }}</p>
    <p v-if="error" class="knowledge-error" role="alert">{{ appErrorMessage(error) }}</p>
    <div class="knowledge-actions"><ActionButton type="submit" variant="primary" :disabled="busy">{{ busy ? t('common.saving') : newIndex ? t('settingsContent.knowledge.saveNewIndex') : t('settingsContent.knowledge.saveLibrary') }}</ActionButton><ActionButton :disabled="busy" @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton></div>
  </form>
  <WebFolderPickerDialog :open="folderPickerOpen" :initial-path="form.folder" :title="t('settingsContent.knowledge.chooseSourceFolder')"
    @close="folderPickerOpen = false" @select="form.folder = $event; folderPickerOpen = false" @error="error = $event" />
</template>

<style scoped>
.knowledge-form { display: grid; gap: 12px; padding: 18px; border: 1px solid var(--border-medium, #334155); border-radius: 10px; background: var(--bg-secondary, #101827); min-width: 0; }
label { display: grid; gap: 6px; }
.knowledge-check { display: flex; align-items: center; gap: 8px; }
.knowledge-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(220px, 100%), 1fr)); gap: 12px; margin-top: 12px; }
.knowledge-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.knowledge-actions > .form-text-input { flex: 1; min-width: 180px; }
.knowledge-error { color: var(--danger, #f87171); overflow-wrap: anywhere; }
</style>
