<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import type { ProviderLimitEntry } from '../../settingsApi'
import ActionButton from '../ActionButton.vue'
import FormSelect from '../FormSelect.vue'
import ProviderDiscoveryNote from './ProviderDiscoveryNote.vue'

const props = defineProps<{
  needsSave: boolean
  busy: boolean
  saving?: boolean
  error?: string
  limit: ProviderLimitEntry | null
  allowedModelIds: string[]
}>()
const emit = defineEmits<{ refresh: []; add: [id: string] }>()
const discovery = computed(() => props.limit?.model_discovery)
const candidates = computed(() => discovery.value?.supported || discovery.value?.last_success_at
  ? (props.limit?.available_model_ids || []).filter(id => !props.allowedModelIds.includes(id))
  : [])
const selected = ref('')
watch(candidates, ids => { if (!ids.includes(selected.value)) selected.value = '' })
const source = computed(() => discovery.value?.source === 'ark_cli' ? 'Ark CLI'
  : discovery.value?.source === 'codex' ? 'OpenAI Codex'
  : discovery.value?.source === 'chatgpt_plan' ? 'ChatGPT' : 'API')
</script>

<template>
  <div class="account-models">
    <div class="account-model-actions">
      <ActionButton compact :disabled="needsSave || busy || saving" @click="emit('refresh')">
        {{ t(busy ? 'provider.modelDiscoveryWorking' : 'provider.modelDiscoveryRefresh') }}
      </ActionButton>
      <small v-if="needsSave">{{ t('provider.modelDiscoverySave') }}</small>
      <small v-else-if="!busy && error" role="status">{{ appErrorMessage(error) }}</small>
      <small v-else-if="!busy && discovery?.supported" role="status">
        {{ t('provider.modelDiscoveryCount', { source, count: discovery.model_count ?? 0 }) }}
      </small>
      <small v-else-if="!busy && discovery" role="status">
        {{ t('provider.modelDiscoveryFailed') }} {{ discovery.tested_at }} {{ appErrorMessage(discovery.reason || '') }}
      </small>
      <small v-else-if="!busy">{{ t('provider.modelDiscoveryHelp') }}</small>
    </div>
    <template v-if="!needsSave && !busy && !error && discovery">
      <ProviderDiscoveryNote :discovery="discovery" />
      <div v-if="candidates.length" class="account-model-actions">
        <FormSelect v-model="selected" compact :disabled="saving" :aria-label="t('provider.modelDiscoveryChoose')">
          <option value="">{{ t('provider.modelDiscoveryChoose') }}</option>
          <option v-for="id in candidates" :key="id" :value="id">{{ id }}</option>
        </FormSelect>
        <ActionButton compact :disabled="!selected || saving" @click="emit('add', selected)">{{ t('common.add') }}</ActionButton>
      </div>
    </template>
  </div>
</template>

<style scoped>
.account-models { display: grid; gap: 6px; }
.account-model-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.account-model-actions :deep(select) { max-width: 100%; }
</style>
