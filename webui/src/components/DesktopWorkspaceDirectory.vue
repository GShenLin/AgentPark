<script setup lang="ts">
import { computed, nextTick, ref, useId } from 'vue'
import type { GraphInfo, NodeInstanceState } from '../api'
import type { AgentGroup, AgentGroupChat } from '../groups/groupApi'
import { t } from '../i18n'
import { buildDirectoryNodeTree, indexDirectoryGroups } from '../composables/directoryNodeTree'
import { orderDirectoryItems, useDirectoryArrangement, type DirectorySide } from '../composables/useDirectoryArrangement'
import { useDirectoryReorder } from '../composables/useDirectoryReorder'
import { workspaceDirectoryFeatures, type DesktopWorkspacePanelId, type WorkspaceDirectoryFeatureId } from '../workspaceDirectoryFeatures'
import ActionButton from './ActionButton.vue'
import DesktopDirectoryGroupChats from './DesktopDirectoryGroupChats.vue'
import DesktopDirectoryNodeTree from './DesktopDirectoryNodeTree.vue'
import FormTextInput from './FormTextInput.vue'
import ProjectDirectoryMenu from './ProjectDirectoryMenu.vue'
import SelectionButton from './SelectionButton.vue'
import WorkspaceDirectoryIcon from './WorkspaceDirectoryIcon.vue'
import NodeContextMenu from './agent-board/NodeContextMenu.vue'

const props = withDefaults(defineProps<{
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
  nodeUnread?: Record<string, boolean>
  groups?: AgentGroup[]
  groupChats?: AgentGroupChat[]
  activeGroupChatId?: string | null
  activeGroupChatGraphId?: string | null
  arrangementScope: string
  activateNodeBoard: (graphId: string) => Promise<boolean>
  renameNode: (graphId: string, nodeId: string, name: string) => Promise<void>
  renameProject: (graphId: string, name: string) => Promise<void>
  deleteProject: (project: GraphInfo) => Promise<void>
  openProjectFolder: (project: GraphInfo) => Promise<void>
  toggleProjectPrivacy: (project: GraphInfo) => Promise<void>
  clearProjectMemory: (project: GraphInfo) => Promise<void>
  assignNodeToGroup?: (memberId: string, targetId: string, groupName?: string) => Promise<unknown>
  removeNodeFromGroup?: (nodeId: string, groupId?: string) => Promise<unknown>
  setGroupLeader?: (groupId: string, leaderId: string) => Promise<unknown>
  dissolveGroup?: (group: AgentGroup) => Promise<unknown>
  renameGroupChat?: (graphId: string, chat: AgentGroupChat, name: string) => Promise<unknown>
  dissolveGroupChat?: (graphId: string, chat: AgentGroupChat) => Promise<unknown>
}>(), { groups: () => [], groupChats: () => [], activeGroupChatId: null, activeGroupChatGraphId: null, nodeUnread: () => ({}) })

const nodeMenu = ref<InstanceType<typeof NodeContextMenu> | null>(null)
const projectMenu = ref<InstanceType<typeof ProjectDirectoryMenu> | null>(null)
const directory = ref<HTMLElement | null>(null)
const collapsed = ref(false)
const collapsedGroups = ref<Set<string>>(new Set())
const draggingNode = ref<{ graphId: string; id: string; parentGroupId: string | null } | null>(null)
const contextNodeId = ref<string | null>(null)
const contextParentGroupId = ref<string | null>(null)
const directoryId = useId()
const { arrangement, error: arrangementError, move } = useDirectoryArrangement(() => props.arrangementScope)
const nodeKey = (node: { graphId: string; id: string }) => JSON.stringify([node.graphId, node.id])

function parseNodeKey(raw: string): { graphId: string; id: string } | null {
  try {
    const parsed = JSON.parse(raw)
    if (Array.isArray(parsed) && parsed.length === 2 && typeof parsed[0] === 'string' && typeof parsed[1] === 'string') {
      return { graphId: parsed[0], id: parsed[1] }
    }
  } catch { /* ignore malformed sort key */ }
  return null
}

const nodeRows = computed(() => {
  const graphId = props.currentProjectId
  if (!graphId) return []
  const rows = (props.nodes[graphId] ?? []).map(node => {
    const note = (props.nodeNotes[node.id] ?? '').trim().replace(/\s+/g, ' ')
    const working = props.nodeStates[node.id] === 'working'
    const unread = !!props.nodeUnread[node.id]
    const statusLabel = unread ? t('nodeUi.unreadSession') : working ? t('nodeUi.working') : ''
    const label = [node.name, note, statusLabel].filter(Boolean).join(' · ')
    return { ...node, graphId, note, working, unread, label }
  })
  return orderDirectoryItems(rows, arrangement.value.nodes, nodeKey)
})

