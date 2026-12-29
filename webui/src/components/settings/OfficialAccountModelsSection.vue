<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import {
  updateProviderModelSettings,
  type CodexAuthStatus,
  type OfficialProviderModelSettings,
  type ProviderLimitEntry,
} from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import ProviderDiscoveryNote from './ProviderDiscoveryNote.vue'

const props = defineProps<{
  storeProviderId: string
  modelSettings?: OfficialProviderModelSettings | null
  limit: ProviderLimitEntry | null
  refreshBusy: boolean
  refreshError?: string
}>()

const emit = defineEmits<{
  status: [value: CodexAuthStatus]
  refresh: []
}>()

const urlDraft = ref('')
const newCustomModel = ref('')
const saving = ref(false)
const localError = ref('')
const localMessage = ref('')

const savedUrlOverride = computed(() => String(props.modelSettings?.modelsUrlOverride || '').trim())
const defaultModelsUrl = computed(() => String(props.modelSettings?.defaultModelsUrl || '').trim())
const hasActiveAccount = computed(() => props.modelSettings?.hasActiveAccount === true)
const customModels = computed(() => props.modelSettings?.customModels ?? [])
const fallbackModels = computed(() => props.modelSettings?.defaultModels ?? [])
const urlDirty = computed(() => urlDraft.value.trim() !== savedUrlOverride.value)

const discovery = computed(() => props.limit?.model_discovery)
const discoveredModels = computed(() => {
  if (!discovery.value) return []
  if (!discovery.value.supported && !discovery.value.last_success_at) return []
  return props.limit?.available_model_ids || []
})
const discoverySource = computed(() => (
  discovery.value?.source === 'ark_cli' ? 'Ark CLI'
    : discovery.value?.source === 'codex' ? 'OpenAI Codex'
      : discovery.value?.source === 'chatgpt_plan' ? 'ChatGPT'
        : 'API'
))

watch(
  [() => props.storeProviderId, savedUrlOverride],
  ([, nextUrl]) => {
    urlDraft.value = nextUrl
    localError.value = ''
    localMessage.value = ''
  },
  { immediate: true },
)

async function saveModelsUrl(overrideValue: string, triggerRefresh: boolean) {
  if (saving.value || !props.storeProviderId) return
  saving.value = true
  localError.value = ''
  localMessage.value = ''
  try {
    const next = await updateProviderModelSettings(props.storeProviderId, {
      modelsUrlOverride: overrideValue.trim(),
    })
    emit('status', next)
    localMessage.value = t('provider.modelsUrlSaved')
    if (triggerRefresh && next.modelSettings?.hasActiveAccount) {
      emit('refresh')
    }
  } catch (error) {
    localError.value = error instanceof Error ? error.message : String(error)
  } finally {
    saving.value = false
  }
}

async function addCustomModel() {
  const modelId = newCustomModel.value.trim()
  if (!modelId) {
    localError.value = t('provider.modelIdRequired')
    return
  }
  if (customModels.value.includes(modelId)) {
    newCustomModel.value = ''
    localError.value = ''
    return
  }
  saving.value = true
  localError.value = ''
  localMessage.value = ''
  try {
    const next = await updateProviderModelSettings(props.storeProviderId, {
      customModels: [...customModels.value, modelId],
    })
    emit('status', next)
    newCustomModel.value = ''
  } catch (error) {
    localError.value = error instanceof Error ? error.message : String(error)
  } finally {
    saving.value = false
  }
}

