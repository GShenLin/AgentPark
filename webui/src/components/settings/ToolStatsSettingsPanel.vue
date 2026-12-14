<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import SettingsDetailLayout from './SettingsDetailLayout.vue'
import { useSettingsDetail } from './settingsNavigation'
import { computed, onMounted, ref } from 'vue'
import {
  clearToolStats,
  clearLongTermMemory,
  getToolStats,
  type ToolCallStatRecord,
  type ToolStatsDocument,
  type ToolStatsProviderSummary,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import SelectionButton from '../SelectionButton.vue'
import DangerButton from '../DangerButton.vue'
import FormSelect from '../FormSelect.vue'
import ToolFailurePatternsPanel from './ToolFailurePatternsPanel.vue'
import TurnStatsPanel from './TurnStatsPanel.vue'
import {
  callKey,
  failureReason,
  formatStructuredValue,
  invocationLabel,
  invocationText,
  shortText,
  statusLabel,
} from './toolStatsFormatting'

const { detailOpen, openDetail, closeDetail } = useSettingsDetail()

const stats = ref<ToolStatsDocument | null>(null)
const selectedProviderId = ref('')
const selectedCallKey = ref('')
const scopeGraphId = ref('')
const scopeHours = ref(0)
const loading = ref(false)
const clearing = ref(false)
const clearingLongTermMemory = ref(false)
const error = ref('')
const operationStatus = ref('')

const providerOptions = computed(() => {
  const ids = new Set([
    ...Object.keys(stats.value?.summary?.providers || {}),
    ...Object.keys(stats.value?.turn_stats?.providers || {}),
  ])
  return Array.from(ids).map((providerId) => {
    const toolStats = stats.value?.summary?.providers?.[providerId]
    const turnStats = stats.value?.turn_stats?.providers?.[providerId]
    return {
      provider_id: providerId,
      success: toolStats?.success || 0,
      total: toolStats?.total || 0,
      turn_count: turnStats?.turn_count || 0,
      usage_turn_count: turnStats?.usage_turn_count || 0,
      missing_usage_turn_count: turnStats?.missing_usage_turn_count || 0,
      model_turn_count: turnStats?.model_turn_count || 0,
      usage_model_turn_count: turnStats?.usage_model_turn_count || 0,
    }
  }).sort((a, b) => b.total - a.total || b.turn_count - a.turn_count || a.provider_id.localeCompare(b.provider_id))
})

const selectedProvider = computed<ToolStatsProviderSummary | null>(() => {
  return stats.value?.summary?.providers?.[selectedProviderId.value] || null
})

const providerTools = computed(() => {
  const tools = selectedProvider.value?.tools || {}
  return Object.values(tools).sort((a, b) => b.total - a.total || a.tool_name.localeCompare(b.tool_name))
})

const recentCalls = computed<ToolCallStatRecord[]>(() => stats.value?.recent_calls || [])
const providerRecentCalls = computed<ToolCallStatRecord[]>(() => {
  if (!selectedProviderId.value) return recentCalls.value
  return stats.value?.recent_calls_by_provider?.[selectedProviderId.value] || []
})
const providerFailureCalls = computed(() => providerRecentCalls.value.filter((call) => !call.success))
const failureAnalysis = computed(() => {
  if (!selectedProviderId.value) return stats.value?.failure_analysis || null
  return stats.value?.failure_analysis_by_provider?.[selectedProviderId.value] || null
})
const selectedCall = computed<ToolCallStatRecord | null>(() => {
  return providerRecentCalls.value.find((call) => callKey(call) === selectedCallKey.value)
    || providerFailureCalls.value[0]
    || providerRecentCalls.value[0]
    || null
})
const totalCalls = computed(() => selectedProvider.value?.total || 0)
const successCalls = computed(() => selectedProvider.value?.success || 0)
const failureCalls = computed(() => selectedProvider.value?.failure || 0)
const successRate = computed(() => {
  if (!totalCalls.value) return '0%'
  return `${Math.round((successCalls.value / totalCalls.value) * 100)}%`
})

function selectProvider(providerId: string) {
  selectedProviderId.value = providerId
  selectDefaultCall(providerId)
}

function selectCall(call: ToolCallStatRecord) {
  selectedCallKey.value = callKey(call)
}

function selectDefaultCall(providerId = selectedProviderId.value, calls = recentCalls.value) {
  const providerCalls = calls.filter((call) => call.provider_id === providerId)
  const next = providerCalls.find((call) => !call.success) || providerCalls[0]
  selectedCallKey.value = next ? callKey(next) : ''
}

async function loadStats() {
  loading.value = true
  error.value = ''
  operationStatus.value = ''
  try {
    const next = await getToolStats(scopeGraphId.value, scopeHours.value)
    stats.value = next
    const availableProviderIds = new Set([
      ...Object.keys(next.summary.providers || {}),
      ...Object.keys(next.turn_stats?.providers || {}),
    ])
    if (!selectedProviderId.value || !availableProviderIds.has(selectedProviderId.value)) {
      selectedProviderId.value = availableProviderIds.values().next().value || ''
    }
    selectDefaultCall(selectedProviderId.value, next.recent_calls || [])
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    loading.value = false
  }
}

function changeScope() {
  selectedCallKey.value = ''
  void loadStats()
}

async function clearStats() {
  const ok = window.confirm(t('settingsDetail.clearStatsConfirm'))
  if (!ok) return
  clearing.value = true
  error.value = ''
  operationStatus.value = ''
  try {
    const next = await clearToolStats(scopeGraphId.value, scopeHours.value)
    stats.value = next
    selectedCallKey.value = ''
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    clearing.value = false
  }
}

async function clearLongTermMemoryFiles() {
  const ok = window.confirm(t('settingsDetail.clearMemoryConfirm'))
  if (!ok) return
  clearingLongTermMemory.value = true
  error.value = ''
  operationStatus.value = ''
  try {
    const result = await clearLongTermMemory()
    operationStatus.value = result.stdout || t('settingsDetail.clearedLongTermMemory')
  } catch (e: any) {
    error.value = String(e?.message || e)
  } finally {
    clearingLongTermMemory.value = false
  }
}

onMounted(loadStats)
</script>

<template>
  <SettingsDetailLayout class="tool-stats" :detail-open="detailOpen" @back="closeDetail">
    <template #list>
      <aside class="settings-split__side">
        <ActionButton class="tool-stats-action" block :disabled="loading || clearing || clearingLongTermMemory" @click="loadStats">
          {{ t(loading ? 'common.loading' : 'settings.reload') }}
        </ActionButton>
        <DangerButton class="tool-stats-action" :disabled="loading || clearing || clearingLongTermMemory" @click="clearStats">
          {{ t(clearing ? 'settingsDetail.clearingLogs' : 'settingsDetail.clear') }}
        </DangerButton>
        <DangerButton
          class="tool-stats-action"
          :disabled="loading || clearing || clearingLongTermMemory"
          @click="clearLongTermMemoryFiles"
        >
          {{ t(clearingLongTermMemory ? 'settingsDetail.clearingLogs' : 'settingsDetail.clearLongTermMemory') }}
        </DangerButton>

        <SelectionButton
          v-for="provider in providerOptions"
          :key="provider.provider_id"
          stacked
          class="settings-list-item"
          :active="selectedProviderId === provider.provider_id"
          @click="selectProvider(provider.provider_id); openDetail()"
        >
          <span>{{ provider.provider_id }}</span>
          <template #detail>
            {{ t('settingsDetail.toolProviderSummary', { success: provider.success, total: provider.total, turns: provider.model_turn_count, runs: provider.turn_count }) }}
            <template v-if="provider.missing_usage_turn_count"> · {{ t('settingsDetail.missingProviderUsage', { count: provider.missing_usage_turn_count }) }}</template>
        </template>
      </SelectionButton>

      <div v-if="!providerOptions.length && !loading" class="tool-stats-empty">{{ t('settingsDetail.noProviderStats') }}</div>
    </aside>
    </template>

    <section class="tool-stats-main settings-split__detail">
      <div class="tool-stats-head">
        <div>
          <h2>{{ selectedProviderId || t('settingsDetail.toolStatistics') }}</h2>
          <span>
            {{ t('settingsDetail.statsScope', { project: scopeGraphId || t('settingsDetail.allGraphs'), duration: scopeHours ? t('settingsDetail.statsHours', { count: scopeHours }) : t('settingsDetail.allTime') }) }}
            <template v-if="stats?.summary.updated_at"> · {{ t('settingsDetail.statsUpdated', { time: stats.summary.updated_at }) }}</template>
          </span>
        </div>
        <div class="tool-stats-scope-controls">
          <label>
            {{ t('nodeUi.graph') }}
            <FormSelect v-model="scopeGraphId" @change="changeScope">
              <option value="">{{ t('settingsDetail.allGraphs') }}</option>
              <option v-for="graphId in stats?.scope.available_graph_ids || []" :key="graphId" :value="graphId">{{ graphId }}</option>
            </FormSelect>
          </label>
          <label>
            {{ t('settingsDetail.timeWindow') }}
            <FormSelect :model-value="scopeHours" @change="scopeHours = Number($event); changeScope()">
              <option :value="0">{{ t('settingsDetail.allTime') }}</option>
              <option :value="24">{{ t('settingsDetail.period24Hours') }}</option>
              <option :value="168">{{ t('settingsDetail.period7Days') }}</option>
              <option :value="720">{{ t('settingsDetail.period30Days') }}</option>
            </FormSelect>
          </label>
        </div>
      </div>

      <div class="metric-grid">
        <div class="metric-item">
          <span>{{ t('settingsDetail.providerToolCalls') }}</span>
          <strong>{{ totalCalls }}</strong>
        </div>
        <div class="metric-item">
          <span>{{ t('settingsDetail.providerSuccess') }}</span>
          <strong>{{ successCalls }}</strong>
        </div>
        <div class="metric-item">
          <span>{{ t('settingsDetail.providerFailure') }}</span>
          <strong>{{ failureCalls }}</strong>
        </div>
        <div class="metric-item">
          <span>{{ t('settingsDetail.providerRate') }}</span>
          <strong>{{ successRate }}</strong>
        </div>
      </div>

      <div v-if="selectedProvider" class="provider-summary-line">
        <strong>{{ t('settingsDetail.successCount', { count: selectedProvider.success }) }}</strong>
        <span>{{ t('settingsDetail.failureCount', { count: selectedProvider.failure }) }}</span>
        <span>{{ selectedProvider.last_call_at }}</span>
      </div>

      <ToolFailurePatternsPanel
        v-if="failureAnalysis?.total_failures"
        :analysis="failureAnalysis"
        :graph-id="scopeGraphId"
        :scope-hours="scopeHours"
      />

      <TurnStatsPanel
        v-if="selectedProviderId"
        :provider-id="selectedProviderId"
        :provider-stats="stats?.turn_stats?.providers?.[selectedProviderId] || null"
      />

      <div class="tool-section-title">{{ t('settingsDetail.tools') }}</div>
      <div class="tool-summary-list">
        <div v-for="tool in providerTools" :key="tool.tool_name" class="tool-summary-row">
          <div>
            <strong>{{ tool.tool_name }}</strong>
            <span>{{ shortText(tool.last_result_preview) }}</span>
          </div>
          <div class="tool-summary-counts">
            <span>{{ tool.success }} / {{ tool.total }}</span>
            <small :class="{ bad: tool.failure > 0 }">{{ tool.last_status }}</small>
          </div>
        </div>
        <div v-if="selectedProvider && !providerTools.length" class="tool-stats-empty">{{ t('settingsDetail.noTools') }}</div>
      </div>

      <div class="tool-section-title">
        {{ t('settingsDetail.recentCalls') }}
        <span v-if="selectedProvider">{{ t('settingsDetail.recentFailureCount', { count: providerFailureCalls.length }) }}</span>
      </div>
      <div class="recent-call-list">
        <button
          v-for="call in providerRecentCalls"
          :key="callKey(call)"
          type="button"
          class="recent-call-row"
          :class="{ selected: callKey(call) === selectedCallKey, failed: !call.success }"
          @click="selectCall(call)"
        >
          <div class="recent-call-main">
            <strong>{{ call.tool_name }}</strong>
            <span>{{ call.provider_id }} / {{ shortText(call.node_id) }}</span>
            <small>{{ !call.success && call.error ? call.error : shortText(call.result_preview) }}</small>
          </div>
          <div class="recent-call-meta">
            <span :class="{ bad: !call.success }">{{ statusLabel(call) }}</span>
            <small>{{ call.duration_ms ?? '-' }} ms</small>
            <small>{{ call.recorded_at }}</small>
          </div>
        </button>
        <div v-if="!providerRecentCalls.length && !loading" class="tool-stats-empty">{{ t('settingsDetail.noRecentProviderCalls') }}</div>
      </div>

      <section v-if="selectedCall" class="call-review" :class="{ failed: !selectedCall.success }">
        <div class="call-review-head">
          <div>
            <div class="tool-section-title">{{ t(selectedCall.success ? 'settingsDetail.callReview' : 'settingsDetail.failureReview') }}</div>
            <h3>{{ selectedCall.tool_name }}</h3>
          </div>
          <span class="call-review-status" :class="{ bad: !selectedCall.success }">{{ statusLabel(selectedCall) }}</span>
        </div>

        <dl class="call-review-meta">
          <div><dt>{{ t('settingsDetail.provider') }}</dt><dd>{{ selectedCall.provider_id }}</dd></div>
          <div><dt>{{ t('settingsDetail.graphAndNode') }}</dt><dd>{{ shortText(selectedCall.graph_id) }} / {{ shortText(selectedCall.node_id) }}</dd></div>
          <div><dt>{{ t('settingsDetail.callId') }}</dt><dd>{{ shortText(selectedCall.call_id) }}</dd></div>
          <div><dt>{{ t('settingsDetail.recorded') }}</dt><dd>{{ selectedCall.recorded_at }}</dd></div>
        </dl>

        <div class="call-review-grid">
          <article>
            <h4>{{ invocationLabel(selectedCall) }}</h4>
            <pre>{{ invocationText(selectedCall) }}</pre>
          </article>
          <article :class="{ failure: !selectedCall.success }">
            <h4>{{ t('settingsDetail.failureReason') }}</h4>
            <pre>{{ failureReason(selectedCall) }}</pre>
          </article>
        </div>

        <article class="call-result">
          <h4>{{ t('settingsDetail.toolResult') }}</h4>
          <pre>{{ formatStructuredValue(selectedCall.result, shortText(selectedCall.result_preview)) }}</pre>
        </article>

        <article v-if="selectedCall.diagnostics?.length" class="call-result diagnostics">
          <h4>{{ t('settingsDetail.diagnostics') }}</h4>
          <pre>{{ selectedCall.diagnostics.join('\n') }}</pre>
        </article>
      </section>

      <div v-if="operationStatus" class="tool-stats-status">{{ operationStatus }}</div>
      <div v-if="error" class="tool-stats-error">{{ appErrorMessage(error) }}</div>
    </section>
  </SettingsDetailLayout>
</template>

<style scoped src="./ToolStatsSettingsPanel.css"></style>
