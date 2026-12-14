<script setup lang="ts">
import { computed, defineAsyncComponent, inject, nextTick, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  getNodeInstanceConfig,
  setNodeInstanceVisibility, updateNodeInstanceConfig, type NodeInstanceConfig,
} from '../../api'
import { getNodeInstancePath } from '../../nodePathsApi'
import { copyText } from '../../clipboard'
import ActionButton from '../ActionButton.vue'
import DangerButton from '../DangerButton.vue'
import { useNodeRemoval } from '../../composables/useNodeRemoval'
import { t } from '../../i18n'
import { openNodeWindow } from '../../nodeWindow'
import { AgentBoardKey } from './context'
import RemoteWorkerPicker from './RemoteWorkerPicker.vue'
import NodeProfileSaveDialog from './NodeProfileSaveDialog.vue'
import NodeKnowledgeDepositDialog from '../NodeKnowledgeDepositDialog.vue'
import type { RegisteredRemoteWorker } from '../../remoteWorkerApi'
const NodeGitDialog = defineAsyncComponent(() => import('../git/NodeGitDialog.vue'))
const NodeFolderDialog = defineAsyncComponent(() => import('../NodeFolderDialog.vue'))

type MenuTarget = { graphId: string; nodeId: string; nodeName?: string }
const props = defineProps<{ activateBoard?: (graphId: string) => Promise<boolean> }>()
const emit = defineEmits<{ openSettings: [nodeId: string, graphId: string]; rename: [nodeId: string, graphId: string];
  startGroupChat: [graphId: string, nodeId: string] }>()
const injected = inject(AgentBoardKey, null)
if (!injected) {
  throw new Error('AgentBoard context not found')
}
const ctx = injected

const menuEl = ref<HTMLElement | null>(null)
const menuLeft = ref(0)
const menuTop = ref(0)
const target = ref<MenuTarget | null>(null)
const removal = useNodeRemoval({
  target: () => target.value && { id: target.value.nodeId, name: target.value.nodeName || target.value.nodeId, graphId: target.value.graphId },
  remove: ctx.deleteNodeCard,
})
const { busy: deletingNode, pending: pendingRemoval, error: removalError } = removal
const showMenu = computed(() => target.value !== null)
const loadedConfig = ref<NodeInstanceConfig | null>(null)
const loadingConfig = ref(false)
let menuVersion = 0
const duplicatingNode = ref(false)
const copyingNodePath = ref(false)
const openingFolder = ref<'node' | 'work' | null>(null)
const changingPrivacy = ref(false)
const remoteTarget = ref<(MenuTarget & { workerId: string; workingPath: string }) | null>(null)
const profileTarget = ref<{ graphId: string; nodeId: string; nodeName: string } | null>(null)
const gitTarget = ref<{ graphId: string; nodeId: string; nodeName: string } | null>(null)
const folderTarget = ref<{ graphId: string; nodeId: string; nodeName: string; rootPath: string } | null>(null)
const depositNodeId = ref('')
const depositGraphId = ref('')
function depositKnowledge() {
  if (!target.value) return
  depositNodeId.value = target.value.nodeId
  depositGraphId.value = target.value.graphId
  closeMenu()
}
async function refreshDepositedNode() {
  if (depositGraphId.value !== (ctx.currentGraphId.value || 'default')) return
  try { await ctx.refreshNodeConfig(depositNodeId.value) }
  catch (error) { ctx.lastError.value = error instanceof Error ? error.message : String(error) }
}
const openingWindow = ref(false)
const isNodeWindow = !!window.agentParkNodeWindow

async function popOutNode() {
  const node = target.value
  if (!node || openingWindow.value) return
  openingWindow.value = true
  try {
    await openNodeWindow(node.nodeId, node.graphId)
    if (target.value === node) closeMenu()
  } catch (error) {
    ctx.lastError.value = error instanceof Error ? error.message : String(error)
  } finally { openingWindow.value = false }
}
function isOnBoard(node: MenuTarget) {
  return node.graphId === (ctx.currentGraphId.value || 'default')
}

const targetConfig = computed(() => {
  const node = target.value
  return node ? (isOnBoard(node) ? ctx.nodeConfigs.value[node.nodeId] : undefined) || loadedConfig.value : null
})
const targetRunning = computed(() => {
  const node = target.value
  return targetConfig.value?.state === 'working'
    || (!!node && isOnBoard(node) && ctx.nodeRuns.value[node.nodeId]?.status === 'running')
})
const targetRemote = computed(() => targetConfig.value?.remote_enabled === true)
const targetIsPrivate = computed(() => targetConfig.value?.private === true)

