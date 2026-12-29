<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { voiceFieldChanges, voiceFieldOptions, voiceProviderHint } from '../../voice/voiceSettingsFields'
import { useGatewayVoiceDiscovery } from '../../voice/useGatewayVoiceDiscovery'
import type { ProviderInfo } from '../../api'
import { appErrorMessage } from '../../appErrorMessage'
import { useNodePromptLibrary } from './useNodePromptLibrary'
import { useProviderModelRefresh } from './useProviderModelRefresh'
import { ASSET_FIELD_KEYS } from '../../composables/droppedPaths'
import {
  AGENT_SUPPORT_MODE_ORDER,
  agentProviderModes,
  cliProviderModes,
  PROVIDER_HARNESS_NODE_TYPES,
  dedupeStrings,
  normalizeSwitch,
  normalizeToolSelection,
  providerReasoningEffortOptions,
  providerThinkingDefault,
  providerModelIds,
  providerModes,
  switchOptions,
} from '../../composables/useAgentNodeCreateSchema'
import {
  getSchemaFieldHint,
  getSchemaFieldLabel,
  getSchemaFieldOptions,
  getSchemaFieldText,
  getSchemaFieldType,
  getSchemaInputAttrs,
  getSchemaInputType,
  isSchemaBooleanValue,
  isSchemaSelectField,
  normalizeSchemaFieldValue,
} from '../../composables/nodeSchemaFields'
import FieldMultiSelect from './FieldMultiSelect.vue'
import FieldCombobox from './FieldCombobox.vue'
import AcpConfigFields from './AcpConfigFields.vue'
import FieldColorPicker from './FieldColorPicker.vue'
import FieldFileListPicker from './FieldFileListPicker.vue'
import FieldImageDimensions from './FieldImageDimensions.vue'
import {
  createNodeConfigFieldSections,
  type NodeConfigFieldSection,
} from './nodeConfigFieldGroups'
import ActionButton from '../ActionButton.vue'
import ExpandableTextarea from '../ExpandableTextarea.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import ProviderSelect from '../ProviderSelect.vue'
import WorkingPathField from './WorkingPathField.vue'
import { t } from '../../i18n'
import { schemaText, providerFeatureHint } from '../../i18n/nodeSchema'

type NodeFields = Record<string, any>
type NodeConfigFieldApplyMode = 'immediate' | 'explicit'

const props = withDefaults(defineProps<{
  typeId: string
  schema: Record<string, any>
  fields: NodeFields
  providers: ProviderInfo[]
  availableTools: string[]
  enablePromptLibrary?: boolean
  forPreset?: boolean
  dropTargetKey?: string
  uploadingKey?: string
  enableAssetDrop?: boolean
  resetKey?: string
  explicitDirtyKeys?: string[]
  applyingKey?: string
  applyDisabled?: boolean
}>(), {
  enablePromptLibrary: false,
  dropTargetKey: '',
  uploadingKey: '',
  enableAssetDrop: false,
  resetKey: '',
  explicitDirtyKeys: () => [],
  applyingKey: '',
  applyDisabled: false,
})

const emit = defineEmits<{
  ready: [value: boolean]
  'update-field': [key: string, value: any, applyMode?: NodeConfigFieldApplyMode]
  'field-dragover': [key: string, event: DragEvent]
  'field-dragleave': [key: string, event: DragEvent]
  'field-drop': [key: string, event: DragEvent]
  'field-error': [message: string]
  'apply-field': [key: string]
  'models-refreshed': [providerId: string]
}>()

