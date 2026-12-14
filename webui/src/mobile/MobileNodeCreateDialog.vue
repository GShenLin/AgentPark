<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { getNodeTemplate, type NodeInfo, type ProviderInfo } from '../api'
import ActionButton from '../components/ActionButton.vue'
import NodeConfigFields from '../components/agent-board/NodeConfigFields.vue'
import DialogCloseButton from '../components/DialogCloseButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import { normalizeSchemaFieldValue } from '../composables/nodeSchemaFields'
import { useAgentNodeCreateSchema } from '../composables/useAgentNodeCreateSchema'
import { useProviderDrivenTemplateSchema } from '../composables/useProviderDrivenTemplateSchema'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { t } from '../i18n'
import { nodeTypeName, nodeTypeTitle } from '../i18n/nodeTypePresentation'

const props = defineProps<{
  open: boolean
  nodeTypes: NodeInfo[]
  providers: ProviderInfo[]
  availableTools: string[]
}>()

const emit = defineEmits<{
  close: []
  create: [payload: { typeId: string; nodeName: string; fields: Record<string, unknown> }]
  error: [message: string]
}>()

const loading = ref(false)
const creating = ref(false)
const panel = ref<HTMLElement | null>(null)
useDialogLifecycle(panel, computed(() => props.open), () => {
  if (!creating.value) emit('close')
})
const fieldsReady = ref(true)
const selectedTypeId = ref('')
const selectedNodeName = ref('')
const selectedNodeSchema = ref<Record<string, any>>({})
const selectedNodeFields = ref<Record<string, any>>({})
let requestId = 0

const providersRef = computed(() => props.providers)
const toolsRef = computed(() => props.availableTools)
const fieldKeys = computed(() => Object.keys(selectedNodeSchema.value || {}))
const selectedTypeName = computed(() => {
  const node = props.nodeTypes.find(item => item.id === selectedTypeId.value)
  return node ? nodeTypeTitle(node) : t('board.chooseNodeType')
})

const {
  toolOptions,
  createProviderOptions,
  ensureCreateAgentSelections,
} = useAgentNodeCreateSchema({
  selectedTypeId,
  selectedNodeFields,
  providers: providersRef,
  availableTools: toolsRef,
})
const { loading: providerSchemaLoading } = useProviderDrivenTemplateSchema({
  typeId: selectedTypeId,
  fields: selectedNodeFields,
  schema: selectedNodeSchema,
  onError: showError,
})

function showError(value: unknown) {
  emit('error', String((value as { message?: unknown })?.message || value || '').trim())
}

function setSelectedNodeField(key: string, value: any) {
  selectedNodeFields.value = { ...selectedNodeFields.value, [key]: value }
}

function resetSelection() {
  selectedTypeId.value = ''
  selectedNodeName.value = ''
  selectedNodeSchema.value = {}
  selectedNodeFields.value = {}
}

async function selectNodeType(node: NodeInfo) {
  const typeId = String(node.id || '').trim()
  if (!typeId) return
  loading.value = true
  requestId += 1
  const currentRequest = requestId
  try {
    const template = await getNodeTemplate(typeId)
    if (currentRequest !== requestId) return
    selectedTypeId.value = typeId
    selectedNodeName.value = nodeTypeName({ id: typeId, name: template.name || node.name })
    selectedNodeSchema.value = (template.schema || {}) as Record<string, any>
    selectedNodeFields.value = { ...(template.fields || {}) }
    ensureCreateAgentSelections({ preserveThinking: template.creation_default_fields?.includes('thinking') })
  } catch (e) {
    if (currentRequest === requestId) showError(e)
  } finally {
    if (currentRequest === requestId) loading.value = false
  }
}

async function createNode() {
  const typeId = String(selectedTypeId.value || '').trim()
  if (!fieldsReady.value || !typeId) return
  const fields: Record<string, unknown> = {}
  for (const key of Object.keys(selectedNodeSchema.value || {})) {
    fields[key] = normalizeSchemaFieldValue(selectedNodeSchema.value, key, selectedNodeFields.value[key])
  }
  creating.value = true
  try {
    emit('create', {
      typeId,
      nodeName: selectedNodeName.value,
      fields,
    })
  } finally {
    creating.value = false
  }
}

watch(
  () => props.open,
  (open) => {
    if (!open) resetSelection()
  },
)

