<script setup lang="ts">
import { computed, inject, onBeforeUnmount, ref, watch } from 'vue'
import {
  controlChannelReceiver,
  getNodeTemplate,
  loadAgentProfileIntoNode,
  startChannelLogin,
  waitChannelLogin,
  type ChannelReceiverStatus,
  type NodeInstanceConfig,
  type ProviderInfo,
} from '../../api'
import { ASSET_FIELD_KEYS, mergeDroppedPaths, resolveDroppedPaths } from '../../composables/droppedPaths'
import { getSchemaFieldType, isSchemaBooleanValue, normalizeSchemaFieldValue } from '../../composables/nodeSchemaFields'
import { PROVIDER_HARNESS_NODE_TYPES, resolveAgentProviderSchemaContext } from '../../composables/useAgentNodeCreateSchema'
import { waitForSelectionRequestWindow } from '../../selectionRequestPolicy'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import { AgentBoardKey, type NodeCard } from './context'
import { withPersistedCapabilityState } from './capabilitySchemaState'
import { formatNodeConfigChangeSummary, normalizeApplyError } from './nodeApplySummary'
import {
  createNodeConfigAutoApplyQueue,
  type NodeConfigAutoApplyBatch,
} from './nodeConfigAutoApply'
import NodeConfigFields from './NodeConfigFields.vue'
import NodeNoteField from './NodeNoteField.vue'
import NodeMemorySettings from './NodeMemorySettings.vue'
import NodeProfileLoadControl from './NodeProfileLoadControl.vue'
import NodeRuntimeEventsFieldGroup from './NodeRuntimeEventsFieldGroup.vue'
import NodeCronFieldGroup from './NodeCronFieldGroup.vue'
import { t } from '../../i18n'
import { cronWorkerId } from '../../nodeCronApi'

const injectedCtx = inject(AgentBoardKey, null)
if (!injectedCtx) {
  throw new Error('AgentBoard context not found')
}
const ctx = injectedCtx

const props = defineProps<{
  node: NodeCard
  config: NodeInstanceConfig | null
  providers: ProviderInfo[]
  availableTools: string[]
}>()

const emit = defineEmits<{
  error: [message: string]
}>()

const loading = ref(false)
const draftFields = ref<Record<string, any>>({})
const dirtyKeys = ref<Record<string, true>>({})
const applying = ref(false)
const applyingKey = ref('')
const autoApplying = ref(false)
const profileLoading = ref(false)
const runtimeEventsRevision = ref(0)
const templateSchema = ref<Record<string, any>>({})
const templateError = ref('')
const fieldSchemaCache = ref<Record<string, any>>({})
const templateFields = ref<Record<string, any>>({})
const dropFieldKey = ref('')
const uploadingFieldKey = ref('')
const channelBusy = ref('')
const channelStatus = ref<ChannelReceiverStatus | null>(null)
const qrModalOpen = ref(false)
const qrCodeUrl = ref('')
const loginSessionKey = ref('')
const loginMessage = ref('')
const applySummaryMessage = ref<(() => string) | null>(null)
const applySummary = computed(() => applySummaryMessage.value?.() || '')
let templateRequestId = 0
let loadedSchemaContextKey = ''
let openRequestId = 0
let openAbortController: AbortController | null = null

