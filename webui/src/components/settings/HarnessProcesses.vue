<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  cleanupIdleHarnessProcesses,
  listHarnessProcesses,
  stopHarnessProcess,
  type HarnessProcess,
  type HarnessSharedSession,
} from '../../harnessApi'
import ActionButton from '../ActionButton.vue'
import { t } from '../../i18n'

const props = defineProps<{ harnessId: string; updating: boolean }>()
const emit = defineEmits<{ openNode: [target: { graphId: string; nodeId: string }] }>()
const processes = ref<HarnessProcess[]>([])
const error = ref('')
const pending = ref(new Set<string>())
const cleaningIdle = ref(false)
let disposed = false
let timer: ReturnType<typeof setTimeout> | undefined

const rowKey = (process: HarnessProcess) =>
  JSON.stringify([process.process_id || '', process.graph_id, process.node_id, process.session_id || ''])

const sessionKey = (process: HarnessProcess, session: HarnessSharedSession) =>
  JSON.stringify([process.process_id || '', session.graph_id, session.node_id, session.session_id || ''])

const hasIdleProcesses = computed(() =>
  processes.value.some(item => item.state === 'ready' || item.state === 'error'),
)

function formatIdle(seconds?: number): string {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 60) return ''
  const mins = Math.floor(seconds / 60)
  if (mins < 60) return `${mins}m`
  const hours = Math.floor(mins / 60)
  const rem = mins % 60
  return rem > 0 ? `${hours}h${rem}m` : `${hours}h`
}

function shortSessionLabel(sessionId?: string, title?: string): string {
  const cleanTitle = (title || '').trim()
  if (cleanTitle) return cleanTitle
  const cleanId = (sessionId || '').trim()
  if (!cleanId || cleanId === 'default') return ''
  return cleanId.slice(0, 8)
}

async function refresh() {
  try {
    const result = await listHarnessProcesses(props.harnessId)
    if (!disposed) {
      processes.value = result.processes
      error.value = ''
    }
  } catch (value) {
    error.value = value instanceof Error ? value.message : String(value)
  } finally {
    if (!disposed) timer = setTimeout(refresh, 2000)
  }
}

async function stopProcess(process: HarnessProcess) {
  const k = rowKey(process)
  pending.value.add(k)
  try {
    const payload = process.process_id
      ? { process_id: process.process_id }
      : { graph_id: process.graph_id, node_id: process.node_id, session_id: process.session_id || '' }
    const result = await stopHarnessProcess(props.harnessId, payload)
    if (!disposed) {
      processes.value = result.processes
      error.value = ''
    }
  } catch (value) {
    error.value = value instanceof Error ? value.message : String(value)
  } finally {
    pending.value.delete(k)
  }
}

async function stopSharedSession(process: HarnessProcess, session: HarnessSharedSession) {
  const k = sessionKey(process, session)
  pending.value.add(k)
  try {
    const result = await stopHarnessProcess(props.harnessId, {
      graph_id: session.graph_id,
      node_id: session.node_id,
      session_id: session.session_id || '',
    })
    if (!disposed) {
      processes.value = result.processes
      error.value = ''
    }
  } catch (value) {
    error.value = value instanceof Error ? value.message : String(value)
  } finally {
    pending.value.delete(k)
  }
}

async function cleanupIdle() {
  cleaningIdle.value = true
  try {
    const result = await cleanupIdleHarnessProcesses(props.harnessId)
    if (!disposed) {
      processes.value = result.processes
      error.value = ''
    }
  } catch (value) {
    error.value = value instanceof Error ? value.message : String(value)
  } finally {
    cleaningIdle.value = false
  }
}

onMounted(refresh)
onBeforeUnmount(() => {
  disposed = true
  if (timer) clearTimeout(timer)
})
</script>

