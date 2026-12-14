<script setup lang="ts">
import { t } from '../../i18n'
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onMounted, ref } from 'vue'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import { nodeSyncClient, type SyncCloudStatus, type SyncRemote } from '../../nodeSyncApi'

const props = defineProps<{ api: ReturnType<typeof nodeSyncClient>; disabled: boolean; remotes: SyncRemote[] }>()
const emit = defineEmits<{ refresh: [] }>()
const status = ref<SyncCloudStatus | null>(null)
const password = ref('')
const busy = ref(false)
const expanded = ref(false)
const error = ref('')

const summary = computed(() => {
  const parts: string[] = []
  const lanPeers = props.remotes.filter(remote => remote.kind === 'peer' && remote.connection_kind === 'lan')
  const lanAvailable = lanPeers.filter(remote => remote.available).length
  if (lanPeers.length === 0) {
    parts.push(t('settingsContent.sync.lanPairedNone'))
  } else if (lanAvailable === lanPeers.length) {
    parts.push(t('settingsContent.sync.lanPairedReady', { available: lanAvailable }))
  } else {
    parts.push(t('settingsContent.sync.lanPairedPartial', { available: lanAvailable, total: lanPeers.length }))
  }

  const cloudPeers = props.remotes.filter(remote => remote.kind === 'peer' && remote.connection_kind === 'cloud')
  if (cloudPeers.length > 0) {
    const cloudAvailable = cloudPeers.filter(remote => remote.available).length
    parts.push(cloudAvailable === cloudPeers.length
      ? t('settingsContent.sync.cloudPairedReady', { available: cloudAvailable })
      : t('settingsContent.sync.cloudPairedPartial', { available: cloudAvailable, total: cloudPeers.length }))
  }

  if (status.value?.connected) {
    parts.push(t('settingsContent.sync.cloudCenterConnected', { origin: status.value.origin }))
  } else if (status.value?.origin) {
    parts.push(t('settingsContent.sync.cloudCenterDisconnected', { origin: status.value.origin }))
  } else if (status.value) {
    parts.push(t('settingsContent.sync.cloudCenterUnconfigured'))
  }
  return parts.join(' · ')
})

const canSignInCloud = computed(() => Boolean(status.value?.connected || status.value?.origin))

async function run(action: 'login' | 'logout' | 'status') {
  busy.value = true; error.value = ''
  try {
    status.value = action === 'login' ? await props.api.cloudLogin(password.value)
      : action === 'logout' ? await props.api.cloudLogout() : await props.api.cloudStatus()
    if (action !== 'status') { expanded.value = false; emit('refresh') }
  } catch (e) { error.value = e instanceof Error ? e.message : String(e) }
  finally { password.value = ''; busy.value = false }
}
async function refreshAll() {
  await run('status')
  emit('refresh')
}
onMounted(() => { void run('status') })
</script>

<template>
  <section class="sync-cloud">
    <div class="sync-cloud-row">
      <strong>{{ t('settingsContent.sync.interconnectedDevices') }}</strong>
      <span>{{ summary }}</span>
      <ActionButton v-if="canSignInCloud" compact :disabled="disabled || busy" @click="expanded = !expanded">{{ status?.connected ? t('settingsContent.sync.signInAgain') : t('settingsContent.sync.connect') }}</ActionButton>
      <ActionButton compact :disabled="disabled || busy" @click="refreshAll">{{ t('settingsContent.sync.refreshList') }}</ActionButton>
      <ActionButton v-if="status?.connected" compact :disabled="disabled || busy" @click="run('logout')">{{ t('settingsContent.sync.disconnect') }}</ActionButton>
    </div>
    <p class="sync-cloud-help">{{ t('settingsContent.sync.interconnectedHelp') }}</p>
    <form v-if="expanded" class="sync-cloud-login" @submit.prevent="run('login')">
      <p>{{ t('settingsContent.sync.passwordHelp') }}</p>
      <label>{{ t('settingsContent.sync.password') }}<FormTextInput v-model="password" type="password" autocomplete="current-password" required :disabled="disabled || busy" :aria-label="t('settingsContent.sync.password')" /></label>
      <ActionButton type="submit" :disabled="disabled || busy || !password">{{ t('settingsContent.sync.signInAndLoad') }}</ActionButton>
      <small>{{ t('settingsContent.sync.sessionHelp') }}</small>
    </form>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </section>
</template>

<style scoped>
.sync-cloud { border: 1px solid var(--ui-control-border); border-radius: 12px; padding: 14px; }
.sync-cloud-row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
.sync-cloud-row span, .sync-cloud-help, small { font-size: 13px; opacity: .8; overflow-wrap: anywhere; }
.sync-cloud-help { margin: 8px 0 0; }
.sync-cloud-login { display: grid; gap: 12px; margin-top: 14px; max-width: 580px; }
.sync-cloud-login label { display: grid; gap: 6px; }
p { margin: 8px 0; } [role=alert] { color: var(--theme-panel-settings-error-text, #dc4545); }
</style>
