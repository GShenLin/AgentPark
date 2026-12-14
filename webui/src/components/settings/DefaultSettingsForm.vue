<script setup lang="ts">
import FormTextInput from '../FormTextInput.vue'
import FormSelect from '../FormSelect.vue'
import FormCheckbox from '../FormCheckbox.vue'
import PasteAgentProfileSettingsGroup from './PasteAgentProfileSettingsGroup.vue'
import StorageSettingsGroup from './StorageSettingsGroup.vue'
import AgentCreationDefaultsGroup from './AgentCreationDefaultsGroup.vue'
import SubagentDefaultsGroup from './SubagentDefaultsGroup.vue'
import type { ProviderInfo } from '../../api'
import { t } from '../../i18n'
import { DEFAULT_AGENT_PANEL_SETTINGS } from '../../agentPanelSettings'
import { completionSoundModes, readCompletionPopupEnabled, readCompletionSoundMode } from '../../workAlertSettings'

const props = withDefaults(defineProps<{
  data: Record<string, unknown>
  providers?: ProviderInfo[]
  availableTools?: string[]
  runtime?: {
    active_memories_root?: string
    configured_memories_root?: string
  }
}>(), { providers: () => [], availableTools: () => [] })

const emit = defineEmits<{
  'update:data': [value: Record<string, unknown>]
}>()

function cloneData() {
  return JSON.parse(JSON.stringify(props.data || {})) as Record<string, unknown>
}