const schema = computed(() => withPersistedCapabilityState(templateSchema.value, props.config))
const fieldKeys = computed(() => Object.keys(schema.value || {}))
const dirtyCount = computed(() => Object.keys(dirtyKeys.value || {}).length)
const isChannelReceiver = computed(() => String(props.node?.typeId || '').trim() === 'channel_receiver_node')
const channelRunning = computed(() => Boolean(channelStatus.value?.running))
const channelStatusText = computed(() => {
  if (channelStatus.value?.last_error) return String(channelStatus.value.last_error)
  if (channelStatus.value?.last_message_at) return t('nodeUi.lastChannelMessage', { time: channelStatus.value.last_message_at })
  if (channelStatus.value?.account_id) return t('nodeUi.channelAccount', { account: channelStatus.value.account_id })
  return t('nodeUi.notStarted')
})
const canShowQrImage = computed(() => /^https?:\/\//i.test(qrCodeUrl.value) || /^data:image\//i.test(qrCodeUrl.value))

function showError(message: string) {
  emit('error', String(message || '').trim())
}

function getFieldType(key: string) {
  return getSchemaFieldType(schema.value, key)
}

function revertFailedAutoApply(batch: NodeConfigAutoApplyBatch) {
  if (String(props.node?.id || '').trim() !== batch.nodeId) return
  const nextDraft = { ...draftFields.value }
  let changed = false
  for (const [key, failedValue] of Object.entries(batch.fields)) {
    if (nextDraft[key] !== failedValue) continue
    nextDraft[key] = (props.config as Record<string, any> | null)?.[key] ?? templateFields.value[key]
    changed = true
  }
  if (changed) draftFields.value = nextDraft
}

const autoApplyQueue = createNodeConfigAutoApplyQueue({
  persist: async ({ nodeId, fields }) => {
    const normalizedFields: Record<string, unknown> = {}
    for (const [key, value] of Object.entries(fields)) {
      normalizedFields[key] = normalizeSchemaFieldValue(fieldSchemaCache.value, key, value)
    }
    await ctx.setNodeFields(nodeId, normalizedFields)
  },
  onError: (error, batch) => {
    revertFailedAutoApply(batch)
    showError(normalizeApplyError(error))
  },
  onBusyChange: (busy) => {
    autoApplying.value = busy
  },
})

function setField(key: string, value: any, applyMode: 'immediate' | 'explicit' = 'immediate') {
  draftFields.value = { ...draftFields.value, [key]: value }
  applySummaryMessage.value = null
  if (applyMode === 'explicit') {
    if (!dirtyKeys.value[key]) {
      dirtyKeys.value = { ...dirtyKeys.value, [key]: true }
    }
    return
  }
  if (dirtyKeys.value[key]) {
    const nextDirty = { ...dirtyKeys.value }
    delete nextDirty[key]
    dirtyKeys.value = nextDirty
  }
  showError('')
  void autoApplyQueue.enqueue(String(props.node?.id || ''), key, value)
}

function resetDraftFromConfig(configOverride?: Record<string, any> | null) {
  const cfg = configOverride === undefined
    ? props.config as Record<string, any> | null
    : configOverride
  const next: Record<string, any> = {}
  for (const key of fieldKeys.value) {
    next[key] = cfg?.[key] ?? templateFields.value[key]
  }
  draftFields.value = next
  dirtyKeys.value = {}
}

function schemaContextKey(fields: Record<string, any> | null | undefined) {
  const { providerId } = resolveAgentProviderSchemaContext(props.providers, fields)
  if (props.node.typeId !== 'agent_node') return providerId
  return JSON.stringify([providerId, String(fields?.working_path ?? '').trim(), isSchemaBooleanValue(fields?.remote_enabled)])
}

async function loadTemplate(
  typeId: string,
  contextFields: Record<string, any> | null | undefined = null,
  preserveDraft = false,
  signal?: AbortSignal,
) {
  const safeTypeId = String(typeId || '').trim()
  templateRequestId += 1
  const requestId = templateRequestId
  templateError.value = ''
  if (!safeTypeId) {
    templateSchema.value = {}
    fieldSchemaCache.value = {}
    templateFields.value = {}
    loadedSchemaContextKey = ''
    return
  }
  try {
    const contextKey = schemaContextKey(contextFields)
    const { providerId } = resolveAgentProviderSchemaContext(props.providers, contextFields)
    const nodeContext = safeTypeId === 'agent_node' ? {
      nodeId: props.node.id, graphId: currentGraphId(),
      ...(preserveDraft && {
        workingPath: String(contextFields?.working_path ?? '').trim(),
        remoteEnabled: isSchemaBooleanValue(contextFields?.remote_enabled),
      }),
    } : {}
    const tpl = await getNodeTemplate(safeTypeId, { providerId, ...nodeContext }, { signal })
    if (requestId !== templateRequestId) return
    const nextSchema = (tpl.schema || {}) as Record<string, any>
    templateSchema.value = nextSchema
    fieldSchemaCache.value = preserveDraft
      ? { ...fieldSchemaCache.value, ...nextSchema }
      : { ...nextSchema }
    templateFields.value = { ...(tpl.fields || {}) }
    loadedSchemaContextKey = contextKey
    if (preserveDraft) {
      const config = props.config as Record<string, any> | null
      const nextDraft = { ...draftFields.value }
      for (const key of Object.keys(nextSchema)) {
        if (nextDraft[key] !== undefined) continue
        nextDraft[key] = config?.[key] ?? templateFields.value[key]
      }
      draftFields.value = nextDraft
    }
  } catch (e: any) {
    if (signal?.aborted) return
    if (requestId !== templateRequestId) return
    templateSchema.value = {}
    fieldSchemaCache.value = {}
    templateFields.value = {}
    loadedSchemaContextKey = ''
    templateError.value = normalizeApplyError(e)
  }
}

async function openForNode(nodeId: string) {
  const targetId = String(nodeId || '').trim()
  const requestId = ++openRequestId
  openAbortController?.abort()
  openAbortController = null
  templateRequestId += 1
  templateError.value = ''
  if (!targetId) {
    draftFields.value = {}
    dirtyKeys.value = {}
    templateSchema.value = {}
    fieldSchemaCache.value = {}
    templateFields.value = {}
    loadedSchemaContextKey = ''
    applySummaryMessage.value = null
    loading.value = false
    channelStatus.value = null
    qrModalOpen.value = false
    return
  }
  const controller = new AbortController()
  openAbortController = controller
  loading.value = true
  try {
    if (!(await waitForSelectionRequestWindow(controller.signal))) return
    await Promise.all([
      ctx.refreshNodeConfig(targetId, { signal: controller.signal }).catch((error) => {
        if (controller.signal.aborted) return null
        showError(String(error?.message || error))
        return null
      }),
      loadTemplate(
        String(props.node?.typeId || '').trim(),
        props.config as Record<string, any> | null,
        false,
        controller.signal,
      ),
    ])
    if (controller.signal.aborted || requestId !== openRequestId) return
    resetDraftFromConfig()
    if (String(props.node?.typeId || '').trim() === 'channel_receiver_node') {
      await refreshChannelStatus()
    } else {
      channelStatus.value = null
      qrModalOpen.value = false
    }
  } finally {
    if (requestId === openRequestId) {
      loading.value = false
      if (openAbortController === controller) openAbortController = null
    }
  }
}

onBeforeUnmount(() => {
  openRequestId += 1
  openAbortController?.abort()
  openAbortController = null
})

async function applyChanges(requestedKeys?: string[]): Promise<boolean> {
  const nodeId = props.node?.id
  if (!nodeId) return false
  await autoApplyQueue.flush()
  const keys = requestedKeys
    ? requestedKeys.filter((key) => dirtyKeys.value[key])
    : Object.keys(dirtyKeys.value || {})
  if (!keys.length) return true

  const fields: Record<string, unknown> = {}
  const rawFields: Record<string, unknown> = {}
  for (const key of keys) {
    const value = draftFields.value[key]
    rawFields[key] = value
    fields[key] = normalizeSchemaFieldValue(fieldSchemaCache.value, key, value)
  }

  applying.value = true
  applyingKey.value = keys.length === 1 ? (keys[0] || '') : ''
  showError('')
  applySummaryMessage.value = null
  try {
    const result = await ctx.setNodeFields(nodeId, fields)
    await ctx.ensureNodeConfig(nodeId).catch(() => null)
    const nextDirty = { ...dirtyKeys.value }
    for (const key of keys) {
      if (draftFields.value[key] === rawFields[key]) delete nextDirty[key]
    }
    dirtyKeys.value = nextDirty
    applySummaryMessage.value = () => formatNodeConfigChangeSummary(result)
    return true
  } catch (e: any) {
    showError(normalizeApplyError(e))
    return false
  } finally {
    applying.value = false
    applyingKey.value = ''
  }
}

function applyField(key: string) {
  void applyChanges([key])
}

async function loadProfile(profileId: string) {
  const safeProfileId = String(profileId || '').trim()
  const nodeId = String(props.node?.id || '').trim()
  if (!safeProfileId || !nodeId || profileLoading.value || applying.value || autoApplying.value) return
  if (dirtyCount.value > 0 && !window.confirm(t('nodeUi.replaceProfile'))) return

  profileLoading.value = true
  showError('')
  applySummaryMessage.value = null
  try {
    const result = await loadAgentProfileIntoNode(safeProfileId, {
      graph_id: currentGraphId(),
      node_id: nodeId,
    })
    await ctx.refreshNodeConfig(nodeId)
    await loadTemplate(String(props.node?.typeId || '').trim(), result.config.after, false)
    resetDraftFromConfig(result.config.after)
    runtimeEventsRevision.value += 1
    const eventWarnings = (result.event_rules.warnings || []).map((item) => String(item || '').trim()).filter(Boolean)
    const warningText = eventWarnings.length ? ` ${eventWarnings.slice(0, 2).join(' ')}` : ''
    applySummaryMessage.value = () => `${t('nodeUi.loadedProfile', { profile: safeProfileId })} ${formatNodeConfigChangeSummary(result.config)}${warningText}`
  } catch (error) {
    showError(normalizeApplyError(error))
  } finally {
    profileLoading.value = false
  }
}

function currentGraphId() {
  return String(ctx.currentGraphId.value || 'default').trim() || 'default'
}

function currentAccountId() {
  return String(draftFields.value.AccountId ?? props.config?.AccountId ?? '').trim()
}

async function refreshChannelStatus() {
  if (!isChannelReceiver.value || !props.node?.id) return
  channelBusy.value = 'status'
  showError('')
  try {
    channelStatus.value = await controlChannelReceiver(currentGraphId(), props.node.id, 'status')
  } catch (e: any) {
    showError(String(e?.message || e))
  } finally {
    if (channelBusy.value === 'status') channelBusy.value = ''
  }
}

async function startReceiver() {
  if (!props.node?.id) return
  if (dirtyCount.value > 0 && !(await applyChanges())) return
  channelBusy.value = 'start'
  showError('')
  try {
    channelStatus.value = await controlChannelReceiver(currentGraphId(), props.node.id, 'start')
    await ctx.ensureNodeConfig(props.node.id).catch(() => null)
  } catch (e: any) {
    showError(String(e?.message || e))
  } finally {
    if (channelBusy.value === 'start') channelBusy.value = ''
  }
}

async function stopReceiver() {
  if (!props.node?.id) return
  channelBusy.value = 'stop'
  showError('')
  try {
    channelStatus.value = await controlChannelReceiver(currentGraphId(), props.node.id, 'stop')
    await ctx.ensureNodeConfig(props.node.id).catch(() => null)
  } catch (e: any) {
    showError(String(e?.message || e))
  } finally {
    if (channelBusy.value === 'stop') channelBusy.value = ''
  }
}

async function openLoginQr() {
  if (!props.node?.id) return
  if (dirtyCount.value > 0 && !(await applyChanges())) return
  channelBusy.value = 'login-start'
  showError('')
  try {
    const res = await startChannelLogin(currentGraphId(), props.node.id, currentAccountId(), true)
    qrCodeUrl.value = String(res.qrcode_url || '').trim()
    loginSessionKey.value = String(res.session_key || '').trim()
    loginMessage.value = String(res.message || '')
    qrModalOpen.value = true
  } catch (e: any) {
    showError(String(e?.message || e))
  } finally {
    if (channelBusy.value === 'login-start') channelBusy.value = ''
  }
}

async function waitLogin() {
  if (!props.node?.id || !loginSessionKey.value) return
  channelBusy.value = 'login-wait'
  showError('')
  try {
    const res = await waitChannelLogin(currentGraphId(), props.node.id, loginSessionKey.value, 60)
    loginMessage.value = String(res.message || res.status || '')
    if (res.connected) {
      qrModalOpen.value = false
      await refreshChannelStatus()
      await ctx.ensureNodeConfig(props.node.id).catch(() => null)
    }
  } catch (e: any) {
    showError(String(e?.message || e))
  } finally {
    if (channelBusy.value === 'login-wait') channelBusy.value = ''
  }
}

function hasDroppedPayload(event: DragEvent) {
  const internal = String(event.dataTransfer?.getData('application/x-agentpark-file') || '').trim()
  if (internal) return true
  return Array.from(event.dataTransfer?.files || []).length > 0
}

function isAssetFieldKey(key: string) {
  return ASSET_FIELD_KEYS.has(String(key || '').trim())
}

function onFieldDragOver(key: string, event: DragEvent) {
  if (!hasDroppedPayload(event)) return
  event.preventDefault()
  if (!isAssetFieldKey(key)) return
  dropFieldKey.value = key
}

function onFieldDragLeave(key: string) {
  if (dropFieldKey.value === key) dropFieldKey.value = ''
}

async function onFieldDrop(key: string, event: DragEvent) {
  if (!hasDroppedPayload(event)) return
  event.preventDefault()
  if (!isAssetFieldKey(key)) return
  dropFieldKey.value = ''
  uploadingFieldKey.value = key
  try {
    const dropped = await resolveDroppedPaths(event, 'node-side-editor-field')
    if (!dropped.length) return
    setField(key, mergeDroppedPaths(getFieldType(key), draftFields.value[key], dropped))
  } catch (e: any) {
    showError(String(e?.message || e))
  } finally {
    uploadingFieldKey.value = ''
  }
}

watch(
  [currentGraphId, () => props.node.id],
  async ([, nodeId]) => {
    await openForNode(String(nodeId || ''))
  },
  { immediate: true },
)

watch(
  () => props.config,
  () => {
    if (applying.value || autoApplying.value || profileLoading.value) return
    if (dirtyCount.value > 0) return
    resetDraftFromConfig()
  },
)

const selectedProviderModelsSignature = computed(() => {
  const { providerId } = resolveAgentProviderSchemaContext(props.providers, draftFields.value)
  if (!providerId) return ''
  const provider = props.providers.find((item) => String(item.id || '').trim() === providerId)
  if (!provider) return ''
  return JSON.stringify([providerId, provider.model || '', provider.models || []])
})

function handleModelsRefreshed() {
  const typeId = String(props.node?.typeId || '').trim()
  if (loading.value || (typeId !== 'agent_node' && !PROVIDER_HARNESS_NODE_TYPES.includes(typeId))) return
  void loadTemplate(typeId, draftFields.value, true)
}

watch(
  () => loading.value ? '' : schemaContextKey(draftFields.value),
  (contextKey) => {
    const typeId = String(props.node?.typeId || '').trim()
    if (typeId !== 'agent_node' && !PROVIDER_HARNESS_NODE_TYPES.includes(typeId)) return
    if (loading.value || !contextKey || contextKey === loadedSchemaContextKey) return
    void loadTemplate(String(props.node?.typeId || '').trim(), draftFields.value, true)
  },
)

watch(
  selectedProviderModelsSignature,
  (nextSig, prevSig) => {
    if (!nextSig || !prevSig || nextSig === prevSig) return
    const typeId = String(props.node?.typeId || '').trim()
    if (loading.value || (typeId !== 'agent_node' && !PROVIDER_HARNESS_NODE_TYPES.includes(typeId))) return
    void loadTemplate(typeId, draftFields.value, true)
  },
)
</script>

<template>
  <section class="editor-section config-section">
    <div class="section-head config-head">
      <div class="config-title-actions">
        <div class="section-title">{{ t('common.config') }}</div>
        <NodeProfileLoadControl
          :node-type-id="node.typeId"
          :busy="profileLoading || applying || autoApplying"
          @load="loadProfile"
          @error="showError"
        />
      </div>
    </div>

    <div v-if="applySummary" class="apply-summary">{{ applySummary }}</div>
    <NodeMemorySettings :key="`memory:${currentGraphId()}:${node.id}`" :node-id="node.id" :graph-id="currentGraphId()" />

    <div v-if="loading" class="empty-hint">{{ t('board.loadingConfig') }}</div>
    <div v-else-if="templateError" class="empty-hint" role="alert">
      {{ t('nodeUi.configLoadFailed', { detail: templateError }) }}
    </div>
    <div v-else-if="fieldKeys.length === 0" class="empty-hint">{{ t('board.noEditableFields') }}</div>

    <NodeConfigFields
      v-if="!loading && fieldKeys.length > 0"
      class="field-list"
      :type-id="node.typeId"
      :schema="schema"
      :fields="draftFields"
      :providers="providers"
      :available-tools="availableTools"
      :drop-target-key="dropFieldKey"
      :uploading-key="uploadingFieldKey"
      :reset-key="node.id"
      :explicit-dirty-keys="Object.keys(dirtyKeys)"
      :applying-key="applyingKey"
      :apply-disabled="autoApplying || profileLoading"
      enable-asset-drop
      enable-prompt-library
      @update-field="setField"
      @field-dragover="onFieldDragOver"
      @field-dragleave="onFieldDragLeave"
      @field-drop="onFieldDrop"
      @field-error="showError"
      @apply-field="applyField"
      @models-refreshed="handleModelsRefreshed"
    />

    <div v-if="isChannelReceiver" class="channel-controls">
      <div class="channel-state">
        <span class="channel-state-label">{{ t('board.status') }}</span>
        <span class="channel-status" :class="{ running: channelRunning }">
          {{ channelRunning ? 'Running' : t('nodeUi.stopped') }}
        </span>
        <ActionButton compact :disabled="!!channelBusy" @click="refreshChannelStatus">
          {{ channelBusy === 'status' ? t('nodeUi.checking') : t('nodeUi.status') }}
        </ActionButton>
      </div>
      <div class="channel-hint">{{ channelStatusText }}</div>
      <div class="channel-actions">
        <ActionButton variant="primary" compact :disabled="!!channelBusy" @click="openLoginQr">
          {{ channelBusy === 'login-start' ? t('nodeUi.opening') : t('nodeUi.loginQr') }}
        </ActionButton>
        <ActionButton v-if="!channelRunning" compact :disabled="!!channelBusy" @click="startReceiver">
          {{ channelBusy === 'start' ? t('nodeUi.starting') : t('nodeUi.start') }}
        </ActionButton>
        <DangerButton v-else compact :disabled="!!channelBusy" @click="stopReceiver">
          {{ channelBusy === 'stop' ? t('nodeUi.stopping') : t('nodeUi.stop') }}
        </DangerButton>
      </div>

      <div v-if="qrModalOpen" class="channel-login">
        <div class="login-copy">
          <div class="login-title">{{ t('nodeUi.weixinLogin') }}</div>
          <ActionButton compact @click="qrModalOpen = false">{{ t('board.hide') }}</ActionButton>
        </div>
        <div class="qr-frame">
          <img v-if="canShowQrImage" class="qr-image" :src="qrCodeUrl" :alt="t('nodeUi.weixinQr')" />
          <a v-else class="qr-link" :href="qrCodeUrl" target="_blank" rel="noreferrer">{{ qrCodeUrl }}</a>
        </div>
        <div v-if="loginMessage" class="qr-message">{{ loginMessage }}</div>
        <div class="qr-actions">
          <a class="qr-open-link" :href="qrCodeUrl" target="_blank" rel="noreferrer">{{ t('board.open') }}</a>
          <ActionButton variant="primary" compact :disabled="channelBusy === 'login-wait'" @click="waitLogin">
            {{ channelBusy === 'login-wait' ? t('nodeUi.waiting') : t('nodeUi.scanned') }}
          </ActionButton>
        </div>
      </div>
    </div>

    <NodeRuntimeEventsFieldGroup
      :key="`${node.id}:${runtimeEventsRevision}`"
      :node="node"
      :graph-id="currentGraphId()"
      @error="showError"
    />

    <NodeCronFieldGroup
      v-if="node.typeId === 'agent_node'"
      :key="`${currentGraphId()}:${node.id}`"
      :node-id="node.id"
      :graph-id="currentGraphId()"
      :worker-id="cronWorkerId(config)"
    />

    <NodeNoteField
      :node-id="node.id"
      :note="ctx.nodeNotes.value[node.id]"
    />
  </section>
</template>

<style scoped>
.editor-section {
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
}

.config-section {
  flex: 1 1 auto;
  min-height: 0;
  justify-content: flex-start;
  overflow: auto;
  border-top: 1px solid var(--theme-panel-node-side-editor-border-color, rgba(148, 163, 184, 0.28));
  padding-top: 16px;
  padding-right: 4px;
}

.section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.config-head {
  position: sticky;
  top: 0;
  z-index: 5;
  padding-bottom: 8px;
  background: var(--theme-panel-node-side-editor-background-color, var(--bg-primary));
}

.config-title-actions {
  min-width: 0;
  display: flex;
  align-items: center;
  gap: 8px;
}

.section-title {
  font-size: 13px;
  font-weight: 700;
  color: var(--theme-panel-node-side-editor-text-primary, #e2e8f0);
  text-transform: uppercase;
  letter-spacing: 0.04em;
}

.empty-hint {
  font-size: 12px;
  color: var(--theme-panel-node-side-editor-text-secondary, rgba(148, 163, 184, 0.84));
}

.apply-summary {
  border: 1px solid rgba(45, 212, 191, 0.24);
  border-radius: 8px;
  background: color-mix(in srgb, var(--accent-green) 9%, var(--bg-primary));
  color: var(--accent-green);
  font-size: 12px;
  line-height: 1.35;
  overflow-wrap: anywhere;
  padding: 8px 10px;
}

.field-list {
  flex: 0 0 auto;
  gap: 12px;
}

.channel-controls {
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex: 0 0 auto;
  margin-top: 2px;
  border-top: 1px solid var(--border-light);
  padding-top: 12px;
}

.channel-state,
.channel-actions,
.login-copy,
.qr-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}

.channel-state-label,
.login-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
}

