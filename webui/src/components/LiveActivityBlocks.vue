<script setup lang="ts">
import FileOpenLink from './FileOpenLink.vue'
import { ref } from 'vue'
import { stopNodeToolCall, type LiveActivityBlock } from '../api'
import { t } from '../i18n'
import DangerButton from './DangerButton.vue'
import { memoryStatusLabel } from './memoryDetailLabels'

const props = defineProps<{
  blocks: LiveActivityBlock[]
  nodeId?: string
  graphId?: string
}>()

const stoppingCalls = ref<Record<string, boolean>>({})
const stopErrors = ref<Record<string, string>>({})
const stopReasons = ref<Record<string, string>>({})

function setStopReason(callId: string, value: string) {
  if (!callId) return
  stopReasons.value = { ...stopReasons.value, [callId]: value }
}

function onStopReasonKeydown(event: KeyboardEvent, block: LiveActivityBlock) {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Enter') {
    event.preventDefault()
    void stopCall(block)
  }
}

function normalizedStatus(block: LiveActivityBlock) {
  return String(block.status || '').trim().toLowerCase()
}

function activityLabel(block: LiveActivityBlock) {
  if (block.type === 'file_search') return t('memory.live.fileSearch')
  if (block.type === 'image_generation') return t('memory.live.imageGeneration')
  if (block.type === 'refusal') return t('memory.live.refusal')
  return block.label
}

function canStop(block: LiveActivityBlock) {
  const callId = String(block.call_id || '').trim()
  const status = normalizedStatus(block)
  return (
    block.type === 'tool_call' &&
    !!callId &&
    !!String(props.nodeId || '').trim() &&
    !!String(props.graphId || '').trim() &&
    (status === 'running' || status === 'in_progress')
  )
}

type PlanEntry = { content: string; status: string; priority?: string }

function planEntries(block: LiveActivityBlock): PlanEntry[] {
  const entries = (block.details as Record<string, unknown> | undefined)?.entries
  if (!Array.isArray(entries)) return []
  return entries
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === 'object'))
    .map(item => ({
      content: String(item.content || '').trim(),
      status: String(item.status || 'pending').trim().toLowerCase(),
      priority: String(item.priority || '').trim().toLowerCase(),
    }))
    .filter(item => item.content)
}

function planStatusIcon(status: string) {
  if (status === 'completed') return '✓'
  if (status === 'in_progress') return '●'
  return '○'
}

function argumentsText(block: LiveActivityBlock) {
  if (!block.arguments || typeof block.arguments !== 'object') return ''
  try {
    return JSON.stringify(block.arguments, null, 2)
  } catch {
    return String(block.arguments)
  }
}

async function stopCall(block: LiveActivityBlock) {
  const callId = String(block.call_id || '').trim()
  const nodeId = String(props.nodeId || '').trim()
  const graphId = String(props.graphId || '').trim()
  if (!callId || !nodeId || !graphId || stoppingCalls.value[callId]) return

  stoppingCalls.value = { ...stoppingCalls.value, [callId]: true }
  const nextErrors = { ...stopErrors.value }
  delete nextErrors[callId]
  stopErrors.value = nextErrors
  const reason = String(stopReasons.value[callId] || '').trim()
  try {
    await stopNodeToolCall(nodeId, graphId, callId, reason || undefined)
    if (callId in stopReasons.value) {
      const nextReasons = { ...stopReasons.value }
      delete nextReasons[callId]
      stopReasons.value = nextReasons
    }
  } catch (error) {
    const nextStopping = { ...stoppingCalls.value }
    delete nextStopping[callId]
    stoppingCalls.value = nextStopping
    stopErrors.value = {
      ...stopErrors.value,
      [callId]: String((error as Error)?.message || error),
    }
  }
}
</script>

<template>
  <section
    v-for="block in blocks"
    :key="block.id"
    class="live-activity-block"
    :class="`activity-${block.type}`"
  >
    <div v-if="block.type === 'web_search'" class="live-activity-web-searching">
      <span>{{ t('memory.live.webSearch') }}</span><span v-if="block.text">&nbsp;{{ block.text }}</span>
    </div>
    <div v-else class="live-activity-head">
      <span class="live-activity-label">{{ activityLabel(block) }}</span>
      <span class="live-activity-actions">
        <span class="live-activity-status">{{ memoryStatusLabel(stoppingCalls[String(block.call_id || '')] ? 'stopping' : block.status) }}</span>
        <input
          v-if="canStop(block)"
          type="text"
          class="live-activity-stop-reason"
          :value="stopReasons[String(block.call_id || '')] || ''"
          :placeholder="t('memory.live.stopReasonPlaceholder')"
          :aria-label="t('memory.live.stopReasonAria')"
          :disabled="!!stoppingCalls[String(block.call_id || '')]"
          @click.stop
          @input="setStopReason(String(block.call_id || ''), ($event.target as HTMLInputElement).value)"
          @keydown="onStopReasonKeydown($event, block)"
        />
        <DangerButton
          v-if="canStop(block)"
          compact
          :disabled="!!stoppingCalls[String(block.call_id || '')]"
          @click="stopCall(block)"
        >
          {{ t(stoppingCalls[String(block.call_id || '')] ? 'memory.live.stopping' : 'common.stop') }}
        </DangerButton>
      </span>
    </div>
    <pre v-if="block.type === 'tool_call' && argumentsText(block)" class="live-activity-arguments">{{ argumentsText(block) }}</pre>
    <ul v-if="block.type === 'plan' && planEntries(block).length" class="live-plan-list">
      <li
        v-for="(entry, index) in planEntries(block)"
        :key="`${block.id}-step-${index}`"
        class="live-plan-entry"
        :class="`plan-status-${entry.status}`"
      >
        <span class="live-plan-icon" aria-hidden="true">{{ planStatusIcon(entry.status) }}</span>
        <span class="live-plan-text">{{ entry.content }}</span>
        <span v-if="entry.priority" class="live-plan-priority">{{ entry.priority }}</span>
      </li>
    </ul>
    <div v-if="block.type !== 'web_search' && block.type !== 'plan' && block.text" class="live-activity-body">{{ block.text }}</div>
    <div v-if="block.type !== 'web_search' && block.sources?.length" class="live-activity-sources">
      <FileOpenLink
        v-for="(source, index) in block.sources.filter(item => item.url)"
        :key="`${block.id}-${index}`"
        :href="source.url!"
        target="_blank"
        rel="noreferrer noopener"
      >
        {{ source.title || source.url }}
      </FileOpenLink>
    </div>
    <div v-if="stopErrors[String(block.call_id || '')]" class="live-activity-error">
      {{ stopErrors[String(block.call_id || '')] }}
    </div>
  </section>
