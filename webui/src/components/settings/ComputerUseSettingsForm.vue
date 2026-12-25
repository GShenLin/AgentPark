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
  mcpEndpoint?: SettingsDocument['mcp_endpoint']
}>()
const emit = defineEmits<{ 'update:data': [data: Record<string, unknown>] }>()

const efforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max']
const imageProfiles = ['fast', 'balanced', 'high']
const controlPolicies = ['all', 'keyboard_mouse_safe']
const msg = (key: string) => t('computerUse.' + key)
const providerId = computed(() => String(props.data.provider_id ?? ''))
const modelId = computed(() => String(props.data.model ?? ''))
const availableModels = computed(() => providerModelIds(props.providers.find(p => p.id === providerId.value)))
const missingProvider = computed(() => !!providerId.value && !props.providers.some(p => p.id === providerId.value))
const missingModel = computed(() => !!modelId.value && availableModels.value.length > 0 && !availableModels.value.includes(modelId.value))

const mcpData = computed<Record<string, unknown>>(() => {
  const raw = props.data.mcp
  return {
    enabled: true,
    server_name: 'agentpark-computer-use',
    default_image_profile: 'fast',
    max_image_width: 960,
    jpeg_quality: 74,
    return_screenshot_on_act: true,
    idle_session_timeout_sec: 300,
    default_record_fps: 30,
    default_record_width: 1280,
    allowed_controls: 'all',
    ...(raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}),
  }
})

function update(key: string, value: unknown) {
  emit('update:data', { ...props.data, [key]: value })
}

function updateMcp(key: string, value: unknown) {
  emit('update:data', { ...props.data, mcp: { ...mcpData.value, [key]: value } })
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

    <section class="settings-group">
      <h2>{{ msg('mcp_section') }}</h2>
      <p v-if="mcpEndpoint" class="route">
        {{ msg('mcp_command') }} · {{ mcpEndpoint.command }} {{ mcpEndpoint.args.join(' ') }}
      </p>
      <div class="toggles">
        <label class="toggle-header">
          <FormCheckbox name="mcp_enabled" :model-value="mcpData.enabled === true" @update:model-value="updateMcp('enabled', $event)" />
          {{ msg('mcp_enabled') }}
        </label>
        <label class="toggle-header">
          <FormCheckbox
            name="mcp_return_screenshot_on_act"
            :model-value="mcpData.return_screenshot_on_act === true"
            @update:model-value="updateMcp('return_screenshot_on_act', $event)"
          />
          {{ msg('mcp_return_screenshot_on_act') }}
        </label>
      </div>
      <div class="form-grid">
        <label>{{ msg('mcp_server_name') }}
          <FormTextInput
            name="mcp_server_name"
            :model-value="String(mcpData.server_name ?? 'agentpark-computer-use')"
            @update:model-value="updateMcp('server_name', String($event).trim() || 'agentpark-computer-use')"
          />
        </label>
        <label>{{ msg('mcp_default_image_profile') }}
          <FormSelect
            name="mcp_default_image_profile"
            :model-value="String(mcpData.default_image_profile ?? 'fast')"
            @change="updateMcp('default_image_profile', $event)"
          >
            <option v-for="p in imageProfiles" :key="p" :value="p">{{ p }}</option>
          </FormSelect>
        </label>
        <label>{{ msg('mcp_allowed_controls') }}
          <FormSelect
            name="mcp_allowed_controls"
            :model-value="String(mcpData.allowed_controls ?? 'all')"
            @change="updateMcp('allowed_controls', $event)"
          >
            <option v-for="c in controlPolicies" :key="c" :value="c">{{ c }}</option>
          </FormSelect>
        </label>
        <label>{{ msg('mcp_max_image_width') }}
          <FormTextInput
            type="number"
            name="mcp_max_image_width"
            min="320"
            max="1920"
            :model-value="String(mcpData.max_image_width ?? 960)"
            @update:model-value="updateMcp('max_image_width', Math.min(1920, Math.max(320, Number($event) || 960)))"
          />
        </label>
        <label>{{ msg('mcp_jpeg_quality') }}
          <FormTextInput
            type="number"
            name="mcp_jpeg_quality"
            min="40"
            max="95"
            :model-value="String(mcpData.jpeg_quality ?? 74)"
            @update:model-value="updateMcp('jpeg_quality', Math.min(95, Math.max(40, Number($event) || 74)))"
          />
        </label>
        <label>{{ msg('mcp_idle_session_timeout_sec') }}
          <FormTextInput
            type="number"
            name="mcp_idle_session_timeout_sec"
            min="30"
            max="3600"
            :model-value="String(mcpData.idle_session_timeout_sec ?? 300)"
            @update:model-value="updateMcp('idle_session_timeout_sec', Math.min(3600, Math.max(30, Number($event) || 300)))"
          />
        </label>
        <label>{{ msg('mcp_default_record_fps') }}
          <FormTextInput
            type="number"
            name="mcp_default_record_fps"
            min="10"
            max="60"
            :model-value="String(mcpData.default_record_fps ?? 30)"
            @update:model-value="updateMcp('default_record_fps', Math.min(60, Math.max(10, Number($event) || 30)))"
          />
        </label>
        <label>{{ msg('mcp_default_record_width') }}
          <FormTextInput
            type="number"
            name="mcp_default_record_width"
            min="640"
            max="1920"
            :model-value="String(mcpData.default_record_width ?? 1280)"
            @update:model-value="updateMcp('default_record_width', Math.min(1920, Math.max(640, Number($event) || 1280)))"
          />
        </label>
      </div>
    </section>
  </div>
</template>
