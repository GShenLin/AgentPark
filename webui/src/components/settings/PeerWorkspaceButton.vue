<script setup lang="ts">
import { ref } from 'vue'
import { ApiHttpError } from '../../api'
import { isLocalDesktop } from '../../desktopEnvironment'
import { t } from '../../i18n'
import { isDeviceCode, peerApi } from '../../peerNetworkApi'
import { isCloudPortal } from '../../portal/environment'
import ActionButton from '../ActionButton.vue'

const props = defineProps<{ peerId: string; disabled: boolean }>()

const opening = ref(false)
const error = ref('')

async function openWorkspace() {
  if (opening.value) return
  error.value = ''
  const portal = isCloudPortal()
  if (portal || !isLocalDesktop()) {
    const path = portal ? '/board/' : '/peer-board/'
    window.open(path + props.peerId, '_blank', 'popup,noopener,noreferrer,width=1440,height=960')
    return
  }
  opening.value = true
  try {
    const result = await peerApi<{ ok: true }>(`/${props.peerId}/open-window`, 'POST')
    if (result?.ok !== true) throw new Error(t('settingsContent.peer.launchFailed'))
  } catch (cause) {
    if (cause instanceof ApiHttpError) {
      error.value = [404, 405].includes(cause.status) ? t('settingsContent.peer.updateDesktop') : cause.detail || cause.message
    } else error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    opening.value = false
  }
}
</script>

<template>
  <ActionButton compact :disabled="disabled || opening || !isDeviceCode(peerId)" @click="openWorkspace">
    <template v-if="opening">{{ t('settingsContent.peer.openingWindow') }}</template>
    <slot v-else />
  </ActionButton>
  <span v-if="error" role="alert">{{ error }}</span>
</template>

<style scoped>
[role=alert] { flex-basis: 100%; color: var(--ui-danger-text, var(--accent-red)); font-size: 13px; }
</style>
