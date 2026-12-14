<script setup lang="ts">
import { t } from '../../i18n'

import { computed, onMounted, ref } from 'vue'
import { listRemoteWorkers, type RegisteredRemoteWorker } from '../../remoteWorkerApi'
import { remoteDirectories } from '../../folderPickerApi'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import WebFolderPickerDialog from '../WebFolderPickerDialog.vue'

const props = withDefaults(defineProps<{
  workerId?: string; workingPath?: string; operationPending?: boolean; operationError?: string; connectionReady?: boolean
}>(), { connectionReady: true })
const emit = defineEmits<{
  close: []
  disconnect: []
  select: [worker: RegisteredRemoteWorker, workingPath: string]
}>()
const workers = ref<RegisteredRemoteWorker[]>([])
const selected = ref('')
const path = ref(props.workingPath || '')
const loading = ref(false)
const error = ref('')
const unavailable = computed(() => props.operationPending || !props.connectionReady)
const folderOpen = ref(false)
const directoryAccess = computed(() => remoteDirectories(selected.value))
function selectDirectory(directory: string) {
  path.value = directory
  folderOpen.value = false
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    workers.value = await listRemoteWorkers()
    if (!selected.value && props.workerId) selected.value = props.workerId
  } catch (cause) {
    error.value = String(cause)
  } finally { loading.value = false }
}
function choose(worker: RegisteredRemoteWorker) {
  selected.value = worker.worker_id
  path.value = worker.worker_id === props.workerId && props.workingPath
    ? props.workingPath : worker.workspace_path
}
function confirm() {
  if (unavailable.value) return
  const worker = workers.value.find(item => item.worker_id === selected.value)
  if (worker?.online && path.value.trim()) emit('select', worker, path.value.trim())
}
onMounted(load)
</script>

<template>
  <Teleport to="body">
    <div class="remote-picker-overlay" @click.self="emit('close')" @keydown.esc="emit('close')">
      <section class="remote-picker" role="dialog" aria-modal="true" aria-labelledby="remote-picker-title">
        <header>
          <h2 id="remote-picker-title">{{ t('nodeUi.remotePickerTitle') }}</h2>
          <ActionButton compact :disabled="operationPending" @click="emit('close')">{{ t('nodeUi.close') }}</ActionButton>
        </header>
        <p>{{ t('nodeUi.remoteHelp') }}</p>
        <p v-if="error" role="alert">{{ error }}</p>
        <p v-if="operationError" role="alert">{{ operationError }}</p>
        <p v-if="loading" role="status">{{ t('nodeUi.loadingDevices') }}</p>
        <p v-else-if="!workers.length" role="status">{{ t('nodeUi.noDevices') }}</p>
        <div class="remote-picker-list">
          <button v-for="worker in workers" :key="worker.worker_id" type="button" class="remote-option"
            :aria-pressed="selected === worker.worker_id" :disabled="!worker.online || unavailable" @click="choose(worker)">
            <strong>{{ worker.display_name }}</strong>
            <span>{{ worker.online ? t('nodeUi.online') : t('nodeUi.offline') }} · {{ worker.host_kind === 'runtime' ? t('nodeUi.runtime') : t('nodeUi.remoteWorker') }} · {{ worker.connection_kind === 'direct' ? t('nodeUi.currentAgentPark') : worker.connection_kind === 'lan' ? t('nodeUi.lanDevice') : t('nodeUi.authDevice') }}</span>
            <span>{{ worker.workspace_path }}</span>
          </button>
        </div>
        <div class="remote-picker-directory">
          <label>{{ t('nodeUi.remoteDirectory') }}
            <FormTextInput v-model="path" :placeholder="t('nodeUi.remoteDirectoryPlaceholder')" :disabled="unavailable" />
          </label>
          <ActionButton :disabled="!selected || unavailable" @click="folderOpen = true">{{ t('nodeUi.browseRemote') }}</ActionButton>
        </div>
        <p v-if="workerId">{{ t('nodeUi.disconnectHelp') }}</p>
        <footer>
          <ActionButton :disabled="loading || unavailable" @click="load">{{ t('nodeUi.refresh') }}</ActionButton>
          <ActionButton v-if="workerId" class="disconnect" :disabled="unavailable" @click="emit('disconnect')">{{ t('nodeUi.disconnect') }}</ActionButton>
          <ActionButton variant="primary" :disabled="unavailable || !path.trim() || !workers.some(w => w.worker_id === selected && w.online)"
            @click="confirm">{{ t('nodeUi.connectDevice') }}</ActionButton>
        </footer>
      </section>
    </div>
  </Teleport>
  <WebFolderPickerDialog :open="folderOpen" :initial-path="path" :title="t('nodeUi.selectRemotePath')"
    :directory-access="directoryAccess" @close="folderOpen = false" @select="selectDirectory" />
</template>

<style scoped>
.remote-picker-overlay {
  position: fixed;
  inset: 0;
  z-index: 12000;
  display: grid;
  place-items: center;
  padding: 20px;
  background: var(--ui-dialog-backdrop);
}

.remote-picker {
  box-sizing: border-box;
  width: min(600px, 100%);
  max-height: 85dvh;
  overflow: auto;
  display: grid;
  gap: 14px;
  padding: 20px;
  border: 1px solid var(--ui-dialog-border);
  border-radius: var(--ui-dialog-radius);
  background: var(--ui-dialog-background);
  color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow);
  font-size: var(--desktop-control-size);
}

header, footer { display: flex; align-items: center; gap: 8px; }
header { justify-content: space-between; }
header > button { flex: none; white-space: nowrap; }
footer { flex-wrap: wrap; padding-top: 12px; border-top: 1px solid var(--ui-dialog-divider); }
footer > button:last-child { margin-inline-start: auto; }
h2 { margin: 0; font-size: var(--desktop-title-size); font-weight: var(--desktop-title-weight); }
p { margin: 0; color: var(--text-secondary); line-height: 1.5; }
[role='alert'] { color: var(--ui-danger-text); overflow-wrap: anywhere; }
.disconnect { --ui-button-text: var(--ui-danger-text); --ui-button-border: var(--ui-danger-border); }

.remote-picker-list { display: grid; gap: 8px; }
.remote-picker-list:empty { display: none; }
.remote-option {
  display: grid;
  gap: 4px;
  padding: 10px 12px;
  border: 1px solid var(--border-light);
  border-radius: var(--ui-control-radius);
  background: var(--bg-secondary);
  color: var(--text-primary);
  font: inherit;
  text-align: start;
  overflow-wrap: anywhere;
  cursor: pointer;
}
.remote-option:hover:not(:disabled):not([aria-pressed='true']) { background: var(--bg-hover); }
.remote-option[aria-pressed='true'] {
  border-color: var(--ui-selection-active-border, var(--border-medium));
  background: var(--ui-selection-active-background, var(--bg-active));
}
.remote-option:focus-visible { outline: 2px solid var(--ui-control-focus); outline-offset: 2px; }
.remote-option:disabled { cursor: default; opacity: .6; }
.remote-option strong { font-weight: 600; }
.remote-option span { font-size: var(--desktop-caption-size); color: var(--text-secondary); }

.remote-picker-directory { display: flex; align-items: end; flex-wrap: wrap; gap: 8px; }
.remote-picker-directory label { flex: 1 1 240px; min-width: 0; display: grid; gap: 6px; }
</style>
