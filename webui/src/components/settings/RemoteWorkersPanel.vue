<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { onUnmounted, ref } from 'vue'
import { listRemoteWorkers, type RegisteredRemoteWorker } from '../../remoteWorkerApi'
import { useVisibleInterval } from '../../utils/visibleInterval'
import ActionButton from '../ActionButton.vue'
import PeerWorkspaceButton from './PeerWorkspaceButton.vue'

const workers = ref<RegisteredRemoteWorker[]>([])
const error = ref('')
let disposed = false
const loading = ref(false)
async function load() {
  if (loading.value) return
  loading.value = true
  try {
    const result = await listRemoteWorkers()
    if (!disposed) { workers.value = result; error.value = '' }
  } catch (cause) { if (!disposed) error.value = String(cause) }
  finally { loading.value = false }
}
useVisibleInterval(() => { void load() }, 5000, { immediate: true })
onUnmounted(() => { disposed = true })
</script>
<template>
  <section class="remote-workers">
    <header>
      <div>
        <h4>{{ t('settingsContent.peer.remoteWorkers') }}</h4>
        <p class="remote-hint">{{ t('settingsContent.peer.remoteWorkersHelp') }}</p>
      </div>
      <ActionButton compact :disabled="loading" @click="load">{{ t('common.refresh') }}</ActionButton>
    </header>
    <p v-if="error" class="remote-hint" role="alert">{{ appErrorMessage(error) }}</p>
    <p v-if="!workers.length && !error" class="remote-empty" role="status">{{ loading ? t('settingsContent.peer.workersLoading') : t('settingsContent.peer.workersEmpty') }}</p>
    <article v-for="worker in workers" :key="worker.worker_id">
      <div class="worker-heading">
        <span><strong>{{ worker.display_name }}</strong> · {{ worker.online ? t('mobile.computerOnline') : t('mobile.computerOffline') }}</span>
        <PeerWorkspaceButton v-if="worker.host_kind === 'runtime' && worker.connection_kind !== 'direct' && worker.host_peer_id"
          :peer-id="worker.host_peer_id" :disabled="!worker.online">
          {{ t('settingsContent.peer.loadSharedBoard') }}
        </PeerWorkspaceButton>
      </div>
      <p>{{ worker.connection_kind === 'direct' ? t('settingsContent.peer.workerRegistered') : worker.connection_kind === 'lan' ? t('settingsContent.peer.workerLan') : t('settingsContent.peer.workerDiscovered') }} · {{ worker.host_kind }}</p>
      <p>{{ t('settingsContent.peer.defaultDirectory') }}{{ worker.workspace_path }}</p>
      <details><summary>{{ t('settingsContent.peer.deviceInfo') }}</summary><code>{{ worker.worker_id }}</code><p>{{ worker.capabilities.join('、') }}</p></details>
    </article>
  </section>
</template>
<style scoped>
.remote-workers {
  display: grid; gap: 10px; padding: 12px 16px; border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 12px; background: var(--bg-primary);
}
header { display: flex; gap: 12px; justify-content: space-between; align-items: start; }
header button { flex-shrink: 0; }
.worker-heading { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 12px; }
h4, p { margin: 0; }
.remote-hint, .remote-empty { color: var(--settings-muted, var(--text-secondary)); font-size: 13px; line-height: 1.55; }
.remote-hint { margin-top: 4px; }
.remote-empty, article { border-top: 1px solid var(--settings-line, var(--border-subtle)); padding-top: 10px; }
article { overflow-wrap: anywhere; }
article p { margin: 6px 0; font-size: 13px; }
code { overflow-wrap: anywhere; }
[role=alert] { color: var(--ui-danger-text, var(--accent-red)); }
</style>
