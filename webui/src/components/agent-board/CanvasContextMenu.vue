<script setup lang="ts">
import { computed, inject, nextTick, ref, watch } from 'vue'
import { getNodeTemplate, loadGraph, type NodeInfo } from '../../api'
import { useAgentNodeCreateSchema } from '../../composables/useAgentNodeCreateSchema'
import { useProviderDrivenTemplateSchema } from '../../composables/useProviderDrivenTemplateSchema'
import { useGlobalState } from '../../composables/useGlobalState'
import { normalizeSchemaFieldValue } from '../../composables/nodeSchemaFields'
import ActionButton from '../ActionButton.vue'
import ConversationWindow from '../ConversationWindow.vue'
import DialogCloseButton from '../DialogCloseButton.vue'
import ProjectCreateDialog from '../ProjectCreateDialog.vue'
import FormSelect from '../FormSelect.vue'
import FormTextInput from '../FormTextInput.vue'
import { AgentBoardKey } from './context'
import { NodeCreationProjectsKey } from './nodeCreationProjects'
import CanvasNodeCreateChoices from './CanvasNodeCreateChoices.vue'
import NodeConfigFields from './NodeConfigFields.vue'
import { preferredProviderForSupportMode } from './nodeSupportModeGroups'
import { t } from '../../i18n'
import { nodeTypeName } from '../../i18n/nodeTypePresentation'

const injected = inject(AgentBoardKey, null)
if (!injected) {
  throw new Error('AgentBoard context not found')
}
const ctx = injected
const projectContext = inject(NodeCreationProjectsKey, null)
const { providers, availableTools, currentGraphWorkingPath } = useGlobalState()

const searchInputRef = ref<InstanceType<typeof FormTextInput> | null>(null)
const nodeNameInput = ref<InstanceType<typeof FormTextInput> | null>(null)

const showMenu = ref(false)
const menuQuery = ref('')
const createPoint = ref({ x: 0, y: 0 })

const choosingNode = ref(false)
const creatingNode = ref(false)
const showNodeDialog = ref(false)
const fieldsReady = ref(true)
const selectedTypeId = ref('')
const selectedNodeName = ref('')
const selectedNodeSchema = ref<Record<string, any>>({})
const selectedNodeFields = ref<Record<string, any>>({})
const originProjectId = ref('')
const selectedProjectId = ref('')
let requestedProjectId: string | null = null
const projectFolderLoading = ref(false)
const projectError = ref('')
const projectFormOpen = ref(false)
const creatingProject = ref(false)
const projectCreateError = ref<string | null>(null)
const projects = computed(() => projectContext?.projects.value.filter(project => project.editable !== false) ?? [])
const validProjectSelected = computed(() => !projectContext || projects.value.some(project => project.id === selectedProjectId.value))
let followProjectWorkingPath = true
let newProjectFolder: { id: string; path: string } | undefined
const {
  toolOptions,
  createProviderOptions,
  ensureCreateAgentSelections,
} = useAgentNodeCreateSchema({
  selectedTypeId,
  selectedNodeFields,
  providers,
  availableTools,
})
const { loading: providerSchemaLoading } = useProviderDrivenTemplateSchema({
  typeId: selectedTypeId,
  fields: selectedNodeFields,
  schema: selectedNodeSchema,
  onError: (error) => { ctx.lastError.value = String((error as { message?: unknown })?.message || error || '') },
})

const schemaKeys = computed(() => Object.keys(selectedNodeSchema.value || {}))

function closeMenu() {
  showMenu.value = false
  menuQuery.value = ''
}

function closeDialog() {
  if (choosingNode.value || creatingNode.value || projectFormOpen.value) return
  closeMenu()
  showNodeDialog.value = false
}

function setInheritedWorkingPath(path: string) {
  if (followProjectWorkingPath && Object.prototype.hasOwnProperty.call(selectedNodeSchema.value, 'working_path')) {
    selectedNodeFields.value = { ...selectedNodeFields.value, working_path: path }
  }
}

watch(selectedProjectId, async (graphId, _, onCleanup) => {
  projectError.value = ''
  projectFolderLoading.value = false
  if (!projectContext || !graphId) return
  if (newProjectFolder?.id === graphId) {
    setInheritedWorkingPath(newProjectFolder.path)
    newProjectFolder = undefined
    return
  }
  if (graphId === ctx.currentGraphId.value) {
    setInheritedWorkingPath(currentGraphWorkingPath.value)
    return
  }
  let current = true
  onCleanup(() => { current = false })
  projectFolderLoading.value = true
  try {
    const graph = await loadGraph(graphId)
    if (current) setInheritedWorkingPath(graph.working_path || '')
  } catch (error) {
    if (current) projectError.value = error instanceof Error ? error.message : String(error)
  } finally {
    if (current) projectFolderLoading.value = false
  }
})