const multiSelectSearchQueries = ref<Record<string, string>>({})
const {
  busyProviderId: modelRefreshBusyProviderId,
  errorMessage: modelRefreshError,
  refreshedOptions: refreshedModelOptions,
  clearError: clearModelRefreshError,
  clearProviderCache: clearRefreshedModelCache,
  refresh: runProviderModelRefresh,
} = useProviderModelRefresh()
const { promptEditorRef, promptActionBusy, promptActionMessage, promptLibraryMode, promptLibraryField, promptLibraryFiles, promptSaveFilename, isPromptLibraryField, isPromptLibraryOpen, defaultPromptFilename, promptLibrarySelectValue, selectPromptLibraryFile, saveSystemPrompt, loadSystemPrompt, openPromptLibraryForField, clearPromptMessage } = useNodePromptLibrary(props, getFieldLabel, message => emit('field-error', message))
const schemaKeys = computed(() => Object.keys(props.schema || {}).filter((key) => (
  shouldShowField(key)
)))
const providerOptions = computed(() => dedupeStrings(
  props.providers
    .filter((provider) => {
      if (props.typeId === 'agent_node') return agentProviderModes(provider).length > 0
      if (PROVIDER_HARNESS_NODE_TYPES.includes(props.typeId)) return cliProviderModes(provider).length > 0
      return true
    })
    .map((provider) => String(provider.id || '').trim())
    .filter(Boolean),
))
const toolOptions = computed(() => dedupeStrings(props.availableTools).sort((a, b) => a.localeCompare(b)))
const unavailableProviderId = computed(() => {
  if (!schemaKeys.value.includes('provider_id') || !isProviderField('provider_id')) return ''
  const id = String(props.fields.provider_id ?? '').trim()
  return providerOptions.value.includes(id) ? '' : id
})
const activeSupportModes = computed(() => {
  if (props.forPreset && props.typeId === 'agent_node') return [...AGENT_SUPPORT_MODE_ORDER]
  const provider = getSelectedProvider()
  if (!provider) return []
  return props.typeId === 'agent_node' ? agentProviderModes(provider) : providerModes(provider)
})
const fieldSections = computed(() => createNodeConfigFieldSections(
  props.typeId,
  schemaKeys.value,
  props.schema,
  activeSupportModes.value,
))
const fieldGroupOpen = ref<Record<string, boolean>>({})
const explicitDirtyKeySet = computed(() => new Set(props.explicitDirtyKeys))

function setField(key: string, value: any, applyMode: NodeConfigFieldApplyMode = 'immediate') {
  if (isPromptLibraryField(key)) clearPromptMessage()
  const changes = props.typeId === 'agent_node' ? voiceFieldChanges(voiceSchema.value, props.fields, key, value) : { [key]: value }
  // Synchronous changes are persisted together by the form's auto-apply queue.
  for (const [field, next] of Object.entries(changes)) emit('update-field', field, next, applyMode)

}

function setExplicitField(key: string, value: any) {
  setField(key, value, 'explicit')
}

function isExplicitDirty(key: string) {
  return explicitDirtyKeySet.value.has(key)
}

function isProviderField(key: string) {
  if (key !== 'provider_id') return false
  return (
    props.typeId === 'agent_node' ||
    PROVIDER_HARNESS_NODE_TYPES.includes(props.typeId)
  )
}

function setProvider(providerId: string) {
  const normalizedProviderId = String(providerId || '').trim()
  setField('provider_id', String(providerId || '').trim())
  if (props.typeId !== 'agent_node' && !PROVIDER_HARNESS_NODE_TYPES.includes(props.typeId)) return
  const provider = props.providers.find((item) => String(item.id || '').trim() === normalizedProviderId)
  const modelIds = providerModelIds(provider)
  setField('model', modelIds[0] || '')
  if (props.typeId === 'agent_node') setField('thinking', providerThinkingDefault(provider))
  if (['hermes_agent_node', 'openclaw_node', 'minimax_code_node', 'opencode_node', 'antigravity_node'].includes(props.typeId)) {
    const feature = provider?.features?.reasoning_effort
    const efforts = feature?.supported ? feature.values || [] : []
    const current = String(props.fields.reasoning_effort || '')
    if (!efforts.includes(current)) setField('reasoning_effort', efforts[0] || '')
  }
}

function isWebSearchField(key: string) {
  return props.typeId === 'agent_node' && key === 'web_search'
}

function isThinkingField(key: string) {
  return props.typeId === 'agent_node' && key === 'thinking'
}

function isReasoningEffortField(key: string) {
  return props.typeId === 'agent_node' && key === 'reasoning_effort'
}

