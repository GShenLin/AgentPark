<script setup lang="ts">
import { t } from '../../i18n'
import { localizedSkill } from '../../i18n/skillCopy'

import { computed, ref, watch } from 'vue'
import type { NodeSchemaOption } from '../../composables/nodeSchemaFields'
import FieldMultiSelectOption from './FieldMultiSelectOption.vue'

type DisplayOption = NodeSchemaOption & {
  title: string
  description: string
  meta: string
  sourceLabel: string
  statusLabel: string
  statusClass: string
  dependencySummary: string
  diagnosticLines: string[]
  nextRunLabel: string
}

const props = defineProps<{
  label: string
  itemName?: string
  options: NodeSchemaOption[]
  selectedValues: string[]
  emptyText: string
  searchQuery?: string
  resetKey?: string
}>()

const emit = defineEmits<{
  toggle: [value: string]
}>()

const selectedSet = computed(() => new Set(props.selectedValues.map((value) => String(value || '').trim()).filter(Boolean)))
const searchText = computed(() => String(props.searchQuery || '').trim().toLowerCase())
const hasSearch = computed(() => searchText.value.length > 0)
const availableOpen = ref(false)
const itemName = computed(() => props.itemName || t('nodeUi.items'))

const displayOptions = computed(() => {
  const seen = new Set<string>()
  const normalized = props.options
    .map((option) => normalizeOption(option))
    .filter((option) => {
      if (!option.value || seen.has(option.value)) return false
      seen.add(option.value)
      return true
    })

  props.selectedValues.forEach((value) => {
    const selectedValue = String(value || '').trim()
    if (!selectedValue || seen.has(selectedValue)) return
    seen.add(selectedValue)
    normalized.push(normalizeOption({ value: selectedValue, label: selectedValue }))
  })

  return normalized
})

const selectedOptions = computed(() =>
  displayOptions.value
    .filter((option) => option.default_availability || selectedSet.value.has(option.value))
    .sort(compareOptions),
)

const availableOptions = computed(() =>
  displayOptions.value
    .filter((option) => !option.default_availability && !selectedSet.value.has(option.value))
    .sort(compareOptions),
)

const visibleSelectedOptions = computed(() => selectedOptions.value.filter(matchesSearch))
const visibleAvailableOptions = computed(() => availableOptions.value.filter(matchesSearch))
const visibleOptionCount = computed(() => visibleSelectedOptions.value.length + visibleAvailableOptions.value.length)

function compareOptions(a: DisplayOption, b: DisplayOption) {
  return a.title.localeCompare(b.title)
}

function onAvailableToggle(event: Event) {
  if (hasSearch.value) return
  availableOpen.value = (event.target as HTMLDetailsElement).open
}

watch(
  () => props.resetKey,
  () => {
    availableOpen.value = false
  },
)

function matchesSearch(option: DisplayOption) {
  if (!searchText.value) return true
  const haystack = [
    option.title,
    option.description,
    option.meta,
    option.sourceLabel,
    option.statusLabel,
    option.dependencySummary,
    option.diagnosticLines.join(' '),
    option.nextRunLabel,
    option.value,
    option.label,
  ].join(' ').toLowerCase()
  return haystack.includes(searchText.value)
}

