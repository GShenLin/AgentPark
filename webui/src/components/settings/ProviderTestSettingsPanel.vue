<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import SettingsDetailLayout from './SettingsDetailLayout.vue'
import { useSettingsDetail } from './settingsNavigation'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  getProviderLimitTestJob,
  getProviderLimits,
  startProviderLimitTests,
  startProviderModelDiscovery,
  type ProviderLimitDocument,
  type ProviderLimitChannelEntry,
  type ProviderLimitEntry,
  type ProviderLimitTestJob,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import SelectionButton from '../SelectionButton.vue'

const { detailOpen, openDetail, closeDetail } = useSettingsDetail()

const limits = ref<ProviderLimitDocument | null>(null)
const selectedProviderId = ref('')
const loading = ref(false)
const testing = ref(false)
const modelRefreshing = ref(false)
const error = ref('')
const activeJob = ref<ProviderLimitTestJob | null>(null)
let pollTimer: number | null = null

const providerIds = computed(() => Object.keys(limits.value?.providers || {}))
const selectedProvider = computed<ProviderLimitEntry | null>(() => {
  return limits.value?.providers?.[selectedProviderId.value] || null
})
const selectedModelIds = computed(() => selectedProvider.value?.available_model_ids || [])
const selectedChannelResults = computed<Array<{ channel: string; result: ProviderLimitChannelEntry }>>(() => {
  const provider = selectedProvider.value
  if (!provider) return []
  const channels = provider.channels || {}
  const entries = Object.entries(channels)
  if (entries.length) {
    return entries.map(([channel, result]) => ({ channel, result }))
  }
  return [{ channel: provider.test_channel || 'native', result: provider }]
})
const jobRunning = computed(() => activeJob.value?.status === 'running')
const progressLine = computed(() => {
  if (activeJob.value?.status === 'running') {
    const isModelRefresh = activeJob.value.kind === 'model_refresh'
    return {
      label: isModelRefresh ? t('settingsDetail.gettingModels') : t('settingsDetail.testing'),
      index: activeJob.value.index || 0,
      total: activeJob.value.total || 0,
      providerId: activeJob.value.provider_id || '',
    }
  }
  if (limits.value?.model_refresh_status === 'running') {
    return {
      label: t('settingsDetail.gettingModels'),
      index: limits.value.model_refresh_completed_providers || 0,
      total: limits.value.model_refresh_total_providers || 0,
      providerId: limits.value.model_refresh_current_provider_id || '',
    }
  }
  if (limits.value?.status === 'running') {
    return {
      label: t('settingsDetail.limitSnapshot'),
      index: limits.value.completed_providers || 0,
      total: limits.value.total_providers || 0,
      providerId: limits.value.current_provider_id || '',
    }
  }
  return null
})

function resultRows(values: ProviderLimitChannelEntry['unsupported'] | ProviderLimitChannelEntry['inconclusive'] | undefined) {
  const rows: Array<{ key: string; value: string }> = []
  for (const [key, value] of Object.entries(values || {})) {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      for (const [childKey, childValue] of Object.entries(value as Record<string, string>)) {
        rows.push({ key: `${key}.${childKey}`, value: String(childValue || t('settingsDetail.unsupported')) })
      }
    } else {
      rows.push({ key, value: String(value || t('settingsDetail.unsupported')) })
    }
  }
  return rows
}

function updateRunningFlags(job: ProviderLimitTestJob | null) {
  const running = job?.status === 'running'
  testing.value = running && job?.kind !== 'model_refresh'
  modelRefreshing.value = running && job?.kind === 'model_refresh'
}

async function loadLimits() {
  loading.value = true
  error.value = ''
  try {
    const next = await getProviderLimits()
    limits.value = next
    if (!selectedProviderId.value || !next.providers?.[selectedProviderId.value]) {
      selectedProviderId.value = Object.keys(next.providers || {})[0] || ''
    }
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    loading.value = false
  }
}

async function startTesting() {
  testing.value = true
  modelRefreshing.value = false
  error.value = ''
  try {
    const response = await startProviderLimitTests()
    activeJob.value = response.job
    limits.value = response.result
    updateRunningFlags(response.job)
    if (!selectedProviderId.value || !response.result.providers?.[selectedProviderId.value]) {
      selectedProviderId.value = Object.keys(response.result.providers || {})[0] || ''
    }
    if (response.job.status !== 'running') {
      testing.value = false
      return
    }
    schedulePoll()
  } catch (e: any) {
    error.value = String(e?.message || e)
    updateRunningFlags(null)
    clearPoll()
  }
}