function section(name: string) {
  const value = props.data[name]
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function fieldText(sectionName: string, key: string) {
  const value = section(sectionName)[key]
  return value === null || value === undefined ? '' : String(value)
}

function agentCreationDefaults() {
  const value = section('agentNode').creationDefaults
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function subagentDefaults() {
  const value = section('agentNode').subagentDefaults
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {}
}

function setNestedField(sectionName: string, key: string, value: unknown) {
  const next = cloneData()
  const target = {
    ...(next[sectionName] && typeof next[sectionName] === 'object' && !Array.isArray(next[sectionName])
      ? next[sectionName] as Record<string, unknown>
      : {}),
  }
  if (value === '' || value === null || value === undefined) {
    delete target[key]
  } else {
    target[key] = value
  }
  next[sectionName] = target
  emit('update:data', next)
}

function setNestedNumber(sectionName: string, key: string, value: string) {
  const text = String(value || '').trim()
  setNestedField(sectionName, key, text ? Number(text) : '')
}
</script>

<template>
  <div class="defaults-form">
    <StorageSettingsGroup
      :memories-path="fieldText('storage', 'memoriesPath')"
      :runtime="props.runtime"
      @update:memories-path="setNestedField('storage', 'memoriesPath', $event)"
    />

    <PasteAgentProfileSettingsGroup />

    <section class="settings-group">
      <h2>{{ t('defaults.notifications') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.completionSound') }}</span>
          <FormSelect :model-value="readCompletionSoundMode(section('notifications').completionSound)"
            @update:model-value="setNestedField('notifications', 'completionSound', $event)">
            <option v-for="mode in completionSoundModes" :key="mode" :value="mode">{{ t(`defaults.completionSound.${mode}`) }}</option>
          </FormSelect>
          <small>{{ t('defaults.completionSoundHelp') }}</small>
        </label>
        <label class="toggle-field">
          <span class="toggle-header">
            <FormCheckbox :model-value="readCompletionPopupEnabled(section('notifications').completionPopup)"
              @update:model-value="setNestedField('notifications', 'completionPopup', $event)" />
            <span>{{ t('defaults.completionPopup') }}</span>
          </span>
          <small>{{ t('defaults.completionPopupHelp') }}</small>
        </label>
      </div>
    </section>

    <AgentCreationDefaultsGroup :model-value="agentCreationDefaults()" :providers="providers" :available-tools="availableTools"
      @update:model-value="setNestedField('agentNode', 'creationDefaults', $event)" />

    <SubagentDefaultsGroup :model-value="subagentDefaults()" :providers="providers"
      @update:model-value="setNestedField('agentNode', 'subagentDefaults', $event)" />

    <slot name="expert-models" />

    <section class="settings-group">
      <h2>{{ t('defaults.agentPanel') }}</h2>
      <div class="form-grid">
        <label v-for="dimension in (['width', 'height'] as const)" :key="dimension">
          <span>{{ t(dimension === 'width' ? 'defaults.agentPanelWidth' : 'defaults.agentPanelHeight') }}</span>
          <FormTextInput
            :model-value="fieldText('agentPanel', dimension)"
            :placeholder="String(DEFAULT_AGENT_PANEL_SETTINGS[dimension])"
            type="number"
            :min="dimension === 'width' ? 360 : 320"
            max="7680"
            step="1"
            @update:model-value="setNestedNumber('agentPanel', dimension, $event)"
          />
          <small>{{ t('defaults.agentPanelSizeHelp') }}</small>
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ t('defaults.boardLayout') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.gridCellWidth') }}</span>
          <FormTextInput
            :model-value="fieldText('boardLayout', 'gridCellWidth') || '300'"
            type="number"
            min="1"
            @update:model-value="setNestedNumber('boardLayout', 'gridCellWidth', $event)"
          />
        </label>
        <label>
          <span>{{ t('defaults.gridCellHeight') }}</span>
          <FormTextInput
            :model-value="fieldText('boardLayout', 'gridCellHeight') || '320'"
            type="number"
            min="1"
            @update:model-value="setNestedNumber('boardLayout', 'gridCellHeight', $event)"
          />
        </label>
        <label>
          <span>{{ t('defaults.nodeWidth') }}</span>
          <FormTextInput
            :model-value="fieldText('boardLayout', 'nodeWidth') || '230'"
            type="number"
            min="1"
            @update:model-value="setNestedNumber('boardLayout', 'nodeWidth', $event)"
          />
          <small>{{ t('defaults.nodeWidthHelp') }}</small>
        </label>
        <label>
          <span>{{ t('defaults.nodeHeight') }}</span>
          <FormTextInput
            :model-value="fieldText('boardLayout', 'nodeHeight') || '250'"
            type="number"
            min="1"
            @update:model-value="setNestedNumber('boardLayout', 'nodeHeight', $event)"
          />
          <small>{{ t('defaults.nodeHeightHelp') }}</small>
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ t('defaults.server') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.host') }}</span>
          <FormTextInput :model-value="fieldText('server', 'host')" @update:model-value="setNestedField('server', 'host', $event)" />
        </label>
        <label>
          <span>{{ t('defaults.port') }}</span>
          <FormTextInput :model-value="fieldText('server', 'port')" type="number" min="1" max="65535" @update:model-value="setNestedNumber('server', 'port', $event)" />
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ t('defaults.network') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.httpProxy') }}</span>
          <FormTextInput
            :model-value="fieldText('network', 'httpProxy')"
            placeholder="http://127.0.0.1:17891"
            @update:model-value="setNestedField('network', 'httpProxy', $event)"
          />
          <small>{{ t('defaults.proxyHelp') }}</small>
        </label>
        <label>
          <span>{{ t('defaults.noProxy') }}</span>
          <FormTextInput
            :model-value="fieldText('network', 'noProxy')"
            placeholder="localhost,127.0.0.1,::1"
            @update:model-value="setNestedField('network', 'noProxy', $event)"
          />
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ t('defaults.agentNode') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.minSendDelay') }}</span>
          <FormTextInput :model-value="fieldText('agentNode', 'minSendDelayMs')" type="number" min="0" @update:model-value="setNestedNumber('agentNode', 'minSendDelayMs', $event)" />
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ t('defaults.runtime') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.consoleTimeout') }}</span>
          <FormTextInput :model-value="fieldText('consoleCommand', 'timeoutSec')" type="number" min="1" @update:model-value="setNestedNumber('consoleCommand', 'timeoutSec', $event)" />
        </label>
        <label>
          <span>{{ t('defaults.memoryEntries') }}</span>
          <FormTextInput :model-value="fieldText('nodeMemory', 'maxEntries')" type="number" min="1" @update:model-value="setNestedNumber('nodeMemory', 'maxEntries', $event)" />
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ t('defaults.undo') }}</h2>
      <div class="form-grid">
        <label>
          <span>{{ t('defaults.undoSteps') }}</span>
          <FormTextInput :model-value="fieldText('undo', 'maxSteps') || '5'" type="number" min="0" max="100" @update:model-value="setNestedNumber('undo', 'maxSteps', $event)" />
        </label>
      </div>
    </section>
  </div>
</template>

<style scoped src="./DefaultSettingsForm.css"></style>