function normalizeOption(option: NodeSchemaOption): DisplayOption {
  const value = String(option.value || '').trim()
  const label = String(option.label || value).trim()
  const original = splitLabel(label, value)
  const originalDescription = String(option.description || '').trim() || original.description
  const { title, description } = option.kind === 'skill'
    ? localizedSkill(option.source, original.title, originalDescription)
    : { title: original.title, description: originalDescription }
  const meta = option.kind === 'knowledge' || shouldShowMeta(value, title, description) ? value : ''
  const status = String(option.status || '').trim()
  const diagnosticLines = option.kind === 'skill' && status === 'unavailable'
    ? [t('nodeUi.selectedSkillUnavailable', { name: value })]
    : normalizeStringList(option.diagnostics).slice(0, 3)
  const isDraftSelected = selectedSet.value.has(value)
  const hasPersistedEnabled = typeof option.enabled === 'boolean'
  const nextRunLabel =
    !option.default_availability && option.effective === 'next_agent_run' && hasPersistedEnabled && option.enabled !== isDraftSelected
      ? (isDraftSelected ? t('nodeUi.enablesNextRun') : t('nodeUi.disablesNextRun'))
      : ''
  return {
    ...option,
    value,
    label,
    title,
    description,
    meta,
    sourceLabel: normalizeBadgeText(option.source),
    statusLabel: option.default_availability && status !== 'error' && status !== 'unavailable'
      ? t(option.default_availability === 'chat_with_memory' ? 'nodeUi.defaultSkillWithMemory' : 'nodeUi.defaultSkill')
      : normalizeBadgeText(status),
    statusClass: normalizeStatusClass(status),
    dependencySummary: summarizeDependencies(option.dependencies),
    diagnosticLines,
    nextRunLabel,
  }
}

function splitLabel(label: string, value: string) {
  const separator = [' - ', ' — ', ' – '].find((token) => label.includes(token))
  if (separator) {
    const [rawTitle, ...rest] = label.split(separator)
    return {
      title: cleanTitle(rawTitle || value),
      description: rest.join(separator).trim(),
    }
  }

  const title = cleanTitle(label || value)
  return {
    title,
    description: '',
  }
}

function cleanTitle(text: string) {
  const trimmed = String(text || '').trim()
  if (!trimmed) return t('nodeUi.untitled')
  const normalized = trimmed.replace(/\\/g, '/').replace(/\/+$/g, '')
  if (!normalized.includes('/') && !normalized.startsWith('.')) return normalized
  const lastPart = normalized.split('/').filter(Boolean).pop() || normalized
  return lastPart.replace(/\.py$/i, '') || normalized
}

function shouldShowMeta(value: string, title: string, description: string) {
  if (!value || description) return false
  return value !== title && (value.includes('/') || value.includes('\\'))
}

function normalizeBadgeText(value: unknown) {
  const text = String(value || '').trim()
  const keys: Record<string, string> = { selected: 'nodeUi.enabled', available: 'nodeUi.available', unavailable: 'nodeUi.badgeUnavailable', error: 'nodeUi.badgeError', workspace: 'nodeUi.badgeWorkspace', node_workspace: 'skillMention.nodeWorkspace', skill: 'nodeUi.skills', plugin: 'nodeUi.plugins', project: 'skillSource.project', user: 'skillSource.user', custom: 'skillSource.custom', codex: 'skillSource.codex' }
  return keys[text] ? t(keys[text]) : text
}

function normalizeStatusClass(status: string) {
  const normalized = String(status || '').trim().toLowerCase()
  if (normalized === 'error') return 'is-error'
  if (normalized === 'unavailable') return 'is-unavailable'
  if (normalized === 'selected') return 'is-selected-status'
  return ''
}

function normalizeStringList(value: unknown) {
  if (!Array.isArray(value)) return []
  return value.map((item) => String(item || '').trim()).filter(Boolean)
}

function summarizeDependencies(value: unknown) {
  if (!Array.isArray(value) || value.length === 0) return ''
  const counts = new Map<string, number>()
  for (const item of value) {
    if (!item || typeof item !== 'object' || Array.isArray(item)) continue
    const kind = String((item as Record<string, unknown>).kind || '').trim()
    const id = String((item as Record<string, unknown>).id || '').trim()
    if (!kind || !id) continue
    counts.set(kind, (counts.get(kind) || 0) + 1)
  }
  const parts = Array.from(counts.entries())
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([kind, count]) => `${count} ${normalizeBadgeText(kind)}`)
  return parts.length ? t('nodeUi.includes', { items: parts.join(', ') }) : ''
}
</script>