function shouldShowField(key: string) {
  const field = props.schema?.[String(key || '').trim()]
  if (!(field && typeof field === 'object' && !Array.isArray(field))) return true
  if (field.hidden === true) return false
  const operations = Array.isArray(field.operations) ? field.operations.map((item: unknown) => String(item || '').trim()) : []
  if (operations.length > 0) {
    return operations.includes(String(props.fields.audio_operation || 'generate').trim())
  }
  const visibleWhen = field.visible_when
  if (visibleWhen && typeof visibleWhen === 'object' && !Array.isArray(visibleWhen)) {
    const dependency = String(visibleWhen.field || '').trim()
    if (!dependency || !Object.prototype.hasOwnProperty.call(visibleWhen, 'equals')) return false
    const current = props.fields[dependency] !== undefined ? props.fields[dependency] : props.schema?.[dependency]?.default
    return current === visibleWhen.equals
  }
  return true
}

function isComboboxField(key: string) {
  return String(props.schema?.[key]?.type || '').trim().toLowerCase() === 'combobox'
}

function isModelRefreshableField(key: string) {
  if (key !== 'model' || props.forPreset) return false
  if (props.typeId !== 'agent_node' && !PROVIDER_HARNESS_NODE_TYPES.includes(props.typeId)) return false
  return Boolean(getSelectedProvider()) && !unavailableProviderId.value
}

async function refreshSelectedProviderModels() {
  const provider = getSelectedProvider()
  const providerId = String(provider?.id || '').trim()
  if (!providerId) return
  const updated = await runProviderModelRefresh(providerId)
  if (updated) emit('models-refreshed', providerId)
}

function getSelectedProvider() {
  const providerId = String(props.fields.provider_id ?? '').trim()
  if (!providerId) return null
  return props.providers.find((provider) => String(provider.id || '').trim() === providerId) || null
}

function getProviderFeatureHint(key: string) {
  if (props.typeId !== 'agent_node') return ''
  if (!['web_search', 'thinking', 'reasoning_effort', 'tools'].includes(key)) return ''
  const provider = getSelectedProvider()
  const feature = provider?.features?.[key]
  if (!feature || typeof feature !== 'object') return ''
  const providerId = String(provider?.id || '').trim()
  const label = providerId ? `${providerId}: ` : ''
  return label + providerFeatureHint(getFieldLabel(key), feature)
}

function isToolsField(key: string) {
  return props.typeId === 'agent_node' && key === 'tools'
}

function isToolSelectionField(key: string) {
  return isToolsField(key)
}

function getFieldType(key: string) {
  return getSchemaFieldType(props.schema, key)
}

function getFieldContainerTag(key: string) {
  if (props.typeId === 'acp_agent_node' && key === 'acp_config') return 'div'
  return ['color', 'image_dimensions'].includes(getFieldType(key)) ? 'div' : 'label'
}

function getInputType(key: string): 'text' | 'number' {
  return getSchemaInputType(props.schema, key) === 'number' ? 'number' : 'text'
}

function isCheckedValue(value: unknown) {
  return isSchemaBooleanValue(value)
}

function getFieldLabel(key: string) {
  return getSchemaFieldLabel(props.schema, key)
}

function getFieldText(key: string) {
  return getSchemaFieldText(props.schema, key, props.fields[key])
}

function getFieldHint(key: string) {
  const schemaHint = getSchemaFieldHint(props.schema, key)
  const providerHint = getProviderFeatureHint(key)
  return props.schema[key]?.provider_feature ? schemaHint : [schemaHint, providerHint].filter(Boolean).join(' ')
}

function isSelectField(key: string) {
  return isSchemaSelectField(props.schema, key)
}

function getFieldOptions(key: string) {
  if (key === 'model' && unavailableProviderId.value) {
    const savedModel = String(props.fields.model ?? '').trim()
    return savedModel ? [{ value: savedModel, label: savedModel }] : []
  }
  if (key === 'model') {
    const providerId = String(props.fields.provider_id ?? '').trim()
    const refreshed = providerId ? refreshedModelOptions.value[providerId] : undefined
    if (refreshed?.length) return refreshed
  }
  if (props.typeId === 'agent_node') {
    const options = voiceFieldOptions(voiceSchema.value, props.fields, key, checkingSelected.value)
    if (options) return options
  }
  if (isToolSelectionField(key)) {
    const schemaOptions = getSchemaFieldOptions(props.schema, key)
    if (schemaOptions.length) return schemaOptions
    return toolOptions.value.map((value) => ({ value, label: value }))
  }
  return getSchemaFieldOptions(props.schema, key)
}

function getInputAttrs(key: string) {
  return getSchemaInputAttrs(props.schema, key)
}