const groupIndex = computed(() => indexDirectoryGroups(props.groups))
const nodeTree = computed(() => buildDirectoryNodeTree(nodeRows.value, props.groups))
const currentNodeNames = computed(() => Object.fromEntries(nodeRows.value.map(node => [node.id, node.name])))
const draggingMemberRow = computed(() => {
  const dragged = draggingNode.value
  if (!dragged || dragged.graphId !== props.currentProjectId) return false
  return dragged.parentGroupId !== null
})
const contextNodeParentGroup = computed(() => {
  if (!contextParentGroupId.value) return null
  return props.groups.find(group => !group.dissolved && group.id === contextParentGroupId.value) ?? null
})
const contextNodeLedGroup = computed(() => contextNodeId.value ? groupIndex.value.ledGroupByNodeId.get(contextNodeId.value) ?? null : null)
const canPromoteContextNode = computed(() => {
  const parent = contextNodeParentGroup.value
  const id = contextNodeId.value
  if (!props.setGroupLeader || !parent || !id || contextNodeLedGroup.value) return false
  if (parent.leader_id === id) return false
  return true
})

const defaultShortcuts = ['skills', 'presets', 'schedule'] as const satisfies readonly WorkspaceDirectoryFeatureId[]
const shortcuts = computed(() => orderDirectoryItems(defaultShortcuts, arrangement.value.shortcuts, id => id))
const orderedProjects = computed(() => orderDirectoryItems(props.projects, arrangement.value.projects, project => project.id))
type RenameTarget = { kind: 'node' | 'project'; graphId: string; id: string; name: string; parentGroupId?: string | null }
const editingEntry = ref<RenameTarget | null>(null)
const renameInputs = ref<InstanceType<typeof FormTextInput>[]>([])
const nameDraft = ref('')
const renameError = ref('')
const savingName = ref(false)
const emit = defineEmits<{
  openHome: []; openProject: [id: string]; openProjectKnowledge: [project: GraphInfo]
  openNode: [graphId: string, nodeId: string, settings: boolean]; newNode: []
  startGroupChat: [graphId: string, nodeId: string]
  openGroupChat: [graphId: string, chat: AgentGroupChat]
  openFeature: [id: WorkspaceDirectoryFeatureId]; newProject: []
}>()

function toggleGroupExpanded(groupId: string) {
  const next = new Set(collapsedGroups.value)
  if (next.has(groupId)) next.delete(groupId)
  else next.add(groupId)
  collapsedGroups.value = next
}

function allowDropInto(branch: string, sourceKey: string, targetKey: string) {
  if (branch !== 'nodes' || !props.assignNodeToGroup) return false
  const source = parseNodeKey(sourceKey)
  const target = parseNodeKey(targetKey)
  if (!source || !target || source.graphId !== target.graphId || source.id === target.id) return false
  if (groupIndex.value.isMemberOfLeader(source.id, target.id)) return false
  return true
}

function handleDropInto(branch: string, sourceKey: string, targetKey: string) {
  if (branch !== 'nodes' || !props.assignNodeToGroup) return
  const source = parseNodeKey(sourceKey)
  const target = parseNodeKey(targetKey)
  if (!source || !target || source.id === target.id) return
  const targetNode = nodeRows.value.find(item => item.id === target.id)
  void props.assignNodeToGroup(source.id, target.id, targetNode?.name)
}

function handleDropUngroup(branch: string, sourceKey: string, sourceParentGroupId: string | null) {
  if (branch !== 'nodes' || !props.removeNodeFromGroup || !sourceParentGroupId) return
  const source = parseNodeKey(sourceKey)
  if (!source) return
  void props.removeNodeFromGroup(source.id, sourceParentGroupId)
}

function moveRow(
  branch: string,
  from: string,
  to: string,
  side: DirectorySide,
  sourceParentGroupId: string | null,
  destParentGroupId: string | null,
) {
  if (branch === 'nodes') {
    if (sourceParentGroupId && !destParentGroupId) {
      const source = parseNodeKey(from)
      if (source && props.removeNodeFromGroup) {
        void props.removeNodeFromGroup(source.id, sourceParentGroupId)
      }
      return
    }
    if (!sourceParentGroupId && !destParentGroupId) {
      move('nodes', nodeRows.value.map(nodeKey), from, to, side)
    }
  } else if (branch === 'shortcuts') move('shortcuts', shortcuts.value, from, to, side)
  else if (branch === 'projects') move('projects', orderedProjects.value.map(project => project.id), from, to, side)
}

const sort = useDirectoryReorder(directory, {
  enabled: () => props.canManage && !props.busy && !editingEntry.value,
  move: moveRow,
  allowInto: allowDropInto,
  dropInto: handleDropInto,
  dropUngroup: handleDropUngroup,
  onDragState: state => {
    if (state?.branch !== 'nodes') {
      draggingNode.value = null
      return
    }
    const parsed = parseNodeKey(state.key)
    draggingNode.value = parsed ? { ...parsed, parentGroupId: state.parentGroupId } : null
  },
})

function openProjectMenu(event: MouseEvent | KeyboardEvent, id: string) {
  if (!props.canManage || props.busy) return
  const project = props.projects.find(item => item.id === id)
  if (!project) return
  event.preventDefault()
  projectMenu.value?.openAt(event, project)
}

