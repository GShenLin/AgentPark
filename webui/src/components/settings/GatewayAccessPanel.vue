<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { onMounted, ref } from 'vue'
import { getGatewayAccess, type GatewayAccessRequest } from '../../gatewayApi'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'

const requests = ref<GatewayAccessRequest[]>([])
const loading = ref(false)
const error = ref('')

async function load() {
  loading.value = true
  error.value = ''
  try {
    requests.value = (await getGatewayAccess()).requests
  } catch (e: unknown) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

function outcome(request: GatewayAccessRequest) {
  if (request.event === 'request_completed' || request.event === 'stream_completed') return 'success'
  if (request.event === 'client_disconnected') return 'disconnected'
  if (request.event === 'request_failed' || request.event === 'stream_failed' || request.event === 'stream_error_event' || request.event === 'request_rejected') return 'failed'
  return 'unfinished'
}

onMounted(load)
</script>

<template>
  <section class="access-panel">
    <header>
      <div>
        <h2>{{ t('gateway.accessTitle') }}</h2>
        <p>{{ t('gateway.accessHelp') }}</p>
      </div>
      <ActionButton compact :disabled="loading" @click="load">{{ t('settings.reload') }}</ActionButton>
    </header>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
    <p v-else-if="!requests.length && !loading">{{ t('gateway.accessEmpty') }}</p>
    <div v-if="requests.length" class="access-table">
      <table>
        <thead>
          <tr>
            <th>{{ t('gateway.accessTime') }}</th>
            <th>{{ t('gateway.accessClient') }}</th>
            <th>{{ t('gateway.accessRoute') }}</th>
            <th>{{ t('gateway.accessResult') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="request in requests" :key="request.requestId">
            <td>
              {{ new Date(request.timestamp).toLocaleString() }}
              <small v-if="request.durationMs !== null">{{ request.durationMs }} ms</small>
            </td>
            <td>
              {{ request.keyName || '—' }}
              <small>{{ [request.clientIp, request.keyId].filter(Boolean).join(' · ') }}</small>
            </td>
            <td>
              {{ request.method }} {{ request.path }}
              <small>{{ [request.publicModel, request.providerId || request.assignedProviderId].filter(Boolean).join(' · ') }}</small>
              <details v-if="request.requestParameters && Object.keys(request.requestParameters).length">
                <summary>{{ t('gateway.accessParameters') }}</summary>
                <pre>{{ JSON.stringify(request.requestParameters, null, 2) }}</pre>
              </details>
            </td>
            <td>
              <strong :class="outcome(request)">{{ t('gateway.access.' + outcome(request)) }}</strong>
              <span v-if="request.status"> · HTTP {{ request.status }}</span>
              <small v-if="request.reason">{{ t('gateway.access.' + request.reason) }}</small>
              <details v-if="request.upstreamStreamError">
                <summary>{{ t('gateway.accessStreamError') }} · {{ request.upstreamStreamError.code || request.upstreamStreamError.incompleteReason || request.upstreamStreamError.eventType }}</summary>
                <pre>{{ JSON.stringify(request.upstreamStreamError, null, 2) }}</pre>
              </details>
              <small><code>{{ request.requestId }}</code></small>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </section>
</template>

<style scoped>
.access-panel { padding: 16px; border: 1px solid var(--border-color, #303846); border-radius: 10px; background: var(--panel-bg, rgba(17, 24, 39, .55)); min-width: 0; }
header { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-bottom: 12px; }
h2 { margin: 0 0 4px; font-size: 16px; }
p, small { margin: 0; color: var(--text-muted, #94a3b8); font-size: 12px; }
.access-table { max-height: 380px; overflow: auto; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
td, th { padding: 8px; border-bottom: 1px solid var(--border-color, #303846); text-align: left; vertical-align: top; overflow-wrap: anywhere; }
small { display: block; margin-top: 3px; }
details { margin-top: 4px; font-size: 12px; }
summary { cursor: pointer; }
pre { margin: 4px 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.success { color: var(--accent-green); }
.failed, .disconnected { color: var(--ui-danger-text); }
</style>
