<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { normalizePortCount } from '../components/agent-board/boardModel'
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  getNodeTemplate,
  type AgentProfile,
  type AgentProfileLoadResponse,
  type MobileNode,
  type NodeInstanceConfig,
  type ProviderInfo,
} from '../api'
import { isSchemaBooleanValue, normalizeSchemaFieldValue } from '../composables/nodeSchemaFields'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { PROVIDER_HARNESS_NODE_TYPES } from '../composables/useAgentNodeCreateSchema'
import ActionButton from '../components/ActionButton.vue'
import NodeConfigFields from '../components/agent-board/NodeConfigFields.vue'
import NodeMemorySettings from '../components/agent-board/NodeMemorySettings.vue'
import DangerButton from '../components/DangerButton.vue'
import DialogCloseButton from '../components/DialogCloseButton.vue'
import ExpandableTextarea from '../components/ExpandableTextarea.vue'
import FormSelect from '../components/FormSelect.vue'
import FormTextInput from '../components/FormTextInput.vue'
import { t } from '../i18n'
import MobileNodeProfilePickerSheet from './MobileNodeProfilePickerSheet.vue'
import NodeRuntimeEventsFieldGroup from '../components/agent-board/NodeRuntimeEventsFieldGroup.vue'
import NodeCronFieldGroup from '../components/agent-board/NodeCronFieldGroup.vue'
import { cronWorkerId } from '../nodeCronApi'
import type { MobileOutputRouteRow } from './useMobileWorkspace'
import {
  mobileNodeTemplateRequestKey,
  resolveMobileNodeTemplateProviderId,
} from './mobileNodeTemplateContext'

const props = defineProps<{
  open: boolean
  node: MobileNode | null
  config: NodeInstanceConfig | null
  providers: ProviderInfo[]
  availableTools: string[]
  agentProfiles: AgentProfile[]
  graphId: string
  nodes: MobileNode[]
  outputRoutes: MobileOutputRouteRow[]
  refreshConfig: () => Promise<unknown>
  saveFields: (fields: Record<string, unknown>) => Promise<void>
  saveNote: (note: string) => Promise<void>
  renameNode: (name: string) => Promise<void>
  saveProfile: (profileId: string, profileName: string) => Promise<unknown>
  loadProfile: (profileId: string) => Promise<AgentProfileLoadResponse>
  addOutputRoute: () => Promise<void>
  updateOutputRoute: (
    routeId: string,
    patch: { outputIndex?: number; targetNodeId?: string; inputIndex?: number },
  ) => Promise<void>
  removeOutputRoute: (routeId: string) => Promise<void>
}>()

const emit = defineEmits<{
  close: []
  saved: []
  error: [message: string]
}>()

const loading = ref(false)
const refreshing = ref(false)
const refreshError = ref('')
const saving = ref(false)
const profileSaving = ref(false)
const fieldsReady = ref(true)
const profileSaved = ref(false)
const profilePickerOpen = ref(false)
const runtimeEventsRevision = ref(0)
const templateSchema = ref<Record<string, any>>({})
const templateError = ref('')
const fieldSchemaCache = ref<Record<string, any>>({})
const templateFields = ref<Record<string, any>>({})
const draftFields = ref<Record<string, any>>({})
const dirtyKeys = ref<Record<string, true>>({})
const nodeNameDraft = ref('')
const nodeNameTouched = ref(false)
const noteDraft = ref('')
const noteTouched = ref(false)
const routing = ref(false)
let templateRequestId = 0
let profileSavedTimer: number | null = null
let loadedSchemaContextKey = ''

const schema = computed(() => templateSchema.value)
const fieldKeys = computed(() => Object.keys(schema.value || {}))
const currentNodeName = computed(() => String(props.node?.name || props.node?.id || '').trim())
const nodeNameDirty = computed(() => nodeNameTouched.value && nodeNameDraft.value.trim() !== currentNodeName.value)
const currentNote = computed(() => String(props.node?.note || '').trim())
const noteDirty = computed(() => noteTouched.value && noteDraft.value.trim() !== currentNote.value)
const dirtyCount = computed(() => (
  Object.keys(dirtyKeys.value || {}).length
  + (nodeNameDirty.value ? 1 : 0)
  + (noteDirty.value ? 1 : 0)
))
const busy = computed(() => loading.value || refreshing.value || saving.value || profileSaving.value || routing.value)
const panel = ref<HTMLElement | null>(null)
useDialogLifecycle(panel, computed(() => props.open), () => {
  if (!refreshing.value && !saving.value && !profileSaving.value) emit('close')
})
const canSave = computed(() => fieldsReady.value && !!props.node && !props.node.readonly && dirtyCount.value > 0 && !busy.value
  && (!nodeNameDirty.value || !!nodeNameDraft.value.trim()))