.channel-status {
  margin-right: auto;
  font-size: 12px;
  color: var(--accent-amber);
}

.channel-status.running {
  color: var(--accent-green);
}

.channel-hint,
.qr-message {
  font-size: 12px;
  line-height: 1.45;
  color: var(--text-secondary);
  word-break: break-word;
}

.channel-hint {
  max-height: 72px;
  overflow: auto;
  padding-right: 2px;
}

.qr-open-link {
  min-height: var(--ui-control-height-compact, 28px);
  display: inline-flex;
  align-items: center;
  box-sizing: border-box;
  border: 1px solid var(--ui-button-border);
  border-radius: var(--ui-control-radius);
  background: var(--ui-button-background);
  color: var(--ui-button-text);
  padding: 0 10px;
  font-size: 12px;
  text-decoration: none;
  white-space: nowrap;
}

.channel-login {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 2px;
  border-top: 1px solid var(--border-light);
  padding-top: 10px;
}

.qr-frame {
  display: flex;
  align-items: center;
  justify-content: center;
  min-height: 154px;
  border: 1px solid var(--border-light);
  border-radius: 8px;
  background: #fff;
  padding: 10px;
}

.qr-image {
  width: 148px;
  max-width: 100%;
  aspect-ratio: 1 / 1;
  object-fit: contain;
}

.qr-link {
  color: #1d4ed8;
  font-size: 12px;
  line-height: 1.4;
  word-break: break-all;
}
</style>
