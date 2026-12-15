<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import SettingsDetailLayout from './SettingsDetailLayout.vue'
import { useSettingsDetail } from './settingsNavigation'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  getProviderLimits,
  type ProviderLimitDocument,
  type ProviderLimitChannelEntry,
  type ProviderLimitEntry,
  type ProviderLimitTestJob,
} from '../../settingsApi'
import { runProviderJob, type ProviderJobRequest } from './providerTestJobs'
import ProviderDiscoveryNote from './ProviderDiscoveryNote.vue'
import ActionButton from '../ActionButton.vue'
import SelectionButton from '../SelectionButton.vue'

const { detailOpen, openDetail, closeDetail } = useSettingsDetail()

const limits = ref<ProviderLimitDocument | null>(null)
const selectedProviderId = ref('')
const loading = ref(false)
const pending = ref<ProviderJobRequest | null>(null)
const waiting = ref(false)
const error = ref('')
const activeJob = ref<ProviderLimitTestJob | null>(null)
let disposed = false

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
const busy = computed(() => loading.value || pending.value !== null)
const refreshingSelected = computed(() => pending.value?.kind === 'model_refresh'
  && pending.value.providerIds?.includes(selectedProviderId.value))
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

function showLimits(next: ProviderLimitDocument) {
  limits.value = next
  if (!next.providers[selectedProviderId.value]) selectedProviderId.value = Object.keys(next.providers)[0] || ''
}

async function loadLimits() {
  loading.value = true
  error.value = ''
  try {
    showLimits(await getProviderLimits())
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    loading.value = false
  }
}

async function start(request: ProviderJobRequest) {
  if (busy.value) return
  pending.value = request
  error.value = ''
  try {
    const result = await runProviderJob(request, {
      interval: 1200,
      disposed: () => disposed,
      progress(job, snapshot) {
        activeJob.value = job
        waiting.value = snapshot === null
        if (snapshot) showLimits(snapshot)
      },
    })
    if (!result) return
    showLimits(result)
    if (request.kind === 'model_refresh' && request.providerIds?.some(id => !result.providers[id]?.model_discovery)) {
      error.value = t('provider.modelDiscoveryNoResult')
    }
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    activeJob.value = null
    pending.value = null
    waiting.value = false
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
onUnmounted(() => { disposed = true })
</script>

<template>
  <SettingsDetailLayout class="provider-test" :detail-open="detailOpen" @back="closeDetail">
    <template #list>
      <aside class="settings-split__side">
        <div class="test-actions">
          <ActionButton variant="primary" compact :disabled="busy" @click="start({kind: 'limit_test'})">
            {{ t(pending?.kind === 'limit_test' ? 'settingsDetail.testing' : 'settingsDetail.testAll') }}
          </ActionButton>
          <ActionButton compact :disabled="busy" @click="start({kind: 'model_refresh'})">
            {{ t(pending?.kind === 'model_refresh' && !pending.providerIds ? 'settingsDetail.getting' : 'settingsDetail.models') }}
          </ActionButton>
          <ActionButton compact :disabled="busy" @click="loadLimits">{{ t('settings.reload') }}</ActionButton>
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
                {{ t('settingsDetail.channelStatus', { status: providerStatusLabel(limits?.providers?.[providerId]) }) }}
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
        <ActionButton v-if="selectedProvider" compact :disabled="busy"
          @click="start({ kind: 'model_refresh', providerIds: [selectedProviderId] })">
          {{ t(refreshingSelected ? 'settingsDetail.gettingModels' : 'settingsDetail.refreshProviderModels') }}
        </ActionButton>
      </div>

      <div v-if="waiting" class="job-line" role="status">{{ t('settingsDetail.modelRefreshWaiting') }}</div>
      <div v-else-if="progressLine" class="job-line" role="status">
        <strong>{{ progressLine.label }}</strong>
        <span>{{ progressLine.index }} / {{ progressLine.total }}</span>
        <span>{{ progressLine.providerId }}</span>
      </div>

      <template v-if="selectedProvider">
        <div class="status-line" :class="providerState(selectedProvider)">
          <strong>{{ t('settingsDetail.channelTest') }} · {{ providerStatusLabel(selectedProvider) }}</strong>
          <span>{{ selectedProvider.type }} / {{ selectedProvider.model }}</span>
          <span v-if="selectedProvider.tested_at" class="generated-at">{{ selectedProvider.tested_at }}</span>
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
              <div v-if="channelResult.result.tested_at">
                <span>{{ t('settingsDetail.channelTestTime') }}</span>
                <code>{{ channelResult.result.tested_at }}</code>
              </div>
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
            <code :class="{ 'query-error': !selectedProvider.model_discovery.supported }">
              {{ t(selectedProvider.model_discovery.supported ? 'settingsDetail.succeeded' : 'settingsDetail.failed') }}
              <template v-if="selectedProvider.model_discovery.tested_at"> · {{ selectedProvider.model_discovery.tested_at }}</template>
            </code>
          </div>
          <div v-if="selectedProvider.model_discovery.endpoint">
            <span>{{ t('settingsDetail.endpoint') }}</span>
            <code>{{ selectedProvider.model_discovery.endpoint }}</code>
          </div>
          <div v-if="selectedProvider.model_discovery.reason">
            <span>{{ t('settingsDetail.reason') }}</span>
            <code>{{ selectedProvider.model_discovery.reason }}</code>
          </div>
          <ProviderDiscoveryNote :discovery="selectedProvider.model_discovery" />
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

      <div v-else-if="busy" class="empty-detail">{{ t('common.loading') }}</div>
      <div v-else class="empty-detail">{{ t('settingsDetail.noProviderSelected') }}</div>

      <div v-if="error" class="settings-error">{{ appErrorMessage(error) }}</div>
    </section>
  </SettingsDetailLayout>
</template>

<style scoped src="./ProviderTestSettingsPanel.css"></style>