</template>

<style scoped>
.live-activity-block {
  border-top: 1px solid rgba(125, 211, 252, 0.16);
  background: var(--bg-secondary);
}

.live-activity-block.activity-web_search { background: rgba(6, 78, 59, 0.18); }
.live-activity-block.activity-file_search { background: rgba(49, 46, 129, 0.16); }
.live-activity-block.activity-image_generation { background: rgba(88, 28, 135, 0.16); }
.live-activity-block.activity-refusal { background: rgba(127, 29, 29, 0.18); }
.live-activity-block.activity-tool_call { background: rgba(83, 22, 54, 0.16); }
.live-activity-block.activity-plan { background: rgba(15, 65, 92, 0.18); }

.live-plan-list {
  list-style: none;
  margin: 0;
  padding: 8px 10px 10px;
  display: grid;
  gap: 5px;
}

.live-plan-entry {
  display: flex;
  align-items: flex-start;
  gap: 7px;
  font-size: 13px;
  line-height: 1.45;
  color: var(--text-primary);
}

.live-plan-entry.plan-status-completed {
  color: var(--text-secondary);
}

.live-plan-icon {
  flex: 0 0 auto;
  width: 14px;
  text-align: center;
  font-size: 12px;
  color: rgba(125, 211, 252, 0.9);
}

.live-plan-entry.plan-status-completed .live-plan-icon {
  color: rgba(74, 222, 128, 0.9);
}

.live-plan-text {
  flex: 1 1 auto;
  min-width: 0;
  overflow-wrap: anywhere;
}

.live-plan-priority {
  flex: 0 0 auto;
  padding: 1px 6px;
  border-radius: 999px;
  background: var(--bg-primary);
  color: var(--text-secondary);
  font-size: 10px;
  text-transform: uppercase;
}

.live-activity-web-searching {
  padding: 8px 10px;
  color: rgba(125, 211, 252, 0.92);
  font-size: 11px;
  font-weight: 700;
  line-height: 1.35;
  overflow-wrap: anywhere;
}

.live-activity-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 10px 0;
}

.live-activity-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: rgba(125, 211, 252, 0.88);
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, 'Liberation Mono', monospace;
  font-size: 11px;
  font-weight: 700;
}

.live-activity-actions {
  display: inline-flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 7px;
  flex: 0 1 auto;
  max-width: 100%;
}

.live-activity-stop-reason {
  min-height: var(--ui-control-height-compact, 32px);
  width: clamp(140px, 24vw, 240px);
  max-width: 100%;
  padding: 0 9px;
  border: 1px solid var(--border-light);
  border-radius: var(--ui-control-radius, 8px);
  background: var(--bg-primary);
  color: var(--text-primary);
  font: inherit;
  font-size: 12px;
  line-height: 1.3;
  transition: border-color 120ms ease, background 120ms ease;
}

.live-activity-stop-reason::placeholder {
  color: var(--text-secondary);
  opacity: 0.78;
}

.live-activity-stop-reason:focus {
  outline: none;
  border-color: rgba(125, 211, 252, 0.72);
}

.live-activity-stop-reason:disabled {
  opacity: 0.55;
  cursor: default;
}

.live-activity-status {
  color: var(--text-secondary);
  font-size: 11px;
}

.live-activity-body {
  padding: 9px 10px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  line-height: 1.5;
  color: var(--text-primary);
  font-size: 14px;
}

.live-activity-arguments {
  margin: 8px 10px 0;
  padding: 7px 8px;
  border: 1px solid var(--border-light);
  border-radius: 7px;
  color: var(--text-secondary);
  background: var(--bg-secondary);
  font-size: 11px;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  overflow: auto;
}

.live-activity-sources {
  display: grid;
  gap: 4px;
  padding: 0 10px 10px;
}

.live-activity-sources a {
  color: rgba(125, 211, 252, 0.92);
  overflow-wrap: anywhere;
}

.live-activity-error {
  padding: 6px 10px 9px;
  color: rgba(254, 202, 202, 0.96);
  font-size: 11px;
  overflow-wrap: anywhere;
}
</style>
