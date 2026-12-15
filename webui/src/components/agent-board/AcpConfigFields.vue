<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { discoverAcp, listAcpTargets, type AcpConfig, type AcpField, type AcpTargetOption } from '../../harnessApi'
import { queryAcpModels, type ModelQueryFailure } from './acpModelDiscovery'
import { t } from '../../i18n'
import { schemaText } from '../../i18n/nodeSchema'
import { schemaCatalogs } from '../../i18n/locales/schemaCatalogs'
import FormCheckbox from '../FormCheckbox.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'

const props = defineProps<{ value: AcpConfig }>()
const emit = defineEmits<{ change: [value: AcpConfig]; ready: [value: boolean] }>()
const fields = ref<AcpField[]>([]), error = ref(''), busy = ref(false)
const targets = ref<AcpTargetOption[]>([]), targetsBusy = ref(false), targetsError = ref('')
const modelRefresh = ref<'local' | 'online' | null>(null)
const modelsError = ref(''), modelProgress = ref('')
const queryErrors = ref<ModelQueryFailure[]>([])
const modelsBusy = computed(() => modelRefresh.value !== null)
type Operation = { config: AcpConfig; change?: [string, string | boolean]; save?: 'selection' | 'defaults' }
const attemptedTarget = ref(props.value.target)
const readyTargets = computed(() => targets.value.filter(t => t.status === 'ready'))
const unavailableTargets = computed(() => targets.value.filter(t => t.status !== 'ready'))
const selectedTarget = computed(() => targets.value.find(t => t.value === attemptedTarget.value))
const native = computed(() => selectedTarget.value?.value === 'agentpark')
const nativeModel = computed(() => native.value ? fields.value.find(f => f.id === 'model') : undefined)
const unavailableModel = computed(() => {
  const model = nativeModel.value
  return !!model && !model.options?.some(option => option.value === model.current)
})
let lastOperation: Operation
let sequence = 0, expectedEcho: string | undefined
let modelSequence = 0
let disposed = false

function fieldLabel(field: AcpField) {
  const key = field.id === 'mode' ? 'collaboration_mode' : field.id
  return native.value && Object.prototype.hasOwnProperty.call(schemaCatalogs.label, key) ? schemaText(key) : field.label
}

function optionLabel(field: AcpField, option: {value: string; label: string}) {
  if (!native.value) return option.label
  if (field.id === 'model') return option.value === 'unbound' ? t('acp.chooseModel') : option.label
  const key = option.value === 'provider_default' ? 'provider default' : option.value
  return Object.prototype.hasOwnProperty.call(schemaCatalogs.option, key) ? schemaText(key, 'option') : option.label
}

function invalidateDiscovery() {
  expectedEcho = undefined
  modelSequence++
  modelRefresh.value = null
  modelsError.value = ''
  queryErrors.value = []
  modelProgress.value = ''
  return ++sequence
}

async function load(op: Operation) {
  const seq = invalidateDiscovery()
  lastOperation = op
  attemptedTarget.value = op.config.target
  busy.value = true
  error.value = ''
  emit('ready', false)
  try {
    const result = await discoverAcp(op.config, op.change)
    if (seq !== sequence) return
    fields.value = result.fields
    if (op.save) {
      const next = { target: op.config.target, selections: op.save === 'defaults' ? {} :
        Object.fromEntries(result.fields.map(f => [f.id, f.current])) }
      expectedEcho = JSON.stringify(next)
      emit('change', next)
    }
    emit('ready', true)
  } catch (e) {
    if (seq !== sequence) return
    fields.value = []
    error.value = String(e)
  } finally {
    if (seq === sequence) busy.value = false
  }
}
function defaults(target: string) {
  if (!readyTargets.value.some(t => t.value === target)) return
  fields.value = []
  return load({ config: { target, selections: {} }, save: 'defaults' })
}

function syncSavedConfig() {
  invalidateDiscovery()
  attemptedTarget.value = props.value.target
  fields.value = []
  busy.value = false
  error.value = ''
  if (selectedTarget.value?.status === 'ready') {
    void load({ config: props.value })
  } else {
    emit('ready', false)
  }
}

async function refreshTargets() {
  if (targetsBusy.value || disposed) return
  targetsBusy.value = true
  targetsError.value = ''
  try {
    const result = await listAcpTargets()
    if (disposed) return
    // A choice or an external config change may have happened during the scan.
    // Compare the current target on both sides of the update, not the one at request time.
    const wasReady = selectedTarget.value?.status === 'ready'
    targets.value = result.targets
    const isReady = selectedTarget.value?.status === 'ready'
    if (wasReady !== isReady) syncSavedConfig()
  } catch (e) {
    if (!disposed) targetsError.value = String(e)
  } finally {
    if (!disposed) targetsBusy.value = false
  }
}

async function refreshNativeModels(source: 'local' | 'online') {
  const model = nativeModel.value
  if (!model || disposed || busy.value || modelRefresh.value === 'online') return
  if (modelRefresh.value === 'local' && source === 'local') return
  // A real model-menu open must supersede a local target-menu read.
  const seq = ++modelSequence
  const stale = () => disposed || seq !== modelSequence
  modelRefresh.value = source
  modelsError.value = ''
  modelProgress.value = ''
  async function reload() {
    const result = await discoverAcp(props.value)
    if (stale()) return
    const options = result.fields.find(f => f.id === 'model')?.options
    if (!options?.length) throw new Error(t('provider.noModels'))
    // Discovery can also return new defaults. Opening a menu must never apply them.
    const wasUnavailable = unavailableModel.value
    fields.value = fields.value.map(field => field.id === 'model' ? { ...field, options } : field)
    if (wasUnavailable !== unavailableModel.value) emit('ready', !unavailableModel.value)
  }
  try {
    if (source === 'local') return await reload()
    queryErrors.value = []
    await queryAcpModels(model, {
      disposed: stale, reload,
      progress(provider, waiting) {
        modelProgress.value = waiting ? t('settingsDetail.modelRefreshWaiting') : provider
          ? t('acp.queryingProvider', { provider }) : t('provider.modelDiscoveryWorking')
      },
      failures(errors) { queryErrors.value = errors },
    })
  } catch (e) {
    if (!stale()) modelsError.value = String(e)
  } finally {
    if (!stale()) modelRefresh.value = null
  }
}

