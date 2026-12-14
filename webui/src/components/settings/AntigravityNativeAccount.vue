<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { getActiveApiBase, requestApiJson } from '../../api'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { getAntigravityUsage, type AntigravityUsageResult } from '../../nativeAccountApi'
import ActionButton from '../ActionButton.vue'
import ProviderAccountPanel from './ProviderAccountPanel.vue'
import type { ProviderAccountActions } from './providerAccountPanel'

type Status = {
  credentialPresent: boolean; email: string | null; accounts: { id: string; email: string }[]
  activeAccountId: string | null; loginRunning: boolean; loginError: string | null
}
type Action = 'status' | 'login' | 'sync-local' | 'import-local' | `accounts/${string}`
const status = ref<Status | null>(null)
const busy = ref(false)
const disabled = computed(() => busy.value || !status.value || status.value.loginRunning)
const error = ref('')
const message = ref('')
const usage = ref<AntigravityUsageResult | null>(null)
const usageBusy = ref(false)
const usageError = ref('')
let closed = false
let timer: ReturnType<typeof setTimeout> | undefined
let usageAbort: AbortController | null = null

async function run(action: Action, method: 'GET' | 'POST' | 'DELETE', success?: string) {
  if (closed || busy.value) return
  clearTimeout(timer)
  busy.value = true
  error.value = message.value = ''
  try {
    const next = await requestApiJson(getActiveApiBase(), `/api/harness-auth/antigravity/${action}`, { method, cache: 'no-store' }) as Status
    if (closed) return
    status.value = next
    if (success) message.value = t(success)
    if (next.loginRunning) timer = setTimeout(() => void refresh(), 2000)
  } catch (cause) {
    if (!closed) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}

async function queryUsage() {
  if (closed || usageBusy.value) return
  usageAbort?.abort()
  const controller = new AbortController()
  usageAbort = controller
  usageBusy.value = true
  usageError.value = ''
  try {
    const result = await getAntigravityUsage(controller.signal)
    if (!closed && !controller.signal.aborted) {
      usage.value = result
    }
  } catch (cause) {
    if (!closed && !controller.signal.aborted) {
      usageError.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (!closed && usageAbort === controller) {
      usageBusy.value = false
    }
  }
}

function formatReset(value: string | null) {
  if (!value) return ''
  const numeric = Number(value)
  if (Number.isFinite(numeric) && numeric > 1_000_000_000) {
    const ms = numeric > 1e12 ? numeric : numeric * 1000
    return new Date(ms).toLocaleString()
  }
  const parsed = Date.parse(value)
  return Number.isNaN(parsed) ? value : new Date(parsed).toLocaleString()
}

const refresh = () => run('status', 'GET')
onMounted(refresh)
onBeforeUnmount(() => {
  closed = true
  clearTimeout(timer)
  usageAbort?.abort()
})

const actions = computed<ProviderAccountActions>(() => ({
  add: { label: t('settingsDetail.addOAuthAccount'), run: () => run('login', 'POST') },
  sync: { label: t('settingsDetail.agySync'), run: () => run('sync-local', 'POST', 'settingsDetail.agySynced') },
  importLocal: { label: t('settingsDetail.agyImport'), run: () => run('import-local', 'POST', 'settingsDetail.agyImported') },
}))
const rows = computed(() => (status.value?.accounts ?? []).map(account => {
  const selected = account.id === status.value?.activeAccountId
  return { id: account.id, label: account.email, selected,
    description: selected ? `OAuth · ${t('settingsDetail.agyCurrent')}` : 'OAuth' }
}))
</script>

<template>
  <ProviderAccountPanel
    :title="t('settingsDetail.agyAccount')" :actions="actions" :rows="rows" :disabled="disabled"
    :summary="status ? (status.credentialPresent ? status.email || t('settingsDetail.agyNoEmail') : t('settingsDetail.agyNoAccount')) : undefined"
    :hint="t('settingsDetail.agyScope')" :message="status?.loginRunning ? t('settingsDetail.agyWaiting') : message"
    :error="error || status?.loginError"
    :select="id => run(`accounts/${id}/activate`, 'POST')" :remove="id => run(`accounts/${id}`, 'DELETE')"
  >
    <template #recovery><ActionButton :disabled="busy" @click="refresh">{{ t('settingsDetail.agyRefresh') }}</ActionButton></template>
    <template #details>
      <div class="agy-usage-panel">
        <div class="agy-usage-head">
          <strong>{{ t('settingsDetail.nativeUsageTitle') }}</strong>
          <ActionButton compact type="button" :disabled="usageBusy || busy" @click="queryUsage">
            {{ usageBusy ? t('settingsContent.quota.checking') : t('settingsDetail.nativeQueryUsage') }}
          </ActionButton>
        </div>
        <small v-if="!usage && !usageError && !usageBusy" class="agy-usage-hint">
          {{ t('settingsDetail.agyUsageHint') }}
        </small>
        <small v-if="usageError" class="agy-usage-error" role="status">{{ appErrorMessage(usageError) }}</small>
        <div v-if="usage" class="agy-usage-body">
          <div class="agy-usage-meta">
            <span v-if="usage.tier">{{ t('settingsDetail.nativePlan') }}: <strong>{{ usage.tier }}</strong></span>
            <span v-if="usage.email">{{ usage.email }}</span>
            <small>{{ t('settingsContent.quota.lastChecked') }} {{ new Date(usage.checkedAt * 1000).toLocaleString() }}</small>
          </div>
          <ul v-if="usage.items.length" class="agy-usage-list">
            <li v-for="(item, idx) in usage.items" :key="`${item.label}-${idx}`">
              <span class="agy-usage-label">{{ item.label }}</span>
              <span v-if="item.remainingPercent !== null">
                {{ t('settingsContent.quota.remaining') }} {{ item.remainingPercent }}%
              </span>
              <small v-if="item.resetAt">
                · {{ formatReset(item.resetAt) }} {{ t('settingsContent.quota.resets') }}
              </small>
              <small v-if="item.detail">· {{ item.detail }}</small>
            </li>
          </ul>
          <details class="agy-usage-raw">
            <summary>{{ t('settingsDetail.nativeRawUsage') }}</summary>
            <pre>{{ JSON.stringify(usage.raw, null, 2) }}</pre>
          </details>
        </div>
      </div>
    </template>
  </ProviderAccountPanel>
</template>

<style scoped>
.agy-usage-panel {
  display: grid;
  flex: 1 0 100%;
  gap: 8px;
}

.agy-usage-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}

.agy-usage-hint {
  color: var(--settings-muted, var(--text-secondary));
}

.agy-usage-error {
  color: var(--accent-red);
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.agy-usage-body {
  display: grid;
  gap: 8px;
}

.agy-usage-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 12px;
}

.agy-usage-list {
  display: grid;
  gap: 4px;
  margin: 0;
  padding-inline-start: 18px;
}

.agy-usage-label {
  font-weight: 600;
  margin-inline-end: 6px;
}

.agy-usage-raw summary {
  cursor: pointer;
  color: var(--settings-muted, var(--text-secondary));
}

.agy-usage-raw pre {
  margin: 6px 0 0;
  padding: 8px;
  border-radius: 6px;
  background: var(--bg-secondary);
  font-size: 11px;
  overflow: auto;
  max-height: 220px;
}
</style>
