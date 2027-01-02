<script setup lang="ts">
import { appErrorMessage } from './appErrorMessage'
import { computed, defineAsyncComponent, inject, nextTick, onBeforeUnmount, onMounted, provide, ref, watch } from 'vue'
import { cloudBoardSession } from './portal/boardSession'
import { getAccessStatus, loadWorkspaceBootstrap, type AccessStatus, type WorkspaceBootstrap } from './api'
import { setAccessUsername } from './accessIdentity'
import AccessUsernameDialog from './components/AccessUsernameDialog.vue'
import WorkspaceAccountSignIn from './components/WorkspaceAccountSignIn.vue'
import UserInteractionDialog from './components/UserInteractionDialog.vue'
import WorkAlertToast from './components/WorkAlertToast.vue'
import { startAppEventStream } from './composables/useAppEventStream'
import { primeUserInteractions, useUserInteractions } from './composables/useUserInteractions'
import { acknowledgeUserInteractionAlert, initializeWorkAlertAudio } from './composables/useWorkAlerts'
const lazyComponent = <T>(loader: () => Promise<{ default: T }>) =>
  defineAsyncComponent(() => loader().then((mod) => mod.default as any))

import DesktopWorkspace from './DesktopWorkspace.vue'
import MobileWorkspace from './mobile/MobileWorkspace.vue'
import MobileUserInteractionDrawer from './mobile/MobileUserInteractionDrawer.vue'
import { applyThemeConfig, applyViewportTheme } from './theme'
import { mobileSkinTheme } from './mobileSkin'
import { workspacePreferences } from './workspacePreferences'
import { t } from './i18n'
const WorkspaceVoiceHost = lazyComponent(() => import('./voice/WorkspaceVoiceHost.vue'))
import { createWorkspaceVoice, workspaceVoiceKey } from './voice/workspaceVoice'

import { useGlobalState } from './composables/useGlobalState'
import { useMemoryFilePreview } from './composables/useMemoryFilePreview'
import { useTextFileEditor } from './composables/useTextFileEditor'
const MemoryFilePreview = lazyComponent(() => import('./components/MemoryFilePreview.vue'))

const selection = useGlobalState()
const { activeRequest } = useUserInteractions()
function acknowledgeVisibleInteraction() {
  if (document.visibilityState === 'visible' && activeRequest.value) {
    acknowledgeUserInteractionAlert(activeRequest.value.id)
  }
}
// Both layouts render the active request. Wait for the dialog to render before clearing its reminder.
watch(() => activeRequest.value?.id, acknowledgeVisibleInteraction, { flush: 'post' })

const filePreview = useMemoryFilePreview(() => selection.selectedNodeId.value ? {
  nodeId: selection.selectedNodeId.value, graphId: selection.currentGraphId.value || 'default',
} : null)

const voice = createWorkspaceVoice()
provide(workspaceVoiceKey, voice)

const MOBILE_QUERY = '(max-width: 760px)'
const isMobile = ref(window.matchMedia(MOBILE_QUERY).matches)
const workspaceBootstrap = ref<WorkspaceBootstrap | null>(null)
const filePreviewEditor = useTextFileEditor(filePreview, {
  readOnly: computed(() => workspaceBootstrap.value?.access.is_developer !== true),
})
const accessStatus = ref<AccessStatus | null>(null)
const accessReady = ref(false)
const accessPromptOpen = ref(false)
const accessBusy = ref(false)
const accessError = ref('')
const bootstrapError = ref('')
const accountPromptOpen = ref(false)
let mediaQuery: MediaQueryList | null = null
let stopWorkAlertAudio: (() => void) | null = null
let stopAppEventStream: (() => void) | null = null
let accessGeneration = 0
const boardSession = inject(cloudBoardSession, null)
const unregisterBoardSession = boardSession?.register({
  suspend() { accessGeneration += 1; stopAppEventStream?.(); stopAppEventStream = null },
  async restore() {
    const generation = accessGeneration
    const status = await getAccessStatus()
    if (generation !== accessGeneration) throw new Error('访问校验已取消，请重新连接。')
    if (status.username_required || status.account_login_required) throw new Error('访问身份已失效，请重新打开设备并验证身份。')
    accessStatus.value = status
    if (workspaceBootstrap.value) workspaceBootstrap.value = { ...workspaceBootstrap.value, access: status }
    if (!accessReady.value) {
      if (!await mountWorkspace(generation)) throw new Error('页面初始化已取消，请重新连接。')
      accessReady.value = true
      bootstrapError.value = ''
      await nextTick()
    }
  },
  activate() { stopAppEventStream = startAppEventStream({ resync: true }) },
})