function openNodeContext(
  event: MouseEvent | KeyboardEvent,
  graphId: string,
  node: { id: string; name: string; readonly?: boolean },
  parentGroup: AgentGroup | null = null,
) {
  if (!props.canManage || props.busy || node.readonly) return
  event.preventDefault()
  contextNodeId.value = node.id
  contextParentGroupId.value = parentGroup?.id ?? null
  const bounds = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const point = event instanceof MouseEvent && (event.clientX || event.clientY)
    ? { x: event.clientX, y: event.clientY } : { x: bounds.left, y: bounds.bottom }
  nodeMenu.value?.openAt(point, node.id, { graphId, nodeName: node.name })
}

function runGroupContextAction(closeMenu: () => void, action: () => Promise<unknown> | void) {
  closeMenu()
  void action()
}

function beginNodeRename(nodeId: string, graphId: string, parentGroupId: string | null = null) {
  if (!props.canManage || props.busy) return
  const node = nodeRows.value.find(item => item.graphId === graphId && item.id === nodeId)
  if (!node || node.readonly) return
  void beginRename({ ...node, kind: 'node', parentGroupId })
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
        <div v-if="nodeTree.length" class="directory-node-list">
          <DesktopDirectoryNodeTree
            :entries="nodeTree"
            :node-key="nodeKey"
            :home="home"
            :active-feature="activeFeature"
            :current-project-id="currentProjectId"
            :current-node-id="currentNodeId"
            :group-chat-open="!!activeGroupChatId"
            :busy="busy"
            :can-manage="canManage"
            :editing-entry="editingEntry"
            :name-draft="nameDraft"
            :saving-name="savingName"
            :rename-error="renameError"
            :collapsed-groups="collapsedGroups"
            @toggle-expand="toggleGroupExpanded"
            @open="(graphId, nodeId) => $emit('openNode', graphId, nodeId, false)"
            @rename="beginNodeRename"
            @context="openNodeContext"
            @update:name-draft="nameDraft = $event"
            @rename-keydown="onRenameKeydown"
            @commit-rename="commitRename"
          />
          <div v-if="draggingMemberRow && removeNodeFromGroup" class="directory-ungroup-zone" data-directory-ungroup-zone>
            {{ t('workspace.groupDropOut') }}
          </div>
        </div>
        <DesktopDirectoryGroupChats
          :project-id="currentProjectId"
          :chats="groupChats"
          :active-chat-id="activeGroupChatId"
          :active-chat-graph-id="activeGroupChatGraphId"
          :node-names="currentNodeNames"
          :can-manage="canManage"
          :has-nodes="nodeRows.length > 0"
          :busy="busy"
          :rename-chat="renameGroupChat"
          :dissolve-chat="dissolveGroupChat"
          @open="(graphId, chat) => $emit('openGroupChat', graphId, chat)"
          @start-group-chat="graphId => $emit('startGroupChat', graphId, '')"
        />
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
      @start-group-chat="(graphId, nodeId) => $emit('startGroupChat', graphId, nodeId)">
      <template #default="{ closeMenu }">
        <template v-if="contextNodeId && contextNodeParentGroup">
          <ActionButton
            v-if="canPromoteContextNode"
            variant="menu"
            @click="runGroupContextAction(closeMenu, () => setGroupLeader!(contextNodeParentGroup!.id, contextNodeId!))"
          >
            {{ t('workspace.groupSetLeader') }}
          </ActionButton>
          <ActionButton
            v-if="removeNodeFromGroup"
            variant="menu"
            @click="runGroupContextAction(closeMenu, () => removeNodeFromGroup!(contextNodeId!, contextNodeParentGroup!.id))"
          >
            {{ t('workspace.groupRemoveMember') }}
          </ActionButton>
          <ActionButton
            v-if="dissolveGroup"
            variant="menu"
            @click="runGroupContextAction(closeMenu, () => dissolveGroup!(contextNodeParentGroup!))"
          >
            {{ t('workspace.groupDissolve') }}
          </ActionButton>
        </template>
        <template v-else-if="contextNodeId && contextNodeLedGroup">
          <ActionButton
            v-if="dissolveGroup"
            variant="menu"
            @click="runGroupContextAction(closeMenu, () => dissolveGroup!(contextNodeLedGroup!))"
          >
            {{ t('workspace.groupDissolve') }}
          </ActionButton>
        </template>
      </template>
    </NodeContextMenu>
    <ProjectDirectoryMenu v-if="canManage" ref="projectMenu" :delete-project="deleteProject" :open-folder="openProjectFolder"
      :toggle-privacy="toggleProjectPrivacy" :clear-memory="clearProjectMemory"
      @rename="beginProjectRename" @open-knowledge="$emit('openProjectKnowledge', $event)" />
  </aside>
</template>

<style scoped src="./DesktopWorkspaceDirectory.css"></style>
