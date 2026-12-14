<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref } from 'vue'
import { isDeviceCode } from '../peerNetworkApi'
import ActionButton from '../components/ActionButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import { t } from '../i18n'
import { useVisibleInterval } from '../utils/visibleInterval'
const first = ref(''), second = ref(''), busy = ref(false), error = ref(''), ready = ref(false)
const validCodes = computed(() => isDeviceCode(first.value) && isDeviceCode(second.value) && first.value !== second.value)
const pairs = ref<{ sender: string; recipient: string; linked: boolean }[]>([])
const current = computed(() => pairs.value.find(row =>
  (row.sender === first.value && row.recipient === second.value) || (row.sender === second.value && row.recipient === first.value)))
async function sync(linked?: boolean) {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    if (linked !== undefined) {
      const response = await fetch('/portal/api/pairings', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ first: first.value, second: second.value, linked }) })
      if (!response.ok) throw new Error((await response.json()).detail)
    }
    const response = await fetch('/portal/api/pairings', { cache: 'no-store' })
    if (!response.ok) throw new Error((await response.json()).detail)
    pairs.value = (await response.json()).pairs
    ready.value = true
  } catch (cause) { ready.value = false; error.value = String(cause) } finally { busy.value = false }
}
useVisibleInterval(() => { void sync() }, 5000, { immediate: true })
</script>
<template>
  <label>{{ t('pair.first') }}
    <FormTextInput :model-value="first" @update:model-value="first = $event.trim().toLowerCase()"
      autocomplete="off" autocapitalize="none" :spellcheck="false" :placeholder="t('pair.codeHint')" />
  </label>
  <label>{{ t('pair.second') }}
    <FormTextInput :model-value="second" @update:model-value="second = $event.trim().toLowerCase()"
      autocomplete="off" autocapitalize="none" :spellcheck="false" :placeholder="t('pair.codeHint')" />
  </label>
  <template v-if="ready && validCodes">
    <p role="status">{{ t(current?.linked ? 'pair.linked' : current ? 'pair.outgoing' : 'pair.available') }}</p>
    <ActionButton v-if="!current?.linked" :disabled="busy" @click="sync(true)">{{ t('pair.link') }}</ActionButton>
    <ActionButton v-if="current" :disabled="busy" @click="sync(false)">{{ t('pair.remove') }}</ActionButton>
  </template>
  <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
</template>