function syncViewportMode() {
  if (!mediaQuery) return
  isMobile.value = mediaQuery.matches
}

function applyViewportSkin() {
  if (workspaceBootstrap.value) {
    applyViewportTheme(isMobile.value ? mobileSkinTheme(workspacePreferences.mobileSkin) : undefined)
  }
}

watch([isMobile, () => workspacePreferences.mobileSkin], applyViewportSkin)

async function mountWorkspace(generation = accessGeneration) {
  // Bootstrap both layouts so changing viewport size can switch without reloading.
    const bootstrap = await loadWorkspaceBootstrap()
    if (generation !== accessGeneration) return false
    workspaceBootstrap.value = bootstrap
    accessStatus.value = bootstrap.access
    primeUserInteractions(bootstrap.user_interactions)
    applyThemeConfig(bootstrap.theme.data, bootstrap.theme.active_preset_id)
  if (isMobile.value && workspacePreferences.mobileSkin !== 'computer') applyViewportSkin()
    const name = String(bootstrap.mobile_pcs.find((pc) => pc.id === 'local')?.name || '').trim()
    document.title = name || 'AgentPark'
  if (!boardSession || boardSession.phase.value === 'ready') stopAppEventStream = startAppEventStream()
  return true
}

async function initializeAccess() {
  const generation = accessGeneration
  accessBusy.value = true
  accessError.value = ''
  try {
    const status = await getAccessStatus()
    if (generation !== accessGeneration) return
    accessStatus.value = status
    if (status.account_login_required) {
      accessPromptOpen.value = false
      accountPromptOpen.value = true
      return
    }
    if (status.username_required) {
      accessPromptOpen.value = true
      return
    }
    accessPromptOpen.value = false
    if (!await mountWorkspace(generation)) return
    accessReady.value = true
  } catch (error) {
    if (generation !== accessGeneration) return
    accessError.value = error instanceof Error ? error.message : String(error)
    bootstrapError.value = accessError.value
  } finally {
    accessBusy.value = false
  }
}

async function submitAccessUsername(username: string) {
  setAccessUsername(username)
  await initializeAccess()
}

onMounted(async () => {
  document.addEventListener('visibilitychange', acknowledgeVisibleInteraction)
  acknowledgeVisibleInteraction()
  stopWorkAlertAudio = initializeWorkAlertAudio()
  mediaQuery = window.matchMedia(MOBILE_QUERY)
  syncViewportMode()
  mediaQuery.addEventListener('change', syncViewportMode)
  await initializeAccess()
})

onBeforeUnmount(() => {
  document.removeEventListener('visibilitychange', acknowledgeVisibleInteraction)
  voice.stopAll()
  unregisterBoardSession?.()
  stopAppEventStream?.()
  stopAppEventStream = null
  stopWorkAlertAudio?.()
  stopWorkAlertAudio = null
  mediaQuery?.removeEventListener('change', syncViewportMode)
  mediaQuery = null
})
</script>

<template>
  <div class="app-shell">
    <AccessUsernameDialog
      v-if="accessPromptOpen"
      :busy="accessBusy"
      :error="accessError"
      @submit="submitAccessUsername"
    />
    <MobileWorkspace v-else-if="accessReady && isMobile && workspaceBootstrap" :bootstrap="workspaceBootstrap"
      @switch-account="accountPromptOpen = true" />
    <DesktopWorkspace v-else-if="accessReady && workspaceBootstrap" :bootstrap="workspaceBootstrap" @switch-account="accountPromptOpen = true" />
    <div v-else class="workspace-bootstrap-status">
      {{ bootstrapError ? appErrorMessage(bootstrapError, '无法打开工作台，请重新连接。') : t('app.loadingWorkspace') }}
    </div>
    <WorkspaceAccountSignIn v-if="accountPromptOpen" :required="accessStatus?.account_login_required" @cancel="accountPromptOpen = false" />
    <MobileUserInteractionDrawer v-if="isMobile" />
    <UserInteractionDialog v-else global />
    <WorkAlertToast :is-mobile="isMobile" />
    <Teleport v-if="voice.sessions.length" :to="voice.panelTarget.value ?? 'body'" :disabled="!voice.panelTarget.value">
      <WorkspaceVoiceHost />
    </Teleport>
    <MemoryFilePreview v-if="filePreview.path.value" :preview="filePreview" :editor="filePreviewEditor" />
  </div>
</template>
