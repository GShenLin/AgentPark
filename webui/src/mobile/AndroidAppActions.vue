<script setup lang="ts">
import { computed } from 'vue'
import { t } from '../i18n'
import { isCloudPortal } from '../portal/environment'
import { PHONE_PREVIEW_FRAME_ATTRIBUTE } from './phonePreviewLocation'

const props = defineProps<{ showComputerLink?: boolean }>()
const android = /\bAgentParkAndroid\//.test(navigator.userAgent)
const preview = window.frameElement?.hasAttribute(PHONE_PREVIEW_FRAME_ATTRIBUTE)
const inPortal = isCloudPortal()
const supportsNotifications = /\bAgentParkNotifications\/1\b/.test(navigator.userAgent)

const visibleActions = computed(() => {
  const shared = [
    { id: 'runtime', href: '/__agentpark_android__/runtime-status', label: 'mobile.runtimeStatus' },
    ...(props.showComputerLink ? [{ id: 'link', href: '/__agentpark_android__/board-link', label: 'mobile.openComputerLink' }] : []),
    ...(supportsNotifications ? [{ id: 'notifications', href: '/__agentpark_android__/notifications', label: 'mobile.messageNotifications' }] : []),
    { id: 'server', href: '/__agentpark_android__/server', label: 'mobile.server' },
  ]
  return [
    inPortal
      ? { id: 'local', href: '/__agentpark_android__/local-workspace', label: 'mobile.switchToLocalWorkspace' }
      : { id: 'remote', href: '/__agentpark_android__/remote-portal', label: 'mobile.remotePortal' },
    ...shared,
  ]
})
</script>

<template>
  <div v-if="android || preview" class="android-app-actions">
    <template v-for="action in visibleActions" :key="action.id">
      <a v-if="android" :href="action.href">{{ t(action.label) }}</a>
      <button v-else type="button" disabled>{{ t(action.label) }}</button>
    </template>
    <small v-if="!android">{{ t('mobilePreview.nativeOnly') }}</small>
  </div>
</template>

<style scoped>
.android-app-actions { display: grid; }
a, button { display: flex; align-items: center; min-height: 48px; padding: 8px 14px; color: var(--text-primary); }
.android-app-actions > * + * { border-top: 1px solid var(--border-subtle); }
button { border: 0; border-radius: 0; background: transparent; text-align: start; }
button:disabled, small { color: var(--text-secondary); }
small { padding: 8px 14px; }
a:hover { background: var(--bg-hover); }
</style>