async function openNodeTemplate(node: NodeInfo, supportMode: string) {
  if (choosingNode.value) return
  choosingNode.value = true
  ctx.lastError.value = null
  try {
    let providerId = preferredProviderForSupportMode(providers.value, supportMode)
    let tpl = await getNodeTemplate(node.id, { providerId: node.id === 'agent_node' ? '' : providerId })
    if (node.id === 'agent_node') {
      const configuredProviderId = String(tpl.fields?.provider_id || '')
      const configuredProvider = providers.value.find(provider => provider.id === configuredProviderId)
      if (configuredProvider && (!supportMode || configuredProvider.supportmode.includes(supportMode))) {
        providerId = configuredProviderId
      } else if (providerId) {
        tpl = await getNodeTemplate(node.id, { providerId })
      }
    }
    const schema = (tpl.schema || {}) as Record<string, any>
    const fields = { ...(tpl.fields || {}) }
    if (providerId && Object.prototype.hasOwnProperty.call(schema, 'provider_id')) {
      fields.provider_id = providerId
    }
    const name = nodeTypeName({ id: node.id, name: tpl.name || node.name })
    if (!projectContext && !Object.keys(schema).length) {
      await ctx.createNodeAtPosition(node.id, name, createPoint.value, fields)
      closeMenu()
      return
    }
    selectedTypeId.value = node.id
    selectedNodeName.value = name
    selectedNodeSchema.value = schema
    selectedNodeFields.value = fields
    followProjectWorkingPath = !fields.working_path
    if (projectContext) {
      selectedProjectId.value = projects.value.find(project => project.id === requestedProjectId)?.id ?? ''
    } else setInheritedWorkingPath(currentGraphWorkingPath.value)
    ensureCreateAgentSelections({ preserveThinking: tpl.creation_default_fields?.includes('thinking') })
    showNodeDialog.value = true
    closeMenu()
    void nextTick(() => nodeNameInput.value?.focus())
  } catch (e: any) {
    ctx.lastError.value = String(e?.message || e)
  } finally {
    choosingNode.value = false
  }
}

function openAt(boardPoint: { x: number; y: number }, projectId: string | null) {
  if (choosingNode.value || showNodeDialog.value) return
  createPoint.value = {
    x: Number(boardPoint?.x ?? 0),
    y: Number(boardPoint?.y ?? 0),
  }
  showMenu.value = true
  menuQuery.value = ''
  requestedProjectId = projectId
  if (projectContext) originProjectId.value = ctx.currentGraphId.value || ''
  selectedProjectId.value = ''
  projectError.value = ''
  newProjectFolder = undefined
  void nextTick(() => {
    searchInputRef.value?.focus()
    searchInputRef.value?.select()
  })
}

function setSelectedNodeField(key: string, value: any) {
  if (key === 'working_path') followProjectWorkingPath = false
  selectedNodeFields.value = { ...selectedNodeFields.value, [key]: value }
}

function openProjectForm() {
  projectCreateError.value = null
  projectFormOpen.value = true
}

async function createProject(name: string, folder: string) {
  if (!projectContext || creatingProject.value) return
  creatingProject.value = true
  projectCreateError.value = null
  try {
    const project = await projectContext.create(name, folder)
    newProjectFolder = { id: project.id, path: project.working_path || '' }
    selectedProjectId.value = project.id
    projectFormOpen.value = false
  } catch (error) {
    projectCreateError.value = error instanceof Error ? error.message : String(error)
  } finally {
    creatingProject.value = false
  }
}

function showFieldError(message: string) {
  ctx.lastError.value = String(message || '').trim() || null
}

async function confirmCreateNode() {
  if (!fieldsReady.value || !selectedTypeId.value || creatingNode.value || !validProjectSelected.value || projectFolderLoading.value || projectError.value) return
  creatingNode.value = true
  ctx.lastError.value = null
  try {
    const fields: Record<string, unknown> = {}
    for (const key of schemaKeys.value) {
      fields[key] = normalizeSchemaFieldValue(selectedNodeSchema.value, key, selectedNodeFields.value[key])
    }
    const graphId = selectedProjectId.value
    if (projectContext && ctx.currentGraphId.value !== graphId && !await projectContext.activate(graphId)) {
      throw new Error(t('workspace.nodeProjectUnavailable'))
    }
    if (projectContext && ctx.currentGraphId.value !== graphId) throw new Error(t('workspace.nodeProjectUnavailable'))
    if (projectContext && graphId !== originProjectId.value) {
      await ctx.createNodeFromPalette(selectedTypeId.value, selectedNodeName.value, fields)
    } else {
      await ctx.createNodeAtPosition(selectedTypeId.value, selectedNodeName.value, createPoint.value, fields)
    }
    showNodeDialog.value = false
  } catch (e: any) {
    ctx.lastError.value = String(e?.message || e)
  } finally {
    creatingNode.value = false
  }
}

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