function isAssetFieldKey(key: string) {
  return ASSET_FIELD_KEYS.has(String(key || '').trim())
}

function isWorkingPathField(key: string) {
  return String(key || '').trim() === 'working_path'
}

function getMultiSelectValue(key: string) {
  if (key === 'skills' && props.typeId === 'agent_node') {
    return (normalizeSchemaFieldValue(props.schema, key, props.fields[key]) as string[])
      .filter(value => value !== 'knowledge')
  }
  if (isToolSelectionField(key)) {
    const allowedTools = getFieldOptions(key).map((option) => option.value)
    return normalizeToolSelection(props.fields[key], allowedTools)
  }
  return normalizeSchemaFieldValue(props.schema, key, props.fields[key]) as string[]
}

function getMultiSelectPlaceholder(key: string) {
  if (key === 'knowledge_ids') return t('nodeUi.selectKnowledge')
  if (String(key || '').trim() === 'plugins') return t('nodeUi.selectPlugins')
  if (isToolsField(key)) return t('nodeUi.selectTools')
  if (String(key || '').trim() === 'mcp_servers') return t('nodeUi.selectMcp')
  if (String(key || '').trim() === 'skills') return t('nodeUi.selectSkills')
  return t('nodeUi.selectField', { label: getFieldLabel(key) })
}

function getMultiSelectLabel(key: string) {
  const selected = new Set(getMultiSelectValue(key))
  const labels = getFieldOptions(key)
    .filter((option) => selected.has(option.value))
    .map((option) => option.label)
  if (!labels.length) return getMultiSelectPlaceholder(key)
  if (labels.length <= 2) return labels.join(', ')
  return t('nodeUi.selectedCount', { count: labels.length })
}

function getMultiSelectEmptyText(key: string) {
  if (key === 'knowledge_ids') return t('nodeUi.emptyKnowledge')
  if (String(key || '').trim() === 'plugins') return t('nodeUi.emptyPlugins')
  if (isToolSelectionField(key)) return t('nodeUi.emptyTools')
  if (String(key || '').trim() === 'mcp_servers') return t('nodeUi.emptyMcp')
  if (String(key || '').trim() === 'skills') return t('nodeUi.emptySkills')
  return t('nodeUi.emptyOptions')
}

function getMultiSelectSearchQuery(key: string) {
  return String(multiSelectSearchQueries.value[key] || '')
}

function setMultiSelectSearchQuery(key: string, value: string) {
  multiSelectSearchQueries.value = {
    ...multiSelectSearchQueries.value,
    [key]: String(value || ''),
  }
}

function getMultiSelectSearchPlaceholder(key: string) {
  return t('nodeUi.searchField', { label: getFieldLabel(key) })
}

function toggleMultiSelectOption(key: string, value: string) {
  const optionValue = String(value || '').trim()
  if (!optionValue) return
  const current = getMultiSelectValue(key)
  const next = current.includes(optionValue)
    ? current.filter((item) => item !== optionValue)
    : [...current, optionValue]
  setField(key, next)
}

function isDropdownMultiSelectField(key: string) {
  if (isToolsField(key)) return true
  return String(props.schema?.[key]?.type || '').trim().toLowerCase() === 'multiselect'
}

function getReasoningEffortValue() {
  return props.fields.reasoning_effort ?? 'high'
}

function getReasoningEffortOptions() {
  return providerReasoningEffortOptions(getSelectedProvider())
}

function resetFieldGroups() {
  fieldGroupOpen.value = {}
}

function isFieldGroupOpen(section: NodeConfigFieldSection) {
  if (!section.collapsible) return true
  return fieldGroupOpen.value[section.id] ?? section.defaultOpen
}

function onFieldGroupToggle(section: NodeConfigFieldSection, event: Event) {
  if (!section.collapsible) return
  const target = event.currentTarget
  if (!(target instanceof HTMLDetailsElement)) return
  fieldGroupOpen.value = {
    ...fieldGroupOpen.value,
    [section.id]: target.open,
  }
}

watch(
  // Disclosure belongs to the selected node, not its editable field values.
  [() => props.resetKey, () => props.typeId],
  () => {
    multiSelectSearchQueries.value = {}
    clearModelRefreshError()
    resetFieldGroups()
  },
)

