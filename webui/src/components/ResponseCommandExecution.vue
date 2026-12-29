<script setup lang="ts">
import { computed } from 'vue'
import { t } from '../i18n'
import { classifyCommandOutcome, memoryStatusLabel, type CommandOutcome } from './memoryDetailLabels'

type DataRecord = Record<string, any>

const props = defineProps<{ command: DataRecord }>()

function text(value: unknown): string {
  return String(value ?? '')
}

function commandText(): string {
  const value = props.command.command
  if (Array.isArray(value)) return value.map(text).join(' ')
  if (text(value).trim()) return text(value)
  const values = Array.isArray(props.command.commands) ? props.command.commands : []
  return values.map((item: unknown) => {
    if (!item || typeof item !== 'object') return text(item)
    const command = (item as DataRecord).command
    return Array.isArray(command) ? command.map(text).join(' ') : text(command)
  }).filter(Boolean).join('\n')
}

function outputRecords(): DataRecord[] {
  return Array.isArray(props.command.outputs)
    ? props.command.outputs.filter((item: unknown): item is DataRecord => !!item && typeof item === 'object')
    : []
}

function parsedOutput(item: DataRecord): DataRecord {
  const raw = item.output ?? item.result ?? item.content
  if (raw && typeof raw === 'object') return raw as DataRecord
  if (typeof raw === 'string') {
    try {
      const parsed = JSON.parse(raw)
      if (parsed && typeof parsed === 'object') return parsed as DataRecord
    } catch {
      return { stdout: raw }
    }
  }
  return item
}

const renderedOutputs = computed(() =>
  outputRecords().map((item) => {
    const parsed = parsedOutput(item)
    const outcome = classifyCommandOutcome(parsed, props.command)
    return { item, parsed, outcome, badge: outcomeBadgeText(outcome) }
  }),
)

const commandLevelOutcome = computed<CommandOutcome>(() => {
  const direct = classifyCommandOutcome(props.command)
  if (direct.kind === 'declined') return direct
  const rows = renderedOutputs.value
  const declinedRow = rows.find((row) => row.outcome.kind === 'declined')
  if (declinedRow) return declinedRow.outcome
  const failedRow = rows.find((row) => row.outcome.kind === 'failed')
  if (failedRow) return failedRow.outcome
  return rows[rows.length - 1]?.outcome ?? direct
})

function outcomeBadgeText(outcome: CommandOutcome): string {
  if (outcome.kind === 'declined') {
    return t(outcome.declinedByPolicy ? 'memory.detail.commandPolicyDeclined' : 'memory.detail.commandDeclined')
  }
  if (outcome.kind === 'failed') {
    if (outcome.exitCode !== null) {
      return t('memory.detail.commandFailedExit', { code: outcome.exitCode })
    }
    return memoryStatusLabel(outcome.status || 'failed')
  }
  if (outcome.kind === 'succeeded') {
    return t('memory.detail.commandSucceeded')
  }
  return outcome.status ? memoryStatusLabel(outcome.status) : ''
}
</script>

