<script setup lang="ts">
import { computed, ref } from 'vue'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'
import { t } from '../../i18n'
import { isDeviceCode, type PairDevice, type PairCommand, type PeerStatus } from '../../peerNetworkApi'
const props = defineProps<{ status: PeerStatus; busy: boolean }>()
const emit = defineEmits<{ act: [scope: 'cloud' | 'lan', command: PairCommand] }>()
const target = ref('')
const code = computed(() => target.value.trim().toLowerCase())
const directory = computed(() => {
  const { pairing_ready, cloud_pairing, lan_pairing } = props.status
  if (typeof pairing_ready !== 'boolean' || !Array.isArray(cloud_pairing) || !Array.isArray(lan_pairing)) return null
  return {
    ready: pairing_ready,
    records: [
      ...cloud_pairing.map(row => ({ row, scope: 'cloud' as const })),
      ...lan_pairing.map(row => ({ row, scope: 'lan' as const })),
    ].filter(({ row }) => row.invitation),
  }
})
const guidance = computed(() => {
  const { settings, coordinator_connected, enrollment_state } = props.status
  if (!directory.value) return 'pair.backendNeedsRestart'
  if (directory.value.ready) return 'pair.help'
  if (!settings.enabled) return 'pair.cloudDisabled'
  if (enrollment_state === 'rejected') return 'pair.approvalRejected'
  return coordinator_connected ? 'pair.awaitingDirectory' : 'pair.awaitingConnection'
})
const canInvite = computed(() => directory.value?.ready && !props.busy &&
  isDeviceCode(code.value) && code.value !== props.status.peer_id)
function invite() {
  if (canInvite.value) emit('act', 'cloud', { target: code.value, action: 'invite' })
}
function respond(scope: 'cloud' | 'lan', row: PairDevice, action: 'accept' | 'decline' | 'remove') {
  emit('act', scope, { target: row.peer_id, invitation: row.invitation, action })
}
</script>
<template>
  <section class="invites">
    <h4>{{ t('pair.title') }}</h4>
    <p class="pair-hint">{{ t(guidance) }}</p>
    <form v-if="directory?.ready" @submit.prevent="invite">
      <label>{{ t('pair.targetCode') }}
        <FormTextInput v-model="target" required autocomplete="off" autocapitalize="none" :spellcheck="false"
          :placeholder="t('pair.codeHint')" :disabled="busy" />
      </label>
      <ActionButton type="submit" compact :disabled="!canInvite">{{ t('pair.invite') }}</ActionButton>
      <p v-if="code === status.peer_id" class="pair-hint" role="status">{{ t('pair.selfCode') }}</p>
    </form>
    <div v-for="{ row, scope } in directory?.records" :key="scope + row.peer_id" class="pair-row">
      <div><strong>{{ row.name }}</strong> · {{ t('pair.' + scope) }} · {{ t('pair.' + row.state) }}
        <details><summary>{{ t('pair.identity') }}</summary><code>{{ row.peer_id }}</code></details>
      </div>
      <div class="actions">
        <template v-if="row.state === 'incoming'">
          <ActionButton compact :disabled="busy" @click="respond(scope, row, 'accept')">{{ t('pair.accept') }}</ActionButton>
          <ActionButton compact :disabled="busy" @click="respond(scope, row, 'decline')">{{ t('pair.decline') }}</ActionButton>
        </template>
        <ActionButton v-if="['outgoing','linked'].includes(row.state)" compact :disabled="busy" @click="respond(scope, row, 'remove')">
          {{ t(row.state === 'linked' ? 'pair.remove' : 'pair.cancel') }}
        </ActionButton>
      </div>
    </div>
  </section>
</template>
<style scoped>
.invites { display: grid; gap: 12px; padding: 16px; border: 1px solid var(--border-subtle); border-radius: 12px; }
.pair-hint { margin: 0; color: var(--text-secondary); }
h4 { margin: 0; } form, .actions, .pair-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
form { align-items: end; } form label { display: grid; gap: 4px; flex: 1 1 16rem; min-width: 0; } form p { flex-basis: 100%; }
.pair-row { justify-content: space-between; } code { overflow-wrap: anywhere; user-select: all; } summary { cursor: pointer; }
</style>
