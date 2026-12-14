<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, inject, onMounted, ref, watch } from 'vue'
import { getMobileDeviceDirectory, type AccessStatus } from '../api'
import { t } from '../i18n'
import { canSignInToWorkspace, signOutFromWorkspace } from '../workspaceAccountsApi'
import { cloudBoardControls } from '../portal/boardControls'
import { mobileOfflineHistory } from '../portal/offlineHistory'
import PortalDeviceSettings from '../portal/PortalDeviceSettings.vue'
import { phoneDeviceDirectoryPath, peerPortalOrigin } from '../portal/portalLocation'
import { workspaceDirectoryFeatures, type WorkspaceDirectoryFeatureId } from '../workspaceDirectoryFeatures'
import ActionButton from '../components/ActionButton.vue'
import DangerButton from '../components/DangerButton.vue'
import CurrentVersion from '../components/CurrentVersion.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import DeviceChatAvatar from '../components/device-chat/DeviceChatAvatar.vue'
import { useLocalDeviceAvatar } from '../components/device-chat/useLocalDeviceAvatar'
import DisplayLanguageSetting from '../components/settings/DisplayLanguageSetting.vue'
import WorkspaceDirectoryIcon from '../components/WorkspaceDirectoryIcon.vue'
import type { FocusedSettingsSection } from '../components/settings/settingsSections'
import AndroidAppActions from './AndroidAppActions.vue'
import { PHONE_PREVIEW_FRAME_ATTRIBUTE } from './phonePreviewLocation'

const props = defineProps<{
  tab: 'discover' | 'personal'
  access: AccessStatus
  deviceName: string
  restart: () => Promise<unknown>
}>()
const emit = defineEmits<{
  openSettings: [section?: FocusedSettingsSection]
  schedule: []
  switchAccount: []
}>()
const board = inject(cloudBoardControls, null)
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
function switchPersonalAccount() {
  window.location.assign('/__agentpark_android__/switch-account')
}
const offlineHistory = inject(mobileOfflineHistory, null)
const operation = ref<'choose-device' | 'restart' | 'reconnect' | 'sign-out-account'>()
const failure = ref('')
const busy = computed(() => !!operation.value)
const devicePickerOpen = ref(false)
const deviceSettingsOpen = ref(false)
const { avatar, loading: avatarLoading, error: avatarError, load: loadAvatar } = useLocalDeviceAvatar()
const deviceStatus = computed(() => board?.ready.value ? board.status.value : t('mobile.deviceDisconnected'))
const discovery = ['schedule', 'presets', 'skills'] as const satisfies readonly WorkspaceDirectoryFeatureId[]
const accountSettings = ['billing', 'gateway'] as const satisfies readonly WorkspaceDirectoryFeatureId[]

onMounted(() => {
  watch([() => props.tab, () => board?.ready.value], ([tab, ready]) => {
    if (tab === 'personal' && (!board || ready)) void loadAvatar()
  }, { immediate: true })
})

function openDeviceSettings() {
  if (props.access.is_developer && (!board || board.ready.value)) {
    emit('openSettings', 'peer-network')
    return
  }
  deviceSettingsOpen.value = true
  if (board?.ready.value) void loadAvatar()
}

function openFeature(id: WorkspaceDirectoryFeatureId) {
  const { section } = workspaceDirectoryFeatures[id]
  if (section) emit('openSettings', section)
  else emit('schedule')
}

function openDevicePicker() {
  failure.value = ''
  devicePickerOpen.value = true
}

async function openDeviceDirectory() {
  if (/\bAgentParkAndroid\//.test(navigator.userAgent)) {
    window.location.assign('/__agentpark_android__/remote-portal')
    return
  }
  const { server_ip } = await getMobileDeviceDirectory()
  if (!devicePickerOpen.value) return
  if (!server_ip) throw new Error(t('mobile.deviceDirectoryUnavailable'))
  const url = new URL(phoneDeviceDirectoryPath, peerPortalOrigin(server_ip))
  // The device center forbids embedding, including in its own origin.
  const target = window.top && window.frameElement?.hasAttribute(PHONE_PREVIEW_FRAME_ATTRIBUTE) ? window.top : window
  target.location.assign(url)
}

async function signOutAccount() {
  if (board) await board.logoutAccount()
  else {
    await signOutFromWorkspace()
    location.reload()
  }
}

async function run(kind: NonNullable<typeof operation.value>, action: () => Promise<unknown>) {
  if (busy.value) return
  operation.value = kind
  failure.value = ''
  try {
    await action()
  } catch (cause) {
    failure.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    operation.value = undefined
  }
}
</script>

