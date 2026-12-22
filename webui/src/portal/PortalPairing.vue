<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref, watch } from 'vue'
import { isDeviceCode } from '../peerNetworkApi'
import ActionButton from '../components/ActionButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import { t } from '../i18n'
import { useVisibleInterval } from '../utils/visibleInterval'
import { clearPairingDraft, readPairingDraft, savePairingDraft } from './portalPairingDraft'

const draft = readPairingDraft()
const host = location.hostname
const first = ref(draft?.first ?? ''), second = ref(draft?.second ?? '')
const busy = ref(false), ready = ref(false)
const loadError = ref(''), actionError = ref('')
watch([first, second], ([a, b]) => {
  actionError.value = ''
  savePairingDraft(a, b)
})
const validCodes = computed(() => isDeviceCode(first.value) && isDeviceCode(second.value) && first.value !== second.value)
const pairs = ref<{ sender: string; recipient: string; linked: boolean }[]>([])
const current = computed(() => pairs.value.find(row =>
  (row.sender === first.value && row.recipient === second.value) || (row.sender === second.value && row.recipient === first.value)))

async function setLinked(linked: boolean) {
  if (busy.value) return
  busy.value = true
  actionError.value = ''
  const pair = { first: first.value, second: second.value, linked }
  const unchanged = () => first.value === pair.first && second.value === pair.second
  try {
    const response = await fetch('/portal/api/pairings', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(pair) })
    if (!response.ok) throw new Error((await response.json()).detail)
    if (unchanged()) clearPairingDraft()
  } catch (cause) {
    if (unchanged()) actionError.value = appErrorMessage(cause)
    return
  } finally { busy.value = false }
  await refresh()
}

async function refresh() {
  if (busy.value) return
  busy.value = true
  try {
    const response = await fetch('/portal/api/pairings', { cache: 'no-store' })
    if (!response.ok) throw new Error((await response.json()).detail)
    pairs.value = (await response.json()).pairs
    loadError.value = ''
    ready.value = true
  } catch (cause) { ready.value = false; loadError.value = appErrorMessage(cause) } finally { busy.value = false }
}
useVisibleInterval(refresh, 5000, { immediate: true })
</script>
<template>
  <p class="pairing-help">{{ t('pair.adminHelp', { host }) }}</p>
  <label>{{ t('pair.first') }}
    <FormTextInput :model-value="first" @update:model-value="first = $event.trim().toLowerCase()"
      autocomplete="off" autocapitalize="none" :spellcheck="false" :placeholder="t('pair.codeHint')" />
  </label>
  <label>{{ t('pair.second') }}
    <FormTextInput :model-value="second" @update:model-value="second = $event.trim().toLowerCase()"
      autocomplete="off" autocapitalize="none" :spellcheck="false" :placeholder="t('pair.codeHint')" />
  </label>
  <p v-if="isDeviceCode(first) && first === second" role="status">{{ t('pair.sameCode') }}</p>
  <template v-if="ready && validCodes">
    <p role="status">{{ t(current?.linked ? 'pair.linked' : current ? 'pair.outgoing' : 'pair.available') }}</p>
    <ActionButton v-if="!current?.linked" :disabled="busy" @click="setLinked(true)">{{ t('pair.link') }}</ActionButton>
    <ActionButton v-if="current" :disabled="busy" @click="setLinked(false)">{{ t('pair.remove') }}</ActionButton>
  </template>
  <p v-if="actionError" role="alert">{{ actionError }}</p>
  <p v-if="loadError" role="alert">{{ loadError }}</p>
</template>

<style scoped>
.pairing-help { margin: 0; color: var(--text-secondary); font-size: 14px; line-height: 1.5; overflow-wrap: anywhere; }
[role="alert"] { margin: 0; color: var(--ui-danger-text); }
</style>