watch(
  () => [
    selectedTypeId.value,
    createProviderOptions.value.join('|'),
    toolOptions.value.join('|'),
  ],
  () => {
    ensureCreateAgentSelections()
  },
)
</script>

<template>
  <div v-if="open" class="create-backdrop" @click.self="emit('close')">
    <section ref="panel" class="create-sheet" role="dialog" aria-modal="true" tabindex="-1" :aria-label="t('board.createNode')">
      <header class="create-head">
        <div>
          <div class="create-title">{{ t('board.createNode') }}</div>
          <div class="create-subtitle">{{ selectedTypeName }}</div>
        </div>
        <DialogCloseButton :aria-label="t('common.close')" @click="emit('close')" />
      </header>

      <div class="create-body">
        <div class="node-type-list">
          <button
            v-for="node in nodeTypes"
            :key="node.id"
            class="node-type-btn"
            type="button"
            :class="{ selected: selectedTypeId === node.id }"
            :disabled="loading || creating || !!node.creation_requirement"
            @click="selectNodeType(node)"
          >
            <span class="node-type-name">{{ nodeTypeTitle(node) }}</span>
            <small v-if="node.creation_requirement">{{ t('mobile.requiresAgentRuntime') }}</small>
          </button>
        </div>

        <div v-if="loading" class="create-empty">{{ t('board.loadingSettings') }}</div>
        <template v-else-if="selectedTypeId">
          <label class="field">
            <span class="field-label">{{ t('board.nodeName') }}</span>
            <FormTextInput v-model="selectedNodeName" />
          </label>

          <NodeConfigFields @ready="fieldsReady = $event"
            v-if="fieldKeys.length"
            :type-id="selectedTypeId"
            :schema="selectedNodeSchema"
            :fields="selectedNodeFields"
            :providers="providers"
            :available-tools="availableTools"
            @update-field="setSelectedNodeField"
            @field-error="showError"
          />
        </template>
      </div>

      <footer class="create-actions">
        <ActionButton @click="emit('close')">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" :disabled="!selectedTypeId || loading || creating || !fieldsReady || providerSchemaLoading" @click="createNode">
          {{ creating ? t('common.creating') : t('board.createNode') }}
        </ActionButton>
      </footer>
    </section>
  </div>
</template>

<style scoped>
.create-backdrop {
  position: fixed;
  inset: 0;
  z-index: 50;
  display: flex;
  align-items: flex-end;
  background: var(--ui-dialog-backdrop);
}

.create-sheet {
  --form-control-font-size: var(--mobile-form-control-size);
  width: 100%;
  max-height: min(88vh, 780px);
  display: flex;
  flex-direction: column;
  border: 1px solid var(--ui-dialog-border);
  border-width: 1px 0 0;
  border-radius: var(--ui-dialog-radius) var(--ui-dialog-radius) 0 0;
  background: var(--ui-dialog-background);
  color: var(--ui-dialog-text);
  box-shadow: var(--ui-dialog-shadow);
  font-family: var(--desktop-ui-font);
}

.create-head,
.create-actions {
  flex: 0 0 auto;
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 12px;
}

.create-head {
  justify-content: space-between;
  border-bottom: 1px solid var(--ui-dialog-divider);
}

.create-title {
  color: var(--text-primary);
  font-size: 15px;
  font-weight: 700;
}

.create-subtitle {
  color: var(--text-secondary);
  font-size: 12px;
}

.create-body {
  flex: 1;
  min-height: 0;
  overflow: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
}

.node-type-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(138px, 1fr));
  gap: 8px;
}

.node-type-btn {
  min-height: 44px;
  padding: 9px 10px;
  border-radius: 8px;
  text-align: left;
  display: flex;
  align-items: center;
  border: 1px solid var(--border-light);
  background: var(--bg-secondary);
}

.node-type-btn.selected {
  border-color: rgba(56, 189, 248, 0.62);
  background: rgba(14, 165, 233, 0.2);
}

.node-type-name {
  color: var(--text-primary);
  font-size: 13px;
  font-weight: 400;
  overflow-wrap: anywhere;
}

.field {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.field-label {
  color: var(--text-secondary);
  font-size: 12px;
}

.create-empty {
  padding: 10px;
  color: var(--text-secondary);
  font-size: 13px;
}

.create-actions {
  justify-content: flex-end;
  border-top: 1px solid var(--border-light);
}

</style>
