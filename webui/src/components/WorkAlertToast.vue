<script setup lang="ts">
import { computed } from 'vue'
import { useGlobalState } from '../composables/useGlobalState'
import { useWorkAlerts, workAlertCopy, type WorkAlert } from '../composables/useWorkAlerts'
import { t } from '../i18n'
import ActionButton from './ActionButton.vue'
import DialogCloseButton from './DialogCloseButton.vue'

const props = defineProps<{ isMobile: boolean }>()
const { currentGraphId, currentGraphName } = useGlobalState()

const {
  visibleAlerts: alerts,
  audioReady,
  notificationPermission,
  dismissWorkAlert,
  activateWorkAlert,
  enableWorkAlertAudio,
  enableDesktopNotifications,
} = useWorkAlerts()

// 最新提醒排在 DOM 首位，列表从底部向上布局，溢出时仍先看到最新一条。
const newestFirst = computed(() => [...alerts.value].reverse().map(alert => {
  const configuredName = alert.graphId === currentGraphId.value ? currentGraphName.value : null
  const graphName = configuredName || alert.graphId
  return {
    ...alert,
    ...workAlertCopy(alert),
    graphName: graphName === 'default' ? t('workspaceUi.Default workspace') : graphName,
  }
}))
const pendingCount = computed(() => alerts.value.filter(isNavigable).length)
const canEnableNotifications = computed(() => !props.isMobile && notificationPermission.value === 'default')

function isNavigable(alert: WorkAlert) {
  return alert.kind === 'work_persisted'
}

function onToastKeyDown(event: KeyboardEvent, alert: WorkAlert) {
  if (!isNavigable(alert) || (event.key !== 'Enter' && event.key !== ' ')) return
  event.preventDefault()
  activateWorkAlert(alert)
}

async function enableAlerts() {
  await enableWorkAlertAudio()
  if (canEnableNotifications.value) {
    await enableDesktopNotifications()
  }
}
</script>

<template>
  <aside v-if="newestFirst.length" class="work-alert-stack" :aria-label="t('workspaceUi.Node alerts')">
    <header class="work-alert-header">
      <strong>{{ pendingCount ? t('workspaceUi.Pending review · {count}', { count: pendingCount }) : t('workspaceUi.Reminders') }}</strong>
      <ActionButton v-if="!audioReady || canEnableNotifications" compact @click="enableAlerts">
        {{ t('workspaceUi.Enable reminders') }}
      </ActionButton>
    </header>
    <ol class="work-alert-list" role="list" aria-live="polite" aria-relevant="additions">
      <li v-for="alert in newestFirst" :key="alert.id" class="work-alert-toast" :class="{ navigable: isNavigable(alert) }">
        <div
          class="work-alert-content"
          :class="{ navigable: isNavigable(alert) }"
          :role="isNavigable(alert) ? 'button' : undefined"
          :tabindex="isNavigable(alert) ? 0 : undefined"
          :aria-label="isNavigable(alert) ? t('workspaceUi.Open {node} in {graph}', { graph: alert.graphName, node: alert.nodeName }) : undefined"
          @click="activateWorkAlert(alert)"
          @keydown="onToastKeyDown($event, alert)"
        >
          <div class="work-alert-kicker">{{ alert.graphName }} · {{ alert.nodeName }}</div>
          <div class="work-alert-title">{{ alert.title }}</div>
          <div v-if="alert.message" class="work-alert-message">{{ alert.message }}</div>
        </div>
        <DialogCloseButton class="work-alert-close" :aria-label="t('workspaceUi.Dismiss alert for {node}', { node: alert.nodeName })" @click="dismissWorkAlert(alert.id)" />
      </li>
    </ol>
  </aside>
</template>

<style scoped>
.work-alert-stack {
  --work-alert-bottom: 18px;
  position: fixed;
  right: 18px;
  bottom: var(--work-alert-bottom);
  z-index: 4000;
  display: flex;
  flex-direction: column;
  gap: 6px;
  width: min(380px, calc(100vw - 28px));
  max-height: min(70dvh, calc(100dvh - var(--work-alert-bottom) - 10px));
}

.work-alert-header {
  display: flex;
  flex: none;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-inline: 2px;
  padding: 6px 12px;
  font-size: 13px;
}

.work-alert-list {
  display: flex;
  flex-direction: column-reverse;
  gap: 10px;
  min-height: 0;
  margin: 0;
  padding: 2px;
  overflow-y: auto;
  overscroll-behavior-y: contain;
  list-style: none;
}

.work-alert-toast {
  position: relative;
  flex: none;
  padding: 15px 42px 14px 16px;
  overflow-wrap: anywhere;
}

.work-alert-header,
.work-alert-toast {
  border: 1px solid rgba(96, 165, 250, 0.38);
  border-radius: 14px;
  background: var(--bg-primary);
  color: var(--text-primary);
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.24);
  backdrop-filter: blur(18px);
}

.work-alert-content.navigable {
  cursor: pointer;
}

.work-alert-toast.navigable:hover,
.work-alert-toast.navigable:focus-within {
  border-color: rgba(96, 165, 250, 0.75);
  box-shadow: 0 20px 56px rgba(0, 0, 0, 0.5), 0 0 0 2px rgba(96, 165, 250, 0.18);
}

.work-alert-content.navigable:focus-visible {
  outline: none;
}

.work-alert-close {
  position: absolute;
  top: 7px;
  right: 8px;
}

.work-alert-kicker {
  color: var(--text-accent);
  font-size: 12px;
  font-weight: 700;
}

.work-alert-title {
  margin-top: 2px;
  font-size: 15px;
  font-weight: 700;
}

.work-alert-message {
  display: -webkit-box;
  margin-top: 6px;
  overflow: hidden;
  color: var(--text-secondary);
  font-size: 13px;
  line-height: 1.45;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
}

@media (max-width: 760px) {
  .work-alert-stack {
    --work-alert-bottom: max(10px, env(safe-area-inset-bottom));
    right: 10px;
    left: 10px;
    width: auto;
  }
}
</style>
