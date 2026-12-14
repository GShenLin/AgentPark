<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { ref } from 'vue'
import {
  getToolFailureHistory,
  type ToolFailureAnalysis,
  type ToolFailureHistory,
} from '../../settingsApi'
import {
  callKey,
  failureReason,
  formatStructuredValue,
  invocationLabel,
  invocationText,
  shortText,
  statusLabel,
} from './toolStatsFormatting'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{
  analysis: ToolFailureAnalysis
  graphId?: string
  scopeHours?: number
}>()

const selectedToolName = ref('')
const history = ref<ToolFailureHistory | null>(null)
const loading = ref(false)
const error = ref('')
let requestId = 0

async function toggleTool(toolName: string) {
  if (selectedToolName.value === toolName) {
    closeHistory()
    return
  }

  const currentRequestId = ++requestId
  selectedToolName.value = toolName
  history.value = null
  error.value = ''
  loading.value = true
  try {
    const next = await getToolFailureHistory(toolName, props.graphId || '', props.scopeHours || 0)
    if (currentRequestId === requestId) history.value = next
  } catch (e: any) {
    if (currentRequestId === requestId) error.value = String(e?.message || e)
  } finally {
    if (currentRequestId === requestId) loading.value = false
  }
}

function closeHistory() {
  selectedToolName.value = ''
  history.value = null
  error.value = ''
  loading.value = false
  requestId += 1
}
</script>

<template>
  <section class="failure-patterns">
    <div class="tool-section-title">
      {{ t('settingsDetail.failurePatterns') }}
      <span>{{ t('settingsDetail.failureOverview', { failures: analysis.total_failures, tools: analysis.affected_tool_count, calls: analysis.analyzed_call_count }) }}</span>
    </div>
    <div v-if="analysis.shared_patterns.length" class="failure-pattern-list">
      <article v-for="pattern in analysis.shared_patterns" :key="pattern.category">
        <strong>{{ pattern.category }}</strong>
        <span>{{ t('settingsDetail.sharedFailureCount', { failures: pattern.count, tools: pattern.tool_count }) }}</span>
        <small>{{ pattern.tools.join(', ') }}</small>
      </article>
    </div>
    <div v-else class="tool-stats-empty">{{ t('settingsDetail.noCommonFailure') }}</div>

    <details class="per-tool-analysis">
      <summary>{{ t('settingsDetail.toolFailureBreakdown') }}</summary>
      <div class="per-tool-grid">
        <button
          v-for="tool in Object.values(analysis.tools)"
          :key="tool.tool_name"
          type="button"
          class="per-tool-card"
          :class="{ selected: selectedToolName === tool.tool_name }"
          :aria-expanded="selectedToolName === tool.tool_name"
          @click="toggleTool(tool.tool_name)"
        >
          <span class="per-tool-card-head">
            <strong>{{ tool.tool_name }}</strong>
            <span class="per-tool-card-toggle">{{ t(selectedToolName === tool.tool_name ? 'settingsDetail.collapse' : 'settingsDetail.viewFailures') }}</span>
          </span>
          <span class="per-tool-card-count">{{ t('settingsDetail.failureCount', { count: tool.failure_count }) }}</span>
          <small>{{ Object.entries(tool.categories).map(([name, count]) => `${name}: ${count}`).join(' / ') }}</small>
          <small v-for="reason in Object.keys(tool.reasons).slice(0, 1)" :key="reason">
            {{ t('settingsDetail.mainFailureReason', { reason }) }}
          </small>
        </button>
      </div>

      <section v-if="selectedToolName" class="failure-history">
        <div class="failure-history-head">
          <div>
            <strong>{{ selectedToolName }}</strong>
            <span v-if="history">{{ t('settingsDetail.failureHistoryCount', { failures: history.failure_count, calls: history.analyzed_call_count }) }}</span>
          </div>
          <ActionButton compact @click="closeHistory">{{ t('common.close') }}</ActionButton>
        </div>

        <div v-if="loading" class="tool-stats-empty">{{ t('settingsDetail.loadingFailureDetails') }}</div>
        <div v-else-if="error" class="tool-stats-error">{{ appErrorMessage(error) }}</div>
        <div v-else-if="history?.calls.length" class="failure-history-list">
          <details
            v-for="(call, index) in history.calls"
            :key="callKey(call)"
            class="failure-history-call"
            :open="index === 0"
          >
            <summary>
              <span>
                <strong>#{{ index + 1 }} · {{ statusLabel(call) }}</strong>
                <small>{{ shortText(call.error, shortText(call.result_preview, t('settingsDetail.noErrorSummary'))) }}</small>
              </span>
              <span class="failure-history-call-meta">
                <small>{{ call.duration_ms ?? '-' }} ms</small>
                <small>{{ call.recorded_at }}</small>
              </span>
            </summary>

            <div class="failure-history-body">
              <dl class="call-review-meta">
                <div><dt>{{ t('settingsDetail.provider') }}</dt><dd>{{ call.provider_id }}</dd></div>
                <div><dt>{{ t('settingsDetail.graphAndNode') }}</dt><dd>{{ shortText(call.graph_id) }} / {{ shortText(call.node_id) }}</dd></div>
                <div><dt>{{ t('settingsDetail.callId') }}</dt><dd>{{ shortText(call.call_id) }}</dd></div>
                <div><dt>{{ t('settingsDetail.startedCompleted') }}</dt><dd>{{ shortText(call.started_at) }} / {{ shortText(call.completed_at) }}</dd></div>
              </dl>

              <div class="call-review-grid">
                <article>
                  <h4>{{ invocationLabel(call) }}</h4>
                  <pre>{{ invocationText(call) }}</pre>
                </article>
                <article class="failure">
                  <h4>{{ t('settingsDetail.failureReason') }}</h4>
                  <pre>{{ failureReason(call) }}</pre>
                </article>
              </div>

              <article class="call-result">
                <h4>{{ t('settingsDetail.toolResult') }}</h4>
                <pre>{{ formatStructuredValue(call.result, shortText(call.result_preview)) }}</pre>
              </article>

              <article v-if="call.diagnostics?.length" class="call-result diagnostics">
                <h4>{{ t('settingsDetail.diagnostics') }}</h4>
                <pre>{{ call.diagnostics.join('\n') }}</pre>
              </article>
            </div>
          </details>
        </div>
        <div v-else class="tool-stats-empty">{{ t('settingsDetail.noToolFailures') }}</div>
      </section>
    </details>
  </section>
</template>

<style scoped src="./ToolFailurePatternsPanel.css"></style>
