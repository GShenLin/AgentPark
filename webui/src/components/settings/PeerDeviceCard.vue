<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import type { PeerInfo, PeerLanAddress } from '../../peerNetworkApi'
import ActionButton from '../ActionButton.vue'
import PeerWorkspaceButton from './PeerWorkspaceButton.vue'

defineProps<{ peer: PeerInfo; busy: boolean }>()
const emit = defineEmits<{ edit: []; connect: []; revoke: [] }>()

const stateLabel: Record<string, string> = { connected: '已连接', connecting: '正在连接', new: '正在协商', disconnected: '未连接', failed: '连接失败', closed: '已断开' }
function lanEndpoint(address: PeerLanAddress) {
  const host = address.ip.includes(':') ? `[${address.ip}]` : address.ip
  return `${host}:${address.port}`
}
</script>

<template>
  <article>
    <strong>{{ peer.name }}</strong> · {{ peer.paired ? stateLabel[peer.state] || peer.state : t('pair.available') }}
    <p><code>{{ peer.lan ? lanEndpoint(peer.lan) : peer.peer_id }}</code></p>
    <p v-if="peer.error && peer.state !== 'connected'">{{ appErrorMessage(peer.error) }}</p>
    <div class="peer-device-actions">
      <ActionButton compact :disabled="busy" @click="emit('edit')">{{ t('settingsContent.peer.editGrant') }}</ActionButton>
      <ActionButton compact :disabled="busy || !peer.paired || peer.state === 'connected'" @click="emit('connect')">{{ t('settingsContent.peer.connect') }}</ActionButton>
      <PeerWorkspaceButton :peer-id="peer.peer_id" :disabled="busy || peer.state !== 'connected'">
        {{ t('settingsContent.peer.openWorkspace') }}
      </PeerWorkspaceButton>
      <ActionButton v-if="peer.lan || peer.has_grant" compact :disabled="busy" @click="emit('revoke')">
        {{ t(peer.lan ? 'settingsContent.peer.removeDevice' : 'settingsContent.peer.revoke') }}
      </ActionButton>
    </div>
  </article>
</template>

<style scoped>
article {
  min-width: 0; overflow-wrap: anywhere; margin: 0; padding: 12px;
  border: 1px solid var(--settings-line, var(--border-subtle)); border-radius: 8px;
}
p { margin: 4px 0 0; color: var(--settings-muted, var(--text-secondary)); font-size: 13px; line-height: 1.55; }
code { user-select: all; }
.peer-device-actions { display: flex; gap: 8px 16px; flex-wrap: wrap; margin-top: 8px; }
</style>
