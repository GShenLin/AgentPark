<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import SettingsDetailLayout from './SettingsDetailLayout.vue'
import { useSettingsDetail } from './settingsNavigation'
import { onMounted, ref, watch } from 'vue'
import { turnKey, useTurnAuditView } from './turnAuditView'
import { formatAuditTime } from './auditTime'
import ActionButton from '../ActionButton.vue'
import SelectionButton from '../SelectionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import type { TurnAuditTimelineEntry } from '../../settingsApi'

type AuditArtifact = {
  name?: string
  path?: string
  size?: number
  content?: string
  too_large?: boolean
}

const tokenMetrics = [
  { key: 'input_tokens', label: 'settingsDetail.totalInputTokens' },
  { key: 'output_tokens', label: 'settingsDetail.totalOutputTokens' },
] as const

const { detailOpen, openDetail, closeDetail } = useSettingsDetail()

const {
  startDate, endDate, graphId, nodeId, catalog, selectedTurnKey, detail,
  loadingList, loadingDetail, error, turns, selectedTurn, loadTurns, loadDetail, changeScope,
} = useTurnAuditView()
const expandedDetails = ref(new Set<string>())
watch(selectedTurnKey, () => { expandedDetails.value = new Set() })

function toggleDetails(event: Event, key: string) {
  if ((event.target as HTMLDetailsElement).open) expandedDetails.value.add(key)
  else expandedDetails.value.delete(key)
}

function shortText(value: unknown, max = 110) {
  const text = String(value || '').replace(/\s+/g, ' ').trim()
  return text.length > max ? `${text.slice(0, max)}…` : text
}

function durationText(value: number | null | undefined) {
  if (value == null) return '-'
  if (value < 1000) return `${value} ms`
  return `${(value / 1000).toFixed(1)} s`
}

function formatDetails(entry: TurnAuditTimelineEntry) {
  const details = { ...entry.details }
  delete details.artifacts
  return JSON.stringify(details, null, 2)
}

function entryArtifacts(entry: TurnAuditTimelineEntry): AuditArtifact[] {
  const value = entry.details.artifacts
  return Array.isArray(value) ? value as AuditArtifact[] : []
}

onMounted(loadTurns)
</script>

