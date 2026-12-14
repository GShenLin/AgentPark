<script setup lang="ts">
import FileOpenLink from './FileOpenLink.vue'
import { computed } from 'vue'
import { t, useI18n } from '../i18n'
import { memoryStatusLabel } from './memoryDetailLabels'
import ResponseToolInsights from './ResponseToolInsights.vue'

const props = defineProps<{ data: unknown }>()
const { locale } = useI18n()

type Source = { url: string; title?: string; type?: string }

const payload = computed<Record<string, any>>(() => (
  props.data && typeof props.data === 'object' ? props.data as Record<string, any> : {}
))

const metadata = computed<Record<string, any>>(() => (
  payload.value.response_metadata && typeof payload.value.response_metadata === 'object'
    ? payload.value.response_metadata
    : {}
))

const response = computed<Record<string, any>>(() => (
  metadata.value.response && typeof metadata.value.response === 'object'
    ? metadata.value.response
    : {}
))

const providerRequests = computed<Record<string, any>>(() => (
  payload.value.provider_requests && typeof payload.value.provider_requests === 'object'
    ? payload.value.provider_requests
    : {}
))

const providerTotals = computed<Record<string, any>>(() => (
  providerRequests.value.totals && typeof providerRequests.value.totals === 'object'
    ? providerRequests.value.totals
    : {}
))

const scope = computed(() => String(payload.value.scope || '').trim())

const heading = computed(() => {
  if (scope.value === 'provider_turn') return t('memory.detail.providerTurn')
  if (scope.value === 'final_assistant') return t('memory.detail.finalResponse')
  if (scope.value === 'agent_run') return t('memory.detail.agentRun')
  return t('memory.detail.response')
})

