<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { getNodeTemplate, type ProviderInfo } from '../../api'
import { t } from '../../i18n'
import { resolveAgentProviderSchemaContext } from '../../composables/useAgentNodeCreateSchema'
import NodeConfigFields from '../agent-board/NodeConfigFields.vue'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{
  modelValue: Record<string, unknown>
  providers: ProviderInfo[]
  availableTools: string[]
}>()
const emit = defineEmits<{ 'update:modelValue': [value: Record<string, unknown>] }>()
const schema = ref<Record<string, any>>({})
const builtInFields = ref<Record<string, unknown>>({})
const loading = ref(false)
const error = ref('')
const fieldError = ref('')
const draft = ref({ ...props.modelValue })
const fields = computed(() => ({ ...builtInFields.value, ...draft.value }))
watch(() => props.modelValue, value => { draft.value = { ...value } }, { deep: true })
let revision = 0

async function loadTemplate() {
  const current = ++revision
  loading.value = true
  error.value = ''
  fieldError.value = ''
  const { providerId } = resolveAgentProviderSchemaContext(props.providers, draft.value)
  try {
    const template = await getNodeTemplate('agent_node', { providerId, forCreationDefaults: true })
    if (current !== revision) return
    schema.value = template.schema || {}
    builtInFields.value = template.fields || {}
  } catch (cause) {
    if (current === revision) error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    if (current === revision) loading.value = false
  }
}

function setField(key: string, value: unknown) {
  draft.value = { ...draft.value, [key]: value }
  emit('update:modelValue', draft.value)
}

function reset() {
  draft.value = {}
  emit('update:modelValue', {})
}

watch(() => draft.value.provider_id, loadTemplate, { immediate: true })
onBeforeUnmount(() => { ++revision })
</script>

<template>
  <section class="settings-group agent-creation-defaults">
    <header>
      <h2>{{ t('defaults.agentCreation') }}</h2>
      <ActionButton compact :disabled="!Object.keys(draft).length" @click="reset">
        {{ t('defaults.resetAgentCreation') }}
      </ActionButton>
    </header>
    <p>{{ t('defaults.agentCreationHelp') }}</p>
    <p v-if="loading" role="status">{{ t('settingsDetail.loadingNodeConfiguration') }}</p>
    <div v-else-if="error" role="alert">
      {{ appErrorMessage(error) }}
      <ActionButton compact @click="loadTemplate">{{ t('settings.reload') }}</ActionButton>
    </div>
    <NodeConfigFields v-else type-id="agent_node" :schema="schema" :fields="fields"
      :providers="providers" :available-tools="availableTools" for-preset enable-prompt-library
      @update-field="setField" @field-error="fieldError = $event" />
    <div v-if="fieldError" role="alert">{{ appErrorMessage(fieldError) }}</div>
  </section>
</template>

<style scoped>
.settings-group { border: 1px solid var(--settings-line, var(--border-subtle)); border-radius: 8px; padding: 12px; background: var(--settings-card, var(--bg-secondary)); }
header { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
h2 { margin: 0; font-size: 15px; }
p { margin: 10px 0; color: var(--settings-muted, var(--text-secondary)); font-size: 12px; line-height: 1.5; }
[role='alert'] { color: var(--accent-red); }
</style>
