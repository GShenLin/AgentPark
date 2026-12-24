<script setup lang="ts">
import { computed, defineAsyncComponent } from 'vue'
import type { ProviderInfo } from '../../api'
import type { SettingsDocument } from '../../settingsApi'
import { providerModelIds } from '../../composables/useAgentNodeCreateSchema'
import { t } from '../../i18n'

import ActionButton from '../ActionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import MissionControl from './MissionControl.vue'

const ComputerUseLibrary = defineAsyncComponent(() => import('./ComputerUseLibrary.vue'))
const roles = ['director', 'actor', 'verifier', 'planner', 'review', 'research'] as const
type Role = typeof roles[number]
type Binding = { source: string; provider_id: string; model: string; reasoning_effort: string }
const props = defineProps<{
  data: Record<string, unknown>
  providers: ProviderInfo[]
  automatic?: SettingsDocument['automatic_actor']
  directors?: SettingsDocument['director_profiles']
}>()
const selectedDirector = computed(() => props.directors?.find(item => item.id === props.data.director_profile))
const emit = defineEmits<{ 'update:data': [data: Record<string, unknown>] }>()
const efforts = ['none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra']
const complex = computed(() => props.data.complex_mission === true)
const visibleRoles = computed<readonly Role[]>(() => complex.value ? roles : ['actor'])
const limits = computed(() => complex.value ? ['desktop_steps', 'game_steps', 'progress_timeout_sec'] : ['desktop_steps', 'game_steps'])
const learning = ['rounds', 'round_sec', 'review_grace_sec']
const minimum: Record<string, number> = { round_sec: 5, review_grace_sec: 0 }
const binding = (key: Role) => props.data[key] as Binding
const models = (key: Role) => providerModelIds(props.providers.find(p => p.id === binding(key).provider_id))
const missing = (key: Role) => !!binding(key).provider_id && !props.providers.some(p => p.id === binding(key).provider_id)
const missingModel = (key: Role) => !!binding(key).model && !models(key).includes(binding(key).model)
function changeMode(enabled: boolean) {
  emit('update:data', { ...props.data, complex_mission: enabled, auto_learn: enabled, assistance: enabled ? 'parallel' : 'auto' })
}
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
      <div class="toggles">
        <label class="toggle-header">
          <FormCheckbox name="complex_mission" :model-value="complex" @update:model-value="changeMode" />
          ComplexMission (PlayGame)
        </label>
      </div>
      <p>{{ msg(complex ? 'teamMode' : 'fastMode') }}</p>
      <MissionControl v-if="complex" :settings="data" :automatic="automatic" :expert="selectedDirector" />
      <div v-if="complex" class="form-grid">
        <label class="toggle-header">
          <FormCheckbox name="ov25_observer" :model-value="data.ov25_observer === true" @update:model-value="update('ov25_observer', $event)" />
          {{ msg('ov25_observer') }}
        </label>
        <label>{{ msg('director_profile') }}
          <FormSelect name="director_profile" :model-value="String(data.director_profile)" @change="update('director_profile', $event)">
            <option v-if="!selectedDirector" :value="String(data.director_profile)" disabled>{{ data.director_profile }}</option>
            <option v-for="item in directors" :key="item.id" :value="item.id">{{ item.name }} · {{ item.id }}</option>
          </FormSelect>
          <p v-if="!selectedDirector" role="alert">{{ msg('missingDirector') }}</p>
          <p v-else class="route">
            {{ msg(selectedDirector.web_search === 'enabled' ? 'searchOn' : 'searchOff') }}
            <template v-if="selectedDirector.tools?.length">· {{ selectedDirector.tools.join(', ') }}</template>
          </p>
        </label>
        <label v-for="key in ['director_interval_sec', 'replay_frames', 'memory_depth']" :key="key">{{ msg(key) }}
          <FormTextInput type="number" :name="key" :min="key === 'replay_frames' ? 2 : 1" :max="key === 'replay_frames' ? 32 : undefined"
            :model-value="String(data[key])" @update:model-value="update(key, Number($event))" />
        </label>
      </div>
      <p v-if="complex">{{ msg('teamPrivacy') }}</p>
    </section>
    <section class="settings-group">
      <header>
        <h2>{{ msg('models') }}</h2>
        <ActionButton v-if="complex" compact @click="followActor">{{ msg('unify') }}</ActionButton>
      </header>
      <article v-for="key in visibleRoles" :key="key" :data-role="key">
        <div class="caption">
          <strong>{{ msg(key) }}</strong>
          <p>{{ msg(key + 'Info') }}</p>
          <template v-if="key === 'director' && binding(key).source === 'auto' && selectedDirector">
            <p v-if="selectedDirector.provider_id && selectedDirector.model" class="route">
              {{ msg('resolved') }} · {{ selectedDirector.provider_id }} / {{ selectedDirector.model }}
            </p>
            <p v-else role="alert">{{ msg('missingBinding') }}</p>
          </template>
          <p v-if="key === 'actor' && binding(key).source === 'auto' && automatic" class="route">
            {{ msg('resolved') }} · {{ automatic.provider_id }} / {{ automatic.model }}
          </p>
        </div>
        <div class="form-grid">
          <label>{{ msg('source') }}
            <FormSelect :model-value="binding(key).source" @change="edit(key, { source: $event, provider_id: '', model: '' })">
              <option v-if="key === 'director'" value="auto">{{ msg('expertModel') }}</option>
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
      <p v-if="complex">{{ msg('privacy') }}</p>
    </section>
    <section v-if="complex" class="settings-group">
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
    <section v-for="group in (complex ? ['runtime', 'learn'] : ['runtime'])" :key="group" class="settings-group">
      <h2>{{ msg(group) }}</h2>
      <div class="form-grid">
        <label v-for="key in (group === 'runtime' ? limits : learning)" :key="key">{{ msg(key) }}
          <FormTextInput type="number" :name="key" :min="minimum[key] ?? 1" step="1"
            :placeholder="['game_steps', 'progress_timeout_sec', 'round_sec'].includes(key) ? msg('empty') : ''"
            :model-value="String(data[key] ?? '')" @update:model-value="update(key, $event === '' ? null : Number($event))" />
        </label>
      </div>
      <div class="toggles">
        <label v-for="key in (group === 'runtime' ? ['enable_hud', 'use_websocket', 'stream_steps'] : [])"
          :key="key" class="toggle-header">
          <FormCheckbox :name="key" :model-value="data[key] === true" @update:model-value="update(key, $event)" />
          {{ msg(key) }}
        </label>
      </div>
      <p v-if="group === 'learn'">{{ msg('note') }}</p>
    </section>
    <section v-if="complex" class="settings-group">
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
