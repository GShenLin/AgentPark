<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { createVisibleInterval } from '../../utils/visibleInterval'
import { copyText } from '../../clipboard'
import { t } from '../../i18n'
import { peerApi, type PairCommand, type PeerGrant, type PeerLanAddress, type PeerSettings, type PeerStatus } from '../../peerNetworkApi'
import ActionButton from '../ActionButton.vue'
import DeviceChatAvatar from '../device-chat/DeviceChatAvatar.vue'
import DeviceChatAvatarSettings from '../device-chat/DeviceChatAvatarSettings.vue'
import { useLocalDeviceAvatar } from '../device-chat/useLocalDeviceAvatar'
import BoundAccountAccess from './BoundAccountAccess.vue'
import PeerInvitations from './PeerInvitations.vue'
import PeerWorkspacePanel from './PeerWorkspacePanel.vue'
import RemoteWorkersPanel from './RemoteWorkersPanel.vue'

defineProps<{ hideHeading?: boolean }>()
const emit = defineEmits<{ dirty: [value: boolean]; busy: [value: boolean]; deviceNameUpdated: [name: string] }>()

const status = ref<PeerStatus | null>(null)
const settings = ref<PeerSettings>({ enabled: true, server_ip: '203.0.113.10', display_name: '' })
const savedSettings = ref<PeerSettings | null>(null)
const cloudConnection = computed<{ label: string; help?: string } | undefined>(() => {
  const current = status.value
  if (!current) return
  if (!current.settings.enabled) return { label: t('settingsContent.peer.disabled') }
  if (!current.settings.server_ip.trim()) return { label: t('settingsContent.peer.enterServerIp') }
  if (current.coordinator_connected) return { label: t('settingsContent.peer.localConnected') }
  if (current.enrollment_state === 'rejected') return {
    label: t('settingsContent.peer.rejected'),
    help: t('settingsContent.peer.rejectedHelp'),
  }
  return { label: t(current.error ? 'settingsContent.peer.disconnected' : 'settingsContent.peer.connecting') }
})
const portalUrl = computed(() => settings.value.server_ip ? `https://${settings.value.server_ip.includes(':') ? `[${settings.value.server_ip}]` : settings.value.server_ip}/?devices=1&manage=pairings` : '')
const error = ref('')
const notice = ref('')
const busy = ref(false)
const lanIp = ref('')
const lanPort = ref<number | string>('')
const lanPortValid = computed(() => typeof lanPort.value === 'number' &&
  Number.isInteger(lanPort.value) && lanPort.value >= 1 && lanPort.value <= 65535)
const lanPeers = computed(() => status.value?.peers.filter(peer => peer.lan) || [])
const sharing = ref(false)
const {
  avatar, loading: avatarLoading, error: avatarError, load: loadAvatar,
} = useLocalDeviceAvatar()
const editingAvatar = ref(false)
const savingAvatar = ref(false)
const avatarSaved = ref(false)
const grant = ref<PeerGrant>({ peer_id: '', name: '', read_only: false, share_billing: false, graph_ids: [] })
const graphIds = ref('')
const grantDraft = computed(() => JSON.stringify({
  grant: grant.value, graphIds: graphIds.value,
}))
const savedGrantDraft = ref(grantDraft.value)
const dirty = computed(() => grantDraft.value !== savedGrantDraft.value || (
  savedSettings.value !== null && (
    settings.value.enabled !== savedSettings.value.enabled
    || settings.value.server_ip !== savedSettings.value.server_ip
    || settings.value.display_name !== savedSettings.value.display_name
  )
))
watch(dirty, value => emit('dirty', value), { immediate: true })
watch(() => busy.value || savingAvatar.value, value => emit('busy', value))
const selectedPeer = ref('')
const selected = computed(() => status.value?.peers.find(p => p.peer_id === selectedPeer.value))
const pollTimer = createVisibleInterval(() => {
  if (!busy.value) void load().catch(cause => { if (!disposed) error.value = String(cause) })
}, 5000)
let disposed = false
let refreshing = false
let statusRevision = 0

async function toggleAvatarSettings() {
  if (editingAvatar.value) {
    editingAvatar.value = false
    return
  }
  if (avatar.value === undefined) await loadAvatar()
  if (!disposed && avatar.value !== undefined) {
    avatarSaved.value = false
    editingAvatar.value = true
  }
}