<template>
  <div class="command-execution" :data-command-outcome="commandLevelOutcome.kind">
    <div class="command-label">{{ t('memory.detail.command') }}</div>
    <pre class="command-code">{{ commandText() }}</pre>
    <div class="command-meta">
      <span v-if="command.working_directory">{{ t('memory.detail.workingDirectory', { path: command.working_directory }) }}</span>
      <span v-if="command.timeout_seconds">{{ t('memory.detail.timeout', { duration: t('memory.detail.seconds', { count: command.timeout_seconds }) }) }}</span>
      <span v-else-if="command.timeout_ms">{{ t('memory.detail.timeout', { duration: t('memory.detail.milliseconds', { count: command.timeout_ms }) }) }}</span>
    </div>
    <div
      v-for="(row, index) in renderedOutputs"
      :key="index"
      class="execution-result"
      :data-command-outcome="row.outcome.kind"
    >
      <div class="result-meta">
        <span
          v-if="row.badge"
          class="outcome-badge"
          :class="`outcome-${row.outcome.kind}`"
        >
          {{ row.badge }}
        </span>
        <span v-if="row.outcome.kind !== 'declined' && row.outcome.exitCode !== null && row.outcome.kind !== 'failed'">
          {{ t('memory.detail.exitCode', { code: row.outcome.exitCode }) }}
        </span>
        <span v-if="row.parsed.duration_ms !== undefined">{{ t('memory.detail.milliseconds', { count: row.parsed.duration_ms }) }}</span>
      </div>
      <div v-if="row.outcome.kind === 'declined' && row.outcome.reason" class="decline-reason">
        {{ t('memory.detail.declineReason', { reason: row.outcome.reason }) }}
      </div>
      <template v-if="row.parsed.stdout !== undefined">
        <div class="stream-label">{{ t('memory.detail.stdout') }}</div>
        <pre class="stream stdout">{{ text(row.parsed.stdout) || t('memory.empty') }}</pre>
      </template>
      <template v-if="row.parsed.stderr !== undefined">
        <div class="stream-label stderr-label">{{ t('memory.detail.stderr') }}</div>
        <pre class="stream stderr">{{ text(row.parsed.stderr) || t('memory.empty') }}</pre>
      </template>
      <pre v-if="row.outcome.kind !== 'declined' && row.parsed.stdout === undefined && row.parsed.stderr === undefined" class="stream">{{ JSON.stringify(row.parsed, null, 2) }}</pre>
    </div>
    <div v-if="!renderedOutputs.length && commandLevelOutcome.kind === 'declined'" class="execution-result declined-summary" data-command-outcome="declined">
      <div class="result-meta">
        <span class="outcome-badge outcome-declined">{{ outcomeBadgeText(commandLevelOutcome) }}</span>
      </div>
      <div v-if="commandLevelOutcome.reason" class="decline-reason">
        {{ t('memory.detail.declineReason', { reason: commandLevelOutcome.reason }) }}
      </div>
    </div>
    <div v-else-if="!renderedOutputs.length" class="no-output">{{ t('memory.detail.noCommandOutput') }}</div>
  </div>
</template>

<style scoped>
.command-execution {
  min-width: 0;
}

.command-label,
.stream-label {
  margin-top: 6px;
  color: rgba(125, 211, 252, 0.88);
  font-size: 10px;
  font-weight: 700;
}

.command-code,
.stream {
  max-height: 280px;
  margin: 4px 0 0;
  padding: 7px;
  overflow: auto;
  border-radius: 6px;
  background: var(--bg-secondary);
  color: var(--text-secondary);
  white-space: pre-wrap;
  word-break: break-word;
  font-size: 10px;
}

.command-meta,
.result-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-top: 4px;
  color: var(--text-secondary);
  font-size: 10px;
}

.execution-result {
  margin-top: 7px;
  padding-top: 4px;
  border-top: 1px solid var(--border-light);
}

.outcome-badge {
  display: inline-flex;
  align-items: center;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 700;
  line-height: 1.4;
}

.outcome-declined {
  background: color-mix(in srgb, var(--accent-amber, #f59e0b) 18%, var(--bg-primary));
  color: var(--accent-amber, #d97706);
  border: 1px solid color-mix(in srgb, var(--accent-amber, #f59e0b) 42%, transparent);
}

.outcome-failed {
  background: var(--ui-danger-background, rgba(239, 68, 68, 0.14));
  color: var(--ui-danger-text, #ef4444);
  border: 1px solid color-mix(in srgb, var(--ui-danger-text, #ef4444) 35%, transparent);
}

.outcome-succeeded {
  background: color-mix(in srgb, var(--accent-green, #22c55e) 14%, var(--bg-primary));
  color: var(--accent-green, #16a34a);
}

.outcome-neutral {
  background: var(--bg-tertiary);
  color: var(--text-secondary);
}

.decline-reason {
  margin-top: 4px;
  padding: 5px 7px;
  border-left: 2px solid var(--accent-amber, #f59e0b);
  border-radius: 4px;
  background: color-mix(in srgb, var(--accent-amber, #f59e0b) 8%, var(--bg-secondary));
  color: var(--text-primary);
  font-size: 10px;
  white-space: pre-wrap;
  word-break: break-word;
}

.stderr-label {
  color: rgba(252, 165, 165, 0.9);
}

.stderr {
  color: rgba(254, 202, 202, 0.92);
}

.no-output {
  margin-top: 6px;
  color: var(--text-secondary);
  font-size: 10px;
  font-style: italic;
}
</style>