<template>
  <section class="harness-processes">
    <div class="process-header">
      <strong>{{ t('harness.process.list') }} · {{ processes.length }}</strong>
      <ActionButton
        v-if="processes.length"
        compact
        :disabled="updating || cleaningIdle || !hasIdleProcesses"
        @click="cleanupIdle"
      >
        {{ t('harness.process.cleanupIdle') }}
      </ActionButton>
    </div>
    <p v-if="!processes.length" class="empty">{{ t('harness.process.empty') }}</p>
    <div v-for="process in processes" :key="rowKey(process)" class="process-card">
      <div class="process-row">
        <div class="process-info">
          <div class="process-title">
            <b>{{ process.shared ? t('harness.process.sharedHost') : process.node_id }}</b>
            <span v-if="process.shared" class="meta-badge">
              {{ t('harness.process.sharedSessions', { count: process.sessions?.length ?? 0 }) }}
            </span>
            <span v-else-if="shortSessionLabel(process.session_id, process.session_title)" class="session-label">
              {{ shortSessionLabel(process.session_id, process.session_title) }}
            </span>
            <span v-if="process.attached === false" class="meta-badge detached">
              {{ t('harness.process.detached') }}
            </span>
          </div>
          <small>
            <template v-if="process.shared">{{ process.node_id }}</template>
            <template v-else>{{ process.graph_id }}</template>
            · {{ t(`harness.process.${process.state}`) }}
            <template v-if="process.pid"> · PID {{ process.pid }}</template>
            <template v-if="formatIdle(process.idle_seconds)">
              · {{ t('harness.process.idleFor', { duration: formatIdle(process.idle_seconds) }) }}
            </template>
          </small>
        </div>
        <div class="process-buttons">
          <ActionButton
            v-if="!process.shared"
            compact
            @click="emit('openNode', { graphId: process.graph_id, nodeId: process.node_id })"
          >
            {{ t('harness.process.openNode') }}
          </ActionButton>
          <ActionButton
            compact
            :disabled="updating || pending.has(rowKey(process)) || process.state === 'stopping'"
            @click="stopProcess(process)"
          >
            {{ t('harness.process.stop') }}
          </ActionButton>
        </div>
      </div>
      <div v-if="process.shared && process.sessions && process.sessions.length" class="shared-sessions">
        <div
          v-for="session in process.sessions"
          :key="sessionKey(process, session)"
          class="shared-session-row"
        >
          <div class="shared-session-info">
            <span class="shared-node">{{ session.node_id }}</span>
            <span v-if="shortSessionLabel(session.session_id, session.session_title)" class="session-label">
              {{ shortSessionLabel(session.session_id, session.session_title) }}
            </span>
            <small>
              {{ session.graph_id }} · {{ t(`harness.process.${session.state}`) }}
              <template v-if="formatIdle(session.idle_seconds)">
                · {{ t('harness.process.idleFor', { duration: formatIdle(session.idle_seconds) }) }}
              </template>
            </small>
          </div>
          <div class="process-buttons">
            <ActionButton
              compact
              @click="emit('openNode', { graphId: session.graph_id, nodeId: session.node_id })"
            >
              {{ t('harness.process.openNode') }}
            </ActionButton>
            <ActionButton
              compact
              :disabled="updating || pending.has(sessionKey(process, session))"
              @click="stopSharedSession(process, session)"
            >
              {{ t('harness.process.closeSession') }}
            </ActionButton>
          </div>
        </div>
      </div>
      <p v-if="process.error" role="alert">{{ appErrorMessage(process.error) }}</p>
    </div>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </section>
</template>

<style scoped>
.harness-processes { border-top: 1px solid var(--border-color, #8885); margin-top: 16px; padding-top: 14px; font-size: 13px; }
.process-header { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 6px; }
.process-card { padding: 8px 0; border-bottom: 1px solid var(--border-color, #8883); }
.process-card:last-of-type { border-bottom: none; }
.process-row { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; }
.process-info { min-width: 0; flex: 1; overflow-wrap: anywhere; }
.process-title { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.session-label { font-size: 12px; opacity: .8; max-width: 240px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.meta-badge { font-size: 11px; padding: 1px 6px; border-radius: 999px; background: var(--surface-muted, #8882); opacity: .9; }
.meta-badge.detached { background: rgba(217, 119, 6, .16); color: #b45309; }
.process-buttons { display: flex; flex-wrap: wrap; gap: 6px; }
.shared-sessions { margin-top: 8px; padding-left: 10px; border-left: 2px solid var(--border-color, #8884); display: flex; flex-direction: column; gap: 6px; }
.shared-session-row { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px; }
.shared-session-info { min-width: 0; flex: 1; display: flex; flex-direction: column; gap: 2px; }
.shared-node { font-weight: 600; font-size: 12px; }
small { display: block; opacity: .7; margin-top: 2px; }
.empty { opacity: .6; }
[role=alert] { color: #dc6565; width: 100%; overflow-wrap: anywhere; }
</style>