<template>
  <div v-if="tab === 'discover'" class="section-scroll">
    <div v-if="access.is_developer" class="discover-menu">
      <ActionButton v-for="id in discovery" :key="id" variant="menu" class="discover-row" @click="openFeature(id)">
        <span class="discover-icon"><WorkspaceDirectoryIcon :kind="id" /></span>
        <span class="discover-label">{{ t(workspaceDirectoryFeatures[id].label) }}</span>
        <span class="discover-chevron" aria-hidden="true" />
      </ActionButton>
    </div>
    <p v-else class="section-status">{{ t('mobile.discoverRestricted') }}</p>
  </div>
  <div v-else class="section-scroll">
    <section class="menu-section identity-section" :aria-label="t('mobile.currentDevice')">
      <div class="identity-row">
        <DeviceChatAvatar v-if="avatar || avatarLoading" :avatar="avatar" :loading="avatarLoading && !avatar" />
        <div class="identity-details">
          <span class="identity-label">{{ t('mobile.currentDevice') }}</span>
          <strong>{{ deviceName }}</strong>
          <small v-if="board" class="identity-label" role="status">{{ deviceStatus }}</small>
        </div>
        <ActionButton compact class="identity-action" :disabled="busy" @click="board ? board.openDevicePicker() : openDevicePicker()">
          {{ t('mobile.changeDevice') }}
        </ActionButton>
      </div>
      <div v-if="board || access.is_developer" class="identity-tools">
        <ActionButton variant="menu" class="settings-link" :disabled="busy"
          @click="openDeviceSettings">{{ t('personal.deviceCenter') }}</ActionButton>
        <ActionButton v-if="board && !board.ready.value" variant="menu" :disabled="busy" @click="run('reconnect', board.reconnect)">
          {{ t('mobile.reconnectDevice') }}
        </ActionButton>
      </div>
    </section>
    <section class="menu-section system-settings">
      <div class="settings-list">
        <ActionButton v-if="access.is_developer" variant="menu" class="settings-row settings-link"
          @click="emit('openSettings', 'model-provider')">{{ t('settings.modelProvider') }}</ActionButton>
        <template v-if="access.is_developer">
          <ActionButton v-for="id in accountSettings" :key="id" variant="menu" class="settings-row settings-link"
            @click="openFeature(id)">{{ t(workspaceDirectoryFeatures[id].label) }}</ActionButton>
        </template>
        <ActionButton v-if="access.is_developer" variant="menu" class="settings-row settings-link"
          @click="emit('openSettings', 'preferences')">{{ t('settings.preferences') }}</ActionButton>
        <ActionButton v-if="access.is_developer" variant="menu" class="settings-row settings-link"
          @click="emit('openSettings')">{{ t('personal.systemSettings') }}</ActionButton>
        <DisplayLanguageSetting v-if="!access.is_developer" class="language" />
        <ActionButton v-if="offlineHistory?.access.value" variant="menu" class="settings-row settings-link"
          @click="offlineHistory.open()">{{ t('mobile.offlineChats') }}</ActionButton>
        <AndroidAppActions />
        <ActionButton v-if="android" variant="menu" class="settings-row settings-link"
          @click="switchPersonalAccount">{{ t('personal.switchAccount') }}</ActionButton>
        <ActionButton v-if="canSignInToWorkspace()" variant="menu" class="settings-row settings-link"
          @click="emit('switchAccount')">{{ t(android ? 'personal.switchWorkspaceAccount' : 'personal.switchAccount') }}</ActionButton>
        <ActionButton v-if="access.is_developer" variant="menu" class="settings-row" :disabled="busy || (!!board && !board.ready.value)"
          @click="run('restart', restart)">{{ t(operation === 'restart' ? 'common.restarting' : 'common.restart') }}</ActionButton>
        <DangerButton v-if="board || (access.managed_account && canSignInToWorkspace())" variant="menu" class="settings-row"
          :disabled="busy" @click="run('sign-out-account', signOutAccount)">{{ t('personal.signOutAccount') }}</DangerButton>
      </div>
      <CurrentVersion class="settings-version" />
    </section>
    <MobileActionSheet v-if="!board" v-model:open="devicePickerOpen" :title="t('mobile.changeDevice')">
      <ActionButton block class="device-picker-current" @click="devicePickerOpen = false">
        <span>{{ deviceName }}</span>
        <small>{{ t('mobile.currentDevice') }}</small>
      </ActionButton>
      <ActionButton block :disabled="busy" @click="run('choose-device', openDeviceDirectory)">
        {{ t(operation === 'choose-device' ? 'common.loading' : 'mobile.browseRemoteDevices') }}
      </ActionButton>
      <p v-if="failure" class="section-status is-error" role="alert">{{ appErrorMessage(failure) }}</p>
    </MobileActionSheet>
    <PortalDeviceSettings v-if="board" v-model:open="deviceSettingsOpen" :logout="board.logout">
      <div class="device-settings-profile">
        <DeviceChatAvatar v-if="avatar || avatarLoading" :avatar="avatar" :loading="avatarLoading && !avatar" />
        <div class="identity-details"><strong>{{ deviceName }}</strong><small>{{ deviceStatus }}</small></div>
      </div>
      <p v-if="avatarError" class="section-status is-error" role="alert">{{ appErrorMessage(avatarError) }}</p>
    </PortalDeviceSettings>
    <p v-if="!devicePickerOpen && (failure || board?.error.value)" class="section-status is-error" role="alert">{{ appErrorMessage(failure || board?.error.value) }}</p>
  </div>