watch(
  () => String(props.fields.provider_id ?? '').trim(),
  () => {
    clearModelRefreshError()
  },
)

watch(
  () => props.schema?.model?.options,
  () => {
    const providerId = String(props.fields.provider_id ?? '').trim()
    if (providerId) clearRefreshedModelCache(providerId)
  },
)

const { schema: voiceSchema, progress: voiceProgress, errors: voiceErrors, checkingSelected } =
  useGatewayVoiceDiscovery(props, () => (
    props.typeId === 'agent_node' && !props.forPreset && fieldGroupOpen.value.voice === true
    && schemaKeys.value.includes('voice_provider_id')
  ))

watch(
  () => activeSupportModes.value.join('|'),
  () => { multiSelectSearchQueries.value = {} },
)

</script>

<template>
  <div class="node-config-fields">
    <p v-if="unavailableProviderId" class="provider-unavailable" role="status">
      {{ t('nodeUi.providerUnavailable', { provider: unavailableProviderId }) }}
    </p>
    <component
      :is="section.collapsible ? 'details' : 'div'"
      v-for="section in fieldSections"
      :key="section.id"
      :class="section.collapsible ? 'config-field-group' : 'config-field-ungrouped'"
      :open="section.collapsible ? isFieldGroupOpen(section) : undefined"
      @toggle="onFieldGroupToggle(section, $event)"
    >
      <summary v-if="section.collapsible" class="config-field-group-summary">
        {{ section.label }}
      </summary>

      <div class="config-field-group-fields">
        <component
          :is="getFieldContainerTag(key)"
          v-for="key in section.keys"
          :key="key"
          class="field"
          :class="{
            'field-check': getFieldType(key) === 'boolean',
            'field-drop-target': dropTargetKey === key,
            'field-busy': uploadingKey === key,
          }"
        >
          <span class="field-head" :class="{ 'field-head-search': isDropdownMultiSelectField(key) }">
            <span class="field-label">{{ getFieldLabel(key) }}</span>
            <span v-if="isExplicitDirty(key) || isPromptLibraryField(key)" class="field-prompt-actions">
              <ActionButton
                v-if="isExplicitDirty(key)"
                variant="primary"
                compact
                :disabled="applyDisabled || !!applyingKey || !!promptActionBusy"
                @click.prevent.stop="emit('apply-field', key)"
              >
                {{ applyingKey === key ? t('nodeUi.applying') : t('nodeUi.apply') }}
              </ActionButton>
              <ActionButton
                v-if="isPromptLibraryField(key)"
                compact
                :disabled="!!promptActionBusy"
                @click.prevent.stop="openPromptLibraryForField('save', key)"
              >
                {{ t('nodeUi.save') }}
              </ActionButton>
              <ActionButton
                v-if="isPromptLibraryField(key)"
                compact
                :disabled="!!promptActionBusy"
                @click.prevent.stop="openPromptLibraryForField('load', key)"
              >
                {{ promptActionBusy === 'load' ? t('nodeUi.loading') : t('nodeUi.load') }}
              </ActionButton>
            </span>
            <FormTextInput
              v-if="isDropdownMultiSelectField(key)"
              class="field-search-input"
              type="search"
              compact
              :placeholder="getMultiSelectSearchPlaceholder(key)"
              :model-value="getMultiSelectSearchQuery(key)"
              @click.stop
              @keydown.stop
              @update:model-value="setMultiSelectSearchQuery(key, $event)"
            />
          </span>

      <AcpConfigFields v-if="typeId === 'acp_agent_node' && key === 'acp_config'"
        :key="resetKey" :value="fields[key]" @ready="emit('ready', $event)" @change="setField(key, $event)" />
      <div v-else-if="isComboboxField(key) && isModelRefreshableField(key)" class="field-model-row">
        <FieldCombobox
          :id="`node-config-${typeId}-${key}`"
          :value="String(fields[key] ?? '')"
          :options="getFieldOptions(key)"
          :reset-key="`${resetKey}:${key}`"
          @update-value="setField(key, $event)"
        />
        <ActionButton
          compact
          type="button"
          class="field-model-refresh"
          data-action="refresh-node-models"
          :disabled="Boolean(modelRefreshBusyProviderId)"
          :title="t('provider.refreshNodeModels')"
          :aria-label="t('provider.refreshNodeModels')"
          @click.prevent.stop="refreshSelectedProviderModels"
        >
          {{ modelRefreshBusyProviderId === String(fields.provider_id ?? '').trim() ? '…' : '↻' }}
        </ActionButton>
      </div>
      <FieldCombobox
        v-else-if="isComboboxField(key)"
        :id="`node-config-${typeId}-${key}`"
        :value="String(fields[key] ?? '')"
        :options="getFieldOptions(key)"
        :reset-key="`${resetKey}:${key}`"
        @update-value="setField(key, $event)"
      />

      <ProviderSelect
        v-else-if="isProviderField(key)"
        class="field-input"
        :model-value="String(fields.provider_id ?? '')"
        :providers="providers"
        :option-ids="providerOptions"
        :disabled="providerOptions.length === 0"
        @change="setProvider($event)"
      />

      <FormSelect
        v-else-if="isWebSearchField(key)"
        class="field-input"
        :model-value="normalizeSwitch(fields.web_search, 'disabled')"
        @change="setField('web_search', normalizeSwitch($event, 'disabled'))"
      >
        <option v-for="option in switchOptions" :key="`web-${option.value}`" :value="option.value">
          {{ schemaText(option.label, 'option') }}
        </option>
      </FormSelect>

      <FormSelect
        v-else-if="isThinkingField(key)"
        class="field-input"
        :model-value="normalizeSwitch(fields.thinking, providerThinkingDefault(getSelectedProvider()))"
        @change="setField('thinking', normalizeSwitch($event, providerThinkingDefault(getSelectedProvider())))"
      >
        <option v-for="option in switchOptions" :key="`thinking-${option.value}`" :value="option.value">
          {{ schemaText(option.label, 'option') }}
        </option>
      </FormSelect>

      <FormSelect
        v-else-if="isReasoningEffortField(key)"
        class="field-input"
        :model-value="getReasoningEffortValue()"
        @change="setField('reasoning_effort', $event)"
      >
        <option v-for="option in getReasoningEffortOptions()" :key="`reasoning-${option.value}`" :value="option.value">
          {{ schemaText(option.label, 'option') }}
        </option>
      </FormSelect>

      <FieldMultiSelect
        v-else-if="isDropdownMultiSelectField(key)"
        :label="getMultiSelectLabel(key)"
        :item-name="getFieldLabel(key)"
        :options="getFieldOptions(key)"
        :selected-values="getMultiSelectValue(key)"
        :empty-text="getMultiSelectEmptyText(key)"
        :search-query="getMultiSelectSearchQuery(key)"
        :reset-key="`${resetKey}:${key}`"
        @toggle="toggleMultiSelectOption(key, $event)"
      />

      <FieldImageDimensions
        v-else-if="getFieldType(key) === 'image_dimensions'"
        :value="fields[key]"
        :aspect-ratio-value="fields.image_aspect_ratio"
        :field-schema="schema[key]"
        :reset-key="`${resetKey}:${key}`"
        @update-value="setField(key, $event)"
        @update-aspect-ratio="setField('image_aspect_ratio', $event)"
      />

      <div v-else-if="isSelectField(key) && isModelRefreshableField(key)" class="field-model-row">
        <FormSelect
          class="field-input"
          :model-value="String(fields[key] ?? '')"
          @change="setField(key, $event)"
        >
          <option v-for="option in getFieldOptions(key)" :key="`option-${key}-${option.value}`" :value="option.value">
            {{ option.label }}
          </option>
        </FormSelect>
        <ActionButton
          compact
          type="button"
          class="field-model-refresh"
          data-action="refresh-node-models"
          :disabled="Boolean(modelRefreshBusyProviderId)"
          :title="t('provider.refreshNodeModels')"
          :aria-label="t('provider.refreshNodeModels')"
          @click.prevent.stop="refreshSelectedProviderModels"
        >
          {{ modelRefreshBusyProviderId === String(fields.provider_id ?? '').trim() ? '…' : '↻' }}
        </ActionButton>
      </div>

      <FormSelect
        v-else-if="isSelectField(key)"
        class="field-input"
        :model-value="String(fields[key] ?? '')"
        @change="setField(key, $event)"
      >
        <option v-for="option in getFieldOptions(key)" :key="`option-${key}-${option.value}`" :value="option.value">
          {{ option.label }}
        </option>
      </FormSelect>

      <WorkingPathField
        v-else-if="isWorkingPathField(key)"
        :value="String(fields[key] ?? '')"
        :input-attrs="getInputAttrs(key)"
        :remote-enabled="isCheckedValue(fields.remote_enabled)"
        :remote-worker-id="String(fields.remote_worker_id ?? '')"
        @update-value="setField(key, $event)"
        @update-remote="setField('remote_enabled', $event)"
        @update-worker="setField('remote_worker_id', $event)"
        @error="emit('field-error', $event)"
      />

      <FieldColorPicker
        v-else-if="getFieldType(key) === 'color'"
        :value="String(fields[key] ?? '')"
        :default-color="String(schema[key]?.default_color || '#FFFFFF')"
        :auto-label="String(schema[key]?.auto_label || t('nodeUi.auto'))"
        @update-value="setField(key, $event)"
      />

      <FieldFileListPicker
        v-else-if="getFieldType(key) === 'file_list'"
        :value="fields[key]"
        :root-path="String(fields.working_path ?? '')"
        :label="getFieldLabel(key)"
        :reset-key="`${resetKey}:${key}`"
        @update-value="setField(key, $event)"
      />

      <ExpandableTextarea
        v-else-if="getFieldType(key) === 'text' || getFieldType(key) === 'json'"
        :ref="promptEditorRef(key)"
        :model-value="getFieldText(key)"
        :title="getFieldLabel(key)"
        :aria-label="getFieldLabel(key)"
        :rows="3"
        v-bind="getInputAttrs(key)"
        @update:model-value="setExplicitField(key, $event)"
        @dragover="enableAssetDrop ? emit('field-dragover', key, $event) : undefined"
        @dragleave="enableAssetDrop ? emit('field-dragleave', key, $event) : undefined"
        @drop="enableAssetDrop ? emit('field-drop', key, $event) : undefined"
      />

      <FormCheckbox
        v-else-if="getFieldType(key) === 'boolean'"
        class="field-checkbox"
        :model-value="isCheckedValue(fields[key])"
        @update:model-value="setField(key, $event)"
      />

      <FormTextInput
        v-else
        class="field-input"
        :type="getInputType(key)"
        v-bind="getInputAttrs(key)"
        :model-value="String(fields[key] ?? '')"
        @update:model-value="setField(key, $event)"
        @dragover="enableAssetDrop ? emit('field-dragover', key, $event) : undefined"
        @dragleave="enableAssetDrop ? emit('field-dragleave', key, $event) : undefined"
        @drop="enableAssetDrop ? emit('field-drop', key, $event) : undefined"
      />

      <div v-if="isPromptLibraryOpen(key)" class="field-prompt-library" @click.stop @keydown.stop>
        <template v-if="promptLibraryMode === 'save'">
          <FormSelect
            v-if="promptLibraryFiles.length"
            class="field-input field-prompt-name field-prompt-select"
            :model-value="promptLibrarySelectValue()"
            @change="selectPromptLibraryFile"
          >
            <option value="" disabled>{{ t('board.selectPrompt') }}</option>
            <option v-for="filename in promptLibraryFiles" :key="filename" :value="filename">{{ filename }}</option>
          </FormSelect>
          <FormTextInput
            v-model="promptSaveFilename"
            class="field-input field-prompt-name field-prompt-custom-name"
            :placeholder="defaultPromptFilename(key)"
          />
          <ActionButton
            class="field-prompt-confirm"
            variant="primary"
            compact
            :disabled="!!promptActionBusy"
            @click.prevent.stop="saveSystemPrompt(key)"
          >
            {{ promptActionBusy === 'save' ? t('nodeUi.saving') : t('nodeUi.save') }}
          </ActionButton>
        </template>
        <template v-else>
          <FormSelect
            v-if="promptLibraryFiles.length"
            class="field-input field-prompt-name"
            :model-value="promptLibrarySelectValue()"
            @change="selectPromptLibraryFile"
          >
            <option v-for="filename in promptLibraryFiles" :key="filename" :value="filename">{{ filename }}</option>
          </FormSelect>
          <span v-else class="field-prompt-empty">{{ t('board.noPrompts') }}</span>
          <ActionButton
            class="field-prompt-confirm"
            variant="primary"
            compact
            :disabled="!!promptActionBusy || !promptLibraryFiles.length"
            @click.prevent.stop="loadSystemPrompt(key)"
          >
            {{ promptActionBusy === 'load' ? t('nodeUi.loading') : t('nodeUi.load') }}
          </ActionButton>
        </template>
      </div>

          <span v-if="getFieldHint(key)" class="field-hint">{{ getFieldHint(key) }}</span>
          <span v-if="key === 'model' && modelRefreshError" class="field-hint voice-error" role="alert">
            {{ appErrorMessage(modelRefreshError) }}
          </span>
          <template v-if="key === 'voice_provider_id'">
            <span v-if="voiceProgress" class="field-hint" role="status">{{ voiceProgress }}</span>
            <span v-for="message in voiceErrors" :key="message" class="field-hint voice-error" role="alert">{{ message }}</span>
            <span class="field-hint">{{ voiceProviderHint(voiceSchema, fields, !!voiceProgress || !!voiceErrors.length) }}</span>
          </template>
          <span v-if="isPromptLibraryField(key) && promptLibraryField === key && promptActionMessage" class="field-prompt-message">{{ promptActionMessage }}</span>
          <span v-if="enableAssetDrop && isAssetFieldKey(key)" class="field-drop-hint">{{ t('board.dropAssets') }}</span>
        </component>
      </div>
    </component>

  </div>