const templateKey = computed(() => {
  return `${props.graphId}:${mobileNodeTemplateRequestKey(
    props.open,
    props.node,
    props.config as Record<string, unknown> | null,
    props.providers,
  )}`
})
const targetNodes = computed(() => {
  const sourceNodeId = String(props.node?.id || '').trim()
  return (props.nodes || []).filter((item) => String(item.id || '').trim() && item.id !== sourceNodeId && normalizePortCount(item.input_num) > 0)
})
const canAddRoute = computed(() => !!props.node && normalizePortCount(props.node.output_num) > 0 && targetNodes.value.length > 0 && !routing.value)
const availableProfiles = computed(() => {
  return (props.agentProfiles || [])
    .slice()
    .sort((left, right) => String(left.name || left.id).localeCompare(String(right.name || right.id)))
})

function showError(value: unknown) {
  emit('error', String((value as { message?: unknown })?.message || value || '').trim())
}

function setField(key: string, value: any) {
  draftFields.value = { ...draftFields.value, [key]: value }
  if (!dirtyKeys.value[key]) {
    dirtyKeys.value = { ...dirtyKeys.value, [key]: true }
  }
}

function setNodeName(value: string) {
  nodeNameDraft.value = value
  nodeNameTouched.value = true
}

function setNote(value: string) {
  noteDraft.value = value
  noteTouched.value = true
}

function portOptions(count: unknown) {
  return Array.from({ length: normalizePortCount(count) }, (_, index) => index)
}

function inputOptions(nodeId: string) {
  const target = targetNodes.value.find((item) => item.id === nodeId)
  return portOptions(target?.input_num)
}

function targetName(nodeId: string) {
  const target = targetNodes.value.find((item) => item.id === nodeId)
  return String(target?.name || nodeId)
}

async function runRouteChange(task: () => Promise<void>) {
  routing.value = true
  try {
    await task()
  } catch (e) {
    showError(e)
  } finally {
    routing.value = false
  }
}

function addRoute() {
  void runRouteChange(props.addOutputRoute)
}

function setRouteOutput(routeId: string, value: string) {
  void runRouteChange(() => props.updateOutputRoute(routeId, { outputIndex: Number(value) }))
}

function setRouteTarget(routeId: string, value: string) {
  void runRouteChange(() => props.updateOutputRoute(routeId, { targetNodeId: value, inputIndex: 0 }))
}

function setRouteInput(routeId: string, value: string) {
  void runRouteChange(() => props.updateOutputRoute(routeId, { inputIndex: Number(value) }))
}

function removeRoute(routeId: string) {
  void runRouteChange(() => props.removeOutputRoute(routeId))
}

function resetDraftFromConfig(config: Record<string, unknown> | null = props.config) {
  const cfg = config as Record<string, any> | null
  const next: Record<string, any> = {}
  for (const key of fieldKeys.value) {
    next[key] = cfg?.[key] ?? templateFields.value[key]
  }
  draftFields.value = next
  dirtyKeys.value = {}
}

function resetNodeNameDraft() {
  nodeNameDraft.value = currentNodeName.value
  nodeNameTouched.value = false
}

function resetNoteDraft() {
  noteDraft.value = String(props.node?.note || '')
  noteTouched.value = false
}

function schemaContextKey(fields: Record<string, any> | null | undefined) {
  const providerId = resolveMobileNodeTemplateProviderId(props.providers, fields)
  if (props.node?.type_id !== 'agent_node') return providerId
  return JSON.stringify([providerId, String(fields?.working_path ?? '').trim(), isSchemaBooleanValue(fields?.remote_enabled)])
}

