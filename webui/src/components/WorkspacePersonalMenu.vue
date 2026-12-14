<script setup lang="ts">
import { onMounted, onScopeDispose, ref, watch } from 'vue'
import ActionButton from '../components/ActionButton.vue'
import SoftwareUpdateButton from './SoftwareUpdateButton.vue'
import DeviceChatAvatar from '../components/device-chat/DeviceChatAvatar.vue'
import { useLocalDeviceAvatar } from './device-chat/useLocalDeviceAvatar'
import { t } from '../i18n'
import type { DesktopWorkspacePanelId } from '../workspaceDirectoryFeatures'
import DisplayLanguageSetting from './settings/DisplayLanguageSetting.vue'

const props = defineProps<{
  canManage: boolean
  deviceName: string
  canSwitchAccount: boolean
}>()
const emit = defineEmits<{
  openPanel: [panel: DesktopWorkspacePanelId]
  switchAccount: []
}>()
const trigger = ref<HTMLButtonElement | null>(null)
const menu = ref<HTMLElement | null>(null)
const opened = ref(false)
const { avatar, loading: avatarLoading, error: avatarError, load: loadAvatar } = useLocalDeviceAvatar()

function ensureAvatarLoaded() {
  if (props.canManage && avatar.value === undefined && !avatarLoading.value) {
    void loadAvatar()
  }
}

onMounted(() => {
  watch(() => props.canManage, ensureAvatarLoaded, { immediate: true })
  window.addEventListener('resize', positionMenu)
})

function positionMenu() {
  if (!opened.value || !trigger.value || !menu.value) return
  const anchor = trigger.value.getBoundingClientRect()
  const menuWidth = Math.min(350, window.innerWidth - 24)
  menu.value.style.setProperty('--personal-left', `${Math.max(12, Math.min(anchor.left, window.innerWidth - menuWidth - 12))}px`)
  menu.value.style.setProperty('--personal-bottom', `${window.innerHeight - anchor.top + 8}px`)
  menu.value.style.setProperty('--personal-height', `${Math.max(0, anchor.top - 20)}px`)
}

function onBeforeToggle(event: ToggleEvent) {
  opened.value = event.newState === 'open'
  if (!opened.value) return
  positionMenu()
  ensureAvatarLoaded()
}

function close() {
  if (opened.value) menu.value?.hidePopover()
}

function openPanel(panel: DesktopWorkspacePanelId) {
  close()
  emit('openPanel', panel)
}

function switchAccount() {
  close()
  emit('switchAccount')
}

onScopeDispose(() => {
  window.removeEventListener('resize', positionMenu)
})
</script>

<template>
  <button ref="trigger" type="button" class="personal-trigger" aria-haspopup="dialog" :aria-expanded="opened"
    popovertarget="workspace-personal-menu">
    <DeviceChatAvatar v-if="canManage" :avatar="avatar" :loading="avatar === undefined" />
    <span :title="deviceName">{{ deviceName }}</span>
  </button>

  <Teleport to="body">
    <div id="workspace-personal-menu" ref="menu" popover="auto" role="dialog"
      class="personal-dialog desktop-glass-surface" :aria-label="deviceName" @beforetoggle="onBeforeToggle">
      <div class="personal-panel">
        <header class="personal-header">
          <DeviceChatAvatar v-if="canManage" :avatar="avatar" :loading="avatar === undefined" />
          <div><h2>{{ deviceName }}</h2></div>
        </header>

        <div class="personal-menu">
          <div v-if="canManage" class="personal-menu-group">
            <ActionButton variant="menu" @click="openPanel('peer-network')">{{ t('personal.deviceCenter') }}</ActionButton>
            <ActionButton variant="menu" @click="openPanel('model-provider')">{{ t('settings.modelProvider') }}</ActionButton>
            <ActionButton variant="menu" @click="openPanel('billing')">{{ t('gateway.billingTitle') }}</ActionButton>
            <ActionButton variant="menu" @click="openPanel('gateway')">{{ t('settings.gateway') }}</ActionButton>
            <ActionButton variant="menu" @click="openPanel('settings')">{{ t('personal.systemSettings') }}</ActionButton>
            <SoftwareUpdateButton />
          </div>
          <ActionButton v-if="canSwitchAccount" variant="menu" @click="switchAccount">{{ t('personal.switchAccount') }}</ActionButton>
          <DisplayLanguageSetting v-if="!canManage" class="personal-language" compact />
        </div>

        <p v-if="avatarError" class="personal-message is-error" role="alert">{{ avatarError }}</p>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.personal-trigger {
  --device-avatar-size: 24px;
  display: flex; align-items: center; gap: 9px; flex: 1; min-width: 0; min-height: 38px; white-space: nowrap;
  padding: 5px 9px; border: 1px solid transparent; border-radius: var(--desktop-control-radius);
  background: transparent; color: var(--text-primary); font: inherit; font-weight: 600; cursor: pointer;
}
.personal-trigger > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.personal-trigger:hover, .personal-trigger[aria-expanded=true] { background: var(--bg-hover); border-color: var(--border-subtle); }
.personal-trigger:focus-visible { outline: 2px solid var(--accent-blue); outline-offset: -2px; }
.personal-dialog {
  position: fixed; inset: auto auto var(--personal-bottom) var(--personal-left); margin: 0;
  box-sizing: border-box; width: min(350px, calc(100vw - 24px)); max-height: var(--personal-height);
  overflow: auto; overscroll-behavior: contain;
  padding: 0; border: 1px solid var(--border-light); border-radius: var(--desktop-panel-radius);
  color: var(--text-primary); background: var(--desktop-glass); box-shadow: var(--desktop-soft-shadow);
  --ui-control-background: var(--bg-primary);
  --ui-button-background: var(--bg-primary);
  --ui-button-hover-background: var(--bg-hover);
  --ui-button-text: var(--text-primary);
  --ui-primary-border: var(--accent-blue);
  --ui-primary-background: var(--accent-blue-soft);
  --ui-primary-text: var(--text-accent);
}
.personal-header { display: flex; align-items: center; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--border-subtle); }
.personal-header > div { flex: 1; min-width: 0; }
.personal-header h2 { margin: 0; font-size: var(--desktop-title-size); font-weight: var(--desktop-title-weight); }
.personal-menu { display: grid; gap: 5px; padding: 10px; }
.personal-menu-group { display: grid; gap: 3px; padding-bottom: 5px; border-bottom: 1px solid var(--border-subtle); }
.personal-menu :deep(.action-button.menu) { min-height: 34px; padding: 6px 9px; font-size: 13px; }
.personal-language { padding: 4px 8px; font-size: 13px; }
.personal-message { margin: 0; padding: 8px 14px 12px; color: var(--text-secondary); font-size: 12px; overflow-wrap: anywhere; }
.personal-message.is-error { color: var(--danger-color, #f87171); }
</style>