</template>

<style scoped>
.node-config-fields,
.field {
  display: flex;
  flex-direction: column;
}

.node-config-fields {
  gap: 12px;
  --form-control-border: var(--theme-panel-node-side-editor-input-border, rgba(148, 163, 184, 0.22));
  --form-control-background: var(--theme-panel-node-side-editor-input-background, rgba(15, 23, 42, 0.88));
  --form-control-text: var(--theme-panel-node-side-editor-input-text, #f8fafc);
  --form-control-focus: var(--theme-panel-node-side-editor-input-focus-border, rgba(56, 189, 248, 0.7));
}

.provider-unavailable {
  margin: 0;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.5;
}

.config-field-ungrouped,
.config-field-group-fields {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.config-field-group > .config-field-group-fields {
  padding: 12px;
}

.field {
  gap: 6px;
}

.field :deep(.expandable-textarea__input) {
  font-size: var(--form-control-font-size, inherit);
}

.field-check {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
}

.field-model-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: 6px;
}

.field-model-refresh {
  min-width: 34px;
  height: var(--ui-control-height, 36px);
  padding: 0 8px;
}

.field-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--theme-panel-node-side-editor-text-primary, var(--text-primary));
}

.field-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-width: 0;
}

.field-head-search .field-label {
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.field-search-input {
  flex: 0 1 150px;
  min-width: 96px;
  max-width: 56%;
}

.field-prompt-actions {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex: 0 0 auto;
}

.field-prompt-library {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  min-width: 0;
}

.field-prompt-name {
  flex: 1 1 auto;
  min-width: 0;
}

.field-prompt-select,
.field-prompt-custom-name {
  flex-basis: 160px;
}

.field-prompt-confirm {
  flex: 0 0 auto;
  min-width: 54px;
  padding: 8px 10px;
}

.field-prompt-empty {
  flex: 1 1 auto;
  min-width: 0;
  border: 1px solid var(--border-light);
  border-radius: 10px;
  color: var(--text-secondary);
  font-size: 12px;
  line-height: 1.2;
  padding: 9px 10px;
}

.field-hint,
.field-drop-hint,
.field-prompt-message {
  font-size: 11px;
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(148, 163, 184, 0.78));
  line-height: 1.35;
}

.field-prompt-message {
  color: var(--accent-green);
}

.voice-error {
  color: var(--accent-red);
  overflow-wrap: anywhere;
}

.field-drop-target .field-input {
  border-color: rgba(45, 212, 191, 0.8);
  box-shadow: 0 0 0 1px rgba(45, 212, 191, 0.28);
}

.field-drop-target :deep(.expandable-textarea__input) {
  border-color: rgba(45, 212, 191, 0.8);
  box-shadow: 0 0 0 1px rgba(45, 212, 191, 0.28);
}

.field-busy .field-input {
  opacity: 0.7;
}

.field-busy :deep(.expandable-textarea__input) {
  opacity: 0.7;
}

</style>
