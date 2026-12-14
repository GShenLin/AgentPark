<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { listAgentProfiles, type AgentProfile, type ProviderInfo } from '../../api'
import { apiFetch } from '../../api/http'
import { appErrorMessage } from '../../appErrorMessage'
import { providerModelIds, PROVIDER_HARNESS_NODE_TYPES } from '../../composables/useAgentNodeCreateSchema'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

type Binding = Record<string, string>
type ModelSettings = { experts: Record<string, Binding>; default: Binding; fields: string[] }
const props = defineProps<{ providers: ProviderInfo[] }>()
const emit = defineEmits<{ save: [] }>()
const profiles = ref<AgentProfile[]>([])
const settings = ref<ModelSettings>()
const selected = ref('')
const draft = ref<Binding>({})
const busy = ref(false)
const error = ref('')
const justSaved = ref(false)
const saved = computed(() => settings.value?.experts[selected.value] || {})
const dirty = computed(() => Object.keys(draft.value).length !== Object.keys(saved.value).length ||
  Object.entries(draft.value).some(([key, value]) => saved.value[key] !== value))
const models = computed(() => providerModelIds(props.providers.find(p => p.id === draft.value.provider_id)))
const auxiliary = computed(() => (settings.value?.fields || []).filter(k =>
  k !== 'provider_id' && k !== 'model' &&
  (profiles.value.find(p => p.id === selected.value)?.node_type_id === 'agent_node' ? k !== 'native_model' : k === 'native_model')))

function select(id: string) {
  if (dirty.value && !window.confirm(t('settings.unsavedConfirm'))) return
  selected.value = id
  draft.value = { ...saved.value }
  justSaved.value = false
  error.value = ''
}

function providerChanged(id: string) {
  const { provider_id, model, ...rest } = draft.value
  draft.value = id ? { ...rest, provider_id: id } : rest
  justSaved.value = false
}

function setField(key: string, value: string) {
  const next = { ...draft.value }
  if (value) next[key] = value
  else delete next[key]
  draft.value = next
  justSaved.value = false
}

async function load() {
  busy.value = true
  error.value = ''
  try {
    const [catalog, local] = await Promise.all([
      listAgentProfiles(), apiFetch('/api/profiles/local-models') as Promise<ModelSettings>,
    ])
    profiles.value = catalog.filter(p => p.node_type_id === 'agent_node' || PROVIDER_HARNESS_NODE_TYPES.includes(p.node_type_id))
    settings.value = local
    select(profiles.value[0]?.id || '')
  } catch (cause) {
    error.value = appErrorMessage(cause)
  } finally {
    busy.value = false
  }
}

async function save() {
  if (!settings.value || !dirty.value) return
  busy.value = true
  error.value = ''
  try {
    const result = await apiFetch(`/api/profiles/local-models/${encodeURIComponent(selected.value)}`, {
      method: 'PUT', body: JSON.stringify(draft.value),
    })
    settings.value.experts[selected.value] = result
    draft.value = { ...result }
    justSaved.value = true
  } catch (cause) {
    error.value = appErrorMessage(cause)
    throw cause
  } finally {
    busy.value = false
  }
}

defineExpose({ dirty, save })
onMounted(load)
</script>

<template>
  <section class="settings-group">
    <h2>{{ t('settingsDetail.expertModelSettings') }}</h2>
    <p>{{ t('settingsDetail.expertModelHelp') }}</p>
    <fieldset v-if="profiles.length" :disabled="busy">
      <label>{{ t('settingsDetail.presetName') }}
        <FormSelect :model-value="selected" @change="select">
          <option v-for="p in profiles" :key="p.id" :value="p.id">{{ p.name }} ({{ p.id }})</option>
        </FormSelect>
      </label>
      <label>{{ t('provider.id') }}
        <FormSelect :model-value="draft.provider_id || ''" @change="providerChanged">
          <option value="">{{ t('settingsDetail.inheritProjectModel') }}</option>
          <option v-if="draft.provider_id && !providers.some(p => p.id === draft.provider_id)" disabled :value="draft.provider_id">{{ draft.provider_id }}</option>
          <option v-for="p in providers" :key="p.id" :value="p.id">{{ p.id }}</option>
        </FormSelect>
      </label>
      <label v-if="draft.provider_id">{{ t('provider.model') }}
        <FormSelect :model-value="draft.model || ''" @change="setField('model', $event)">
          <option value="">{{ t('settingsDetail.useProviderModel') }}</option>
          <option v-if="draft.model && !models.includes(draft.model)" disabled :value="draft.model">{{ draft.model }}</option>
          <option v-for="id in models" :key="id" :value="id">{{ id }}</option>
        </FormSelect>
      </label>
      <details>
        <summary>{{ t('settingsDetail.otherModelIds') }}</summary>
        <label v-for="key in auxiliary" :key="key">{{ key }}
          <FormTextInput :model-value="draft[key] || ''" :placeholder="settings?.default[key] || ''" @update:model-value="setField(key, $event)" />
        </label>
      </details>
      <div>
        <ActionButton compact :disabled="!Object.keys(draft).length" @click="draft = {}; justSaved = false">{{ t('settingsDetail.resetExpertModels') }}</ActionButton>
        <ActionButton compact variant="primary" :disabled="!dirty || busy" @click="emit('save')">{{ t('common.save') }}</ActionButton>
      </div>
    </fieldset>
    <p v-if="error" role="alert">{{ error }} <ActionButton v-if="!settings" compact @click="load">{{ t('common.refresh') }}</ActionButton></p>
    <p v-if="dirty || justSaved" role="status">{{ dirty ? t('settingsDetail.expertModelUnsaved', { expert: selected }) : t('settingsDetail.expertModelSaved', { expert: selected }) }}</p>
  </section>
</template>

<style scoped>
section { padding: 12px; border: 1px solid var(--border-subtle); border-radius: 8px; }
h2 { font-size: 15px; margin: 0; }
p { color: var(--text-secondary); font-size: 13px; }
fieldset { padding: 0; margin: 0; border: 0; display: grid; gap: 10px; }
label { display: grid; gap: 4px; font-size: 13px; margin: 4px 0; }
fieldset > div { display: flex; flex-wrap: wrap; gap: 8px; }
</style>
