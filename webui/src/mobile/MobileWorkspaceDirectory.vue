<script setup lang="ts">
import { computed, ref } from 'vue'
import type { MobileGraph, MobileGraphInstance, MobileNode, NodeInfo } from '../api'
import { t } from '../i18n'
import { useDialogLifecycle } from '../composables/useDialogLifecycle'
import { useTouchLongPress } from '../composables/useTouchLongPress'
import ActionButton from '../components/ActionButton.vue'
import SelectionButton from '../components/SelectionButton.vue'
import WorkspaceDirectoryIcon from '../components/WorkspaceDirectoryIcon.vue'

const open = defineModel<boolean>('open', { required: true })
const props = defineProps<{
  projects: MobileGraphInstance[]
  graph: MobileGraph | null
  nodes: MobileNode[]
  nodeTypes: NodeInfo[]
  nodeId?: string
  canCreateNode: boolean
  canCreateProject: boolean
  canConfigureNode: (node: MobileNode) => boolean
  canManageProjects: boolean
}>()
const emit = defineEmits<{
  project: [MobileGraph]
  node: [MobileNode]
  createNode: []
  createProject: []
  nodeActions: [MobileNode]
  projectActions: [MobileGraph]
}>()
const drawer = ref<HTMLElement | null>(null)
const typeGroups = computed(() => {
  const groups = new Map<string, MobileNode[]>()
  for (const node of props.nodes) {
    const group = groups.get(node.type_id)
    if (group) group.push(node)
    else groups.set(node.type_id, [node])
  }
  return groups
})
const typeNames = computed(() => new Map(props.nodeTypes.map(type => [type.id, type.name])))
useDialogLifecycle(drawer, open, () => { open.value = false })

function openNodeActions(event: Event, node: MobileNode) {
  if (!props.canConfigureNode(node)) return
  event.preventDefault()
  open.value = false
  emit('nodeActions', node)
}

const nodeLongPress = useTouchLongPress<MobileNode>({
  onLongPress(node) {
    if (!props.canConfigureNode(node)) return
    open.value = false
    emit('nodeActions', node)
  },
})

function selectAgent(agent: MobileNode) {
  if (nodeLongPress.consumeSuppressedClick()) return
  emit('node', agent)
  open.value = false
}

function openProjectActions(event: Event, project: MobileGraph) {
  if (!props.canManageProjects) return
  event.preventDefault()
  open.value = false
  emit('projectActions', project)
}

</script>

