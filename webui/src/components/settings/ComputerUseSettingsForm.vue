<script setup lang="ts">
import { computed } from 'vue'
import type { ProviderInfo } from '../../api'
import { providerModelIds } from '../../composables/useAgentNodeCreateSchema'
import { t } from '../../i18n'
import ComputerUseLibrary from './ComputerUseLibrary.vue'
import ActionButton from '../ActionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const roles = ['actor', 'verifier', 'planner', 'review', 'research'] as const
type Role = typeof roles[number]
type Binding = { source: string; provider_id: string; model: string; reasoning_effort: string }
const props = defineProps<{ data: Record<string, unknown>; providers: ProviderInfo[]; automatic?: { provider_id: string; model: string } }>()
const emit = defineEmits<{ 'update:data': [data: Record<string, unknown>] }>()
const efforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const limits = ['desktop_steps', 'game_steps', 'progress_timeout_sec']
const learning = ['rounds', 'round_sec', 'review_grace_sec']
const minimum: Record<string, number> = { round_sec: 5, review_grace_sec: 0 }
const binding = (key: Role) => props.data[key] as Binding
const models = (key: Role) => providerModelIds(props.providers.find(p => p.id === binding(key).provider_id))
const missing = (key: Role) => !!binding(key).provider_id && !props.providers.some(p => p.id === binding(key).provider_id)
const missingModel = (key: Role) => !!binding(key).model && !models(key).includes(binding(key).model)
const conflict = computed(() => props.data.assistance === 'off' && (props.data.auto_learn || props.data.progress_timeout_sec != null))
const msg = (key: string) => t('computerUse.' + key)
function update(key: string, value: unknown) {
  emit('update:data', { ...props.data, [key]: value })
}
function edit(role: Role, patch: Partial<Binding>) {
  update(role, { ...binding(role), ...patch })
}
function followActor() {
  const match = { source: 'actor', provider_id: '', model: '', reasoning_effort: '' }
  emit('update:data', { ...props.data, verifier: match, planner: match, review: match })
}
function selectProvider(role: Role, provider_id: string) {
  const provider = props.providers.find(p => p.id === provider_id)
  edit(role, { provider_id, model: providerModelIds(provider)[0] || '' })
}
</script>

