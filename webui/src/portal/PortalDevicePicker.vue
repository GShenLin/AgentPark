<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { appErrorMessage } from '../appErrorMessage'
import ActionButton from '../components/ActionButton.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import { t } from '../i18n'
import PortalCodeScanner from './PortalCodeScanner.vue'
import { localWorkspaceHref, useAndroidLocalPeer } from '../mobile/useAndroidLocalPeer'
import type { Device, Enrollment } from './portalDirectoryTypes'
import { portalSignInCode, withPhoneLogin } from './portalLocation'

const props = defineProps<{
  currentId: string; devices: Device[]; enrollments: Enrollment[]; phoneLogin: boolean; canScan: boolean
  busy: boolean; error: string; signInError: string; signingIn: boolean
}>()
const emit = defineEmits<{ qr: [code: string]; clearError: [] }>()
const open = defineModel<boolean>('open', { required: true })
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
const localPeer = useAndroidLocalPeer()
const scanning = ref(false)
const scanError = ref('')
watch(open, visible => { if (!visible) scanning.value = false })

const options = computed(() => {
  const items = new Map(props.devices.map(device => [device.peer_id, {
    name: device.name, href: device.portal_board ? withPhoneLogin('/board/' + device.peer_id, props.phoneLogin) : '',
    status: device.portal_board ? 'mobile.computerOnline' : 'mobile.computerBoardDisabled',
  }]))
  for (const device of props.enrollments) {
    if (device.state === 'approved' && !items.has(device.peer_id)) {
      items.set(device.peer_id, { name: device.name, href: '', status: 'mobile.computerOffline' })
    }
  }
  return Array.from(items, ([id, item]) => id === localPeer.value
    ? { id, name: item.name, href: localWorkspaceHref, status: 'mobile.switchToLocalWorkspace' }
    : { id, ...item })
})

function startScan() {
  scanError.value = ''
  emit('clearError')
  scanning.value = true
}

function scan(value: string) {
  const code = portalSignInCode(value, location.origin)
  if (code) emit('qr', code)
  else scanError.value = t('portal.wrongQr')
}
</script>

<template>
  <MobileActionSheet v-model:open="open" :title="t('mobile.changeDevice')" bottom>
    <div v-if="android" class="device-option">
      <a class="device-row" :href="localWorkspaceHref">
        <strong>{{ t('mobile.localWorkspace') }}</strong>
        <small>{{ t('mobile.switchToLocalWorkspace') }}</small>
      </a>
    </div>
    <p v-if="busy" role="status">{{ t('common.loading') }}</p>
    <p v-if="error" role="alert">{{ appErrorMessage(error, '无法读取设备列表，请检查网络后重试。') }}</p>
    <div v-for="item in options" :key="item.id" class="device-option">
      <ActionButton v-if="item.id === currentId && item.id !== localPeer" block class="device-row" @click="open = false">
        <strong>{{ item.name }}</strong><small>{{ t('mobile.currentDevice') }}</small>
      </ActionButton>
      <a v-else-if="item.href" class="device-row" :href="item.href">
        <strong>{{ item.name }}</strong><small>{{ t(item.status) }}</small>
      </a>
      <div v-else class="device-row unavailable"><strong>{{ item.name }}</strong><small>{{ t(item.status) }}</small></div>
    </div>
    <p v-if="!busy && !error && !options.length">{{ t('mobile.noBoundComputers') }}</p>
    <ActionButton v-if="canScan" block @click="startScan">{{ t('portal.connectComputer') }}</ActionButton>
  </MobileActionSheet>
  <MobileActionSheet v-if="scanning" v-model:open="scanning" :title="t('portal.connectComputer')" bottom>
    <PortalCodeScanner :busy="signingIn" :help="t('portal.phoneScanHelp')" @scan="scan" @clear-error="scanError = ''; emit('clearError')" />
    <p v-if="scanError || signInError" role="alert">{{ appErrorMessage(scanError || signInError) }}</p>
  </MobileActionSheet>
</template>

<style scoped>
.device-option { min-width: 0; }
.device-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px 12px; min-height: 44px; }
.device-row strong { min-width: 0; overflow-wrap: anywhere; }
.device-row small { flex: none; color: var(--text-secondary); }
a.device-row { color: inherit; border: 1px solid var(--border-subtle); border-radius: 10px; }
.unavailable { color: var(--text-secondary); }
p { margin: 0; }
p[role='alert'] { color: var(--ui-danger-text); }
</style>