</template>

<style scoped>
.section-scroll { flex: 1; min-height: 0; overflow: auto; overscroll-behavior: contain; padding-bottom: 8px; --settings-inset: 12px; }
.menu-section + .menu-section { margin-top: 16px; }
.settings-list { display: grid; }
.settings-list > .settings-row, .settings-list > .language, .identity-tools > .action-button.menu {
  display: flex; align-items: center; gap: 10px; min-height: 48px; padding: 8px var(--settings-inset);
}
.settings-list > .settings-row, .identity-tools > .action-button.menu { border: 0; border-radius: 0; }
.settings-list > :not(:first-child), .identity-section > * + *, .identity-tools > .action-button.menu + .action-button.menu {
  border-block-start: 1px solid var(--border-subtle);
}
.settings-link { justify-content: space-between; }
.settings-link::after {
  content: ''; width: 7px; height: 7px; flex: none; margin-inline-end: 3px;
  border-block-start: 1.5px solid var(--text-secondary); border-inline-end: 1.5px solid var(--text-secondary);
  transform: rotate(45deg);
}
.settings-list :deep(.android-app-actions > :is(a, button)) { padding-inline: var(--settings-inset); }
.settings-list :deep(.android-app-actions > small) { border: 0; padding: 0 var(--settings-inset) 8px; }
.system-settings .settings-version { margin-top: 8px; padding-inline: var(--settings-inset); }
.identity-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 10px var(--settings-inset); }
.identity-details { display: grid; gap: 2px; flex: 1; min-width: 0; overflow-wrap: anywhere; }
.device-settings-profile { display: flex; align-items: center; gap: 12px; }
.identity-label { color: var(--text-secondary); font-size: 12px; }
.device-picker-current { display: flex; align-items: center; justify-content: space-between; gap: 10px; text-align: start; }
.device-picker-current span { min-width: 0; overflow-wrap: anywhere; }
.device-picker-current small { flex: none; color: var(--text-secondary); }
.identity-details strong { min-width: 0; font-weight: 650; }
.identity-row .identity-action { flex: none; min-height: 44px; max-width: 48%; padding: 6px 10px; font-size: 13px; text-align: center; }
.discover-menu { display: grid; border: 1px solid var(--border-light); border-radius: 12px; overflow: hidden; }
.discover-menu > .action-button.discover-row {
  display: grid;
  grid-template-columns: 36px minmax(0, 1fr) 12px;
  align-items: center;
  gap: 12px;
  min-height: 62px;
  padding: 10px var(--settings-inset);
  border: 0;
  border-radius: 0;
  text-align: start;
}
.discover-menu > .discover-row + .discover-row { border-block-start: 1px solid var(--border-subtle); }
.discover-row:focus-visible { outline-offset: -3px; }
.discover-icon {
  display: grid; place-items: center;
  width: 36px; height: 36px;
  border-radius: 9px; background: var(--bg-tertiary); color: var(--text-accent);
}
.discover-icon svg { width: 21px; height: 21px; }
.discover-label { overflow-wrap: anywhere; }
.discover-chevron {
  justify-self: center;
  width: 7px; height: 7px;
  border-block-start: 1.5px solid; border-inline-end: 1.5px solid;
  transform: rotate(45deg); color: var(--text-secondary);
}
.section-status { margin: 10px 4px; color: var(--text-secondary); overflow-wrap: anywhere; }
.is-error { color: var(--ui-danger-text); }
</style>
