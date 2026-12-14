<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue'
import type { GraphInfo, NodeInstanceState } from '../api'
import { t } from '../i18n'
import { orderDirectoryItems, useDirectoryArrangement, type DirectorySide } from '../composables/useDirectoryArrangement'
import { useDirectoryReorder } from '../composables/useDirectoryReorder'
import { workspaceDirectoryFeatures, type DesktopWorkspacePanelId, type WorkspaceDirectoryFeatureId } from '../workspaceDirectoryFeatures'
import SelectionButton from './SelectionButton.vue'
import ProcessingSpinner from './ProcessingSpinner.vue'
import FormTextInput from './FormTextInput.vue'
import ProjectDirectoryMenu from './ProjectDirectoryMenu.vue'
import WorkspaceDirectoryIcon from './WorkspaceDirectoryIcon.vue'
import NodeContextMenu from './agent-board/NodeContextMenu.vue'

const props = defineProps<{
  projects: GraphInfo[]
  currentProjectId: string | null
  canManage: boolean
  creatingProject: boolean
  busy: boolean
  home: boolean
  activeFeature?: DesktopWorkspacePanelId
  currentNodeId: string | null
  nodes: Record<string, { id: string; name: string; readonly?: boolean }[]>
  nodeNotes: Record<string, string>
  nodeStates: Record<string, NodeInstanceState>
  arrangementScope: string
  activateNodeBoard: (graphId: string) => Promise<boolean>
  renameNode: (graphId: string, nodeId: string, name: string) => Promise<void>
  renameProject: (graphId: string, name: string) => Promise<void>
  deleteProject: (project: GraphInfo) => Promise<void>
  openProjectFolder: (project: GraphInfo) => Promise<void>
  toggleProjectPrivacy: (project: GraphInfo) => Promise<void>
  clearProjectMemory: (project: GraphInfo) => Promise<void>
}>()
const nodeMenu = ref<InstanceType<typeof NodeContextMenu> | null>(null)
const projectMenu = ref<InstanceType<typeof ProjectDirectoryMenu> | null>(null)
const directory = ref<HTMLElement | null>(null)
const collapsed = ref(false)
const directoryId = useId()
const { arrangement, error: arrangementError, move } = useDirectoryArrangement(() => props.arrangementScope)
const nodeKey = (node: { graphId: string; id: string }) => JSON.stringify([node.graphId, node.id])
const nodeRows = computed(() => {
  const graphId = props.currentProjectId
  if (!graphId) return []
  const rows = (props.nodes[graphId] ?? []).map(node => {
    const note = (props.nodeNotes[node.id] ?? '').trim().replace(/\s+/g, ' ')
    const working = props.nodeStates[node.id] === 'working'
    const label = [node.name, note, working ? t('nodeUi.working') : ''].filter(Boolean).join(' · ')
    return { ...node, graphId, note, working, label }
  })
  return orderDirectoryItems(rows, arrangement.value.nodes, nodeKey)
})
const defaultShortcuts = ['skills', 'presets', 'schedule'] as const satisfies readonly WorkspaceDirectoryFeatureId[]
const shortcuts = computed(() => orderDirectoryItems(defaultShortcuts, arrangement.value.shortcuts, id => id))
const orderedProjects = computed(() => orderDirectoryItems(props.projects, arrangement.value.projects, project => project.id))
type RenameTarget = { kind: 'node' | 'project'; graphId: string; id: string; name: string }
const editingEntry = ref<RenameTarget | null>(null)
const renameInputs = ref<InstanceType<typeof FormTextInput>[]>([])
const nameDraft = ref('')
const renameError = ref('')
const savingName = ref(false)
const emit = defineEmits<{
  openHome: []; openProject: [id: string]; openProjectKnowledge: [project: GraphInfo]
  openNode: [graphId: string, nodeId: string, settings: boolean]; newNode: []
  startGroupChat: [graphId: string, nodeId: string]
  openFeature: [id: WorkspaceDirectoryFeatureId]; newProject: []
}>()