<template>
  <div v-if="open" class="directory-overlay" @click.self="open = false">
    <aside id="mobile-workspace-directory" ref="drawer" class="directory" tabindex="-1" role="dialog"
      aria-modal="true" :aria-label="t('workspace.directory')">
      <header>
        <h2>{{ t('workspace.directory') }}</h2>
        <ActionButton icon :aria-label="t('common.close')" @click="open = false">×</ActionButton>
      </header>
      <nav :aria-label="t('workspace.directory')">
        <section v-if="graph">
          <h3>{{ t('workspace.nodeManagement') }} <small>{{ graph.name }}</small></h3>
          <SelectionButton v-if="canCreateNode" class="directory-create" @click="open = false; emit('createNode')">
            <span aria-hidden="true">＋</span> {{ t('workspace.newNode') }}
          </SelectionButton>
          <div v-for="[typeId, agents] in typeGroups" :key="typeId" class="directory-group">
            <h4>{{ typeNames.get(typeId) || typeId }}</h4>
            <div v-for="agent in agents" :key="agent.id" class="directory-row">
              <SelectionButton class="directory-select" :active="agent.id === nodeId"
                @click="selectAgent(agent)" @contextmenu="openNodeActions($event, agent)"
                @keydown.shift.f10="openNodeActions($event, agent)"
                @touchstart.passive="nodeLongPress.onTouchStart($event, agent)"
                @touchmove.passive="nodeLongPress.onTouchMove($event)"
                @touchend="nodeLongPress.onTouchEnd"
                @touchcancel="nodeLongPress.onTouchCancel">
                <span :class="['node-state', agent.state]" aria-hidden="true" /><span class="directory-node-name">{{ agent.name || agent.id }}</span><span v-if="agent.has_unread_session" class="session-unread-dot" aria-hidden="true" />
              </SelectionButton>
              <ActionButton v-if="canConfigureNode(agent)" icon class="directory-more" aria-haspopup="dialog"
                :aria-label="t('workspace.itemActions', { name: agent.name || agent.id })"
                @click="openNodeActions($event, agent)">
                <WorkspaceDirectoryIcon kind="settings" />
              </ActionButton>
            </div>
          </div>
        </section>
        <section>
          <h3>{{ t('workspace.projectManagement') }}</h3>
          <SelectionButton v-if="canCreateProject" class="directory-create" @click="open = false; emit('createProject')">
            <span aria-hidden="true">＋</span> {{ t('mobile.newGraph') }}
          </SelectionButton>
          <div v-for="instance in projects" :key="instance.id" class="directory-group">
            <h4 v-if="projects.length > 1">{{ instance.name }}</h4>
            <div v-for="project in instance.graphs" :key="project.id" class="directory-row">
              <SelectionButton class="directory-select" :active="project.id === graph?.id"
                @click="emit('project', project); open = false" @contextmenu="openProjectActions($event, project)"
                @keydown.shift.f10="openProjectActions($event, project)">
                <WorkspaceDirectoryIcon kind="project" /><span>{{ project.name }}</span>
              </SelectionButton>
              <ActionButton v-if="canManageProjects" icon class="directory-more" aria-haspopup="dialog"
                :aria-label="t('workspace.projectSettings', { name: project.name })"
                @click="openProjectActions($event, project)">
                <WorkspaceDirectoryIcon kind="settings" />
              </ActionButton>
            </div>
          </div>
        </section>
      </nav>
    </aside>
  </div>
</template>

<style scoped>
.directory-overlay { position: absolute; z-index: 150; inset: 0; background: var(--ui-dialog-backdrop, #0005); }
.directory {
  width: min(86%, 330px); height: 100%; min-height: 0; display: flex; flex-direction: column;
  padding: env(safe-area-inset-top) 0 env(safe-area-inset-bottom) env(safe-area-inset-left);
  background: var(--bg-secondary); border-inline-end: 1px solid var(--border-light); box-shadow: var(--ui-dialog-shadow);
}
header { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 5px 12px; border-bottom: 1px solid var(--border-subtle); }
header button { width: 44px; min-height: 44px; font-size: 22px; }
h2, h3, h4 { margin: 0; overflow-wrap: anywhere; }
h2 { font-size: 16px; }
nav { overflow: auto; overscroll-behavior: contain; padding: 8px 12px 14px; }
section + section { margin-top: 12px; border-top: 1px solid var(--border-subtle); }
h3 { padding: 10px 6px 5px; font-size: 13px; }
h3 small { display: block; margin-top: 3px; color: var(--text-secondary); font-weight: 400; }
h4 { padding: 6px; color: var(--text-secondary); font-size: 12px; font-weight: 500; }
.directory-group { display: grid; gap: 3px; }
.directory-create, .directory-select { --ui-selection-height: 44px; text-align: start; }
.directory-create { margin-block: 3px; color: var(--text-accent); }
.directory-create span { margin-inline-end: 5px; }
.directory-row { display: flex; align-items: center; gap: 4px; }
.directory-select { flex: 1; min-width: 0; }
.directory-select :deep(.selection-button__label) { display: flex; align-items: center; gap: 7px; width: 100%; min-width: 0; }
.directory-select :deep(.directory-node-name) { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.directory-select :deep(.selection-button__label > span:last-child) { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.session-unread-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; background: #3b82f6; }
.directory-row .directory-more { flex: none; width: 44px; height: 44px; border-color: transparent; background: transparent; font-size: 21px; }
.directory-row .directory-more:hover { background: var(--bg-hover); }
svg { flex: none; width: 17px; height: 17px; }
.node-state { width: 8px; height: 8px; margin: 0 4px; flex: none; border-radius: 50%; background: var(--text-tertiary); }
.node-state.working { background: var(--accent-green); }
</style>
