<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { remoteDirectories } from '../folderPickerApi'
import { t } from '../i18n'
import type { CronWorkspace } from '../nodeCronApi'
import ActionButton from './ActionButton.vue'
import WebFolderPickerDialog from './WebFolderPickerDialog.vue'

const props = defineProps<{ workerId: string | null; disabled: boolean }>()
const workspace = defineModel<CronWorkspace | null>({ required: true })
const open = ref(false)
const directoryAccess = computed(() => props.workerId ? remoteDirectories(props.workerId) : undefined)
const folder = computed(() => workspace.value?.worker_id === props.workerId ? workspace.value?.path : undefined)
watch(() => props.workerId, () => { open.value = false })

function select(path: string) {
  if (open.value && props.workerId !== null) workspace.value = { path, worker_id: props.workerId }
  open.value = false
}
</script>

<template>
  <div class="scheduled-folder" role="group" :aria-label="t('nodeCron.folder')">
    <ActionButton compact :disabled="disabled || workerId === null" @click="open = true">
      {{ t('nodeCron.chooseFolder') }}
    </ActionButton>
    <span v-if="folder" class="scheduled-path" :title="folder">{{ folder }}</span>
  </div>
  <WebFolderPickerDialog :open="open" :initial-path="folder" :directory-access="directoryAccess"
    :title="t('nodeCron.folder')" @close="open = false" @select="select" />
</template>

<style scoped>
.scheduled-folder { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; min-width: 0; max-width: 100%; }
.scheduled-path { min-width: 0; max-width: 20ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--text-secondary); font-size: 12px; }
</style>
