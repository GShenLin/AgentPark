<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { computed, ref, watch } from 'vue'
import ActionButton from '../ActionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import { mergeKnowledge, type KnowledgeLibrary, type KnowledgeMergePreview } from '../../knowledgeApi'

const props = defineProps<{ libraries: KnowledgeLibrary[] }>()
const emit = defineEmits<{ merged: []; cancel: [] }>()
const sourceIds = ref<string[]>([]), targetId = ref(''), busy = ref(false), error = ref('')
const preview = ref<KnowledgeMergePreview | null>(null)
const targets = computed(() => props.libraries.filter(item => !sourceIds.value.includes(item.id)))
watch([sourceIds, targetId], () => { preview.value = null; error.value = '' })
function select(id: string, checked: boolean) {
  sourceIds.value = checked ? [...sourceIds.value, id] : sourceIds.value.filter(value => value !== id)
  if (sourceIds.value.includes(targetId.value)) targetId.value = ''
}
async function run(commit = false) {
  busy.value = true; error.value = ''
  try {
    const result = await mergeKnowledge(sourceIds.value, targetId.value, commit ? preview.value!.revision : undefined)
    if (commit) emit('merged')
    else preview.value = result
  } catch (e) { error.value = e instanceof Error ? e.message : String(e); preview.value = null }
  finally { busy.value = false }
}
</script>

<template>
  <section class="merge-form" :aria-label="t('settingsContent.knowledge.merge')">
    <h3>{{ t('settingsContent.knowledge.merge') }}</h3>
    <p>{{ t('settingsContent.knowledge.mergeHelp') }}</p>
    <p>{{ t('settingsContent.knowledge.dedupeHelp') }}</p>
    <fieldset :disabled="busy"><legend>{{ t('settingsContent.knowledge.sourcesMulti') }}</legend>
      <label v-for="item in libraries" :key="item.id"><FormCheckbox :model-value="sourceIds.includes(item.id)" @update:model-value="select(item.id, $event)" />{{ item.name }}</label>
    </fieldset>
    <label>{{ t('settingsContent.knowledge.destination') }}<FormSelect v-model="targetId" :disabled="busy"><option value="" disabled>{{ t('settingsContent.knowledge.selectDestination') }}</option>
      <option v-for="item in targets" :key="item.id" :value="item.id">{{ item.name }}</option>
    </FormSelect></label>
    <p v-if="preview" role="status">{{ t('settingsContent.knowledge.mergePreview', {
      new_messages: preview.new_messages, new_files: preview.new_files,
      duplicate_messages: preview.duplicate_messages, duplicate_files: preview.duplicate_files,
    }) }}</p>
    <p v-if="preview && !preview.index_configured">{{ t('settingsContent.knowledge.keywordAfterMerge') }}</p>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <div class="actions">
      <ActionButton :disabled="busy || !sourceIds.length || !targetId" @click="run()">{{ busy ? t('settingsContent.skills.processing') : '预览合并' }}</ActionButton>
      <ActionButton v-if="preview" variant="primary" :disabled="busy" @click="run(true)">{{ t('settingsContent.knowledge.confirmMerge') }}</ActionButton>
      <ActionButton :disabled="busy" @click="emit('cancel')">{{ t('common.cancel') }}</ActionButton>
    </div>
  </section>
</template>

<style scoped>
.merge-form { display: grid; gap: 12px; padding: 18px; border: 1px solid var(--border-medium); border-radius: 10px; }
fieldset { display: grid; gap: 8px; max-height: 240px; overflow: auto; }
fieldset label, .actions { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
[role=alert] { color: var(--danger, #f87171); }
</style>