<template>
  <div class="defaults-form computer-use">
    <p class="intro">{{ msg('intro') }}</p>
    <section class="settings-group">
      <header>
        <h2>{{ msg('models') }}</h2>
        <ActionButton compact @click="followActor">{{ msg('unify') }}</ActionButton>
      </header>
      <article v-for="key in roles" :key="key" :data-role="key">
        <div class="caption">
          <strong>{{ msg(key) }}</strong>
          <p>{{ msg(key + 'Info') }}</p>
          <p v-if="key === 'actor' && binding(key).source === 'auto' && automatic" class="route">
            {{ msg('resolved') }} · {{ automatic.provider_id }} / {{ automatic.model }}
          </p>
        </div>
        <div class="form-grid">
          <label>{{ msg('source') }}
            <FormSelect :model-value="binding(key).source" @change="edit(key, { source: $event, provider_id: '', model: '' })">
              <option v-if="key === 'actor' || key === 'verifier'" value="auto">{{ msg('auto') }}</option>
              <option v-if="key !== 'actor'" value="actor">{{ msg('follow') }}</option>
              <option value="agent">{{ msg('agent') }}</option>
              <option value="custom">{{ msg('custom') }}</option>
            </FormSelect>
          </label>
          <label>{{ msg('effort') }}
            <FormSelect :model-value="binding(key).reasoning_effort" @change="edit(key, { reasoning_effort: $event })">
              <option value="">{{ msg('inherit') }}</option>
              <option v-for="e in efforts" :key="e" :value="e">{{ e }}</option>
            </FormSelect>
          </label>
          <template v-if="binding(key).source === 'custom'">
            <label>{{ msg('provider') }}
              <FormSelect :model-value="binding(key).provider_id" @change="selectProvider(key, $event)">
                <option value="">{{ msg('choose') }}</option>
                <option v-if="missing(key)" :value="binding(key).provider_id" disabled>{{ binding(key).provider_id }}</option>
                <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.id }}</option>
              </FormSelect>
            </label>
            <label>{{ msg('model') }}
              <FormTextInput
                v-if="binding(key).provider_id && models(key).length === 0"
                :model-value="binding(key).model"
                @update:model-value="edit(key, { model: $event })"
              />
              <FormSelect
                v-else
                :model-value="binding(key).model"
                :disabled="!binding(key).provider_id"
                @change="edit(key, { model: $event })"
              >
                <option v-if="!binding(key).model" value="">{{ msg('choose') }}</option>
                <option v-if="missingModel(key)" :value="binding(key).model" disabled>{{ binding(key).model }}</option>
                <option v-for="id in models(key)" :key="id" :value="id">{{ id }}</option>
              </FormSelect>
            </label>
          </template>
        </div>
      </article>
      <p>{{ msg('effortHelp') }}</p>
      <p>{{ msg('privacy') }}</p>
    </section>
    <section class="settings-group">
      <h2>{{ msg('tracking') }}</h2>
      <div class="form-grid">
        <label>{{ msg('tracker_backend') }}
          <FormSelect :model-value="String(data.tracker_backend)" @change="update('tracker_backend', $event)">
            <option value="auto">{{ msg('auto') }}</option>
            <option value="correlation">{{ msg('correlation') }}</option>
            <option value="vittrack">ViTTrack</option>
          </FormSelect>
        </label>
        <label>{{ msg('coast_ms') }}
          <FormTextInput type="number" name="coast_ms" min="0" max="1500" :model-value="String(data.coast_ms ?? '')"
            @update:model-value="update('coast_ms', $event === '' ? null : Number($event))" />
        </label>
      </div>
      <div class="toggles">
        <label v-for="key in ['pitch_enabled', 'auto_calibrate', 'stuck_detection', 'threat_detection']"
          :key="key" class="toggle-header">
          <FormCheckbox :name="key" :model-value="data[key] === true" @update:model-value="update(key, $event)" />
          {{ msg(key) }}
        </label>
      </div>
      <p>{{ msg('trackingHelp') }}</p>
    </section>
    <section v-for="group in ['runtime', 'learn']" :key="group" class="settings-group">
      <h2>{{ msg(group) }}</h2>
      <div class="form-grid">
        <label v-if="group === 'runtime'">{{ msg('assistance') }}
          <FormSelect :model-value="String(data.assistance)" @change="update('assistance', $event)">
            <option v-for="id in ['auto', 'parallel', 'off']" :key="id" :value="id">{{ msg(id) }}</option>
          </FormSelect>
        </label>
        <label v-for="key in (group === 'runtime' ? limits : learning)" :key="key">{{ msg(key) }}
          <FormTextInput type="number" :name="key" :min="minimum[key] ?? 1" step="1"
            :placeholder="['game_steps', 'progress_timeout_sec', 'round_sec'].includes(key) ? msg('empty') : ''"
            :model-value="String(data[key] ?? '')" @update:model-value="update(key, $event === '' ? null : Number($event))" />
        </label>
      </div>
      <div class="toggles">
        <label v-for="key in (group === 'runtime' ? ['enable_hud', 'use_websocket', 'stream_steps'] : ['auto_learn'])"
          :key="key" class="toggle-header">
          <FormCheckbox :name="key" :model-value="data[key] === true" @update:model-value="update(key, $event)" />
          {{ msg(key) }}
        </label>
      </div>
      <p v-if="group === 'learn'">{{ msg('note') }}</p>
      <p v-if="group === 'runtime' && conflict" role="alert">{{ msg('conflict') }}</p>
    </section>
    <section class="settings-group">
      <h2>{{ msg('library') }}</h2>
      <label>{{ msg('space') }}
        <FormTextInput :model-value="String(data.memory_space ?? 'default')" name="memory_space"
          @update:model-value="update('memory_space', $event)" />
      </label>
      <p>{{ msg('spaceHelp') }}</p>
      <ComputerUseLibrary :space="String(data.memory_space ?? 'default')" />
    </section>
  </div>
</template>

<style scoped src="./DefaultSettingsForm.css"></style>
<style scoped>
.computer-use { container-type: inline-size; color: var(--settings-ink, var(--text-primary)); }
header, .toggles { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
header { justify-content: space-between; margin-bottom: 12px; }
header h2, p { margin: 0; }
p { font-size: 12px; color: var(--settings-muted, var(--text-secondary)); line-height: 1.6; }
.intro { font-size: 13px; }
article { display: grid; grid-template-columns: minmax(160px, 1fr) 2fr; gap: 16px; padding: 14px 0; border-top: 1px solid var(--settings-line, var(--border-subtle)); }
.caption strong { font-size: 13px; }
.caption p { margin-top: 5px; overflow-wrap: anywhere; }
.route { color: var(--settings-ink, var(--text-primary)); }
.form-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.toggles { margin-top: 14px; }
.toggles label { flex-direction: row; align-items: center; gap: 7px; }
.toggles + p { margin-top: 10px; }
[role="alert"] { color: var(--accent-amber); }
label, article > div { min-width: 0; }
@container (max-width: 635px) { article { grid-template-columns: 1fr; gap: 10px; } }
@container (max-width: 420px) { .form-grid { grid-template-columns: 1fr; } }
</style>
