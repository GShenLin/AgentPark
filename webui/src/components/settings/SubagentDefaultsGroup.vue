<script setup lang="ts">
import { computed } from 'vue'
import type { ProviderInfo } from '../../api'
import { providerModelIds } from '../../composables/useAgentNodeCreateSchema'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{
  modelValue: Record<string, unknown>
  providers: ProviderInfo[]
}>()

const emit = defineEmits<{ 'update:modelValue': [value: Record<string, unknown>] }>()

const REASONING_EFFORTS = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'auto'] as const

const providerId = computed(() => String(props.modelValue.provider_id || '').trim())
const modelId = computed(() => String(props.modelValue.model || '').trim())
const thinking = computed(() => String(props.modelValue.thinking || '').trim())
const reasoningEffort = computed(() => String(props.modelValue.reasoning_effort || '').trim())
const maxConcurrency = computed(() => {
  const value = props.modelValue.max_concurrency
  return value === null || value === undefined ? '' : String(value)
})
const timeoutSec = computed(() => {
  const value = props.modelValue.timeout_sec
  return value === null || value === undefined ? '' : String(value)
})
const models = computed(() => providerModelIds(props.providers.find(p => p.id === providerId.value)))
const hasCustomValues = computed(() => Object.keys(props.modelValue || {}).length > 0)

function update(patch: Record<string, unknown>) {
  const next: Record<string, unknown> = { ...(props.modelValue || {}) }
  for (const [key, value] of Object.entries(patch)) {
    if (value === '' || value === null || value === undefined) delete next[key]
    else next[key] = value
  }
  emit('update:modelValue', next)
}

function onProviderChange(value: string) {
  const nextId = String(value || '').trim()
  update({ provider_id: nextId, model: '' })
}

function onNumberChange(key: 'max_concurrency' | 'timeout_sec', value: string) {
  const text = String(value || '').trim()
  if (!text) {
    update({ [key]: '' })
    return
  }
  const parsed = Number(text)
  if (Number.isFinite(parsed)) update({ [key]: Math.trunc(parsed) })
}

function reset() {
  emit('update:modelValue', {})
}
</script>

<template>
  <section class="settings-group subagent-defaults">
    <header>
      <h2>{{ t('defaults.subagent') }}</h2>
      <ActionButton compact :disabled="!hasCustomValues" @click="reset">
        {{ t('defaults.resetSubagent') }}
      </ActionButton>
    </header>
    <p>{{ t('defaults.subagentHelp') }}</p>
    <div class="form-grid">
      <label>
        <span>{{ t('provider.id') }}</span>
        <FormSelect :model-value="providerId" @update:model-value="onProviderChange">
          <option value="">{{ t('defaults.subagentInheritParent') }}</option>
          <option v-if="providerId && !providers.some(p => p.id === providerId)" disabled :value="providerId">
            {{ providerId }}
          </option>
          <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.id }}</option>
        </FormSelect>
      </label>

      <label v-if="providerId">
        <span>{{ t('provider.model') }}</span>
        <FormSelect :model-value="modelId" @update:model-value="update({ model: $event })">
          <option value="">{{ t('defaults.subagentUseProviderModel') }}</option>
          <option v-if="modelId && !models.includes(modelId)" disabled :value="modelId">{{ modelId }}</option>
          <option v-for="id in models" :key="id" :value="id">{{ id }}</option>
        </FormSelect>
      </label>

      <label>
        <span>{{ t('defaults.subagentThinking') }}</span>
        <FormSelect :model-value="thinking" @update:model-value="update({ thinking: $event })">
          <option value="">{{ t('defaults.subagentDefaultOption') }}</option>
          <option value="enabled">{{ t('defaults.subagentEnabled') }}</option>
          <option value="disabled">{{ t('defaults.subagentDisabled') }}</option>
        </FormSelect>
      </label>

      <label>
        <span>{{ t('defaults.subagentReasoningEffort') }}</span>
        <FormSelect :model-value="reasoningEffort" @update:model-value="update({ reasoning_effort: $event })">
          <option value="">{{ t('defaults.subagentDefaultOption') }}</option>
          <option v-for="effort in REASONING_EFFORTS" :key="effort" :value="effort">{{ effort }}</option>
        </FormSelect>
      </label>

      <label>
        <span>{{ t('defaults.subagentMaxConcurrency') }}</span>
        <FormTextInput
          :model-value="maxConcurrency"
          type="number"
          min="1"
          max="8"
          step="1"
          placeholder="4"
          @update:model-value="onNumberChange('max_concurrency', $event)"
        />
      </label>

      <label>
        <span>{{ t('defaults.subagentTimeoutSec') }}</span>
        <FormTextInput
          :model-value="timeoutSec"
          type="number"
          min="5"
          max="600"
          step="1"
          placeholder="180"
          @update:model-value="onNumberChange('timeout_sec', $event)"
        />
      </label>
    </div>
  </section>
</template>

<style scoped>
.settings-group { border: 1px solid var(--settings-line, var(--border-subtle)); border-radius: 8px; padding: 12px; background: var(--settings-card, var(--bg-secondary)); }
header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
h2 { margin: 0; font-size: 15px; }
p { margin: 10px 0 12px; color: var(--settings-muted, var(--text-secondary)); font-size: 12px; line-height: 1.5; }
.form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; }
label { display: flex; flex-direction: column; gap: 6px; font-size: 12px; color: var(--text-secondary); }
label span { color: var(--text-primary); font-weight: 500; }
</style>
