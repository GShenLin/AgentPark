<script setup lang="ts">
import { computed } from 'vue'
import type { ProviderInfo } from '../../api'
import type { SettingsDocument } from '../../settingsApi'
import { providerModelIds } from '../../composables/useAgentNodeCreateSchema'
import { t } from '../../i18n'

import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{
  data: Record<string, unknown>
  providers: ProviderInfo[]
  automatic?: SettingsDocument['automatic_actor']
}>()
const emit = defineEmits<{ 'update:data': [data: Record<string, unknown>] }>()

const efforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']
const msg = (key: string) => t('computerUse.' + key)
const providerId = computed(() => String(props.data.provider_id ?? ''))
const modelId = computed(() => String(props.data.model ?? ''))
const availableModels = computed(() => providerModelIds(props.providers.find(p => p.id === providerId.value)))
const missingProvider = computed(() => !!providerId.value && !props.providers.some(p => p.id === providerId.value))
const missingModel = computed(() => !!modelId.value && availableModels.value.length > 0 && !availableModels.value.includes(modelId.value))

function update(key: string, value: unknown) {
  emit('update:data', { ...props.data, [key]: value })
}

function selectProvider(nextProvider: string) {
  if (!nextProvider) {
    emit('update:data', { ...props.data, provider_id: '', model: '' })
    return
  }
  const provider = props.providers.find(p => p.id === nextProvider)
  emit('update:data', { ...props.data, provider_id: nextProvider, model: providerModelIds(provider)[0] || '' })
}
</script>

<template>
  <div class="defaults-form computer-use">
    <p class="intro">{{ msg('intro') }}</p>
    <section class="settings-group">
      <h2>{{ msg('actor') }}</h2>
      <p v-if="!providerId && automatic" class="route">
        {{ msg('resolved') }} · {{ automatic.provider_id }} / {{ automatic.model }}
      </p>
      <div class="form-grid">
        <label>{{ msg('provider') }}
          <FormSelect :model-value="providerId" @change="selectProvider($event)">
            <option value="">{{ msg('auto') }}</option>
            <option v-if="missingProvider" :value="providerId" disabled>{{ providerId }}</option>
            <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.id }}</option>
          </FormSelect>
        </label>
        <label>{{ msg('model') }}
          <FormTextInput
            v-if="providerId && availableModels.length === 0"
            :model-value="modelId"
            @update:model-value="update('model', $event)"
          />
          <FormSelect
            v-else
            :model-value="modelId"
            :disabled="!providerId"
            @change="update('model', $event)"
          >
            <option value="">{{ providerId ? msg('choose') : msg('auto') }}</option>
            <option v-if="missingModel" :value="modelId" disabled>{{ modelId }}</option>
            <option v-for="id in availableModels" :key="id" :value="id">{{ id }}</option>
          </FormSelect>
        </label>
        <label>{{ msg('effort') }}
          <FormSelect :model-value="String(data.reasoning_effort ?? 'low')" @change="update('reasoning_effort', $event)">
            <option value="">{{ msg('inherit') }}</option>
            <option v-for="e in efforts" :key="e" :value="e">{{ e }}</option>
          </FormSelect>
        </label>
      </div>
    </section>

    <section class="settings-group">
      <h2>{{ msg('execution') }}</h2>
      <div class="form-grid">
        <label>{{ msg('desktop_steps') }}
          <FormTextInput
            type="number"
            name="desktop_steps"
            min="1"
            max="100"
            :model-value="String(data.desktop_steps ?? 12)"
            @update:model-value="update('desktop_steps', Math.max(1, Number($event) || 12))"
          />
        </label>
        <label>{{ msg('game_steps') }}
          <FormTextInput
            type="number"
            name="game_steps"
            min="1"
            :model-value="data.game_steps == null ? '' : String(data.game_steps)"
            @update:model-value="update('game_steps', $event === '' ? null : Math.max(1, Number($event)))"
          />
        </label>
        <label>Live Review Interval (ms)
          <FormTextInput
            type="number"
            name="live_review_interval_ms"
            min="100"
            max="2000"
            :model-value="String(data.live_review_interval_ms ?? 250)"
            @update:model-value="update('live_review_interval_ms', Math.max(100, Number($event) || 250))"
          />
        </label>
      </div>
      <div class="toggles">
        <label v-for="key in ['enable_hud', 'use_websocket', 'stream_steps']" :key="key" class="toggle-header">
          <FormCheckbox :name="key" :model-value="data[key] === true" @update:model-value="update(key, $event)" />
          {{ msg(key) }}
        </label>
      </div>
    </section>
  </div>
</template>