function linkRemote() {
  const node = target.value
  if (!node) return
  remoteTarget.value = {
    ...node,
    workerId: String(targetConfig.value?.remote_worker_id || ''),
    workingPath: String(targetConfig.value?.working_path || ''),
  }
  closeMenu()
}

async function changeRemote(node: MenuTarget, fields: Record<string, unknown>, errorMessage: string) {
  try {
    const { node: config } = await getNodeInstanceConfig(node.nodeId, node.graphId)
    if (config.state === 'working' || (isOnBoard(node) && ctx.nodeRuns.value[node.nodeId]?.status === 'running')) {
      throw new Error(t(errorMessage))
    }
    if (isOnBoard(node)) await ctx.setNodeFields(node.nodeId, fields)
    else await updateNodeInstanceConfig(node.nodeId, { fields }, node.graphId)
    if (remoteTarget.value === node) remoteTarget.value = null
    if (target.value === node) closeMenu()
  } catch (error) { ctx.lastError.value = error instanceof Error ? error.message : String(error) }
}

function selectRemote(worker: RegisteredRemoteWorker, workingPath: string) {
  if (remoteTarget.value) void changeRemote(remoteTarget.value, {
    remote_enabled: true, remote_worker_id: worker.worker_id, working_path: workingPath,
  }, 'nodeUi.stopBeforeRemoteChange')
}

function unlinkRemote(node: MenuTarget | null) {
  if (node) void changeRemote(node, { remote_enabled: false, remote_worker_id: '', working_path: '' }, 'nodeUi.stopBeforeDisconnect')
}

const actionBusy = computed(
  () => duplicatingNode.value || copyingNodePath.value || openingFolder.value !== null || changingPrivacy.value || openingWindow.value || !!pendingRemoval.value,
)

function closeMenu() {
  if (deletingNode.value) return
  removal.cancel()
  menuVersion += 1
  target.value = null
  loadedConfig.value = null
  loadingConfig.value = false
}

function requestRemoval() {
  removal.request()
  void nextTick(() => {
    updateMenuPosition()
    menuEl.value?.querySelector<HTMLButtonElement>('.node-menu-cancel-removal')?.focus()
  })
}

function cancelRemoval() {
  removal.cancel()
  void nextTick(() => menuEl.value?.querySelector<HTMLButtonElement>('.node-menu-delete')?.focus())
}

async function confirmRemoval() {
  if (await removal.confirm()) closeMenu()
  else await nextTick(updateMenuPosition)
}

function openSettings() {
  const node = target.value
  closeMenu()
  if (node) emit('openSettings', node.nodeId, node.graphId)
}

function startGroupChat() {
  const node = target.value
  closeMenu()
  if (node) emit('startGroupChat', node.graphId, node.nodeId)
}

function updateMenuPosition() {
  const menu = menuEl.value
  if (!menu) return
  const width = menu.offsetWidth || 180
  const height = menu.offsetHeight || 72
  const margin = 12
  menuLeft.value = Math.max(margin, Math.min(menuLeft.value, window.innerWidth - width - margin))
  menuTop.value = Math.max(margin, Math.min(menuTop.value, window.innerHeight - height - margin))
}

async function copyNodePath() {
  const node = target.value
  if (!node || actionBusy.value) return
  copyingNodePath.value = true
  ctx.lastError.value = null
  try {
    const { path } = await getNodeInstancePath(node.nodeId, node.graphId)
    await copyText(path)
    if (target.value === node) closeMenu()
  } catch (error) {
    ctx.lastError.value = t('nodeUi.copyNodePathFailed', { error: error instanceof Error ? error.message : String(error) })
  } finally {
    copyingNodePath.value = false
  }
}

async function openFolder(kind: 'node' | 'work') {
  const node = target.value
  if (!node || openingFolder.value) return
  openingFolder.value = kind
  ctx.lastError.value = null
  try {
    if (kind === 'node') {
      const { path } = await getNodeInstancePath(node.nodeId, node.graphId)
      const nodeName = node.nodeName || ctx.nodes?.value.find(item => item.id === node.nodeId)?.name || node.nodeId
      folderTarget.value = { graphId: node.graphId, nodeId: node.nodeId, nodeName, rootPath: path }
    } else {
      await ctx.openWorkFolder(node.nodeId)
    }
    if (target.value === node) closeMenu()
  } catch (error) {
    if (kind === 'node') ctx.lastError.value = t('nodeUi.openNodeFolderFailed', {
      error: error instanceof Error ? error.message : String(error),
    })
  } finally {
    openingFolder.value = null
  }
}

