<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { computed, ref } from 'vue'
import { getProviderPressure, type ProviderPressureDocument, type ProviderPressureEntry } from '../../settingsApi'
import { useVisibleInterval } from '../../utils/visibleInterval'
import ActionButton from '../ActionButton.vue'

const pressure = ref<ProviderPressureDocument | null>(null)
const loading = ref(false)
const error = ref('')

const providers = computed<ProviderPressureEntry[]>(() => {
  return (pressure.value?.providers || []).slice().sort((a, b) => {
    const loadDiff = (b.queued + b.in_flight) - (a.queued + a.in_flight)
    return loadDiff || a.provider_id.localeCompare(b.provider_id)
  })
})

function limitText(value: number | null | undefined) {
  return value == null ? '∞' : String(value)
}

function currentPeakText(current: number, peak: number) {
  return `${current} / ${Math.max(current, peak || 0)}`
}

function secondsText(value: number | null | undefined) {
  if (value == null) return '∞'
  if (value <= 0) return '0s'
  if (value < 1) return `${Math.round(value * 1000)}ms`
  return `${value.toFixed(1)}s`
}

function tokenText(value: number | null | undefined) {
  if (value == null) return '∞'
  return Math.max(0, value).toLocaleString()
}

function pressureClass(provider: ProviderPressureEntry) {
  if (provider.queued > 0) return 'queued'
  if (provider.in_flight > 0) return 'active'
  return ''
}

async function refreshPressure() {
  if (loading.value) return
  loading.value = true
  error.value = ''
  try {
    pressure.value = await getProviderPressure()
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    loading.value = false
  }
}

useVisibleInterval(refreshPressure, 1500, { immediate: true })
</script>

<template>
  <section class="pressure-panel">
    <div class="pressure-toolbar">
      <div class="pressure-title">
        <h2>{{ t('settingsDetail.providerPressure') }}</h2>
        <span>{{ t('settingsDetail.providerCount', { count: providers.length }) }}</span>
      </div>
      <ActionButton :disabled="loading" @click="refreshPressure">{{ t(loading ? 'settingsDetail.refreshing' : 'common.refresh') }}</ActionButton>
    </div>

    <div class="pressure-table-wrap">
      <table class="pressure-table">
        <thead>
          <tr>
            <th>{{ t('settingsDetail.provider') }}</th>
            <th>{{ t('settingsDetail.type') }}</th>
            <th>{{ t('settingsDetail.model') }}</th>
            <th>{{ t('settingsDetail.concurrency') }}</th>
            <th>{{ t('settingsDetail.queue') }}</th>
            <th>{{ t('settingsDetail.rpmUsage') }}</th>
            <th>{{ t('settingsDetail.interval') }}</th>
            <th>{{ t('settingsDetail.next') }}</th>
            <th>{{ t('settingsDetail.totalTpm') }}</th>
            <th>{{ t('settingsDetail.inputTpm') }}</th>
            <th>{{ t('settingsDetail.outputTpm') }}</th>
            <th>{{ t('settingsDetail.tpmNext') }}</th>
            <th>{{ t('settingsDetail.peak') }}</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="provider in providers" :key="provider.provider_id" :class="pressureClass(provider)">
            <td :data-label="t('settingsDetail.provider')" class="provider-id">{{ provider.provider_id }}</td>
            <td :data-label="t('settingsDetail.type')">{{ provider.type || '-' }}</td>
            <td :data-label="t('settingsDetail.model')" class="model-cell">{{ provider.model || '-' }}</td>
            <td :data-label="t('settingsDetail.concurrency')">{{ provider.in_flight }} / {{ limitText(provider.concurrency_limit) }}</td>
            <td :data-label="t('settingsDetail.queue')">{{ currentPeakText(provider.queued, provider.peak_queued) }}</td>
            <td :data-label="t('settingsDetail.rpmUsage')">{{ provider.rpm_used }} / {{ limitText(provider.rpm_limit) }}</td>
            <td :data-label="t('settingsDetail.interval')">{{ secondsText(provider.rpm_interval_sec) }}</td>
            <td :data-label="t('settingsDetail.next')">{{ secondsText(provider.rpm_next_available_in_sec) }}</td>
            <td :data-label="t('settingsDetail.totalTpm')">
              {{ tokenText(provider.tpm_used) }} / {{ tokenText(provider.tpm_limit) }}
              <small>{{ t('settingsDetail.remainingTokens', { count: tokenText(provider.tpm_remaining) }) }}</small>
            </td>
            <td :data-label="t('settingsDetail.inputTpm')">{{ tokenText(provider.input_tpm_used) }}</td>
            <td :data-label="t('settingsDetail.outputTpm')">{{ tokenText(provider.output_tpm_used) }}</td>
            <td :data-label="t('settingsDetail.tpmNext')">{{ secondsText(provider.tpm_next_available_in_sec) }}</td>
            <td :data-label="t('settingsDetail.peak')" class="peak-cell">
              <span>C {{ provider.peak_in_flight }}</span>
              <span>Q {{ provider.peak_queued }}</span>
              <span>R {{ provider.peak_rpm_used }}</span>
              <span>T {{ tokenText(provider.peak_tpm_used) }}</span>
              <span>TI {{ tokenText(provider.peak_input_tpm_used) }}</span>
              <span>TO {{ tokenText(provider.peak_output_tpm_used) }}</span>
            </td>
          </tr>
          <tr v-if="!providers.length && !loading">
            <td colspan="13" class="empty-cell">{{ t('settingsDetail.noProviders') }}</td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="error" class="pressure-error">{{ appErrorMessage(error) }}</div>
  </section>