async function load() {
  if (refreshing) return
  refreshing = true
  const revision = statusRevision
  try {
    const value = await peerApi<PeerStatus>()
    if (disposed || revision !== statusRevision) return
    status.value = value
    if (savedSettings.value === null) {
      settings.value = { ...value.settings, display_name: value.device_name }
      savedSettings.value = { ...settings.value }
      error.value = ''
    }
  } finally { refreshing = false }
}
async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true; error.value = ''; notice.value = ''
  try { await action() } catch (cause) { error.value = String(cause) } finally { busy.value = false }
}
async function updateStatus(path: string, method: string, payload?: unknown) {
  statusRevision += 1
  status.value = await peerApi<PeerStatus>(path, method, payload)
}
async function saveSettings() {
  if (!settings.value.display_name.trim()) throw new Error(t('settingsContent.peer.requireName'))
  try { await updateStatus('/settings', 'PUT', settings.value) }
  catch (cause) { if (status.value) settings.value.enabled = status.value.settings.enabled; throw cause }
  if (!status.value) return
  settings.value = { ...status.value.settings }
  savedSettings.value = { ...settings.value }
  emit('deviceNameUpdated', status.value.device_name)
  notice.value = t('settingsContent.peer.saved')
}
async function saveGrant() {
  const split = (value: string) => value.split(/[,，\s]+/).filter(Boolean)
  await updateStatus('/grants', 'PUT', {
    ...grant.value, graph_ids: split(graphIds.value),
  })
  savedGrantDraft.value = grantDraft.value
  notice.value = t('settingsContent.peer.grantSaved')
}
function editPeer(peer: PeerGrant) {
  sharing.value = true
  const { peer_id, name, read_only, share_billing, graph_ids } = peer
  grant.value = { peer_id, name, read_only, share_billing, graph_ids }
  graphIds.value = peer.graph_ids.join(', ')
  savedGrantDraft.value = grantDraft.value
}
async function copyDeviceCode() {
  if (!status.value) return
  await copyText(status.value.peer_id)
  notice.value = t('pair.codeCopied')
}
async function pairingAction(scope: 'cloud' | 'lan', command: PairCommand) {
  await run(async () => {
    await updateStatus('/pairing/' + scope, 'POST', command)
    if (command.action === 'invite') notice.value = t('pair.cloudSent')
  })
}
async function addLanDevice() {
  if (!lanIp.value.trim() || !lanPortValid.value) return
  await updateStatus('/lan', 'POST', { ip: lanIp.value.trim(), port: lanPort.value })
  lanIp.value = ''
  notice.value = t('pair.sent')
}
function lanEndpoint(address: PeerLanAddress) {
  const host = address.ip.includes(':') ? `[${address.ip}]` : address.ip
  return `${host}:${address.port}`
}
async function connect(peer: string) { await updateStatus(`/${peer}/connect`, 'POST', {}) }
async function revoke(peer: string, lan = false) {
  await updateStatus(`/${peer}`, 'DELETE')
  if (selectedPeer.value === peer) selectedPeer.value = ''
  notice.value = lan ? '已移除局域网设备并撤销本机授权。' : '已撤销授权并关闭与这台设备的连接。'
}
const stateLabel: Record<string, string> = { connected: '已连接', connecting: '正在连接', new: '正在协商', disconnected: '未连接', failed: '连接失败', closed: '已断开' }
onMounted(async () => {
  void loadAvatar()
  await run(load)
  if (!disposed) pollTimer.start()
})
onUnmounted(() => { disposed = true; pollTimer.stop() })
</script>

