<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { t } from '../../i18n'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import { peerModelId, type PeerModelDirectory } from './peerModelDevices'

const props = defineProps<{
  directory?: PeerModelDirectory
  disabled: boolean
  placeholder?: string
}>()
const url = defineModel<string>({ required: true })
const selected = computed(() => props.directory ? peerModelId(url.value) : '')
const manual = ref('')
const list = computed(() => props.directory?.state)
const unknown = computed(() => selected.value && !list.value?.devices.some(d => d.id === selected.value))

onMounted(() => { void props.directory?.refresh() })

function choose(value: string) {
  if (value === 'refresh') {
    void props.directory?.refresh()
    return
  }
  if (value === 'manual') {
    url.value = manual.value
    return
  }
  const device = list.value?.devices.find(item => item.id === value)
  if (!device) return
  if (!selected.value) manual.value = url.value
  url.value = device.baseUrl
}
</script>

<template>
  <div class="endpoint-address">
    <span>{{ t('provider.customEndpointUrl') }}</span>
    <div class="endpoint-controls">
      <FormTextInput
        v-if="!selected"
        v-model="url"
        compact
        autocomplete="off"
        spellcheck="false"
        :disabled="disabled"
        :aria-label="t('provider.customEndpointUrl')"
        :placeholder="placeholder"
      />
      <FormSelect
        v-if="directory && list"
        :model-value="selected"
        :disabled="disabled"
        :aria-label="t('provider.selectDevice')"
        :class="{ picker: !selected }"
        compact
        @change="choose"
      >
        <option v-if="!selected" value="" disabled hidden>{{ t('provider.peerDevices') }}</option>
        <option v-else value="manual">{{ t('provider.manualUrl') }}</option>
        <option v-if="unknown" :value="selected" disabled>{{ directory.describe(url) }}</option>
        <option v-for="item in list.devices" :key="item.id" :value="item.id">
          {{ directory.label(item) }}
        </option>
        <option v-if="list.loading" disabled>{{ t('common.loading') }}</option>
        <option v-else-if="list.pending" disabled>{{ t('provider.peerWaiting') }}</option>
        <option v-else-if="!list.devices.length && !list.error" disabled>{{ t('provider.peerEmpty') }}</option>
        <option value="refresh" :disabled="list.loading">{{ t('provider.refreshDevices') }}</option>
      </FormSelect>
    </div>
    <small v-if="list?.error" role="alert">{{ list.error }}</small>
    <small v-else-if="selected">{{ t('provider.peerKeyHint') }}</small>
  </div>
</template>

<style scoped>
.endpoint-address { display: grid; min-width: 0; gap: 4px; }
.endpoint-controls { display: flex; gap: 6px; min-width: 0; }
.endpoint-controls > * { min-width: 0; flex: 1 1 0; }
.endpoint-controls .picker { flex: 0 0 8em; color: var(--text-accent); }
.endpoint-address small { color: var(--text-secondary); line-height: 1.4; }
.endpoint-address [role="alert"] { color: var(--text-error); }
@container (max-width: 330px) {
  .endpoint-controls { flex-direction: column; }
  .endpoint-controls > *, .endpoint-controls .picker { flex: auto; }
}
</style>