</template>

<style scoped>
.pressure-panel {
  display: flex;
  flex-direction: column;
  gap: 12px;
  min-height: 0;
}

.pressure-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.pressure-title {
  display: flex;
  align-items: baseline;
  gap: 10px;
}

.pressure-title h2 {
  margin: 0;
  font-size: 18px;
  font-weight: 650;
}

.pressure-title span {
  color: var(--text-muted, #6b7280);
  font-size: 12px;
}

.pressure-table-wrap {
  overflow: auto;
  border: 1px solid var(--border, #d1d5db);
  border-radius: 8px;
}

.pressure-table {
  width: 100%;
  border-collapse: collapse;
  min-width: 1380px;
  font-size: 13px;
}

.pressure-table th,
.pressure-table td {
  padding: 10px 12px;
  border-bottom: 1px solid var(--border-subtle, #e5e7eb);
  text-align: left;
  white-space: nowrap;
}

.pressure-table th {
  background: var(--surface-subtle, #f9fafb);
  color: var(--text-muted, #6b7280);
  font-size: 12px;
  font-weight: 650;
}

.pressure-table tbody tr:last-child td {
  border-bottom: 0;
}

.pressure-table tr.active td {
  background: rgba(37, 99, 235, 0.06);
}

.pressure-table tr.queued td {
  background: rgba(217, 119, 6, 0.08);
}

.provider-id {
  font-weight: 650;
}

.model-cell {
  max-width: 260px;
  overflow: hidden;
  text-overflow: ellipsis;
}

.peak-cell {
  display: flex;
  gap: 8px;
}

.peak-cell span {
  color: var(--text-muted, #6b7280);
}

.pressure-table td small {
  display: block;
  margin-top: 2px;
  color: var(--text-muted, #6b7280);
  font-size: 11px;
}

.empty-cell {
  color: var(--text-muted, #6b7280);
  text-align: center;
}

.pressure-error {
  color: #b91c1c;
  font-size: 13px;
}
</style>

<style scoped>
@media (max-width: 960px) {
  .pressure-toolbar, .pressure-title { flex-wrap: wrap; }
  .pressure-table-wrap { overflow: visible; border: 0; }
  .pressure-table { display: block; min-width: 0; }
  .pressure-table thead { display: none; }
  .pressure-table tbody { display: grid; gap: 12px; }
  .pressure-table tr { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); border: 1px solid var(--border-light); border-radius: 10px; padding: 8px; }
  .pressure-table td { display: flex; flex-direction: column; gap: 4px; min-width: 0; max-width: none; white-space: normal; overflow-wrap: anywhere; }
  .pressure-table td::before { content: attr(data-label); font-size: 11px; color: var(--text-secondary); }
  .pressure-table .provider-id, .pressure-table .model-cell, .pressure-table .peak-cell, .pressure-table .empty-cell { grid-column: 1 / -1; }
}
</style>