async function loadTemplate(
  contextFields: Record<string, any> | null | undefined = props.config as Record<string, any> | null,
  preserveDraft = false,
) {
  const typeId = String(props.node?.type_id || '').trim()
  templateRequestId += 1
  const requestId = templateRequestId
  templateError.value = ''
  if (!props.open || !typeId) {
    loading.value = false
    templateSchema.value = {}
    fieldSchemaCache.value = {}
    templateFields.value = {}
    loadedSchemaContextKey = ''
    resetDraftFromConfig()
    return
  }
  loading.value = true
  try {
    const contextKey = schemaContextKey(contextFields)
    const providerId = resolveMobileNodeTemplateProviderId(props.providers, contextFields)
    const nodeContext = typeId === 'agent_node' ? {
      nodeId: props.node?.id, graphId: props.graphId,
      ...(preserveDraft && {
        workingPath: String(contextFields?.working_path ?? '').trim(),
        remoteEnabled: isSchemaBooleanValue(contextFields?.remote_enabled),
      }),
    } : {}
    const template = await getNodeTemplate(typeId, { providerId, ...nodeContext })
    if (requestId !== templateRequestId) return
    const nextSchema = (template.schema || {}) as Record<string, any>
    templateSchema.value = nextSchema
    fieldSchemaCache.value = preserveDraft
      ? { ...fieldSchemaCache.value, ...nextSchema }
      : { ...nextSchema }
    templateFields.value = { ...(template.fields || {}) }
    loadedSchemaContextKey = contextKey
    if (preserveDraft) {
      const config = props.config as Record<string, any> | null
      const nextDraft = { ...draftFields.value }
      for (const key of Object.keys(nextSchema)) {
        if (nextDraft[key] !== undefined) continue
        nextDraft[key] = config?.[key] ?? templateFields.value[key]
      }
      draftFields.value = nextDraft
    } else {
      resetDraftFromConfig()
    }
  } catch (e) {
    if (requestId !== templateRequestId) return
    templateSchema.value = {}
    fieldSchemaCache.value = {}
    templateFields.value = {}
    loadedSchemaContextKey = ''
    resetDraftFromConfig()
    templateError.value = String((e as { message?: unknown })?.message || e)
  } finally {
    if (requestId === templateRequestId) loading.value = false
  }
}

async function persistPendingChanges(emitSaved = true) {
  if (loading.value) return false
  const nodeId = String(props.node?.id || '').trim()
  if (!nodeId) return false
  const keys = Object.keys(dirtyKeys.value || {})
  const shouldRename = nodeNameDirty.value
  const shouldSaveNote = noteDirty.value
  const nextNodeName = nodeNameDraft.value.trim()
  const nextNote = noteDraft.value.trim()
  if (!keys.length && !shouldRename && !shouldSaveNote) return true
  if (shouldRename && !nextNodeName) {
    showError('Agent name is required')
    return false
  }

  const fields: Record<string, unknown> = {}
  for (const key of keys) {
    fields[key] = normalizeSchemaFieldValue(fieldSchemaCache.value, key, draftFields.value[key])
  }

  saving.value = true
  try {
    if (shouldRename) {
      await props.renameNode(nextNodeName)
      nodeNameTouched.value = false
      nodeNameDraft.value = nextNodeName
    }
    if (keys.length) {
      await props.saveFields(fields)
      dirtyKeys.value = {}
    }
    if (shouldSaveNote) {
      await props.saveNote(nextNote)
      noteDraft.value = nextNote
      noteTouched.value = false
    }
    if (emitSaved) emit('saved')
    return true
  } catch (e) {
    showError(e)
    return false
  } finally {
    saving.value = false
  }
}

function applyChanges() {
  if (canSave.value) void persistPendingChanges()
}

async function refreshConfig() {
  const nodeId = props.node?.id
  const graphId = props.graphId
  if (!nodeId || busy.value) return
  if (dirtyCount.value > 0 && !window.confirm(t('settings.unsavedConfirm'))) return

  refreshing.value = true
  refreshError.value = ''
  try {
    await props.refreshConfig()
    await nextTick()
    if (!props.open || props.node?.id !== nodeId || props.graphId !== graphId) return
    resetNodeNameDraft()
    resetNoteDraft()
    await loadTemplate()
  } catch (cause) {
    refreshError.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    refreshing.value = false
  }
}

function defaultProfileId() {
  const normalize = (value: unknown) => String(value || '')
    .trim()
    .replace(/[^A-Za-z0-9_-]+/g, '_')
    .replace(/^_+|_+$/g, '')
  return normalize(nodeNameDraft.value) || normalize(props.node?.id) || 'node_profile'
}

async function saveNodeProfile() {
  if (!fieldsReady.value || !props.node || profileSaving.value || saving.value) return
  const suggestedId = defaultProfileId()
  const profileId = String(window.prompt('Profile ID (existing ID will be overwritten)', suggestedId) || '').trim()
  if (!profileId) return
  if (!/^[A-Za-z0-9_-]+$/.test(profileId)) {
    showError('Profile ID may contain only letters, numbers, underscores, or hyphens')
    return
  }
  const suggestedName = nodeNameDraft.value.trim() || currentNodeName.value || profileId
  const profileName = String(window.prompt('Profile name', suggestedName) || '').trim() || profileId

  profileSaving.value = true
  profileSaved.value = false
  try {
    const persisted = await persistPendingChanges(false)
    if (!persisted) return
    await props.saveProfile(profileId, profileName)
    emit('saved')
    profileSaved.value = true
    if (profileSavedTimer != null) window.clearTimeout(profileSavedTimer)
    profileSavedTimer = window.setTimeout(() => {
      profileSaved.value = false
      profileSavedTimer = null
    }, 1800)
  } catch (e) {
    showError(e)
  } finally {
    profileSaving.value = false
  }
}