<template>
  <SettingsDetailLayout class="turn-audit" :detail-open="detailOpen" @back="closeDetail">
    <template #list>
      <aside class="settings-split__side">
        <div class="audit-filters">
          <label class="audit-date-filter">
            {{ t('settingsDetail.from') }}
            <FormTextInput v-model="startDate" type="date" />
          </label>
          <label class="audit-date-filter">
            {{ t('settingsDetail.to') }}
            <FormTextInput v-model="endDate" type="date" />
          </label>
          <label>
            {{ t('nodeUi.graph') }}
            <FormSelect v-model="graphId" @change="changeScope">
              <option value="">{{ t('settingsDetail.allGraphs') }}</option>
              <option v-for="item in catalog?.available_graph_ids || []" :key="item" :value="item">{{ item }}</option>
            </FormSelect>
          </label>
          <label>
            {{ t('settingsDetail.node') }}
            <FormSelect v-model="nodeId" @change="changeScope">
              <option value="">{{ t('settingsDetail.allNodes') }}</option>
              <option v-for="item in catalog?.available_node_ids || []" :key="item" :value="item">{{ item }}</option>
            </FormSelect>
          </label>
          <ActionButton class="audit-filter-action" compact block :disabled="loadingList" @click="loadTurns">
            {{ t(loadingList ? 'common.loading' : 'settings.reload') }}
          </ActionButton>
        </div>

        <div class="settings-split__items">
          <SelectionButton
            v-for="turn in turns"
            :key="turnKey(turn)"
            stacked
            class="audit-turn settings-list-item"
            :active="selectedTurnKey === turnKey(turn)"
            @click="loadDetail(turn); openDetail()"
          >
            <span class="audit-turn-top">
              <strong>{{ turn.node_id }}</strong>
              <small :class="turn.audit_completeness">{{ turn.audit_completeness }}</small>
            </span>
            <template #detail>
              <span class="settings-list-item__lines">
                <span>{{ shortText(turn.question || turn.answer_preview) }}</span>
                <small>{{ formatAuditTime(turn.started_at) }} · {{ durationText(turn.duration_ms) }}</small>
                <small>{{ t('settingsDetail.auditToolCount', { count: turn.tool_call_count + turn.server_tool_call_count }) }} · {{ turn.provider_id }}</small>
              </span>
          </template>
        </SelectionButton>
        <div v-if="!turns.length && !loadingList" class="audit-empty">{{ t('settingsDetail.noAuditRuns') }}</div>
      </div>
    </aside>
    </template>

    <main class="turn-audit-main settings-split__detail" :aria-busy="loadingDetail">
      <div v-if="loadingDetail && !detail" class="audit-empty">{{ t('settingsDetail.loadingAudit') }}</div>
      <template v-else-if="detail && selectedTurn">
        <header class="audit-head">
          <div>
            <h2>{{ selectedTurn.graph_id }} / {{ selectedTurn.node_id }}</h2>
            <span>{{ selectedTurn.trace_id }}</span>
            <small v-if="loadingDetail">{{ t('common.loading') }}</small>
          </div>
          <span class="audit-badge" :class="detail.turn.audit_completeness">
            {{ detail.turn.audit_completeness }}
          </span>
        </header>

        <div class="audit-metrics">
          <div><span>{{ t('settingsDetail.status') }}</span><strong>{{ detail.turn.status }}</strong></div>
          <div><span>{{ t('settingsDetail.duration') }}</span><strong>{{ durationText(detail.turn.duration_ms) }}</strong></div>
          <div><span>{{ t('settingsDetail.modelRounds') }}</span><strong>{{ detail.model_rounds.length }}</strong></div>
          <div><span>{{ t('settingsDetail.toolCalls') }}</span><strong>{{ detail.tool_calls.length + detail.server_tool_calls.length }}</strong></div>
          <div><span>{{ t('settingsDetail.filesChanged') }}</span><strong>{{ detail.file_changes.length }}</strong></div>
          <div v-for="metric in tokenMetrics" :key="metric.key">
            <span>{{ t(metric.label) }}</span>
            <strong>{{ detail.token_usage[metric.key].total?.toLocaleString() ?? t('settingsDetail.noTokenUsage') }}</strong>
            <small v-if="detail.token_usage[metric.key].reported_rounds > 0 && detail.token_usage[metric.key].reported_rounds < detail.model_rounds.length">
              {{ t('settingsDetail.partialTokenUsage', {
                reported: detail.token_usage[metric.key].reported_rounds,
                rounds: detail.model_rounds.length,
              }) }}
            </small>
          </div>
        </div>

        <section v-if="detail.file_changes.length" class="audit-files">
          <h3>{{ t('settingsDetail.persistedChanges') }}</h3>
          <div v-for="change in detail.file_changes" :key="`${change.call_id}:${change.path}`">
            <span>{{ change.operation }}</span>
            <code>{{ change.path }}</code>
          </div>
        </section>

        <section class="audit-timeline">
          <h3>{{ t('settingsDetail.timeline') }}</h3>
          <article
            v-for="entry in detail.timeline"
            :key="`${selectedTurnKey}:${entry.id}`"
            class="audit-event"
            :class="entry.kind"
          >
            <div class="audit-event-marker"></div>
            <div class="audit-event-body">
              <header>
                <strong>{{ entry.title }}</strong>
                <span>{{ entry.status }}</span>
                <time :datetime="entry.at" :title="entry.at">{{ formatAuditTime(entry.at) }}</time>
              </header>
              <p v-if="entry.summary">{{ entry.summary }}</p>
              <details @toggle="toggleDetails($event, entry.id)">
                <summary>{{ t('settingsDetail.rawDetails') }}</summary>
                <pre v-if="expandedDetails.has(entry.id)">{{ formatDetails(entry) }}</pre>
              </details>
              <details
                v-for="artifact in entryArtifacts(entry)"
                :key="artifact.path"
                class="audit-artifact"
                @toggle="toggleDetails($event, `${entry.id}:${artifact.path}`)"
              >
                <summary>{{ artifact.name }} · {{ artifact.size || 0 }} bytes</summary>
                <pre v-if="expandedDetails.has(`${entry.id}:${artifact.path}`)">{{ artifact.too_large ? `Artifact is larger than the review limit: ${artifact.path}` : artifact.content }}</pre>
              </details>
            </div>
          </article>
        </section>
      </template>
      <div v-else-if="!error" class="audit-empty">{{ t('settingsDetail.selectAuditRun') }}</div>
      <div v-if="error" class="audit-error">{{ appErrorMessage(error) }}</div>
    </main>
  </SettingsDetailLayout>
</template>

<style scoped src="./TurnAuditPanel.css"></style>
