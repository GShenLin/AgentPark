<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import { computed, onMounted, ref } from 'vue'
import { getRuntimeEventDiagnostics, type RuntimeEventConfig, type RuntimeEventDiagnostics } from '../../api'
import {
  actionLabel,
  cloneRuntimeEventConfig,
  deleteRuntimeEventHandler,
  flattenRules,
  eventLabel,
  RUNTIME_EVENT_NAMES,
  RUNTIME_EVENT_TTLS,
} from '../../runtimeEventsConfig'
import DangerButton from '../DangerButton.vue'
import ActionButton from '../ActionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const COMPANION_GROUP_ID = 'companion'
const props = defineProps<{ data: Record<string, unknown> }>()
const emit = defineEmits<{ 'update:data': [value: Record<string, unknown>] }>()

const diagnostics = ref<RuntimeEventDiagnostics | null>(null)
const diagnosticsError = ref('')
const diagnosticsLoading = ref(false)
const config = computed(() => cloneRuntimeEventConfig(props.data) as RuntimeEventConfig)
const companionGroup = computed(() => config.value.receiver_groups?.[COMPANION_GROUP_ID] || null)
const handlers = computed(() => flattenRules(config.value.rules || {}))
const groupedHandlers = computed(() => {
  const eventOrder = new Map(RUNTIME_EVENT_NAMES.map((event, index) => [event, index]))
  const sorted = handlers.value.slice().sort((left, right) => {
    const eventDelta = (eventOrder.get(left.event as any) ?? 999) - (eventOrder.get(right.event as any) ?? 999)
    return eventDelta || left.graphId.localeCompare(right.graphId) || left.nodeId.localeCompare(right.nodeId) || left.handlerIndex - right.handlerIndex
  })
  const groups: Array<{
    event: string
    count: number
    graphs: Array<{
      graphId: string
      nodes: Array<{ nodeId: string; handlerIndex: number; handler: (typeof sorted)[number]['handler'] }>
    }>
  }> = []
  for (const item of sorted) {
    let eventGroup = groups.find((group) => group.event === item.event)
    if (!eventGroup) {
      eventGroup = { event: item.event, count: 0, graphs: [] }
      groups.push(eventGroup)
    }
    let graphGroup = eventGroup.graphs.find((group) => group.graphId === item.graphId)
    if (!graphGroup) {
      graphGroup = { graphId: item.graphId, nodes: [] }
      eventGroup.graphs.push(graphGroup)
    }
    graphGroup.nodes.push({ nodeId: item.nodeId, handlerIndex: item.handlerIndex, handler: item.handler })
    eventGroup.count += item.handler.enabled === false ? 0 : 1
  }
  return groups
})
const compiledText = computed(() => {
  const compiled = diagnostics.value?.compiled || {}
  return [`${compiled.enabled_rules ?? compiled.rules ?? 0} enabled handlers`, `${compiled.source_nodes ?? 0} nodes`, `${compiled.receiver_groups ?? 0} receiver groups`].join(' / ')
})

function emitConfig(next: RuntimeEventConfig) {
  emit('update:data', next as unknown as Record<string, unknown>)
}

function ensureCompanionGroup(next: RuntimeEventConfig) {
  if (!next.receiver_groups) next.receiver_groups = {}
  if (!next.receiver_groups[COMPANION_GROUP_ID]) {
    next.receiver_groups[COMPANION_GROUP_ID] = {
      enabled: true,
      graph_id: 'Companion',
      merge_target: { graph_id: 'Companion', node_id: 'Companion' },
      receivers: [],
    }
  }
  return next.receiver_groups[COMPANION_GROUP_ID]
}

function updateRoot(key: keyof RuntimeEventConfig, value: unknown) {
  const next = cloneRuntimeEventConfig(config.value)
  ;(next as Record<string, unknown>)[key] = value
  emitConfig(next)
}

function updatePolicy(key: string, value: unknown) {
  const next = cloneRuntimeEventConfig(config.value)
  const policy = { ...(next.context_policy || {}) }
  if (value === '' || value === null || value === undefined) delete policy[key]
  else policy[key] = value
  next.context_policy = policy
  emitConfig(next)
}