function moveRow(branch: string, from: string, to: string, side: DirectorySide) {
  if (branch === 'nodes') move('nodes', nodeRows.value.map(nodeKey), from, to, side)
  else if (branch === 'shortcuts') move('shortcuts', shortcuts.value, from, to, side)
  else if (branch === 'projects') move('projects', orderedProjects.value.map(project => project.id), from, to, side)
}
const sort = useDirectoryReorder(directory, { enabled: () => props.canManage && !props.busy && !editingEntry.value, move: moveRow })

function openProjectMenu(event: MouseEvent | KeyboardEvent, id: string) {
  if (!props.canManage || props.busy) return
  const project = props.projects.find(item => item.id === id)
  if (!project) return
  event.preventDefault()
  projectMenu.value?.openAt(event, project)
}

function openNodeContext(event: MouseEvent | KeyboardEvent, graphId: string, node: { id: string; name: string; readonly?: boolean }) {
  if (!props.canManage || props.busy || node.readonly) return
  event.preventDefault()
  const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const point = event instanceof MouseEvent && (event.clientX || event.clientY)
    ? { x: event.clientX, y: event.clientY } : { x: bounds.left, y: bounds.bottom }
  nodeMenu.value?.openAt(point, node.id, { graphId, nodeName: node.name })
}

function beginNodeRename(nodeId: string, graphId: string) {
  const node = nodeRows.value.find(item => item.graphId === graphId && item.id === nodeId)
  if (!node || node.readonly) return
  void beginRename({ ...node, kind: 'node' })
}

function beginProjectRename(project: GraphInfo) {
  if (project.editable === false) return
  void beginRename({ kind: 'project', graphId: project.id, id: project.id, name: project.name || project.id })
}

async function beginRename(entry: RenameTarget) {
  if (savingName.value) return
  editingEntry.value = entry
  nameDraft.value = entry.name
  renameError.value = ''
  await nextTick()
  renameInputs.value[0]?.focus()
  renameInputs.value[0]?.select()
}

async function commitRename() {
  const entry = editingEntry.value
  if (!entry || savingName.value) return
  const name = nameDraft.value.trim()
  if (!name || name === entry.name) {
    editingEntry.value = null
    return
  }

  savingName.value = true
  renameError.value = ''
  try {
    if (entry.kind === 'project') await props.renameProject(entry.id, name)
    else await props.renameNode(entry.graphId, entry.id, name)
    editingEntry.value = null
  } catch (error) {
    renameError.value = error instanceof Error ? error.message : String(error)
  } finally {
    savingName.value = false
  }
}

function onRenameKeydown(event: KeyboardEvent) {
  if (event.isComposing || (event.key !== 'Enter' && event.key !== 'Escape')) return
  event.stopPropagation()
  event.preventDefault()
  if (event.key === 'Enter') void commitRename()
  else if (!savingName.value) editingEntry.value = null
}
</script>