function openProfilePicker() {
  if (!props.node || saving.value || profileSaving.value) return
  profilePickerOpen.value = true
}

async function loadNodeProfile(profile: AgentProfile) {
  if (dirtyCount.value > 0 && !window.confirm(t('nodeUi.replaceProfile'))) {
    return
  }
  saving.value = true
  try {
    const result = await props.loadProfile(profile.id)
    resetDraftFromConfig(result.config.after)
    profilePickerOpen.value = false
    resetNodeNameDraft()
    runtimeEventsRevision.value += 1
    emit('saved')
  } catch (e) {
    showError(e)
  } finally {
    saving.value = false
  }
}

watch(
  templateKey,
  () => {
    refreshError.value = ''
    if (!props.open || !refreshing.value) void loadTemplate()
  },
  { immediate: true },
)

watch(
  () => props.config,
  () => {
    if (saving.value || refreshing.value || dirtyCount.value > 0) return
    resetDraftFromConfig()
  },
)

watch(
  () => schemaContextKey(draftFields.value),
  (contextKey) => {
    const typeId = String(props.node?.type_id || '').trim()
    if (typeId !== 'agent_node' && !PROVIDER_HARNESS_NODE_TYPES.includes(typeId)) return
    // A provider change during an in-flight template request must supersede it.
    // Initial draft hydration is the only loading state that should be ignored.
    if (!props.open || refreshing.value || (loading.value && !dirtyKeys.value.provider_id &&
      !dirtyKeys.value.working_path && !dirtyKeys.value.remote_enabled)) return
    if (!loading.value && contextKey === loadedSchemaContextKey) return
    void loadTemplate(draftFields.value, true)
  },
)

watch(
  () => [props.open, props.node?.id, props.node?.name],
  () => {
    if (saving.value || refreshing.value || nodeNameTouched.value) return
    resetNodeNameDraft()
  },
  { immediate: true },
)

watch(
  () => [props.open, props.node?.id, props.node?.note],
  () => {
    if (saving.value || refreshing.value || noteTouched.value) return
    resetNoteDraft()
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  if (profileSavedTimer != null) window.clearTimeout(profileSavedTimer)
})
</script>

