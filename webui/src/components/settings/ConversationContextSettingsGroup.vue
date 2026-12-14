<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { CompactionCatalog, CompactionPolicy, RuntimeCompactionSettings } from '../../conversationContextSettings'
import { advancedFields, conflictingModels, defaultPolicy, materializeCatalog, sessionFields, toolFields } from './compactionForm'
import { t } from '../../i18n'
import AgentInferenceProfileSelect from './AgentInferenceProfileSelect.vue'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import SelectionButton from '../SelectionButton.vue'
import FormCheckbox from '../FormCheckbox.vue'
import FormTextInput from '../FormTextInput.vue'
import ExpandableTextarea from '../ExpandableTextarea.vue'

const props = defineProps<{ data: Record<string, unknown>; defaults?: CompactionCatalog }>()
const emit = defineEmits<{ 'update:data': [value: Record<string, unknown>] }>()
const selectedId = ref('default')
const modelIdsText = ref('')
const catalog = computed(() => props.defaults ? materializeCatalog(props.data, props.defaults) : null)
const selected = computed(() => catalog.value?.overrides.find(entry => entry.id === selectedId.value))
const policy = computed(() => selected.value?.policy || (catalog.value ? defaultPolicy(catalog.value) : null))
const conflicts = computed(() => catalog.value ? conflictingModels(catalog.value) : [])
const historyFields = ['input_tokens', 'retain_tokens', 'summary_tokens'] as const

watch(selectedId, () => { modelIdsText.value = selected.value?.model_ids.join('\n') || '' })

function copyCatalog(): CompactionCatalog {
  return JSON.parse(JSON.stringify(catalog.value)) as CompactionCatalog
}
function publish(next: CompactionCatalog) {
  emit('update:data', { ...next })
}
function updatePolicy(nextPolicy: CompactionPolicy) {
  if (!catalog.value) return
  const next = copyCatalog()
  const entry = next.overrides.find(item => item.id === selectedId.value)
  if (entry) entry.policy = nextPolicy
  else Object.assign(next, nextPolicy)
  publish(next)
}
function setHistory(key: typeof historyFields[number], value: string) {
  if (policy.value) updatePolicy({ ...policy.value, [key]: Number(value) })
}
function setRuntime(key: keyof RuntimeCompactionSettings, value: string | boolean) {
  if (!policy.value) return
  updatePolicy({ ...policy.value, runtime: { ...policy.value.runtime,
    [key]: typeof value === 'boolean' ? value : Number(value) } })
}
function editAssignment(key: 'name' | 'model_ids', value: string) {
  if (!catalog.value || !selected.value) return
  const next = copyCatalog()
  const entry = next.overrides.find(item => item.id === selectedId.value)!
  if (key === 'name') entry.name = value
  else {
    modelIdsText.value = value
    entry.model_ids = value.split(/[\s,，]+/).filter(Boolean)
  }
  publish(next)
}
function addPolicy() {
  if (!catalog.value) return
  const next = copyCatalog()
  const id = crypto.randomUUID()
  next.overrides.push({ id, name: t('conversation.newPolicy'), model_ids: [], policy: defaultPolicy(next) })
  publish(next)
  selectedId.value = id
}
function removePolicy() {
  if (!catalog.value) return
  publish({ ...catalog.value, overrides: catalog.value.overrides.filter(entry => entry.id !== selectedId.value) })
  selectedId.value = 'default'
}
</script>