async function startModelDiscovery() {
  modelRefreshing.value = true
  testing.value = false
  error.value = ''
  try {
    const response = await startProviderModelDiscovery()
    activeJob.value = response.job
    limits.value = response.result
    updateRunningFlags(response.job)
    if (!selectedProviderId.value || !response.result.providers?.[selectedProviderId.value]) {
      selectedProviderId.value = Object.keys(response.result.providers || {})[0] || ''
    }
    if (response.job.status !== 'running') return
    schedulePoll()
  } catch (e: any) {
    error.value = String(e?.message || e)
    updateRunningFlags(null)
    clearPoll()
  }
}

async function pollJob() {
  const jobId = activeJob.value?.job_id || ''
  if (!jobId) {
    updateRunningFlags(null)
    return
  }
  try {
    const response = await getProviderLimitTestJob(jobId)
    activeJob.value = response.job
    limits.value = response.result
    if (!response.result.providers[selectedProviderId.value]) {
      selectedProviderId.value = Object.keys(response.result.providers)[0] || ''
    }
    updateRunningFlags(response.job)
    if (response.job.status === 'running') {
      schedulePoll()
      return
    }
    if (response.job.status === 'failed') {
      error.value = response.job.error || t('settingsDetail.providerTestFailed')
    }
  } catch (e: any) {
    error.value = String(e?.message || e)
    activeJob.value = {
      ...(activeJob.value || { job_id: jobId }),
      status: 'failed',
      error: error.value,
    }
    updateRunningFlags(activeJob.value)
  } finally {
    if (activeJob.value?.status !== 'running') {
      clearPoll()
    }
  }
}

function schedulePoll() {
  clearPoll()
  pollTimer = window.setTimeout(() => {
    pollTimer = null
    void pollJob()
  }, 1200)
}

function clearPoll() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer)
    pollTimer = null
  }
}

function providerState(provider: ProviderLimitEntry | undefined) {
  if (provider?.accessible === true) return 'ok'
  if (provider?.accessible === false) return 'bad'
  return 'untested'
}

function providerStatusLabel(provider: ProviderLimitEntry | undefined) {
  if (provider?.accessible === true) return t('settingsDetail.accessible')
  if (provider?.accessible === false) return t('settingsDetail.unavailable')
  return t('settingsDetail.untested')
}

function testChannelLabel(channel: string | undefined) {
  if (channel === 'responses') return 'Responses API'
  if (channel === 'chat_completions') return 'Chat Completions'
  if (channel === 'messages') return 'Messages API'
  if (channel === 'generate_content') return 'Generate Content'
  if (channel === 'native') return 'Native API'
  return channel || 'Native API'
}

onMounted(loadLimits)
onUnmounted(clearPoll)
</script>