defineExpose({
  openAt,
  closeMenu,
})
</script>

<template>
  <ConversationWindow v-if="showMenu || showNodeDialog" size="form" class="node-create-dialog"
    :label="t('board.createNode')" @close="closeDialog">
    <header class="node-create-head">
      <div>
        <h3>{{ t(showMenu ? 'board.createNode' : 'nodeUi.nodeSettings') }}</h3>
        <p v-if="showMenu">{{ t('board.createPosition', { x: Math.round(createPoint.x), y: Math.round(createPoint.y) }) }}</p>
      </div>
      <DialogCloseButton :aria-label="t('common.close')" @click="closeDialog" />
    </header>

    <div v-if="showMenu" class="node-create-body node-create-picker">
      <FormTextInput ref="searchInputRef" v-model="menuQuery" class="node-create-search" compact
        :placeholder="t('board.searchNodeChoices')" :aria-label="t('board.searchNodeChoices')" />
      <CanvasNodeCreateChoices :query="menuQuery" :nodes="ctx.availableNodes.value" :choosing-node="choosingNode"
        @select-node="openNodeTemplate" />
    </div>

    <template v-else>
      <div class="node-create-body">
        <label class="node-create-name">
          <span>{{ t('board.nodeName') }}</span>
          <FormTextInput ref="nodeNameInput" v-model="selectedNodeName" />
        </label>
        <div v-if="projectContext" class="node-create-project">
          <label>
            <span>{{ t('workspace.nodeProject') }}</span>
            <FormSelect v-model="selectedProjectId" :disabled="creatingNode" required>
              <option value="" disabled>{{ t('workspace.chooseNodeProject') }}</option>
              <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name || project.id }}</option>
            </FormSelect>
          </label>
          <ActionButton :disabled="creatingNode" @click="openProjectForm">{{ t('nodeUi.newGraph') }}</ActionButton>
        </div>
        <p v-if="projectError" class="node-create-project-error" role="alert">{{ projectError }}</p>
        <NodeConfigFields @ready="fieldsReady = $event" :type-id="selectedTypeId" :schema="selectedNodeSchema" :fields="selectedNodeFields"
          :providers="providers" :available-tools="availableTools"
          @update-field="setSelectedNodeField" @field-error="showFieldError" />
      </div>
      <footer class="node-create-actions">
        <ActionButton :disabled="creatingNode" @click="closeDialog">{{ t('common.cancel') }}</ActionButton>
        <ActionButton variant="primary" :disabled="creatingNode || !fieldsReady || providerSchemaLoading || !validProjectSelected || projectFolderLoading || !!projectError"
          @click="confirmCreateNode">
          {{ creatingNode ? t('common.creating') : t('board.createNode') }}
        </ActionButton>
      </footer>
    </template>
  </ConversationWindow>
  <ProjectCreateDialog v-if="projectFormOpen" folder-optional :busy="creatingProject" :error="projectCreateError"
    @create="createProject" @cancel="projectFormOpen = false" />
</template>

<style scoped>
.node-create-head,
.node-create-actions {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 20px;
  background: var(--desktop-chrome);
}
.node-create-head { border-bottom: 1px solid var(--border-subtle); }
.node-create-head h3 { margin: 0; font-size: var(--desktop-title-size); font-weight: var(--desktop-title-weight); }
.node-create-head p, .node-create-name span, .node-create-project label span { color: var(--text-secondary); font-size: 12px; }
.node-create-head p { margin: 3px 0 0; }
.node-create-body { flex: 1; min-height: 0; overflow: auto; padding: 16px 20px; }
.node-create-picker { display: flex; flex-direction: column; gap: 10px; overflow: hidden; }
.node-create-search { flex: none; }
.node-create-name, .node-create-project { margin-bottom: 10px; }
.node-create-name, .node-create-project label { display: grid; gap: 6px; min-width: 0; }
.node-create-project { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: end; gap: 8px; }
.node-create-project-error { margin: 0 0 10px; color: var(--text-error); font-size: 12px; }
.node-create-actions { justify-content: flex-end; border-top: 1px solid var(--border-subtle); }
</style>