function openMenu(field?: AcpField) {
  if (!field) {
    void refreshTargets()
    void refreshNativeModels('local')
  } else if (field.id === 'model') {
    void refreshNativeModels('online')
  }
}

function onMenuKeydown(event: KeyboardEvent, field?: AcpField) {
  if (event.repeat || event.ctrlKey || event.metaKey) return
  if (event.key === ' ' || event.key === 'Enter' || (event.key === 'F4' && !event.altKey)
    || (event.altKey && event.key === 'ArrowDown')) openMenu(field)
}

watch(() => JSON.stringify(props.value), key => {
  if (key === expectedEcho) { expectedEcho = undefined; return }
  syncSavedConfig()
})
onMounted(() => {
  emit('ready', false)
  void refreshTargets()
})
onBeforeUnmount(() => { disposed = true; sequence++; emit('ready', true) })
</script>
<template>
  <div class="acp-fields" :aria-busy="targetsBusy || busy || modelsBusy">
    <label>{{ t('acp.target') }}
      <FormSelect
        :model-value="attemptedTarget" :disabled="busy"
        @pointerdown.left="openMenu()" @keydown="onMenuKeydown($event)" @change="defaults($event)"
      >
        <option value="" disabled>{{ t('acp.choose') }}</option>
        <option v-if="attemptedTarget && !selectedTarget" :value="attemptedTarget" disabled>{{ attemptedTarget }}</option>
        <option v-for="target in targets" :key="target.value" :value="target.value" :disabled="target.status !== 'ready'">{{ target.label }}</option>
      </FormSelect>
    </label>
    <div class="acp-target-status">
      <small v-if="targetsBusy" role="status">{{ t('acp.checking') }}</small>
      <small v-else-if="targetsError" role="alert">{{ t('acp.listError', { error: targetsError }) }}</small>
      <template v-else>
        <small v-if="attemptedTarget && !selectedTarget" role="status">{{ t('acp.unavailable', { target: attemptedTarget }) }}</small>
        <small v-if="!readyTargets.length" role="status">{{ t('acp.noTargets') }}</small>
        <small v-else-if="native">{{ t('acp.builtin') }}</small>
        <small v-for="target in unavailableTargets" :key="target.value" role="status">
          {{ target.status === 'busy' ? t('acp.busy', { name: target.label }) : t('acp.checkError', { name: target.label, error: target.error }) }}
        </small>
      </template>
    </div>
    <label v-for="f in fields" :key="f.id">{{ fieldLabel(f) }}
      <FormCheckbox
        v-if="f.type === 'boolean'"
        :model-value="Boolean(f.current)"
        :disabled="busy"
        @update:model-value="load({config: value, change: [f.id, $event], save: 'selection'})"
      />
      <FormTextInput
        v-else-if="f.type === 'text'"
        :model-value="String(f.current ?? '')"
        :disabled="busy"
        @change="load({config: value, change: [f.id, $event], save: 'selection'})"
      />
      <FormSelect
        v-else :model-value="String(f.current ?? '')" :disabled="busy"
        @pointerdown.left="openMenu(f)" @keydown="onMenuKeydown($event, f)"
        @change="load({config: value, change: [f.id, $event], save: 'selection'})"
      >
        <option v-if="f.id === 'model' && unavailableModel" disabled :value="f.current">{{ f.current }}</option>
        <option v-for="o in f.options ?? []" :key="o.value" :value="o.value">{{ optionLabel(f, o) }}</option>
      </FormSelect>
      <small v-if="f.id === 'model' && modelsBusy" role="status">{{ modelProgress || t('acp.loading') }}</small>
    </label>
    <details v-if="queryErrors.length" class="acp-query-errors" :open="queryErrors.length === 1">
      <summary role="status">{{ t('acp.providerQueryFailures', { count: queryErrors.length }) }}</summary>
      <small v-for="failure in queryErrors" :key="failure.provider" role="alert">
        {{ failure.provider }} · {{ failure.reason }}
      </small>
    </details>
    <small v-if="busy" role="status">{{ t('acp.loading') }}</small>
    <div v-if="error || modelsError || unavailableModel" role="alert">
      <template v-if="error">
        {{ error }}
        <button type="button" :disabled="busy" @click="load(lastOperation)">{{ t('nodeUi.retry') }}</button>
      </template>
      <small v-if="modelsError">{{ t('acp.modelRefreshError', { error: modelsError }) }}</small>
      <small v-if="unavailableModel">{{ t('gateway.access.model_unavailable') }}</small>
      <button type="button" :disabled="busy" @click="defaults(attemptedTarget)">{{ t('acp.reset') }}</button>
    </div>
  </div>
</template>
<style scoped>
.acp-fields, .acp-fields label, .acp-target-status { display: grid; gap: .35rem; }
.acp-fields { gap: .65rem; }
.acp-query-errors { font-size: .85em; overflow-wrap: anywhere; }
.acp-query-errors summary { cursor: pointer; }
.acp-query-errors small { display: block; margin-top: .35rem; }
</style>