<template>
  <div class="peer-network">
    <div class="peer-overview">
      <h3 v-if="!hideHeading">{{ t('settingsContent.peer.title') }}</h3>
      <div class="peer-profile">
        <button type="button" class="peer-avatar-button" :aria-label="t('personal.avatar')" :title="t('personal.avatar')"
          :aria-expanded="editingAvatar" :disabled="avatarLoading || savingAvatar" @click="toggleAvatarSettings">
          <DeviceChatAvatar :avatar="avatar" :loading="avatarLoading" />
        </button>
        <div class="peer-profile-copy">
          <strong>{{ status?.device_name || t('personal.thisDevice') }}</strong>
          <p v-if="cloudConnection" role="status">{{ cloudConnection.label }}</p>
        </div>
      </div>
      <DeviceChatAvatarSettings v-if="editingAvatar" :avatar="avatar"
        @cancel="editingAvatar = false" @busy="savingAvatar = $event" @saved="editingAvatar = false; avatarSaved = true" />
      <p v-if="avatarError" class="peer-hint peer-alert" role="alert">{{ appErrorMessage(avatarError) }}</p>
      <p v-else-if="avatarSaved" class="peer-hint" role="status">{{ t('personal.avatarSaved') }}</p>
    </div>
    <p v-if="status?.error" class="peer-hint peer-alert" role="alert">{{ appErrorMessage(status.error) }}</p>
    <fieldset :disabled="busy || !savedSettings">
      <legend>{{ t('settingsContent.peer.connectionSettings') }}</legend>
      <h4 aria-hidden="true">{{ t('settingsContent.peer.connectionSettings') }}</h4>
      <label class="peer-field"><span>{{ t('personal.deviceName') }}</span><input v-model="settings.display_name" maxlength="100" :placeholder="t('settingsContent.peer.deviceNameHint')"></label>
      <label class="peer-field"><span>{{ t('settingsContent.peer.serverIp') }}</span><input v-model="settings.server_ip" :placeholder="t('settingsContent.peer.serverExample')"></label>
      <label class="peer-check"><input v-model="settings.enabled" type="checkbox" @change="run(saveSettings)">{{ t('settingsContent.peer.cloudEnabled') }}</label>
      <div class="peer-connection-help">
        <p v-if="cloudConnection?.help" class="peer-hint">{{ cloudConnection.help }}</p>
        <a v-if="portalUrl && status?.settings.server_ip === settings.server_ip" :href="portalUrl" target="_blank" rel="noopener noreferrer">{{ t('pair.openAdminCenter') }} ↗</a>
      </div>
      <div class="peer-card-actions peer-connection-actions">
        <details v-if="status"><summary>{{ t('settingsContent.peer.deviceId') }}</summary><code>{{ status.peer_id }}</code></details>
        <ActionButton v-if="status" compact @click="run(copyDeviceCode)">{{ t('pair.copyCode') }}</ActionButton>
        <ActionButton compact variant="primary" :disabled="!status || !settings.display_name.trim()" @click="run(saveSettings)">{{ t('settingsContent.peer.saveConnection') }}</ActionButton>
      </div>
    </fieldset>
    <p v-if="notice" class="peer-hint" role="status">{{ notice }}</p><p v-if="error" class="peer-hint peer-alert" role="alert">{{ appErrorMessage(error) }}</p>
    <BoundAccountAccess v-if="status?.can_manage_accounts && status.coordinator_connected" />
    <PeerInvitations v-if="status" :status="status" :busy="busy" @act="pairingAction" />
    <form @submit.prevent="run(addLanDevice)">
      <fieldset :disabled="busy || !status">
        <legend>{{ t('settingsContent.peer.lanDevices') }}</legend>
        <h4 aria-hidden="true">{{ t('settingsContent.peer.lanDevices') }}</h4>
        <label class="peer-field"><span>{{ t('settingsContent.peer.ipAddress') }}</span><input v-model.trim="lanIp" required maxlength="64" :placeholder="t('settingsContent.peer.lanExample')"></label>
        <label class="peer-field"><span>{{ t('settingsContent.peer.port') }}</span><input v-model.number="lanPort" required type="number" min="1" max="65535" step="1" :placeholder="t('settingsContent.peer.portExample')"></label>
        <p class="peer-hint">{{ t('pair.lanHint') }}</p>
        <div class="peer-card-actions">
          <ActionButton compact variant="primary" type="submit" :disabled="!lanIp || !lanPortValid">{{ t('pair.invite') }}</ActionButton>
        </div>
        <article v-for="peer in lanPeers" :key="peer.peer_id">
          <strong>{{ peer.name }}</strong> · {{ peer.paired ? stateLabel[peer.state] || peer.state : t('pair.available') }}
          <p v-if="peer.lan" class="peer-hint"><code>{{ lanEndpoint(peer.lan) }}</code></p>
          <p v-if="peer.error && peer.state !== 'connected'" class="peer-hint">{{ appErrorMessage(peer.error) }}</p>
          <div class="peer-device-actions">
            <ActionButton compact type="button" @click="editPeer(peer)">{{ t('settingsContent.peer.editGrant') }}</ActionButton>
            <ActionButton compact type="button" :disabled="!peer.paired || peer.state === 'connected'" @click="run(() => connect(peer.peer_id))">{{ t('settingsContent.peer.connect') }}</ActionButton>
            <ActionButton compact type="button" :disabled="peer.state !== 'connected'" @click="sharing = true; selectedPeer = peer.peer_id">{{ t('settingsContent.peer.openWorkspace') }}</ActionButton>
            <ActionButton compact type="button" @click="run(() => revoke(peer.peer_id, true))">{{ t('settingsContent.peer.removeDevice') }}</ActionButton>
          </div>
        </article>
      </fieldset>
    </form>
    <RemoteWorkersPanel />
    <details class="peer-sharing" :open="sharing" @toggle="sharing = ($event.target as HTMLDetailsElement).open">
      <summary>{{ t('settingsContent.peer.sharing') }}</summary>
      <div class="peer-sharing-body">
        <fieldset :disabled="busy">
          <legend>{{ t('settingsContent.peer.editSharing') }}</legend>
          <h4 aria-hidden="true">{{ t('settingsContent.peer.editSharing') }}</h4>
          <label class="peer-field"><span>{{ t('settingsContent.peer.remoteId') }}</span><input v-model="grant.peer_id" maxlength="64"></label>
          <label class="peer-field"><span>{{ t('settingsContent.peer.nickname') }}</span><input v-model="grant.name" maxlength="100"></label>
          <label class="peer-field">
            <span>{{ t('settingsContent.peer.graphIds') }}</span>
            <input v-model="graphIds" :placeholder="t('settingsContent.peer.graphIdsExample')" aria-describedby="peer-project-sharing-hint">
          </label>
          <p id="peer-project-sharing-hint" class="peer-hint">{{ t('settingsContent.peer.graphIdsHelp') }}</p>
          <div class="peer-permissions" role="group" :aria-label="t('settingsContent.peer.permissions')">
            <label class="peer-check"><input v-model="grant.read_only" type="checkbox">{{ t('deviceAccess.readOnly') }}</label>
            <label class="peer-check"><input v-model="grant.share_billing" type="checkbox">{{ t('gateway.billingShareDevice') }}</label>
          </div>
          <div class="peer-card-actions">
            <ActionButton compact variant="primary" type="button" @click="run(saveGrant)">{{ t('settingsContent.peer.saveGrant') }}</ActionButton>
          </div>
        </fieldset>
        <article v-for="peer in status?.peers.filter(peer => !peer.lan) || []" :key="peer.peer_id">
          <strong>{{ peer.name }}</strong> · {{ peer.paired ? stateLabel[peer.state] || peer.state : t('pair.available') }}
          <p class="peer-hint"><code>{{ peer.peer_id }}</code></p>
          <p v-if="peer.error && peer.state !== 'connected'" class="peer-hint">{{ appErrorMessage(peer.error) }}</p>
          <div class="peer-device-actions">
            <ActionButton compact :disabled="busy" @click="editPeer(peer)">{{ t('settingsContent.peer.editGrant') }}</ActionButton>
            <ActionButton compact :disabled="busy || !peer.paired || peer.state === 'connected'" @click="run(() => connect(peer.peer_id))">{{ t('settingsContent.peer.connect') }}</ActionButton>
            <ActionButton compact :disabled="busy || peer.state !== 'connected'" @click="selectedPeer = peer.peer_id">{{ t('settingsContent.peer.openWorkspace') }}</ActionButton>
            <ActionButton v-if="peer.has_grant" compact :disabled="busy" @click="run(() => revoke(peer.peer_id))">{{ t('settingsContent.peer.revoke') }}</ActionButton>
          </div>
        </article>
        <PeerWorkspacePanel v-if="selected" :key="selected.peer_id" :peer-id="selected.peer_id" :peer-name="selected.name" />
        <p class="peer-hint">{{ t('settingsContent.peer.collaborationHelp', { tool: 'peer_network_tools' }) }}</p>
      </div>
    </details>
    <slot />
  </div>