<template>
  <aside class="left-sidebar workspace-directory" :class="{ 'is-collapsed': collapsed }">
    <div class="directory-header">
      <SelectionButton v-show="!collapsed" class="directory-link directory-home-link" :active="home && !activeFeature" :disabled="busy" @click="$emit('openHome')">
        {{ t('workspace.home') }}
      </SelectionButton>
      <button type="button" class="directory-toggle" :aria-expanded="!collapsed" :aria-controls="directoryId"
        :aria-label="t(collapsed ? 'workspace.expandDirectory' : 'workspace.collapseDirectory')"
        :title="t(collapsed ? 'workspace.expandDirectory' : 'workspace.collapseDirectory')"
        @click="collapsed = !collapsed">
        <svg viewBox="0 0 20 20" aria-hidden="true"><path :d="collapsed ? 'M8 5l5 5-5 5' : 'M12 5l-5 5 5 5'" /></svg>
      </button>
    </div>
    <nav v-show="!collapsed" :id="directoryId" ref="directory" class="directory-links" :class="{ 'directory-reorder-enabled': canManage && !busy }" :aria-label="t('workspace.directory')"
      @pointerdown.capture="sort.onPointerDown" @click.capture="sort.onClickCapture" @keydown="sort.onKeyDown">
      <section class="directory-nodes">
        <h2>{{ t('workspace.nodeManagement') }}</h2>
        <SelectionButton v-if="canManage" class="directory-link directory-create-action" :disabled="busy" @click="$emit('newNode')">
          <svg class="directory-symbol" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" aria-hidden="true">
            <path d="M8 3.5v9m-4.5-4.5h9" />
          </svg>
          <span class="directory-label">{{ t('workspace.newNode') }}</span>
        </SelectionButton>
        <div v-if="nodeRows.length" class="directory-node-list">
          <div v-for="node in nodeRows" :key="nodeKey(node)" class="directory-node-row"
            data-directory-sort-branch="nodes" :data-directory-sort-key="nodeKey(node)">
            <div v-if="editingEntry?.kind === 'node' && editingEntry.graphId === node.graphId && editingEntry.id === node.id" class="directory-rename-editor">
              <FormTextInput ref="renameInputs" v-model="nameDraft" :readonly="savingName"
                :aria-label="t('board.renameNode')" :aria-invalid="!!renameError" @keydown="onRenameKeydown" @blur="commitRename" />
              <p v-if="renameError" class="directory-error" role="alert">{{ renameError }}</p>
            </div>
            <SelectionButton v-else class="directory-link" :disabled="busy" :stacked="!!node.note"
              :active="!home && !activeFeature && currentProjectId === node.graphId && currentNodeId === node.id"
              :aria-label="node.label"
              :title="canManage && !node.readonly ? `${node.label} · ${t('workspace.nodeSettingsContext')}` : node.label"
              @click="$emit('openNode', node.graphId, node.id, false)"
              @contextmenu="openNodeContext($event, node.graphId, node)"
              @keydown.shift.f10="openNodeContext($event, node.graphId, node)">
              <span class="directory-label">{{ node.name }}</span>
              <ProcessingSpinner v-if="node.working" />
              <template v-if="node.note" #detail>{{ node.note }}</template>
            </SelectionButton>
          </div>
        </div>
      </section>
      <hr v-if="canManage" class="directory-divider" />
      <div v-if="canManage" class="directory-shortcuts">
        <SelectionButton v-for="id in shortcuts" :key="id" class="directory-link" :disabled="busy"
          :active="activeFeature === id" :aria-current="activeFeature === id ? 'page' : undefined"
          data-directory-sort-branch="shortcuts" :data-directory-sort-key="id" @click="emit('openFeature', id)">
          <WorkspaceDirectoryIcon :kind="id" class="directory-symbol" />
          <span class="directory-label">{{ t(workspaceDirectoryFeatures[id].label) }}</span>
        </SelectionButton>
      </div>
      <hr class="directory-divider" />
      <h2>{{ t('workspace.projectManagement') }}</h2>
      <SelectionButton v-if="canManage" class="directory-link directory-create-action"
        :active="creatingProject" :disabled="busy" @click="$emit('newProject')">
        <svg class="directory-symbol" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" aria-hidden="true">
          <path d="M8 3.5v9m-4.5-4.5h9" />
        </svg>
        <span class="directory-label">{{ t('nodeUi.newGraph') }}</span>
      </SelectionButton>
      <div class="directory-project-rows">
        <div v-for="project in orderedProjects" :key="project.id" class="directory-project-row"
          data-directory-sort-branch="projects" :data-directory-sort-key="project.id">
          <div v-if="editingEntry?.kind === 'project' && editingEntry.id === project.id" class="directory-rename-editor">
            <FormTextInput ref="renameInputs" v-model="nameDraft" :readonly="savingName" maxlength="240"
              :aria-label="t('memory.graphName')" :aria-invalid="!!renameError" @keydown="onRenameKeydown" @blur="commitRename" />
            <p v-if="renameError" class="directory-error" role="alert">{{ renameError }}</p>
          </div>
          <SelectionButton v-else class="directory-link" :disabled="busy"
            :active="!home && !activeFeature && !creatingProject && currentProjectId === project.id"
            :aria-current="!home && !activeFeature && !creatingProject && currentProjectId === project.id ? 'page' : undefined"
            :title="project.name || project.id" @click="$emit('openProject', project.id)"
            @contextmenu="openProjectMenu($event, project.id)" @keydown.shift.f10="openProjectMenu($event, project.id)">
            <WorkspaceDirectoryIcon kind="project" class="directory-symbol" />
            <span class="directory-label">{{ project.name || project.id }}</span>
          </SelectionButton>
        </div>
      </div>
      <p v-if="arrangementError" class="directory-error" role="alert">{{ arrangementError }}</p>
    </nav>
    <div v-show="!collapsed" class="directory-footer" :inert="busy"><slot name="footer" /></div>
    <NodeContextMenu v-if="canManage" ref="nodeMenu" :activate-board="activateNodeBoard"
      @open-settings="(nodeId, graphId) => $emit('openNode', graphId, nodeId, true)" @rename="beginNodeRename"
      @start-group-chat="(graphId, nodeId) => $emit('startGroupChat', graphId, nodeId)" />
    <ProjectDirectoryMenu v-if="canManage" ref="projectMenu" :delete-project="deleteProject" :open-folder="openProjectFolder"
      :toggle-privacy="toggleProjectPrivacy" :clear-memory="clearProjectMemory"
      @rename="beginProjectRename" @open-knowledge="$emit('openProjectKnowledge', $event)" />
  </aside>
