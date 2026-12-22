<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, ref } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import CurrentVersion from '../components/CurrentVersion.vue'
import DangerButton from '../components/DangerButton.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import AndroidAppActions from '../mobile/AndroidAppActions.vue'
import { localWorkspaceHref, useAndroidLocalPeer } from '../mobile/useAndroidLocalPeer'
import { t } from '../i18n'
import brandIcon from '../assets/agentpark.svg?no-inline'
import PersonalProfile from './PersonalProfile.vue'
import PersonalAuthorization from './PersonalAuthorization.vue'
import PhoneAccountRegistration from './PhoneAccountRegistration.vue'
import { personalRequest } from './personalApi'
import PortalPairing from './PortalPairing.vue'
import { clearPairingDraft, readPairingDraft } from './portalPairingDraft'
import PortalDeviceSettings from './PortalDeviceSettings.vue'
import PortalCodeScanner from './PortalCodeScanner.vue'
import type { Device, Enrollment } from './portalDirectoryTypes'
import { portalLoginPath, portalSignInCode, portalSwitchAccountPath, withPhoneLogin } from './portalLocation'

const props = defineProps<{ busy: boolean; error: string; devices: Device[]; enrollments: Enrollment[];
  personalAccount?: string; boundDeviceId?: string | null; passwordAccount?: boolean; offline?: boolean; managePairs?: boolean; signedIn: boolean;
  historyAvailable?: boolean; phoneLogin?: boolean; canScanComputer?: boolean; logout?: () => Promise<void>;
  logoutAccount?: () => Promise<void> }>()
const emit = defineEmits<{
  logout: []; refresh: []; openHistory: []
  qr: [code: string]; clearError: []
}>()
const pairingOpen = ref(new URLSearchParams(globalThis.location?.search).get('manage') === 'pairings'
  || (props.managePairs === true && !!readPairingDraft()))
function closePairing() {
  pairingOpen.value = false
  clearPairingDraft()
}
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
const localPeer = useAndroidLocalPeer()
const loginHref = computed(() => withPhoneLogin(portalLoginPath, !!props.phoneLogin))
const accountOpen = ref(false)
const deviceSettingsOpen = ref(false)
const computerScannerOpen = ref(false)
const scanError = ref('')
const accountSigningOut = ref(false)
const signOutError = ref('')
const removeError = ref('')
async function removeDevice(id: string, name: string) {
  if (!window.confirm(t('pa.removePrompt', { name }))) return
  removeError.value = ''
  try {
    await personalRequest('my-devices/' + id, undefined, 'DELETE')
    emit('refresh')
  } catch (cause) { removeError.value = String(cause) }
}
function openDeviceSettings() {
  accountOpen.value = false
  deviceSettingsOpen.value = true
}
function switchAccount() {
  window.location.assign(withPhoneLogin(portalSwitchAccountPath, !!props.phoneLogin))
}
async function signOutAccount() {
  if (!props.logoutAccount || accountSigningOut.value) return
  accountSigningOut.value = true
  signOutError.value = ''
  try {
    await props.logoutAccount()
    accountOpen.value = false
  } catch (cause) {
    signOutError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    accountSigningOut.value = false
  }
}
function clearScanError() {
  scanError.value = ''
  emit('clearError')
}
function scanComputer(value: string) {
  const code = portalSignInCode(value, location.origin)
  if (code) emit('qr', code)
  else scanError.value = t('portal.wrongQr')
}
const boundComputers = computed(() => {
  const online = new Map(props.devices.map(device => [device.peer_id, device]))
  return props.enrollments.filter(device => device.state === 'approved').map(device => {
    const live = online.get(device.peer_id)
    const local = device.peer_id === localPeer.value
    const href = local ? localWorkspaceHref : !props.offline && live?.portal_board ? withPhoneLogin('/board/' + live.peer_id, !!props.phoneLogin) : undefined
    const status = local ? 'mobile.switchToLocalWorkspace' : props.offline ? 'mobile.deviceDisconnected' : !live ? 'mobile.computerOffline' : href ? 'mobile.computerOnline' : 'mobile.computerBoardDisabled'
    return { id: device.peer_id, readOnly: device.read_only === true, name: live?.name ?? device.name, href, status, lastSeen: !live && device.last_seen ? new Date(device.last_seen * 1000).toLocaleString() : '' }
  })
})
</script>