const sources = computed<Source[]>(() => {
  const values: unknown[] = []
  if (Array.isArray(payload.value.citations)) values.push(...payload.value.citations)
  if (Array.isArray(payload.value.server_tool_calls)) {
    for (const call of payload.value.server_tool_calls) {
      if (call && typeof call === 'object' && Array.isArray(call.sources)) values.push(...call.sources)
    }
  }
  const seen = new Set<string>()
  const output: Source[] = []
  for (const value of values) {
    if (!value || typeof value !== 'object') continue
    const item = value as Record<string, unknown>
    const url = String(item.url || '').trim()
    if (!/^https?:\/\//i.test(url) || seen.has(url)) continue
    seen.add(url)
    output.push({
      url,
      title: String(item.title || '').trim() || undefined,
      type: String(item.type || '').trim() || undefined,
    })
  }
  return output
})

const summary = computed(() => {
  const chunks: string[] = []
  const status = memoryStatusLabel(response.value.status)
  const model = String(response.value.model || '').trim()
  const responseId = String(response.value.id || '').trim()
  if (status) chunks.push(status)
  if (model) chunks.push(model)
  if (responseId) chunks.push(responseId)
  return chunks.join(' / ')
})

const usage = computed(() => {
  const value = response.value.usage
  if (!value || typeof value !== 'object') return ''
  const input = Number((value as any).input_tokens)
  const output = Number((value as any).output_tokens)
  const total = Number((value as any).total_tokens)
  const chunks: string[] = []
  if (Number.isFinite(input)) chunks.push(t('memory.detail.inputTokens', { count: input.toLocaleString(locale.value) }))
  if (Number.isFinite(output)) chunks.push(t('memory.detail.outputTokens', { count: output.toLocaleString(locale.value) }))
  if (Number.isFinite(total)) chunks.push(t('memory.detail.totalTokens', { count: total.toLocaleString(locale.value) }))
  return chunks.join(' / ')
})

const totalUsage = computed(() => {
  const fields: Array<[string, string]> = [
    ['actual_input_tokens', 'memory.detail.inputTokens'],
    ['actual_cached_input_tokens', 'memory.detail.cachedTokens'],
    ['actual_cache_write_input_tokens', 'memory.detail.cacheWriteTokens'],
    ['actual_output_tokens', 'memory.detail.outputTokens'],
    ['actual_reasoning_output_tokens', 'memory.detail.reasoningTokens'],
    ['actual_total_tokens', 'memory.detail.totalTokens'],
  ]
  const chunks: string[] = []
  for (const [key, labelKey] of fields) {
    const value = Number(providerTotals.value[key])
    if (Number.isFinite(value)) chunks.push(t(labelKey, { count: value.toLocaleString(locale.value) }))
  }
  const completed = Number(providerTotals.value.completed_request_count)
  if (Number.isFinite(completed)) {
    chunks.push(t(completed === 1 ? 'memory.detail.providerRequest.one' : 'memory.detail.providerRequest.other', {
      count: completed.toLocaleString(locale.value),
    }))
  }
  return chunks.join(' / ')
})
</script>

<template>
  <section class="response-metadata">
    <div class="response-metadata-head">
      <strong>{{ heading }}</strong>
      <span v-if="summary">{{ summary }}</span>
    </div>
    <div v-if="totalUsage" class="response-usage">{{ t('memory.detail.fullTurnUsage', { usage: totalUsage }) }}</div>
    <div v-else-if="usage" class="response-usage">{{ t('memory.detail.lastResponseUsage', { usage }) }}</div>
    <details v-if="sources.length" class="response-category">
      <summary>{{ t('memory.detail.webSources', { count: sources.length }) }}</summary>
      <div class="response-sources">
        <FileOpenLink
          v-for="source in sources"
          :key="source.url"
          class="response-source"
          :href="source.url"
          target="_blank"
          rel="noreferrer noopener"
        >
          <span>{{ source.title || source.url }}</span>
          <small v-if="source.title">{{ source.url }}</small>
        </FileOpenLink>
      </div>
    </details>
    <ResponseToolInsights :metadata="metadata" />
    <details v-if="Object.keys(metadata).length" class="response-raw">
      <summary>{{ t(scope === 'provider_turn' ? 'memory.detail.providerTurnPayload' : 'memory.detail.providerPayload') }}</summary>
      <pre>{{ JSON.stringify(metadata, null, 2) }}</pre>
    </details>
  </section>
</template>

<style scoped>
.response-metadata {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 9px;
  border: 1px solid rgba(56, 189, 248, 0.24);
  border-radius: 8px;
  background: var(--bg-secondary);
  min-width: 0;
}

.response-category,
.response-raw {
  min-width: 0;
}

.response-category[open] > summary,
.response-raw[open] > summary {
  position: sticky;
  top: 0;
  z-index: 30;
  margin: 0 -4px;
  padding: 5px 4px;
  border-radius: 5px;
  background: var(--bg-primary);
  box-shadow: 0 4px 8px rgba(2, 6, 23, 0.22);
}

.response-metadata-head {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  color: var(--text-primary);
  font-size: 12px;
}

.response-metadata-head span,
.response-usage {
  color: var(--text-secondary);
  font-size: 11px;
  overflow-wrap: anywhere;
}

.response-sources {
  display: flex;
  flex-direction: column;
  gap: 5px;
  margin-top: 6px;
}

.response-category summary {
  cursor: pointer;
  color: rgba(186, 230, 253, 0.9);
  font-size: 11px;
  font-weight: 700;
}

.response-source {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 6px 7px;
  border-radius: 6px;
  color: rgba(125, 211, 252, 0.96);
  background: rgba(2, 132, 199, 0.09);
  text-decoration: none;
  overflow-wrap: anywhere;
  font-size: 11px;
}

.response-source:hover {
  background: rgba(2, 132, 199, 0.18);
}

.response-source small {
  color: var(--text-secondary);
}

.response-raw summary {
  cursor: pointer;
  color: var(--text-secondary);
  font-size: 11px;
}

.response-raw pre {
  max-height: 360px;
  margin: 7px 0 0;
  padding: 8px;
  overflow: auto;
  border-radius: 7px;
  background: var(--bg-secondary);
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 10px;
}
</style>