async function removeCustomModel(modelId: string) {
  if (saving.value) return
  saving.value = true
  localError.value = ''
  localMessage.value = ''
  try {
    const next = await updateProviderModelSettings(props.storeProviderId, {
      customModels: customModels.value.filter(item => item !== modelId),
    })
    emit('status', next)
  } catch (error) {
    localError.value = error instanceof Error ? error.message : String(error)
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div class="official-models">
    <form class="official-models__url-form" @submit.prevent="saveModelsUrl(urlDraft, true)">
      <label class="official-models__url-label">
        <span>{{ t('provider.modelsUrlLabel') }}</span>
        <div class="official-models__url-row">
          <FormTextInput
            v-model="urlDraft"
            compact
            autocomplete="off"
            spellcheck="false"
            :disabled="saving || refreshBusy"
            :placeholder="defaultModelsUrl || t('provider.modelsUrlPlaceholder')"
          />
          <ActionButton
            v-if="urlDirty"
            compact
            variant="primary"
            type="submit"
            data-action="save-models-url"
            :disabled="saving || refreshBusy"
          >
            {{ t('common.save') }}
          </ActionButton>
          <ActionButton
            v-if="savedUrlOverride"
            compact
            type="button"
            data-action="reset-models-url"
            :disabled="saving || refreshBusy"
            @click="saveModelsUrl('', true)"
          >
            {{ t('provider.modelsUrlReset') }}
          </ActionButton>
        </div>
      </label>
      <small v-if="defaultModelsUrl" class="official-models__hint">
        {{ t('provider.modelsUrlDefaultHint') }}
        <code>{{ defaultModelsUrl }}</code>
      </small>
      <small v-else class="official-models__hint">
        {{ t('provider.modelsUrlCliDefaultHint') }}
      </small>
    </form>

    <div class="official-models__actions">
      <ActionButton
        compact
        type="button"
        data-action="refresh-official-models"
        :disabled="!hasActiveAccount || refreshBusy || saving || urlDirty"
        @click="emit('refresh')"
      >
        {{ t(refreshBusy ? 'provider.modelDiscoveryWorking' : 'provider.modelDiscoveryRefresh') }}
      </ActionButton>
      <small v-if="!hasActiveAccount" class="official-models__hint">
        {{ t('provider.officialModelsNeedAccount') }}
      </small>
      <small v-else-if="!refreshBusy && refreshError" role="status" class="official-models__error">
        {{ appErrorMessage(refreshError) }}
      </small>
      <small v-else-if="!refreshBusy && discovery?.supported" role="status" class="official-models__hint">
        {{ t('provider.modelDiscoveryCount', { source: discoverySource, count: discovery.model_count ?? discoveredModels.length }) }}
        <template v-if="discovery.tested_at"> · {{ discovery.tested_at }}</template>
      </small>
      <small v-else-if="!refreshBusy && discovery" role="status" class="official-models__error">
        {{ t('provider.modelDiscoveryFailed') }}
        <template v-if="discovery.tested_at"> {{ discovery.tested_at }}</template>
        {{ appErrorMessage(discovery.reason || '') }}
      </small>
      <small v-else-if="!refreshBusy" class="official-models__hint">
        {{ t('provider.modelDiscoveryHelp') }}
      </small>
    </div>

    <ProviderDiscoveryNote v-if="!refreshBusy && !refreshError && discovery" :discovery="discovery" />
    <small v-if="localMessage" role="status" class="official-models__hint">{{ localMessage }}</small>
    <small v-if="localError" role="alert" class="official-models__error">{{ appErrorMessage(localError) }}</small>

    <div v-if="discoveredModels.length" class="official-models__list">
      <div class="official-models__list-head">
        <strong>{{ t('provider.remoteModelsTitle') }}</strong>
        <span>{{ discoveredModels.length }}</span>
      </div>
      <div class="official-models__chips" data-testid="official-remote-models">
        <span v-for="modelId in discoveredModels" :key="modelId" class="official-models__chip">
          {{ modelId }}
        </span>
      </div>
    </div>
    <div v-else-if="fallbackModels.length" class="official-models__list">
      <div class="official-models__list-head">
        <strong>{{ t('provider.fallbackModelsTitle') }}</strong>
        <span>{{ fallbackModels.length }}</span>
      </div>
      <div class="official-models__chips" data-testid="official-fallback-models">
        <span v-for="modelId in fallbackModels" :key="modelId" class="official-models__chip official-models__chip--muted">
          {{ modelId }}
        </span>
      </div>
    </div>

    <div class="official-models__custom">
      <div class="official-models__list-head">
        <strong>{{ t('provider.customModelsTitle') }}</strong>
        <span v-if="customModels.length">{{ customModels.length }}</span>
      </div>
      <div v-if="customModels.length" class="official-models__chips" data-testid="official-custom-models">
        <span v-for="modelId in customModels" :key="modelId" class="official-models__chip official-models__chip--custom">
          <span>{{ modelId }}</span>
          <button
            type="button"
            class="official-models__chip-remove"
            :disabled="saving"
            :aria-label="`${t('common.remove')} ${modelId}`"
            @click="removeCustomModel(modelId)"
          >
            ×
          </button>
        </span>
      </div>
      <small v-else class="official-models__hint">{{ t('provider.customModelsEmpty') }}</small>
      <form class="official-models__add-form" @submit.prevent="addCustomModel">
        <FormTextInput
          v-model="newCustomModel"
          compact
          autocomplete="off"
          spellcheck="false"
          :disabled="saving"
          :placeholder="t('provider.customModelPlaceholder')"
        />
        <ActionButton compact type="submit" data-action="add-custom-model" :disabled="saving || !newCustomModel.trim()">
          {{ t('common.add') }}
        </ActionButton>
      </form>
    </div>
  </div>
</template>

<style scoped>
.official-models {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.official-models__url-form {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.official-models__url-label {
  display: flex;
  flex-direction: column;
  gap: 5px;
  font-size: 12px;
  font-weight: 600;
}

.official-models__url-row,
.official-models__add-form {
  display: flex;
  align-items: center;
  gap: 6px;
}

.official-models__url-row :deep(input),
.official-models__add-form :deep(input) {
  flex: 1 1 auto;
  min-width: 0;
}

.official-models__actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}

.official-models__hint {
  color: var(--settings-muted, var(--text-secondary));
  font-size: 12px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.official-models__hint code {
  font-family: var(--font-mono, monospace);
  font-size: 11.5px;
}

.official-models__error {
  color: var(--danger-text, #f87171);
  font-size: 12px;
  line-height: 1.45;
  overflow-wrap: anywhere;
}

.official-models__list,
.official-models__custom {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.official-models__list-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
}

.official-models__list-head span {
  color: var(--settings-muted, var(--text-secondary));
}

.official-models__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.official-models__chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 8px;
  border-radius: 6px;
  border: 1px solid var(--border-light, rgba(148, 163, 184, 0.25));
  background: var(--bg-subtle, rgba(148, 163, 184, 0.08));
  font-family: var(--font-mono, monospace);
  font-size: 12px;
  line-height: 1.3;
}

.official-models__chip--muted {
  opacity: 0.78;
}

.official-models__chip--custom {
  border-color: color-mix(in srgb, var(--text-accent, #38bdf8) 45%, transparent);
}

.official-models__chip-remove {
  border: 0;
  padding: 0 2px;
  background: transparent;
  color: inherit;
  cursor: pointer;
  font-size: 13px;
  line-height: 1;
  opacity: 0.72;
}

.official-models__chip-remove:hover:not(:disabled) {
  opacity: 1;
}
</style>
