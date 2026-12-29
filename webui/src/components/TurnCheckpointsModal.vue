<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { t } from '../i18n'
import {
  listTurnCheckpoints,
  previewTurnCheckpoint,
  restoreTurnCheckpoint,
  type TurnCheckpointPreviewResult,
  type TurnCheckpointRestoreResult,
  type TurnCheckpointSummary,
} from '../api/turnCheckpoints'
import ActionButton from './ActionButton.vue'
import DangerButton from './DangerButton.vue'

const props = defineProps<{
  graphId: string
  nodeId: string
  sessionId: string
  nodeBusy?: boolean
}>()
const emit = defineEmits<{ close: []; restored: [string] }>()

const checkpoints = ref<TurnCheckpointSummary[]>([])
const loading = ref(false)
const busyId = ref('')
const error = ref('')
const previewById = ref<Record<string, TurnCheckpointPreviewResult>>({})
const checkpointRows = computed(() => checkpoints.value.map(item => ({
  item,
  previewResult: previewById.value[item.checkpoint_id],
})))
const lastRestore = ref<TurnCheckpointRestoreResult | null>(null)

function formatTimestamp(raw: number | string): string {
  if (typeof raw === 'number' && Number.isFinite(raw)) {
    const ms = raw > 1e12 ? raw : raw * 1000
    return new Date(ms).toLocaleString()
  }
  const text = String(raw || '').trim()
  if (!text) return ''
  const parsed = Date.parse(text)
  return Number.isNaN(parsed) ? text : new Date(parsed).toLocaleString()
}

async function refresh() {
  loading.value = true
  error.value = ''
  try {
    checkpoints.value = await listTurnCheckpoints(props.nodeId, {
      graphId: props.graphId,
      sessionId: props.sessionId,
    })
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    loading.value = false
  }
}

async function preview(item: TurnCheckpointSummary) {
  busyId.value = item.checkpoint_id
  error.value = ''
  try {
    const result = await previewTurnCheckpoint(props.nodeId, item.checkpoint_id, {
      graphId: props.graphId,
      sessionId: props.sessionId,
    })
    previewById.value = { ...previewById.value, [item.checkpoint_id]: result }
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busyId.value = ''
  }
}

async function restore(item: TurnCheckpointSummary) {
  if (props.nodeBusy) return
  busyId.value = item.checkpoint_id
  error.value = ''
  try {
    const result = await restoreTurnCheckpoint(props.nodeId, item.checkpoint_id, undefined, {
      graphId: props.graphId,
      sessionId: props.sessionId,
    })
    lastRestore.value = result
    const summary = result.conflicts.length
      ? `${t('checkpoints.restoredSummary', { restored: result.restored.length, deleted: result.deleted.length })} · ${t('checkpoints.conflicts', { count: result.conflicts.length })}`
      : t('checkpoints.restoredSummary', { restored: result.restored.length, deleted: result.deleted.length })
    emit('restored', summary)
    await preview(item)
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busyId.value = ''
  }
}

onMounted(() => { void refresh() })
</script>