function openAt(screenPoint: { x: number; y: number }, nodeId: string, location?: { graphId: string; nodeName: string }) {
  const safeNodeId = String(nodeId || '').trim()
  if (!safeNodeId || deletingNode.value) return
  closeMenu()
  const graphId = location?.graphId || ctx.currentGraphId.value || 'default'
  target.value = { graphId, nodeId: safeNodeId, nodeName: location?.nodeName }
  menuLeft.value = Number(screenPoint?.x ?? 0)
  menuTop.value = Number(screenPoint?.y ?? 0)
  void nextTick(() => {
    updateMenuPosition()
    if (location) menuEl.value?.querySelector<HTMLButtonElement>('button:not(:disabled)')?.focus()
  })
  if (location && !targetConfig.value) void loadConfig(graphId, safeNodeId, menuVersion)
}

async function loadConfig(graphId: string, nodeId: string, version: number) {
  loadingConfig.value = true
  try {
    const { node } = await getNodeInstanceConfig(nodeId, graphId)
    if (menuVersion === version) loadedConfig.value = node
  } catch (error) {
    if (menuVersion === version) ctx.lastError.value = error instanceof Error ? error.message : String(error)
  } finally {
    if (menuVersion === version) loadingConfig.value = false
  }
}

function renameNode() {
  const node = target.value
  if (!node) return
  closeMenu()
  if (props.activateBoard) emit('rename', node.nodeId, node.graphId)
  else ctx.startNodeRename(node.nodeId)
}

async function duplicateNode() {
  const node = target.value
  if (!node || duplicatingNode.value) return
  duplicatingNode.value = true
  try {
    if (!props.activateBoard || await props.activateBoard(node.graphId)) await ctx.duplicateNodeCard(node.nodeId)
    if (target.value === node) closeMenu()
  } catch (error) {
    ctx.lastError.value = error instanceof Error ? error.message : String(error)
  } finally {
    duplicatingNode.value = false
  }
}

function openProfileSave() {
  const node = target.value
  if (!node) return
  const nodeName = node.nodeName || ctx.nodes.value.find(item => item.id === node.nodeId)?.name || node.nodeId
  profileTarget.value = { ...node, nodeName }
  closeMenu()
}

function openGitView() {
  const node = target.value
  if (!node) return
  const nodeName = node.nodeName || ctx.nodes.value.find(item => item.id === node.nodeId)?.name || node.nodeId
  gitTarget.value = { ...node, nodeName }
  closeMenu()
}

async function togglePrivacy() {
  const node = target.value
  if (!node || changingPrivacy.value) return
  changingPrivacy.value = true
  try {
    const makePrivate = !targetIsPrivate.value
    if (isOnBoard(node)) await ctx.setNodePrivacy(node.nodeId, makePrivate)
    else await setNodeInstanceVisibility(node.nodeId, node.graphId, makePrivate)
    if (target.value === node) closeMenu()
  } catch (error) {
    ctx.lastError.value = error instanceof Error ? error.message : String(error)
  } finally {
    changingPrivacy.value = false
  }
}

function onWindowKeyDown(event: KeyboardEvent) {
  if (event.key === 'Escape' && !event.defaultPrevented && showMenu.value) {
    event.preventDefault()
    if (pendingRemoval.value) cancelRemoval()
    else closeMenu()
  }
}

onMounted(() => {
  document.addEventListener('keydown', onWindowKeyDown)
  window.addEventListener('resize', updateMenuPosition)
})

onBeforeUnmount(() => {
  document.removeEventListener('keydown', onWindowKeyDown)
  window.removeEventListener('resize', updateMenuPosition)
})

defineExpose({
  openAt,
  closeMenu,
})
</script>

