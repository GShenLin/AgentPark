<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, provide, ref, shallowRef, type Component } from 'vue'
import { getAccessStatus, loadWorkspaceBootstrap, type WorkspaceBootstrap } from './api'
import { setAccessUsername } from './accessIdentity'
import AccessUsernameDialog from './components/AccessUsernameDialog.vue'
import WorkspaceAccountSignIn from './components/WorkspaceAccountSignIn.vue'
import { t } from './i18n'
import { getSettingsSection } from './settingsApi'
import { startAppEventStream } from './composables/useAppEventStream'
import { initializeWorkAlertAudio } from './composables/useWorkAlerts'
import { useGlobalState } from './composables/useGlobalState'
import { useMemoryFilePreview } from './composables/useMemoryFilePreview'
import { useTextFileEditor } from './composables/useTextFileEditor'
import MemoryFilePreview from './components/MemoryFilePreview.vue'
import WorkspaceVoiceHost from './voice/WorkspaceVoiceHost.vue'
import { createWorkspaceVoice, workspaceVoiceKey } from './voice/workspaceVoice'
import { applyThemeConfig } from './theme'

const bridge = window.agentParkNodeWindow
if (!bridge) throw new Error('Desktop window host is required.')
const host = bridge
const { graphId, requestId } = host.target
const panel = shallowRef<Component>()
const startup = shallowRef<{ bootstrap: WorkspaceBootstrap }>()
const needsUsername = ref(false)
const needsAccount = ref(false)
const loading = ref(false)
const error = ref('')
const selection = useGlobalState()
const filePreview = useMemoryFilePreview(() => selection.selectedNodeId.value ? {
  nodeId: selection.selectedNodeId.value, graphId,
} : null)
const filePreviewEditor = useTextFileEditor(filePreview, {
  readOnly: computed(() => startup.value?.bootstrap.access.is_developer !== true),
})
const voice = createWorkspaceVoice()
provide(workspaceVoiceKey, voice)
let stopEvents: (() => void) | undefined
let stopAlertAudio: (() => void) | undefined
let disposed = false

async function initialize() {
  loading.value = true
  error.value = ''
  try {
    const access = await getAccessStatus()
    if (disposed) return
    needsUsername.value = access.username_required
    needsAccount.value = access.account_login_required === true
    if (needsUsername.value || needsAccount.value) return

    if (requestId) {
      const [view, appearance] = await Promise.all([import('./InteractionWindowWorkspace.vue'), getSettingsSection('theme')])
      if (disposed) return
      applyThemeConfig(appearance.data, appearance.active_preset_id)
      panel.value = view.default
    } else {
      const [view, bootstrap] = await Promise.all([import('./NodeWindowWorkspace.vue'), loadWorkspaceBootstrap()])
      if (disposed) return
      applyThemeConfig(bootstrap.theme.data, bootstrap.theme.active_preset_id)
      startup.value = { bootstrap }
      panel.value = view.default
    }
    stopEvents = startAppEventStream()
  } catch (cause) {
    if (disposed) return
    error.value = cause instanceof Error ? cause.message : String(cause)
    if (!needsUsername.value) host.fail(error.value)
  } finally {
    loading.value = false
  }
}

function submitUsername(username: string) {
  setAccessUsername(username)
  void initialize()
}

onMounted(() => {
  if (!requestId) stopAlertAudio = initializeWorkAlertAudio()
  void initialize()
})

onBeforeUnmount(() => {
  disposed = true
  voice.stopAll()
  stopEvents?.()
  stopAlertAudio?.()
})
</script>

<template>
  <div class="app-shell">
    <AccessUsernameDialog v-if="needsUsername" :busy="loading" :error="error" @submit="submitUsername" />
    <WorkspaceAccountSignIn v-else-if="needsAccount" required />
    <component :is="panel" v-else-if="panel" v-bind="startup ?? {}" />
    <div v-else class="popup-bootstrap-status" :role="error ? 'alert' : 'status'">
      {{ error || t(requestId ? 'popup.loadingInteraction' : 'popup.loadingConversation') }}
    </div>
    <template v-if="!requestId">
      <WorkspaceVoiceHost />
      <MemoryFilePreview :preview="filePreview" :editor="filePreviewEditor" />
    </template>
  </div>
</template>

<style scoped>
.popup-bootstrap-status { flex: 1; display: grid; place-items: center; padding: 24px; text-align: center; }
</style>