function updateReceiver(index: number, key: 'graph_id' | 'node_id', value: string) {
  const next = cloneRuntimeEventConfig(config.value)
  const group = ensureCompanionGroup(next)
  const receivers = [...(group.receivers || [])]
  receivers[index] = { ...(receivers[index] || { graph_id: 'Companion', node_id: '' }), [key]: value }
  group.receivers = receivers
  emitConfig(next)
}

function addReceiver() {
  const next = cloneRuntimeEventConfig(config.value)
  const group = ensureCompanionGroup(next)
  group.receivers = [...(group.receivers || []), { graph_id: 'Companion', node_id: '' }]
  emitConfig(next)
}

function deleteReceiver(index: number) {
  const next = cloneRuntimeEventConfig(config.value)
  const group = ensureCompanionGroup(next)
  group.receivers = (group.receivers || []).filter((_receiver, itemIndex) => itemIndex !== index)
  emitConfig(next)
}

function deleteHandler(event: string, graphId: string, nodeId: string, handlerIndex: number) {
  const next = cloneRuntimeEventConfig(config.value)
  deleteRuntimeEventHandler(next, { event, graphId, nodeId, handlerIndex })
  emitConfig(next)
}

async function refreshDiagnostics() {
  diagnosticsLoading.value = true
  diagnosticsError.value = ''
  try {
    diagnostics.value = await getRuntimeEventDiagnostics()
  } catch (error: any) {
    diagnosticsError.value = String(error?.message || error)
  } finally {
    diagnosticsLoading.value = false
  }
}

onMounted(refreshDiagnostics)
</script>

<template>
  <div class="runtime-events-form">
    <section class="settings-group">
      <div class="group-head">
        <h2>{{ t('settings.runtimeEvents') }}</h2>
        <ActionButton compact @click="refreshDiagnostics">{{ t(diagnosticsLoading ? 'settingsDetail.refreshing' : 'common.refresh') }}</ActionButton>
      </div>
      <div class="form-grid">
        <label class="checkbox-label"><span>{{ t('settingsDetail.enabled') }}</span><FormCheckbox :model-value="config.enabled" @update:model-value="updateRoot('enabled', $event)" /></label>
        <label>
          <span>{{ t('settingsDetail.defaultTtl') }}</span>
          <FormSelect :model-value="String(config.context_policy?.default_ttl || 'next_turn')" @change="updatePolicy('default_ttl', $event)">
            <option v-for="ttl in RUNTIME_EVENT_TTLS" :key="ttl" :value="ttl">{{ t('settingsDetail.ttl_' + ttl) }}</option>
          </FormSelect>
        </label>
        <label><span>{{ t('settingsDetail.maxFragmentChars') }}</span><FormTextInput :model-value="String(config.context_policy?.max_fragment_chars || 8000)" type="number" min="1" @update:model-value="updatePolicy('max_fragment_chars', Number($event || 0))" /></label>
        <label><span>{{ t('settingsDetail.dedupeWindowMs') }}</span><FormTextInput :model-value="String(config.context_policy?.dedupe_window_ms || 30000)" type="number" min="0" @update:model-value="updatePolicy('dedupe_window_ms', Number($event || 0))" /></label>
      </div>
      <div class="diagnostics-line"><span>{{ diagnostics ? compiledText : t('settingsContent.diagnostics.notLoaded') }}</span><span v-if="diagnosticsError" class="inline-error">{{ appErrorMessage(diagnosticsError) }}</span></div>
    </section>

    <section class="settings-group">
      <div class="group-head"><h2>{{ t('settingsDetail.explicitReceivers') }}</h2><ActionButton compact @click="addReceiver">{{ t('settingsDetail.addReceiver') }}</ActionButton></div>
      <div class="receiver-list">
        <div v-for="(receiver, index) in companionGroup?.receivers || []" :key="index" class="receiver-row">
          <FormTextInput :model-value="receiver.graph_id || 'Companion'" :placeholder="t('nodeUi.graph')" @update:model-value="updateReceiver(index, 'graph_id', $event)" />
          <FormTextInput :model-value="receiver.node_id || ''" :placeholder="t('settingsDetail.node')" @update:model-value="updateReceiver(index, 'node_id', $event)" />
          <DangerButton @click="deleteReceiver(index)">{{ t('common.delete') }}</DangerButton>
        </div>
        <div v-if="!(companionGroup?.receivers || []).length" class="empty-hint">{{ t('settingsDetail.noReceivers') }}</div>
      </div>
    </section>

    <section class="settings-group">
      <div class="group-head"><h2>{{ t('settingsDetail.eventHandlers') }}</h2><span class="small-count">{{ handlers.length }}</span></div>
      <div class="node-route-tree">
        <div v-for="eventGroup in groupedHandlers" :key="eventGroup.event" class="event-route-group">
      <div class="event-route-head"><span class="event-name">{{ eventLabel(eventGroup.event) }}</span><span class="route-count">{{ eventGroup.count }} {{ t('settingsDetail.enabled') }}</span></div>
          <div v-for="graphGroup in eventGroup.graphs" :key="`${eventGroup.event}/${graphGroup.graphId}`" class="graph-route-group">
            <div class="graph-route-head">{{ graphGroup.graphId }}</div>
            <div v-for="node in graphGroup.nodes" :key="`${node.nodeId}/${node.handlerIndex}`" class="node-route-row">
              <span class="route-source">{{ node.nodeId }} #{{ node.handlerIndex + 1 }}</span>
              <span>{{ actionLabel(node.handler.action) }}</span>
              <span v-if="node.handler.action === 'node.send'">{{ node.handler.target && `${node.handler.params?.graph_id}/${node.handler.target}` }}</span>
              <span v-else>{{ node.handler.action === 'node.dispatch' ? (node.handler.params?.profile_ids || []).join(', ') : (node.handler.action === 'context.append_file' ? `${(node.handler.params?.paths || []).join(', ')} (${node.handler.params?.role || 'developer'})` : node.handler.target) }}</span>
              <span>{{ node.handler.enabled === false ? 'disabled' : 'enabled' }}<template v-if="node.handler.only_when_files_changed"> · {{ t('nodeUi.onlyWhenFilesChanged') }}</template></span>
              <DangerButton @click="deleteHandler(eventGroup.event, graphGroup.graphId, node.nodeId, node.handlerIndex)">{{ t('common.delete') }}</DangerButton>
            </div>
          </div>
        </div>
        <div v-if="!handlers.length" class="empty-hint">{{ t('settingsDetail.noEventHandlers') }}</div>
      </div>
    </section>
  </div>