<template>
  <Teleport to="body">
    <div v-if="showMenu" class="node-menu-overlay" @pointerdown="closeMenu" @contextmenu.prevent="closeMenu">
      <section
        ref="menuEl"
        class="node-menu"
        :style="{ left: `${menuLeft}px`, top: `${menuTop}px` }"
        @pointerdown.stop
        @contextmenu.prevent
      >
        <slot :close-menu="closeMenu" />
        <ActionButton v-if="!isNodeWindow && ctx.canConfigure?.value !== false" variant="menu"
          :disabled="actionBusy" @click="openSettings">{{ t('nodeUi.nodeSettings') }}</ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy" @click="openGitView">
          {{ t('git.openGitView') }}
        </ActionButton>
        <ActionButton v-if="activateBoard" variant="menu" :disabled="actionBusy" @click="startGroupChat">
          {{ t('groupChat.start') }}
        </ActionButton>
        <ActionButton v-if="!isNodeWindow && !activateBoard" variant="menu" :disabled="actionBusy" @click="popOutNode">
          {{ openingWindow ? t('nodeUi.openingAgent') : t('nodeUi.popOut') }}
        </ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy" @click="renameNode">
          {{ t('board.renameNode') }}
        </ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy" @click="duplicateNode">
          {{ t('nodeUi.duplicateNode') }}
        </ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy" @click="openFolder('node')">
          {{ t(openingFolder === 'node' ? 'nodeUi.openingNodeFolder' : 'nodeUi.openNodeFolder') }}
        </ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy" @click="copyNodePath">
          {{ t(copyingNodePath ? 'nodeUi.copyingNodePath' : 'nodeUi.copyNodePath') }}
        </ActionButton>
        <ActionButton v-if="!activateBoard" variant="menu" :disabled="actionBusy" @click="openFolder('work')">
          {{ t(openingFolder === 'work' ? 'nodeUi.openingWorkFolder' : 'nodeUi.openWorkFolder') }}
        </ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy" @click="openProfileSave">{{ t('nodeUi.saveProfile') }}</ActionButton>
        <ActionButton v-if="!activateBoard" variant="menu" :disabled="actionBusy" @click="depositKnowledge">{{ t('nodeUi.depositChatToKnowledge') }}</ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy || targetRunning || (activateBoard && !targetConfig)" @click="linkRemote">{{ t('nodeUi.linkRemote') }}</ActionButton>
        <ActionButton v-if="targetRemote" variant="menu" :disabled="actionBusy || targetRunning" @click="unlinkRemote(target)">{{ t('nodeUi.disconnectRemote') }}</ActionButton>
        <ActionButton variant="menu" :disabled="actionBusy || (activateBoard && !targetConfig)" @click="togglePrivacy">
          <template v-if="loadingConfig">{{ t('common.loading') }}</template>
          <template v-else>
          {{ changingPrivacy ? t('nodeUi.changingVisibility') : (targetIsPrivate ? t('nodeUi.setPublic') : t('nodeUi.setPrivate')) }}
          </template>
        </ActionButton>
        <div v-if="activateBoard" class="node-menu-removal">
          <DangerButton v-if="!pendingRemoval" class="node-menu-delete" variant="menu" :disabled="actionBusy" @click="requestRemoval">
            {{ t('board.deleteNode') }}
          </DangerButton>
          <div v-else class="node-menu-confirm-removal">
            <p>{{ t('nodeUi.deleteNodeConfirm', { name: pendingRemoval.name }) }}</p>
            <div class="node-menu-removal-actions">
              <ActionButton class="node-menu-cancel-removal" compact :disabled="deletingNode" @click="cancelRemoval">{{ t('nodeUi.cancel') }}</ActionButton>
              <DangerButton compact :disabled="deletingNode" @click="confirmRemoval">{{ t(deletingNode ? 'nodeUi.deletingNode' : 'nodeUi.confirmDeleteNode') }}</DangerButton>
            </div>
            <p v-if="removalError" role="alert">{{ removalError }}</p>
          </div>
        </div>
      </section>
    </div>
  </Teleport>
  <NodeProfileSaveDialog v-if="profileTarget" v-bind="profileTarget" @close="profileTarget = null" />
  <NodeGitDialog v-if="gitTarget" v-bind="gitTarget" @close="gitTarget = null" />
  <NodeFolderDialog v-if="folderTarget" v-bind="folderTarget" @close="folderTarget = null" />
  <RemoteWorkerPicker v-if="remoteTarget"
    :worker-id="remoteTarget.workerId" :working-path="remoteTarget.workingPath"
    @close="remoteTarget = null" @select="selectRemote" @disconnect="unlinkRemote(remoteTarget)" />
  <NodeKnowledgeDepositDialog v-if="depositNodeId" :graph-id="depositGraphId" :node-id="depositNodeId"
    @close="depositNodeId = ''" @saved="refreshDepositedNode" />
</template>

<style scoped src="./NodeContextMenu.css"></style>