<template>
  <Teleport to="body">
    <div class="turn-checkpoints-overlay" @keydown.esc.stop="!busyId && emit('close')" @click.self="!busyId && emit('close')">
      <section class="turn-checkpoints-dialog" role="dialog" aria-modal="true" :aria-label="t('checkpoints.title')" tabindex="-1">
        <header class="turn-checkpoints-header">
          <h2>{{ t('checkpoints.title') }}</h2>
          <div class="turn-checkpoints-header-actions">
            <ActionButton compact :disabled="loading || !!busyId" @click="refresh">{{ t('checkpoints.refresh') }}</ActionButton>
            <ActionButton compact :disabled="!!busyId" @click="emit('close')">{{ t('checkpoints.close') }}</ActionButton>
          </div>
        </header>
        <p v-if="error" class="turn-checkpoints-error" role="alert">{{ error }}</p>
        <p v-if="lastRestore" class="turn-checkpoints-status" role="status">
          {{ t('checkpoints.restoredSummary', { restored: lastRestore.restored.length, deleted: lastRestore.deleted.length }) }}
          <span v-if="lastRestore.conflicts.length"> · {{ t('checkpoints.conflicts', { count: lastRestore.conflicts.length }) }}</span>
        </p>
        <p v-if="loading" class="turn-checkpoints-note" role="status">{{ t('checkpoints.loading') }}</p>
        <p v-else-if="!checkpoints.length" class="turn-checkpoints-note">{{ t('checkpoints.empty') }}</p>
        <ul v-else class="turn-checkpoints-list">
          <li v-for="{ item, previewResult } in checkpointRows" :key="item.checkpoint_id" class="turn-checkpoint-row">
            <div class="turn-checkpoint-meta">
              <strong>{{ item.turn_id || item.checkpoint_id }}</strong>
              <span class="turn-checkpoint-time">{{ formatTimestamp(item.created_at) }}</span>
              <span class="turn-checkpoint-count">{{ t('checkpoints.fileCount', { count: item.files?.length ?? 0 }) }}</span>
            </div>
            <div class="turn-checkpoint-actions">
              <ActionButton compact :disabled="!!busyId" @click="preview(item)">{{ t('checkpoints.preview') }}</ActionButton>
              <DangerButton compact :disabled="!!busyId || !!nodeBusy" @click="restore(item)">{{ t('checkpoints.restore') }}</DangerButton>
            </div>
            <div v-if="previewResult" class="turn-checkpoint-preview">
              <p v-if="previewResult.conflicts.length" class="turn-checkpoints-conflict" role="status">
                {{ t('checkpoints.conflicts', { count: previewResult.conflicts.length }) }}
              </p>
              <ul class="turn-checkpoint-files">
                <li
                  v-for="change in previewResult.changes"
                  :key="change.path"
                  :class="{ 'is-conflict': change.conflict || change.change_type === 'conflict' || change.status === 'conflict' }"
                >
                  <span class="file-badge">{{ change.status || change.change_type }}</span>
                  <code>{{ change.path }}</code>
                  <small v-if="change.conflict_reason || change.reason">{{ change.conflict_reason || change.reason }}</small>
                </li>
              </ul>
            </div>
          </li>
        </ul>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.turn-checkpoints-overlay { position: fixed; inset: 0; z-index: 1400; background: var(--ui-dialog-backdrop); display: grid; place-items: center; padding: 16px; }
.turn-checkpoints-dialog { width: min(680px, 100%); max-height: 85vh; overflow: auto; padding: 18px; border: 1px solid var(--border-color); border-radius: 12px; background: var(--ui-dialog-background, var(--bg-primary)); color: var(--ui-dialog-text, var(--text-primary)); box-shadow: var(--ui-dialog-shadow); }
.turn-checkpoints-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 12px; }
.turn-checkpoints-header h2 { margin: 0; font-size: 16px; }
.turn-checkpoints-header-actions { display: flex; gap: 6px; }
.turn-checkpoints-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; }
.turn-checkpoint-row { border: 1px solid var(--border-color); border-radius: 8px; padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }
.turn-checkpoint-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px; }
.turn-checkpoint-time, .turn-checkpoint-count, .turn-checkpoints-note { color: var(--text-secondary); font-size: 12px; }
.turn-checkpoint-actions { display: flex; gap: 8px; }
.turn-checkpoint-preview { border-top: 1px solid var(--border-light, var(--border-color)); padding-top: 8px; }
.turn-checkpoint-files { list-style: none; margin: 6px 0 0; padding: 0; display: flex; flex-direction: column; gap: 4px; font-size: 12px; }
.turn-checkpoint-files li { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.turn-checkpoint-files li.is-conflict { color: var(--accent-amber, #b45309); }
.file-badge { padding: 1px 6px; border-radius: 999px; background: var(--bg-secondary); font-size: 11px; }
.turn-checkpoints-error { color: var(--danger-color, #b91c1c); font-size: 13px; margin: 6px 0; }
.turn-checkpoints-status { color: var(--text-primary); font-size: 12px; margin: 6px 0; }
.turn-checkpoints-conflict { color: var(--accent-amber, #b45309); font-size: 12px; margin: 0; }
</style>