<template>
  <div class="multi-select-panel">
    <div class="multi-select-status" aria-live="polite">
      <span>{{ t('nodeUi.enabledCount', { count: selectedOptions.length }) }}</span>
      <span>{{ t('nodeUi.totalCount', { count: displayOptions.length }) }}</span>
      <span v-if="hasSearch">{{ t('nodeUi.matchCount', { count: visibleOptionCount }) }}</span>
    </div>

    <div v-if="displayOptions.length === 0" class="multi-select-empty">
      {{ emptyText }}
    </div>

    <template v-else>
      <div class="multi-select-group-heading">{{ t('nodeUi.enabled') }}</div>
      <div v-if="visibleSelectedOptions.length" class="multi-select-list">
        <FieldMultiSelectOption
          v-for="option in visibleSelectedOptions"
          :key="`selected-option-${option.value}`"
          :option="option"
          selected
          diagnostic-key-prefix="selected-diagnostic"
          @toggle="emit('toggle', $event)"
        />
      </div>
      <div v-else-if="hasSearch && selectedOptions.length" class="multi-select-empty compact">
        {{ t('nodeUi.noMatchingEnabled', { label: itemName }) }}
      </div>
      <div v-else class="multi-select-empty compact">
        {{ t('nodeUi.noneEnabled', { label: itemName }) }}
      </div>

      <details class="multi-select-available" :open="hasSearch || availableOpen" @toggle="onAvailableToggle">
        <summary>
          <span>{{ t('nodeUi.available') }}</span>
          <span>{{ hasSearch ? visibleAvailableOptions.length : availableOptions.length }}</span>
          <span class="multi-select-disclosure" aria-hidden="true">{{ t(hasSearch || availableOpen ? 'nodeUi.collapse' : 'nodeUi.expand') }}</span>
        </summary>
        <div class="multi-select-list available-list">
          <FieldMultiSelectOption
            v-for="option in visibleAvailableOptions"
            :key="`available-option-${option.value}`"
            :option="option"
            :selected="false"
            diagnostic-key-prefix="available-diagnostic"
            @toggle="emit('toggle', $event)"
          />
          <div
            v-if="hasSearch && visibleAvailableOptions.length === 0 && availableOptions.length"
            class="multi-select-empty compact"
          >
            {{ t('nodeUi.noMatchingAvailable', { label: itemName }) }}
          </div>
          <div v-else-if="availableOptions.length === 0" class="multi-select-empty compact">
            {{ t('nodeUi.allEnabled', { label: itemName }) }}
          </div>
        </div>
      </details>
    </template>
  </div>
</template>

<style scoped>
.multi-select-panel {
  display: flex;
  flex-direction: column;
  gap: 8px;
  border: 1px solid var(--theme-panel-node-side-editor-input-border, rgba(148, 163, 184, 0.22));
  border-radius: 8px;
  background: var(--theme-panel-node-side-editor-input-background, rgba(15, 23, 42, 0.72));
  padding: 8px;
  width: 100%;
  min-width: 0;
}

.multi-select-status,
.multi-select-available summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(148, 163, 184, 0.9));
  font-size: 11px;
  line-height: 1.2;
}

.multi-select-status span:last-child,
.multi-select-available summary span:nth-child(2) {
  color: var(--text-secondary);
}

.multi-select-group-heading {
  color: var(--theme-panel-node-side-editor-text-primary, #e2e8f0);
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0;
  text-transform: uppercase;
}

.multi-select-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 220px;
  overflow: auto;
  padding-right: 2px;
}

.available-list {
  margin-top: 8px;
  max-height: 260px;
}

.multi-select-available {
  border-top: 1px solid var(--border-light);
  padding-top: 8px;
}

.multi-select-available summary {
  cursor: pointer;
  list-style: none;
}

.multi-select-available summary::-webkit-details-marker {
  display: none;
}

.multi-select-disclosure {
  color: #7dd3fc;
  font-size: 11px;
}

.multi-select-empty {
  font-size: 12px;
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(148, 163, 184, 0.78));
  border: 1px dashed var(--theme-panel-node-side-editor-input-border, rgba(148, 163, 184, 0.2));
  border-radius: 8px;
  padding: 10px;
}

.multi-select-empty.compact {
  padding: 8px;
}
</style>