<template>
  <main class="portal-directory">
    <header class="directory-bar">
      <div class="brand"><img :src="brandIcon" alt="" width="34" height="34"><span>AgentPark</span></div>
      <ActionButton class="more" @click="accountOpen = true">{{ t('personal.title') }}</ActionButton>
    </header>

    <div class="directory-content">
      <h1>{{ t(personalAccount ? 'pa.myDevices' : 'mobile.selectDevice') }}</h1>
      <p v-if="personalAccount">{{ personalAccount }}</p>
      <PhoneAccountRegistration v-if="android && personalAccount && signedIn && !offline" :key="personalAccount"
        :account="personalAccount" @refresh="emit('refresh')" />
      <PersonalAuthorization v-if="personalAccount && signedIn && !offline" @refresh="emit('refresh')" />
      <p v-if="removeError" role="alert">{{ appErrorMessage(removeError) }}</p>
      <p v-if="offline" role="status">{{ t('mobile.coordinatorOffline') }}</p>
      <p v-if="error" class="error" role="alert">{{ appErrorMessage(error) }}</p>
      <a v-if="android" class="directory-row device-row" :href="localWorkspaceHref">
        <span class="device-icon" aria-hidden="true"><span /></span>
        <span class="device-info"><span class="device-name">{{ t('mobile.localWorkspace') }}</span>
          <small class="connected">{{ t('mobile.switchToLocalWorkspace') }}</small>
        </span>
        <span class="chevron" aria-hidden="true">›</span>
      </a>
      <a v-if="!signedIn && !offline" :href="loginHref">{{ t('account.signIn') }}</a>
      <ActionButton v-if="historyAvailable" block @click="emit('openHistory')">{{ t('mobile.offlineChats') }}</ActionButton>
      <ActionButton v-if="!offline && signedIn && managePairs" @click="pairingOpen = true">{{ t('pair.admin') }}</ActionButton>
      <section v-if="signedIn && (personalAccount || boundDeviceId)" :aria-label="t('mobile.boundComputers')">
        <h2>{{ t('mobile.boundComputers') }}</h2>
        <ul v-if="boundComputers.length" class="devices">
          <li v-for="device in boundComputers" :key="device.id">
            <component :is="device.href ? 'a' : 'div'" class="directory-row device-row" :href="device.href">
              <span class="device-icon" aria-hidden="true"><span /></span>
              <span class="device-info"><span class="device-name">{{ device.name }}</span>
                <small :class="{ connected: device.href }">{{ t(device.status) }} <span v-if="device.readOnly">· {{ t('deviceAccess.readOnly') }}</span> <span v-if="device.lastSeen">· {{ t('pa.lastSeen') }} {{ device.lastSeen }}</span></small>
              </span>
              <span v-if="device.href" class="chevron" aria-hidden="true">›</span>
            </component>
            <ActionButton v-if="personalAccount && !offline" compact @click="removeDevice(device.id, device.name)">{{ t('pa.remove') }}</ActionButton>
          </li>
        </ul>
        <div v-else-if="!offline" class="empty">
          <strong>{{ t('mobile.noBoundComputers') }}</strong>
        </div>
      </section>
      <ActionButton v-if="canScanComputer && signedIn && !offline" block :disabled="busy"
        @click="clearScanError(); computerScannerOpen = true">{{ t('portal.connectComputer') }}</ActionButton>
    </div>

    <MobileActionSheet v-model:open="accountOpen" :title="t('personal.title')">
      <ActionButton v-if="signedIn && !offline" block @click="switchAccount">{{ t('personal.switchAccount') }}</ActionButton>
      <ActionButton v-if="!canScanComputer" block :disabled="busy" @click="emit('refresh')">{{ t('mobile.refreshDevices') }}</ActionButton>
      <PersonalProfile v-if="personalAccount && signedIn && !offline" :account="personalAccount" :password-account="passwordAccount" @signed-out="emit('logout')" />
      <AndroidAppActions show-computer-link />
      <CurrentVersion android-only />
      <ActionButton v-if="logout && signedIn" block @click="openDeviceSettings">{{ t('personal.deviceCenter') }}</ActionButton>
      <DangerButton v-if="logoutAccount && signedIn" :disabled="offline || accountSigningOut" @click="signOutAccount">
        {{ t('personal.signOutAccount') }}
      </DangerButton>
      <p v-if="signOutError" class="error" role="alert">{{ appErrorMessage(signOutError) }}</p>
    </MobileActionSheet>
    <PortalDeviceSettings v-if="logout && signedIn" v-model:open="deviceSettingsOpen" :logout="logout" :disabled="offline" />
    <MobileActionSheet v-if="computerScannerOpen" v-model:open="computerScannerOpen" :title="t('portal.connectComputer')" bottom>
      <PortalCodeScanner :busy="busy" :help="t('portal.phoneScanHelp')" @scan="scanComputer" @clear-error="clearScanError" />
      <p v-if="scanError || error" class="error" role="alert">{{ appErrorMessage(scanError || error) }}</p>
    </MobileActionSheet>
    <MobileActionSheet v-if="managePairs && signedIn && !offline" :open="pairingOpen" :title="t('pair.admin')"
      prevent-backdrop-close @update:open="closePairing">
      <PortalPairing v-if="pairingOpen" />
    </MobileActionSheet>
  </main>