</template>

<style scoped>
.peer-network {
  display: grid;
  align-content: start;
  gap: 18px;
  min-width: 0;
}
h3, h4, p { margin: 0; }
.peer-hint, .peer-profile-copy p {
  color: var(--settings-muted, var(--text-secondary)); font-size: 13px; line-height: 1.55;
  overflow-wrap: anywhere;
}
.peer-hint.peer-alert { color: var(--ui-danger-text, var(--accent-red)); }
.peer-overview { display: grid; gap: 10px; }
.peer-profile {
  display: grid; grid-template-columns: auto minmax(0, 1fr); align-items: center; gap: 12px;
  --device-avatar-size: 44px;
}
.peer-avatar-button {
  display: grid; place-items: center; min-width: 44px; min-height: 44px; padding: 0;
  border: 0; border-radius: 10px; background: transparent;
}
.peer-avatar-button:hover:not(:disabled) { background: transparent; transform: none; }
.peer-avatar-button:focus:not(:focus-visible) { outline: none; }
.peer-profile-copy { overflow-wrap: anywhere; }
.peer-profile-copy strong { color: var(--settings-ink, var(--text-primary)); }
.peer-overview :deep(.device-avatar-form) {
  border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 12px;
  background: var(--settings-card, var(--bg-secondary));
}
fieldset {
  display: grid; gap: 12px; min-width: 0; margin: 0;
  border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 12px; padding: 16px;
  background: var(--settings-card, var(--bg-secondary));
}
legend { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); white-space: nowrap; }
fieldset h4 { padding-bottom: 8px; border-bottom: 1px solid var(--settings-line, var(--border-subtle)); }
.peer-field {
  display: grid; grid-template-columns: 120px minmax(0, 1fr);
  gap: 12px; align-items: center;
}
input:not([type=checkbox]), textarea {
  min-width: 0; border: 1px solid var(--ui-control-border, var(--border-light));
  border-radius: 8px; padding: 8px;
  background: var(--ui-control-background, var(--bg-primary));
  color: var(--ui-control-text, var(--text-primary));
}
.peer-check { display: inline-flex; align-items: center; gap: 7px; }
.peer-check input { margin: 0; }
.peer-connection-help { display: grid; justify-items: start; gap: 4px; font-size: 13px; }
.peer-connection-help a { color: var(--text-primary); text-underline-offset: 3px; }
.peer-card-actions {
  display: flex; flex-wrap: wrap; align-items: start; gap: 8px 12px;
  padding-top: 10px; border-top: 1px solid var(--settings-line, var(--border-subtle));
}
.peer-card-actions > button { margin-inline-start: auto; }
.peer-card-actions :deep(.action-button.primary) {
  --ui-primary-background: var(--bg-hover);
  --ui-primary-text: var(--text-primary);
  --ui-primary-border: var(--ui-control-border, var(--border-subtle));
  --ui-primary-hover-background: var(--bg-tertiary, var(--bg-hover));
}
.peer-connection-actions details {
  flex: 1 1 150px; min-width: 0; padding-block: 7px;
  color: var(--settings-muted, var(--text-secondary)); font-size: 13px;
}
.peer-connection-actions details code { display: block; margin-top: 5px; }
.peer-sharing {
  border: 1px solid var(--settings-line, var(--border-subtle));
  border-radius: 12px; background: var(--bg-primary);
}
.peer-sharing > summary { font-weight: 600; padding: 12px 16px; }
summary { cursor: pointer; }
.peer-sharing-body { display: grid; gap: 12px; padding: 0 16px 16px; }
.peer-permissions, .peer-device-actions { display: flex; gap: 8px 16px; flex-wrap: wrap; }
.peer-device-actions { margin-top: 8px; }
article { border: 1px solid var(--settings-line, var(--border-subtle)); padding: 12px; border-radius: 8px; }
article p { margin-top: 4px; }
code { overflow-wrap: anywhere; }
.peer-connection-actions code, article code { user-select: all; }
@media (max-width: 600px) { .peer-field { grid-template-columns: 1fr; gap: 5px; } }
</style>
