<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import brandIcon from '../assets/agentpark.svg?no-inline'
import DeviceChatInbox from './device-chat/DeviceChatInbox.vue'
import { reconnectAppEventStream } from '../composables/useAppEventStream'
import { t } from '../i18n'

defineProps<{
  canUseDeviceChat: boolean
  remoteDevice?: string
  showNavigation?: boolean
  canGoBack?: boolean
  canGoForward?: boolean
}>()

defineEmits<{
  navigateBack: []
  navigateForward: []
}>()

const overlay = (typeof navigator === 'undefined' ? undefined
  : (navigator as Navigator & { windowControlsOverlay?: { visible: boolean } }).windowControlsOverlay)
const setCaptionTone = window.agentParkWorkspaceWindow?.setCaptionTone
const hasNativeCaptionOverlay = Boolean(overlay?.visible && setCaptionTone)
const restartStatus = ref<'idle' | 'restarting' | 'succeeded' | 'failed'>('idle')
let successTimer: ReturnType<typeof setTimeout> | undefined
let stopRestart: (() => void) | undefined
let themeObserver: MutationObserver | undefined

onMounted(() => {
  stopRestart = window.agentParkWorkspaceWindow?.onRestartChanged?.(state => {
    clearTimeout(successTimer)
    restartStatus.value = state
    if (state === 'succeeded') {
      reconnectAppEventStream()
      successTimer = setTimeout(() => { restartStatus.value = 'idle' }, 5000)
    }
  })
  if (!setCaptionTone) return
  const root = document.documentElement
  const syncTone = () => setCaptionTone(getComputedStyle(root).colorScheme === 'dark' ? 'dark' : 'light')
  syncTone()
  themeObserver = new MutationObserver(syncTone)
  themeObserver.observe(root, { attributeFilter: ['data-theme-preset'] })
})

onUnmounted(() => {
  clearTimeout(successTimer)
  stopRestart?.()
  themeObserver?.disconnect()
})
</script>

<template>
  <header class="topbar" :class="{ 'native-caption': hasNativeCaptionOverlay }">
    <div class="brand">
      <img class="brand-symbol" :src="brandIcon" width="28" height="28" alt="" />
      <span>{{ t('topbar.title') }}</span>
      <div v-if="showNavigation" class="topbar-nav-history" role="group" :aria-label="t('navigation.historyControls')">
        <button
          type="button"
          class="topbar-nav-btn"
          :disabled="!canGoBack"
          :aria-label="t('navigation.back')"
          :title="t('navigation.backShortcut')"
          @click="$emit('navigateBack')"
        >
          ←
        </button>
        <button
          type="button"
          class="topbar-nav-btn"
          :disabled="!canGoForward"
          :aria-label="t('navigation.forward')"
          :title="t('navigation.forwardShortcut')"
          @click="$emit('navigateForward')"
        >
          →
        </button>
      </div>
      <Transition name="restart">
        <span v-if="restartStatus !== 'idle'" role="status" class="restart-status">
          {{ t(restartStatus === 'restarting' ? 'topbar.restarting' : restartStatus === 'succeeded' ? 'topbar.restartSuccess' : 'topbar.restartFailed') }}
        </span>
      </Transition>
    </div>
    <div class="topbar-actions">
      <span v-if="remoteDevice" class="remote-device" :title="remoteDevice">
        {{ t('settingsContent.peer.remoteWindow', { name: remoteDevice }) }}
      </span>
      <DeviceChatInbox v-if="canUseDeviceChat" />
    </div>
  </header>
</template>

<style scoped>
.topbar {
  position: relative;
  z-index: 120;
  overflow: visible;
  flex: 0 0 auto;
  flex-wrap: nowrap;
  align-items: center;
  height: 52px;
  padding: 0 calc(var(--desktop-workspace-gutter, 12px) + 12px);
  border-bottom: 0;
  background-color: var(--theme-panel-topbar-background-color, var(--bg-secondary));
  --form-control-border: var(--theme-panel-topbar-input-border, var(--border-light));
  --form-control-background: var(--theme-panel-topbar-input-background, var(--bg-primary));
  --form-control-text: var(--theme-panel-topbar-input-text, var(--text-primary));
  --form-control-focus: var(--theme-panel-topbar-button-active-text, var(--accent-blue));
  --ui-control-radius: 999px;
  --ui-control-height-compact: 34px;
  --ui-button-background: var(--theme-panel-topbar-button-background, var(--desktop-glass));
  --ui-button-border: var(--theme-panel-topbar-button-border, var(--border-subtle));
  --ui-button-text: var(--theme-panel-topbar-button-text, var(--text-primary));
  --ui-button-hover-border: var(--border-light);
  --ui-button-hover-background: var(--theme-panel-topbar-button-hover-background, var(--bg-hover));
  --ui-primary-border: var(--theme-panel-topbar-button-active-text, var(--accent-blue));
  --ui-primary-background: var(--theme-panel-topbar-button-active-background, var(--accent-blue-soft));
  --ui-primary-text: var(--theme-panel-topbar-button-active-text, var(--text-accent));
}

.topbar-actions {
  display: flex;
  min-width: 0;
  gap: 6px;
  margin-inline-start: auto;
}
.remote-device {
  margin-inline-start: 12px; padding: 6px 12px; border-radius: 16px;
  background: var(--ui-primary-background); color: var(--ui-primary-text);
  font-size: 13px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis;
}

.brand { display: flex; align-items: center; gap: 9px; white-space: nowrap; font-size: 18px; font-weight: var(--desktop-title-weight); letter-spacing: -.02em; }
.topbar-nav-history { display: inline-flex; align-items: center; gap: 3px; margin-inline-start: 6px; -webkit-app-region: no-drag; }
.topbar-nav-btn {
  display: inline-flex; align-items: center; justify-content: center;
  width: 26px; height: 26px; padding: 0;
  border: 1px solid var(--ui-button-border); border-radius: 7px;
  background: var(--ui-button-background); color: var(--ui-button-text);
  font-size: 13px; line-height: 1; cursor: pointer;
}
.topbar-nav-btn:hover:not(:disabled) { background: var(--ui-button-hover-background); border-color: var(--ui-button-hover-border); }
.topbar-nav-btn:disabled { opacity: 0.38; cursor: default; }
.restart-status { color: var(--text-secondary); font-size: 13px; font-weight: 500; }
@media (prefers-reduced-motion: no-preference) {
  .restart-enter-active, .restart-leave-active { transition: opacity 160ms ease; }
  .restart-enter-from, .restart-leave-to { opacity: 0; }
}
.brand .brand-symbol { display: block; width: 30px; height: 30px; flex: none; }
.native-caption { -webkit-app-region: drag; }
.native-caption .topbar-actions {
  margin-inline-end: max(0px, calc(100vw - env(titlebar-area-x, 0px) - env(titlebar-area-width, 100vw)));
  -webkit-app-region: no-drag;
}
</style>