</template>

<style scoped>
.workspace-directory {
  --ui-selection-font-size: var(--desktop-control-size);
  display: flex;
  flex: none;
  flex-direction: column;
  width: clamp(150px, 18vw, 220px);
  min-width: 0;
  overflow: hidden;
  font-family: var(--desktop-ui-font);
  font-size: var(--desktop-control-size);
  background-color: color-mix(in srgb, var(--theme-panel-file-panel-background-color, var(--bg-secondary)) 72%, transparent);
  background-image: linear-gradient(152deg, color-mix(in srgb, var(--bg-primary) 58%, transparent), transparent 72%),
    var(--theme-panel-file-panel-background-image, none);
  background-size: auto, var(--theme-panel-file-panel-background-size, cover);
  background-position: center, var(--theme-panel-file-panel-background-position, center);
  background-repeat: no-repeat, var(--theme-panel-file-panel-background-repeat, no-repeat);
  background-blend-mode: normal, var(--theme-panel-file-panel-background-blend-mode, normal);
  border: 1px solid var(--theme-panel-file-panel-border-color, var(--border-subtle));
  border-radius: var(--desktop-panel-radius);
  backdrop-filter: blur(16px);
  box-shadow: var(--desktop-soft-edge), var(--desktop-workspace-panel-shadow, var(--desktop-panel-shadow));
}
.directory-links {
  display: flex; flex: 1; flex-direction: column; min-height: 0; padding: 0 12px 12px;
  overflow-y: auto;
}
.directory-header { display: flex; flex: none; align-items: center; gap: 4px; padding: 16px 12px 0; }
.directory-header .directory-home-link { flex: 1; min-width: 0; }
.directory-toggle {
  display: inline-flex; flex: none; align-items: center; justify-content: center;
  width: 28px; height: 28px; padding: 2px; border: 0; border-radius: 6px;
  color: var(--text-secondary); background: transparent; cursor: pointer;
}
.directory-toggle:hover { color: var(--text-primary); background: var(--bg-hover); }
.directory-toggle:focus-visible { outline: 2px solid var(--accent-color, var(--accent-blue)); outline-offset: 2px; }
.directory-toggle svg { width: 18px; height: 18px; fill: none; stroke: currentColor; stroke-width: 1.4; stroke-linecap: round; stroke-linejoin: round; }
.workspace-directory.is-collapsed { width: 40px; align-self: flex-start; border-radius: var(--desktop-control-radius); }
.is-collapsed .directory-header { justify-content: center; padding: 6px; }
.directory-links h2 { margin: 3px 10px 7px; color: var(--text-secondary); font-size: var(--desktop-caption-size); font-weight: 500; }
.directory-node-list, .directory-project-rows, .directory-shortcuts { display: grid; align-content: start; gap: 3px; }
.directory-reorder-enabled [data-directory-sort-key] { touch-action: none; user-select: none; }
.directory-reorder-enabled [data-directory-sort-branch='nodes'] > .directory-link,
.directory-reorder-enabled [data-directory-sort-branch='projects'] > .directory-link { cursor: grab; }
.directory-reorder-enabled [data-directory-dragging] .directory-link { cursor: grabbing; }
.directory-links [data-directory-dragging] { opacity: .6; cursor: grabbing; }
.directory-links [data-directory-drop='before'] { box-shadow: inset 0 2px var(--text-accent, #4269c7); }
.directory-links [data-directory-drop='after'] { box-shadow: inset 0 -2px var(--text-accent, #4269c7); }
.directory-project-rows, .directory-shortcuts { flex: none; }
.directory-nodes { margin-block: 10px 4px; }
.directory-node-list { margin-top: 8px; }
.directory-node-row { display: flex; align-items: center; min-width: 0; gap: 4px; }
.directory-node-row > .directory-link {
  flex: 1; min-width: 0; --ui-selection-height: 31px; --ui-selection-label-weight: 400;
}
.directory-node-row :deep(.selection-button__label) { width: 100%; }
.directory-node-row .directory-label { flex: 1; }
.directory-node-row :deep(.session-spinner) { color: var(--text-secondary); }
.directory-project-row { display: flex; min-width: 0; }
.directory-project-row > .directory-link { flex: 1; min-width: 0; }
.directory-rename-editor { flex: 1; min-width: 0; --ui-control-height: 31px; }
.directory-rename-editor .form-text-input { padding-block: 4px; }
.directory-divider { flex: none; border: 0; border-top: 1px solid var(--border-subtle); margin: 12px 0 10px; }
.directory-error { margin: 6px 10px; font-size: 12px; color: var(--ui-danger-text); overflow-wrap: anywhere; }
.directory-link {
  --ui-selection-radius: var(--desktop-control-radius);
  --ui-selection-height: 37px;
  --ui-selection-text: var(--text-primary);
  --ui-selection-hover-border: transparent;
  --ui-selection-active-background: var(--bg-primary);
  --ui-selection-active-border: var(--border-subtle);
  --ui-selection-active-text: var(--text-primary);
  font-weight: 400;
}
.directory-link :deep(.selection-button__label) { display: flex; align-items: center; gap: 9px; min-width: 0; }
.directory-link:focus:not(:focus-visible) { outline: none; }
.directory-symbol, .directory-symbol svg { display: block; width: 16px; height: 16px; flex: 0 0 16px; }
.directory-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.directory-link.active { font-weight: 500; box-shadow: var(--shadow-sm); }
.directory-link.directory-home-link,
.directory-link.directory-home-link.active { font-weight: 600; }
.directory-create-action {
  --ui-selection-height: 40px;
  --ui-selection-radius: 999px;
  --ui-selection-text: var(--bg-primary);
  --ui-selection-background: var(--text-primary);
  --ui-selection-hover-text: var(--bg-primary);
  --ui-selection-hover-background: color-mix(in srgb, var(--text-primary) 83%, var(--bg-primary));
  --ui-selection-active-text: var(--bg-primary);
  --ui-selection-active-background: var(--text-primary);
  --ui-selection-active-border: transparent;
  --ui-control-focus: var(--bg-primary);
  flex: none; justify-content: center; font-weight: 500;
}
.directory-create-action + .directory-project-rows { margin-top: 14px; }
.directory-footer { display: flex; align-items: center; gap: 4px; flex: none; margin: 0 12px; padding: 8px 0; border-top: 1px solid var(--border-subtle); }
.directory-footer :deep(.personal-trigger) { font-weight: 500; }
@media (prefers-reduced-transparency: reduce) {
  .workspace-directory { background-color: var(--theme-panel-file-panel-background-color, var(--bg-secondary)); }
}
</style>
