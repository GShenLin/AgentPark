<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { fetchMcpStatus, type McpStatusSnapshot } from '../../api/mcpStatus'
import { appErrorMessage } from '../../appErrorMessage'
import { t } from '../../i18n'
import ActionButton from '../ActionButton.vue'

const KNOWN_STATES = new Set(['configured', 'starting', 'ready', 'failed', 'stopped'])

const snapshot = ref<McpStatusSnapshot | null>(null)
const loading = ref(false)
const error = ref('')
let requestController: AbortController | null = null

function stateLabel(state: string): string {
  const normalized = String(state || '').trim().toLowerCase()
  return KNOWN_STATES.has(normalized) ? t(`mcpStatus.state.${normalized}`) : normalized
}

async function refresh() {
  requestController?.abort()
  const controller = new AbortController()
  requestController = controller
  loading.value = true
  error.value = ''
  try {
    const next = await fetchMcpStatus(controller.signal)
    if (!controller.signal.aborted) snapshot.value = next
  } catch (cause) {
    if (!controller.signal.aborted) {
      error.value = cause instanceof Error ? cause.message : String(cause)
    }
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}

onMounted(() => { void refresh() })
onBeforeUnmount(() => { requestController?.abort() })
</script>

<template>
  <section class="mcp-status-panel" :aria-label="t('mcpStatus.title')" :aria-busy="loading">
    <div class="mcp-status-head">
      <div class="mcp-status-title">
        <h4>{{ t('mcpStatus.title') }}</h4>
        <span v-if="snapshot" class="mcp-pool-meta">
          {{ t('mcpStatus.poolSessions', { count: snapshot.pool_active_sessions }) }}
        </span>
      </div>
      <ActionButton compact :disabled="loading" @click="refresh">
        {{ t('mcpStatus.refresh') }}
      </ActionButton>
    </div>

    <p v-if="error" class="mcp-status-error" role="alert">{{ appErrorMessage(error) }}</p>
    <p v-else-if="loading && !snapshot" class="mcp-status-empty" role="status">{{ t('common.loading') }}</p>
    <p v-else-if="!snapshot || !snapshot.servers.length" class="mcp-status-empty">{{ t('mcpStatus.empty') }}</p>
    <ul v-else class="mcp-status-list">
      <li v-for="server in snapshot.servers" :key="server.name" class="mcp-status-row" :data-mcp-state="server.state">
        <div class="mcp-status-main">
          <strong>{{ server.name }}</strong>
          <span class="mcp-state-badge" :class="`state-${server.state}`">{{ stateLabel(server.state) }}</span>
          <span v-if="server.transport" class="mcp-status-meta">{{ server.transport }}</span>
          <span class="mcp-status-meta">{{ t('mcpStatus.toolsCount', { count: server.tool_count }) }}</span>
          <span v-if="server.updated_at" class="mcp-status-meta">{{ t('mcpStatus.updatedAt', { time: server.updated_at }) }}</span>
        </div>
        <ul v-if="server.diagnostics.length" class="mcp-diagnostics">
          <li v-for="(line, idx) in server.diagnostics" :key="idx">{{ line }}</li>
        </ul>
      </li>
    </ul>
  </section>
</template>

<style scoped>
.mcp-status-panel {
  margin-top: 14px;
  padding-top: 12px;
  border-top: 1px solid var(--settings-line, var(--border-subtle));
}

.mcp-status-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.mcp-status-title {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 8px;
}

.mcp-status-title h4 {
  margin: 0;
  font-size: 13px;
  color: var(--settings-ink, var(--text-primary));
}

.mcp-pool-meta,
.mcp-status-meta,
.mcp-status-empty {
  color: var(--settings-muted, var(--text-secondary));
  font-size: 12px;
}

.mcp-status-empty,
.mcp-status-error {
  margin: 8px 0 0;
}

.mcp-status-error {
  color: var(--ui-danger-text, #ef4444);
  font-size: 12px;
}

.mcp-status-list {
  list-style: none;
  margin: 10px 0 0;
  padding: 0;
  display: grid;
  gap: 6px;
}

.mcp-status-row {
  padding: 8px 10px;
  border: 1px solid var(--border-subtle);
  border-radius: 6px;
  background: var(--bg-primary);
}

.mcp-status-main {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  font-size: 12px;
}

.mcp-state-badge {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  background: var(--bg-tertiary);
  color: var(--text-secondary);
}

.mcp-state-badge.state-ready {
  background: color-mix(in srgb, var(--accent-green, #22c55e) 16%, var(--bg-primary));
  color: var(--accent-green, #16a34a);
}

.mcp-state-badge.state-failed {
  background: var(--ui-danger-background, rgba(239, 68, 68, 0.14));
  color: var(--ui-danger-text, #ef4444);
}

.mcp-state-badge.state-starting {
  background: color-mix(in srgb, var(--accent-amber, #f59e0b) 16%, var(--bg-primary));
  color: var(--accent-amber, #d97706);
}

.mcp-diagnostics {
  margin: 6px 0 0;
  padding-inline-start: 18px;
  color: var(--ui-danger-text, #ef4444);
  font-size: 11px;
  overflow-wrap: anywhere;
}
</style>