<template>
  <section class="conversation-settings">
    <h2>{{ t('conversation.title') }}</h2>
    <p class="help">{{ t('conversation.policyHelp') }}</p>
    <p class="help">{{ t('conversation.saveHelp') }}</p>
    <p v-if="!catalog" role="alert">{{ t('longMemory.unavailable') }}</p>
    <div v-else-if="policy" class="policy-layout">
      <aside class="policy-list">
        <SelectionButton stacked :active="selectedId === 'default'" @click="selectedId = 'default'">
          {{ t('conversation.defaultPolicy') }}
          <template #detail>{{ t('conversation.defaultScope') }}</template>
        </SelectionButton>
        <SelectionButton v-for="entry in catalog.overrides" :key="entry.id" stacked
          :active="selectedId === entry.id" @click="selectedId = entry.id">
          {{ entry.name || t('conversation.newPolicy') }}
          <template #detail>{{ entry.model_ids.join(', ') || t('conversation.assignModels') }}</template>
        </SelectionButton>
        <ActionButton compact block @click="addPolicy">{{ t('conversation.addPolicy') }}</ActionButton>
      </aside>
      <div class="policy-editor">
        <section v-if="selected" class="settings-group">
          <div class="policy-heading">
            <h3>{{ t('conversation.modelPolicy') }}</h3>
            <DangerButton compact @click="removePolicy">{{ t('conversation.removePolicy') }}</DangerButton>
          </div>
          <div class="conversation-grid">
            <label><span>{{ t('conversation.policyName') }}</span>
              <FormTextInput :model-value="selected.name" @update:model-value="editAssignment('name', $event)" />
            </label>
            <label><span>{{ t('conversation.modelIds') }}</span>
              <ExpandableTextarea :model-value="modelIdsText" :rows="3" :aria-label="t('conversation.modelIds')" @update:model-value="editAssignment('model_ids', $event)" />
              <small>{{ t('conversation.modelIdsHelp') }}</small>
            </label>
          </div>
        </section>
        <p v-if="conflicts.length" class="assignment-error" role="alert">{{ t('conversation.duplicateModels') }} {{ conflicts.join(', ') }}</p>
        <section class="settings-group">
          <h3>{{ t('conversation.historyTitle') }}</h3>
          <p class="help">{{ t('conversation.description') }}</p>
          <div class="conversation-grid">
            <label v-for="key in historyFields" :key="key"><span>{{ t(`conversation.${key}`) }}</span>
              <FormTextInput :model-value="String(policy[key] ?? '')" type="number" :min="key === 'input_tokens' ? 4096 : 1" step="1" @update:model-value="setHistory(key, $event)" />
              <small>{{ t(`conversation.${key}Help`) }}</small>
            </label>
            <label><span>{{ t('conversation.profile_id') }}</span>
              <AgentInferenceProfileSelect :model-value="policy.profile_id" allow-unset
                @update:model-value="updatePolicy({ ...policy, profile_id: $event })" />
              <small>{{ t('conversation.profileHelp') }}</small>
            </label>
          </div>
        </section>
        <section class="settings-group">
          <h3>{{ t('conversation.toolsTitle') }}</h3>
          <label class="switch-field"><span>{{ t('conversation.toolsEnabled') }}</span>
            <FormCheckbox :model-value="policy.runtime.toolContextCompactionEnabled" @update:model-value="setRuntime('toolContextCompactionEnabled', $event)" />
          </label>
          <p class="help">{{ t('conversation.toolsHelp') }}</p>
          <div class="conversation-grid">
            <label v-for="field in toolFields" :key="field.key"><span>{{ t(`conversation.${field.key}`) }}</span>
              <FormTextInput :model-value="String(policy.runtime[field.key] ?? '')" type="number" :min="field.min" :max="field.max" step="1" @update:model-value="setRuntime(field.key, $event)" />
            </label>
          </div>
        </section>
        <section class="settings-group">
          <h3>{{ t('conversation.sessionTitle') }}</h3>
          <label class="switch-field"><span>{{ t('conversation.sessionEnabled') }}</span>
            <FormCheckbox :model-value="policy.runtime.sessionContextCompactionEnabled" @update:model-value="setRuntime('sessionContextCompactionEnabled', $event)" />
          </label>
          <p class="help">{{ t('conversation.sessionHelp') }}</p>
          <div class="conversation-grid">
            <label><span>{{ t('conversation.modelContextWindowTokens') }}</span>
              <FormTextInput :model-value="String(policy.runtime.modelContextWindowTokens ?? '')" type="number" min="0" step="1" @update:model-value="setRuntime('modelContextWindowTokens', $event)" />
              <small>{{ t('conversation.windowHelp') }}</small>
            </label>
            <label v-for="field in sessionFields" :key="field.key"><span>{{ t(`conversation.${field.key}`) }}</span>
              <FormTextInput :model-value="String(policy.runtime[field.key] ?? '')" type="number" :min="field.min" :max="field.max" step="1" @update:model-value="setRuntime(field.key, $event)" />
            </label>
          </div>
        </section>
        <section class="settings-group">
          <h3>{{ t('conversation.resultTitle') }}</h3>
          <p class="help">{{ t('conversation.resultHelp') }}</p>
          <div class="conversation-grid"><label><span>{{ t('conversation.toolResultSubmissionMaxChars') }}</span>
            <FormTextInput :model-value="String(policy.runtime.toolResultSubmissionMaxChars ?? '')" type="number" min="1" step="1" @update:model-value="setRuntime('toolResultSubmissionMaxChars', $event)" />
          </label></div>
          <details class="advanced"><summary>{{ t('conversation.advanced') }}</summary>
            <div class="conversation-grid"><label v-for="field in advancedFields" :key="field.key"><span>{{ t(`conversation.${field.key}`) }}</span>
              <FormTextInput :model-value="String(policy.runtime[field.key] ?? '')" type="number" :min="field.min" step="1" @update:model-value="setRuntime(field.key, $event)" />
            </label></div>
          </details>
        </section>
      </div>
    </div>
  </section>
</template>

<style scoped src="./ConversationContextSettingsGroup.css"></style>