<template>
  <SettingsDetailLayout class="provider-test" :detail-open="detailOpen" @back="closeDetail">
    <template #list>
      <aside class="settings-split__side">
        <div class="test-actions">
          <ActionButton variant="primary" compact :disabled="jobRunning || loading" @click="startTesting">
            {{ t(testing ? 'settingsDetail.testing' : 'settingsDetail.testAll') }}
          </ActionButton>
          <ActionButton compact :disabled="jobRunning || loading" @click="startModelDiscovery">
            {{ t(modelRefreshing ? 'settingsDetail.getting' : 'settingsDetail.models') }}
          </ActionButton>
          <ActionButton compact :disabled="loading" @click="loadLimits">{{ t('settings.reload') }}</ActionButton>
        </div>

        <div class="settings-split__items">
          <SelectionButton
            v-for="providerId in providerIds"
            :key="providerId"
            stacked
            class="settings-list-item"
            :active="selectedProviderId === providerId"
            @click="selectedProviderId = providerId; openDetail()"
          >
            <span class="provider-item-head">
              <span class="provider-name" :title="providerId">{{ providerId }}</span>
              <span class="provider-health" :class="providerState(limits?.providers?.[providerId])">
                <span class="provider-health-dot" aria-hidden="true"></span>
                {{ providerStatusLabel(limits?.providers?.[providerId]) }}
              </span>
            </span>
            <template #detail>
              <span class="provider-meta">
                <span
                  v-if="limits?.providers?.[providerId]?.type"
                  class="provider-type"
                  :title="limits?.providers?.[providerId]?.type"
                >
                  {{ limits?.providers?.[providerId]?.type }}
                </span>
                <span
                  v-if="limits?.providers?.[providerId]?.model"
                  class="provider-model"
                  :title="limits?.providers?.[providerId]?.model"
                >
                  {{ limits?.providers?.[providerId]?.model }}
                </span>
                <span
                  v-if="!limits?.providers?.[providerId]?.type && !limits?.providers?.[providerId]?.model"
                  class="provider-model"
                >
                  {{ t('settingsDetail.noProviderMetadata') }}
                </span>
              </span>
          </template>
        </SelectionButton>

        <div v-if="!providerIds.length && !loading" class="empty-list">{{ t('settingsDetail.noConfiguredProviders') }}</div>
      </div>
    </aside>
    </template>

    <section class="provider-detail settings-split__detail">
      <div class="detail-head">
        <div>
          <h2>{{ selectedProviderId || t('settingsDetail.limitSnapshot') }}</h2>
          <span>{{ limits?.path || '' }}</span>
        </div>
        <div v-if="limits?.generated_at" class="generated-at">{{ limits.generated_at }}</div>
      </div>

      <div v-if="progressLine" class="job-line">
        <strong>{{ progressLine.label }}</strong>
        <span>{{ progressLine.index }} / {{ progressLine.total }}</span>
        <span>{{ progressLine.providerId }}</span>
      </div>

      <template v-if="selectedProvider">
        <div class="status-line" :class="providerState(selectedProvider)">
          <strong>{{ providerStatusLabel(selectedProvider) }}</strong>
          <span>{{ selectedProvider.type }} / {{ selectedProvider.model }}</span>
        </div>

        <div class="channel-results">
          <article
            v-for="channelResult in selectedChannelResults"
            :key="channelResult.channel"
            class="channel-result"
            :class="providerState(channelResult.result)"
          >
            <div class="channel-result-head">
              <strong>{{ testChannelLabel(channelResult.channel) }}</strong>
              <span>{{ providerStatusLabel(channelResult.result) }}</span>
            </div>
            <div class="channel-summary">
              <div v-if="channelResult.result.test_endpoint">
                <span>{{ t('settingsDetail.endpoint') }}</span>
                <code>{{ channelResult.result.test_endpoint }}</code>
              </div>
              <div v-if="channelResult.result.access_error">
                <span>{{ t('settingsDetail.accessError') }}</span>
                <code>{{ appErrorMessage(channelResult.result.access_error) }}</code>
              </div>
            </div>
            <div v-if="resultRows(channelResult.result.unsupported).length" class="channel-unsupported">
              <strong>{{ t('settingsDetail.unsupported') }}</strong>
              <div
                v-for="row in resultRows(channelResult.result.unsupported)"
                :key="row.key"
                class="unsupported-row"
              >
                <div class="limit-key">{{ row.key }}</div>
                <div class="limit-value">{{ row.value }}</div>
              </div>
            </div>
            <div v-if="resultRows(channelResult.result.inconclusive).length" class="channel-unsupported">
              <strong>{{ t('settingsDetail.inconclusive') }}</strong>
              <div
                v-for="row in resultRows(channelResult.result.inconclusive)"
                :key="row.key"
                class="unsupported-row"
              >
                <div class="limit-key">{{ row.key }}</div>
                <div class="limit-value">{{ row.value }}</div>
              </div>
            </div>
            <div
              v-if="!resultRows(channelResult.result.unsupported).length && !resultRows(channelResult.result.inconclusive).length"
              class="all-supported"
            >
              {{ t('settingsDetail.noUnsupportedAttributes') }}
            </div>
          </article>
        </div>

        <div v-if="selectedProvider.model_discovery" class="channel-summary">
          <div>
            <span>{{ t('settingsDetail.modelQuery') }}</span>
            <code>{{ t(selectedProvider.model_discovery.supported ? 'settingsDetail.succeeded' : 'settingsDetail.failed') }} · {{ selectedProvider.model_discovery.tested_at || '' }}</code>
          </div>
          <div v-if="selectedProvider.model_discovery.endpoint">
            <span>{{ t('settingsDetail.endpoint') }}</span>
            <code>{{ selectedProvider.model_discovery.endpoint }}</code>
          </div>
          <div v-if="selectedProvider.model_discovery.reason">
            <span>{{ t('settingsDetail.reason') }}</span>
            <code>{{ selectedProvider.model_discovery.reason }}</code>
          </div>
        </div>

        <div v-if="selectedModelIds.length" class="model-list">
          <div class="model-list-head">
            <strong>{{ t('settingsDetail.models') }}</strong>
            <span>{{ selectedModelIds.length }}</span>
          </div>
          <div class="model-grid">
            <span v-for="modelId in selectedModelIds" :key="modelId">{{ modelId }}</span>
          </div>
        </div>

      </template>

      <div v-else-if="loading || testing" class="empty-detail">{{ t('common.loading') }}</div>
      <div v-else class="empty-detail">{{ t('settingsDetail.noProviderSelected') }}</div>

      <div v-if="error" class="settings-error">{{ appErrorMessage(error) }}</div>
    </section>
  </SettingsDetailLayout>
</template>

<style scoped src="./ProviderTestSettingsPanel.css"></style>