</template>

<style scoped>
.runtime-events-form { display: flex; flex-direction: column; gap: 14px; }
.settings-group { border: 1px solid var(--settings-line, var(--border-subtle)); border-radius: 8px; padding: 12px; background: var(--settings-card, var(--bg-secondary)); }
.group-head, .diagnostics-line { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.settings-group h2 { margin: 0; font-size: 15px; }
.form-grid { display: grid; grid-template-columns: repeat(2, minmax(220px, 1fr)); gap: 12px; margin-top: 10px; }
.receiver-list, .node-route-tree { display: flex; flex-direction: column; gap: 8px; margin-top: 10px; }
.receiver-row, .event-route-group, .graph-route-group, .node-route-row { display: grid; align-items: center; gap: 8px; border: 1px solid rgba(148, 163, 184, 0.14); border-radius: 8px; padding: 8px; font-size: 12px; }
.receiver-row { grid-template-columns: 1fr 1fr auto; }
.event-route-group, .graph-route-group { display: flex; flex-direction: column; align-items: stretch; }
.event-route-group { padding: 9px; gap: 8px; }
.graph-route-group { margin-left: 12px; padding: 8px; gap: 7px; border-style: dashed; }
.event-route-head { display: grid; grid-template-columns: 180px 100px; align-items: center; gap: 8px; font-size: 12px; }
.graph-route-head { font-family: Consolas, Menlo, monospace; color: var(--text-accent); }
.node-route-row { grid-template-columns: minmax(180px, 1fr) 140px minmax(160px, 1fr) 90px auto; }
.event-name, .route-source { font-family: Consolas, Menlo, monospace; color: var(--text-accent); overflow-wrap: anywhere; }
.route-count, .small-count, .empty-hint, .diagnostics-line { color: var(--settings-muted, var(--text-secondary)); font-size: 12px; }
.inline-error { color: var(--accent-red); }
label { color: var(--settings-ink, var(--text-primary)); font-size: 12px; }
.checkbox-label { display: flex; flex-direction: column; gap: 5px; }
@media (max-width: 1120px) { .form-grid, .receiver-row, .event-route-head, .node-route-row { grid-template-columns: 1fr; } .graph-route-group { margin-left: 0; } }
</style>