<template>
  <div v-if="open" class="config-backdrop" @click.self="!refreshing && !saving && !profileSaving && emit('close')">
    <section ref="panel" class="config-sheet" role="dialog" aria-modal="true" tabindex="-1" :aria-label="t('mobile.openNodeConfig')">
      <header class="config-sheet-head">
        <div class="config-title-wrap">
          <FormTextInput class="config-title-input" :model-value="nodeNameDraft"
            :aria-label="t('board.nodeName')" :disabled="busy || !!node?.readonly" @update:model-value="setNodeName" />
          <div class="config-subtitle">{{ node?.type_id || '' }}</div>
        </div>
        <DialogCloseButton class="config-close" :aria-label="t('common.close')"
          :disabled="refreshing || saving || profileSaving" @click="emit('close')" />
        <div class="config-head-actions">
          <ActionButton compact :disabled="busy || !node" @click="refreshConfig">
            {{ refreshing ? t('settingsDetail.refreshing') : t('common.refresh') }}
          </ActionButton>
          <ActionButton variant="primary" compact :disabled="!canSave" @click="applyChanges">
            {{ t(saving ? 'nodeUi.saving' : 'nodeUi.save') }}
          </ActionButton>
        </div>
      </header>

      <div class="config-body" :inert="refreshing || saving || profileSaving" :aria-busy="refreshing || saving || profileSaving">
        <p v-if="refreshError" class="config-empty" role="alert">{{ t('nodeUi.configLoadFailed', { detail: appErrorMessage(refreshError) }) }}</p>
        <NodeMemorySettings v-if="node" :key="`memory:${graphId}:${node.id}`" :node-id="node.id" :graph-id="graphId" />
        <details :key="`note:${graphId}:${node?.id}`" class="config-field-group config-note">
          <summary class="config-field-group-summary">{{ t('board.note') }}</summary>
          <div class="config-note-body">
            <ExpandableTextarea
              :model-value="noteDraft"
              :rows="3"
              :title="t('board.note')"
              :aria-label="t('board.note')"
              :placeholder="t('board.notePlaceholder')"
              :disabled="saving || profileSaving || !!node?.readonly"
              @update:model-value="setNote"
            />
            <div class="node-note-hint">{{ t('board.noteHint') }}</div>
          </div>
        </details>

        <details class="config-field-group config-presets">
          <summary class="config-field-group-summary">{{ t('settings.nodePreset') }}</summary>
          <div class="config-preset-actions">
            <ActionButton :disabled="busy || !node" @click="openProfilePicker">{{ t('nodeUi.loadProfile') }}</ActionButton>
            <ActionButton :disabled="busy || !node || !fieldsReady" @click="saveNodeProfile">
              {{ profileSaving ? t('nodeUi.saving') : (profileSaved ? t('nodeUi.saved') : t('nodeUi.saveProfile')) }}
            </ActionButton>
          </div>
        </details>

        <section class="config-fields-section">
          <div v-if="loading" class="config-empty">{{ t('board.loadingConfig') }}</div>
          <div v-else-if="templateError" class="config-empty" role="alert">
            {{ t('nodeUi.configLoadFailed', { detail: appErrorMessage(templateError) }) }}
          </div>
          <div v-else-if="fieldKeys.length === 0" class="config-empty">{{ t('board.noEditableFields') }}</div>
          <NodeConfigFields
            v-if="fieldKeys.length > 0"
            :type-id="node?.type_id || ''"
            :schema="schema"
            :fields="draftFields"
            :reset-key="node?.id || ''"
            :providers="providers"
            :available-tools="availableTools"
            enable-prompt-library
            @ready="fieldsReady = $event"
            @update-field="setField"
            @field-error="showError"
          />
        </section>

        <NodeRuntimeEventsFieldGroup
          :key="`${node?.id || ''}:${runtimeEventsRevision}`"
          v-if="node"
          :node="node"
          :graph-id="graphId"
          @error="showError"
        />

        <NodeCronFieldGroup
          v-if="node?.type_id === 'agent_node'"
          :key="`${graphId}:${node.id}`"
          :node-id="node.id"
          :graph-id="graphId"
          :worker-id="cronWorkerId(config)"
        />

        <section class="output-routes-section">
          <div class="route-head">
            <div class="route-copy">
              <div class="route-title">{{ t('board.outputs') }}</div>
              <div class="route-subtitle">{{ t('board.outputHelp') }}</div>
            </div>
            <ActionButton class="route-add-btn" compact :disabled="!canAddRoute" @click="addRoute">
              {{ routing ? t('nodeUi.saving') : t('nodeUi.add') }}
            </ActionButton>
          </div>

          <div v-if="targetNodes.length === 0" class="route-empty">{{ t('board.noRouteTargets') }}</div>
          <div v-else-if="outputRoutes.length === 0" class="route-empty">{{ t('board.noRoutes') }}</div>
          <div v-else class="route-list">
            <div v-for="route in outputRoutes" :key="route.id" class="route-row">
              <label class="route-target">
                <span>{{ t('board.targetNode') }}</span>
                <FormSelect
                  :model-value="route.targetNodeId"
                  compact
                  :title="targetName(route.targetNodeId)"
                  :disabled="routing"
                  @change="setRouteTarget(route.id, $event)"
                >
                  <option v-for="target in targetNodes" :key="target.id" :value="target.id">
                    {{ target.name || target.id }}
                  </option>
                </FormSelect>
              </label>
              <label>
                <span>{{ t('board.output') }}</span>
                <FormSelect :model-value="route.outputIndex" compact :disabled="routing" @change="setRouteOutput(route.id, $event)">
                  <option v-for="index in portOptions(node?.output_num)" :key="index" :value="index">{{ index }}</option>
                </FormSelect>
              </label>
              <label>
                <span>{{ t('board.input') }}</span>
                <FormSelect :model-value="route.inputIndex" compact :disabled="routing" @change="setRouteInput(route.id, $event)">
                  <option v-for="index in inputOptions(route.targetNodeId)" :key="index" :value="index">{{ index }}</option>
                </FormSelect>
              </label>
              <DangerButton icon :disabled="routing" :aria-label="t('board.removeRoute')" @click="removeRoute(route.id)">×</DangerButton>
            </div>
          </div>
        </section>

      </div>

    </section>
    <MobileNodeProfilePickerSheet
      :open="profilePickerOpen"
      :profiles="availableProfiles"
      @close="profilePickerOpen = false"
      @select="loadNodeProfile"
    />
  </div>
</template>

<style scoped src="./mobileNodeConfig.css" />