</template>

<style scoped>
.portal-directory {
  height: 100dvh;
  overflow: auto;
  background: var(--bg-secondary);
  color: var(--text-primary);
  padding: max(16px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right))
    max(24px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
}
.directory-bar, .directory-content { width: min(100%, 640px); margin-inline: auto; }
.directory-bar, .brand { display: flex; align-items: center; gap: 10px; }
.directory-bar { justify-content: space-between; min-height: 48px; }
.brand { font-size: 19px; font-weight: 700; }
.brand img { flex: none; }
.more { min-width: 44px; min-height: 44px; }
.directory-content { margin-top: clamp(20px, 5vh, 46px); display: grid; gap: 18px; }
h1 { margin: 0; font-size: clamp(25px, 6vw, 36px); letter-spacing: -.03em; line-height: 1.2; }
h2 { margin: 0 0 10px; font-size: 14px; color: var(--text-secondary); }
p { margin: 0; }
p, small { color: var(--text-secondary); }
.devices { list-style: none; margin: 0; padding: 0; border: 1px solid var(--border-light); border-radius: 14px; background: var(--bg-primary); }
.devices li + li { border-top: 1px solid var(--border-subtle); }
.directory-row { display: flex; align-items: center; gap: 12px; width: 100%; min-height: 66px; padding: 12px 14px; color: var(--text-primary); text-align: left; }
.device-row { border-radius: 13px; }
a.device-row:hover { background: var(--bg-hover); color: var(--text-primary); }
.device-icon { display: grid; place-items: center; width: 38px; height: 38px; flex: none; border-radius: 10px; background: var(--bg-tertiary); color: var(--text-secondary); }
.device-icon span { position: relative; width: 19px; height: 14px; margin-top: -3px; border: 1.5px solid currentColor; border-radius: 3px; }
.device-icon span::after { position: absolute; content: ''; width: 9px; height: 1.5px; left: calc(50% - 4.5px); bottom: -5px; border-radius: 2px; background: currentColor; }
.device-info { flex: 1; min-width: 0; overflow-wrap: anywhere; }
.device-name, .directory-row small { display: block; }
.directory-row small { font-size: 12px; line-height: 1.4; }
.connected::before { display: inline-block; content: ''; width: 6px; height: 6px; border-radius: 50%; background: var(--accent-green); margin-right: 6px; vertical-align: 2px; }
.chevron { color: var(--text-tertiary); font-size: 23px; line-height: 1; }
.empty { border: 1px solid var(--border-light); border-radius: 14px; background: var(--bg-primary); }
.empty { padding: 24px 16px; }
.empty p { margin-top: 4px; font-size: 14px; }
.error { color: var(--ui-danger-text); overflow-wrap: anywhere; }
@media (max-width: 760px) {
  .portal-directory { font-size: 14px; line-height: 1.45; }
  .directory-bar { min-height: 44px; }
  .brand { font-size: 17px; }
  .brand img { width: 28px; height: 28px; }
  .directory-content { margin-top: 20px; gap: 12px; }
  h1 { font-size: 22px; }
  h2 { margin-bottom: 8px; font-size: 13px; }
  .directory-row { min-height: 56px; gap: 10px; padding: 8px 12px; font-size: 14px; }
  .device-icon { width: 32px; height: 32px; }
  .empty p { font-size: 13px; }
}
</style>
