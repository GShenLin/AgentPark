<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { listApplicationSources } from '../../knowledgeDepositApi'
import KnowledgeSourceDialog from '../KnowledgeSourceDialog.vue'
import ActionButton from '../ActionButton.vue'
const props = defineProps<{ libraryId: string }>()
const entries = ref<Array<{ id: string; title: string; created_at: string; pending: number }>>([])
const error = ref(''), sourceId = ref(''), busy = ref(false)
let disposed = false
async function load() {
  busy.value = true; error.value = ''
  try { const result = await listApplicationSources(props.libraryId); if (!disposed) entries.value = result.entries }
  catch (e) { if (!disposed) error.value = e instanceof Error ? e.message : String(e) }
  finally { if (!disposed) busy.value = false }
}
onMounted(load)
onBeforeUnmount(() => { disposed = true })
</script>
<template>
  <details><summary>{{ t('settingsContent.knowledge.savedSources') }}</summary>
    <ActionButton compact :disabled="busy" @click="load">{{ t('settingsContent.knowledge.refreshSources') }}</ActionButton>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p><p v-if="!busy && !entries.length">{{ t('settingsContent.knowledge.noSavedSources') }}</p>
    <ul><li v-for="entry in entries" :key="entry.id">{{ entry.title }} · {{ entry.created_at }}
      <span v-if="entry.pending"> {{ t('settingsContent.knowledge.awaitingIndex') }}</span>
      <ActionButton compact @click="sourceId = entry.id">{{ t('settingsContent.knowledge.viewSource') }}</ActionButton></li></ul>
    <small>{{ t('settingsContent.knowledge.recentSources') }}</small>
  </details>
  <KnowledgeSourceDialog v-if="sourceId" :library-id="libraryId" :entry-id="sourceId" @close="sourceId = ''" />
</template>
