<script setup lang="ts">
import { appErrorMessage } from '../appErrorMessage'
import { computed, defineAsyncComponent, nextTick, ref, watch } from 'vue'
import {
  getNodeInstanceConfig, setNodeInstanceVisibility, updateNodeInstanceConfig,
  type GraphInfo, type MobileNode, type NodeInstanceConfig,
} from '../api'
import { copyText } from '../clipboard'
import { getNodeInstancePath } from '../nodePathsApi'
import { useNodeRemoval } from '../composables/useNodeRemoval'
import { t } from '../i18n'
import ActionButton from '../components/ActionButton.vue'
import DangerButton from '../components/DangerButton.vue'
import FormTextInput from '../components/FormTextInput.vue'
import MobileActionSheet from '../components/MobileActionSheet.vue'
import NodeProfileSaveDialog from '../components/agent-board/NodeProfileSaveDialog.vue'
import RemoteWorkerPicker from '../components/agent-board/RemoteWorkerPicker.vue'
import StartGroupChatDialog from '../groups/StartGroupChatDialog.vue'
import GroupBoardPanel from '../groups/GroupBoardPanel.vue'
import type { AgentGroupChat } from '../groups/groupApi'
import type { GroupNodeConfig } from '../groups/groupMentions'
import type { RegisteredRemoteWorker } from '../remoteWorkerApi'
const NodeGitDialog = defineAsyncComponent(() => import('../components/git/NodeGitDialog.vue'))
const NodeFolderDialog = defineAsyncComponent(() => import('../components/NodeFolderDialog.vue'))

const props = defineProps<{
  node: MobileNode
  projects: GraphInfo[]
  nodeConfigs?: Record<string, GroupNodeConfig>
  ready: boolean
  rename: (node: MobileNode, name: string) => Promise<void>
  duplicate: (node: MobileNode) => Promise<unknown>
  remove: (node: MobileNode) => Promise<void>
  refresh: () => Promise<void>
}>()
const emit = defineEmits<{ close: []; configure: [MobileNode]; groupChatOpened: [graphId: string, chat: AgentGroupChat] }>()
const view = ref<'menu' | 'rename' | 'profile' | 'remote' | 'group-picker' | 'group-chat' | 'git' | 'folder'>('menu')
const name = computed(() => props.node.name || props.node.id)
const nameDraft = ref(name.value)
const nameInput = ref<InstanceType<typeof FormTextInput> | null>(null)
const config = ref<NodeInstanceConfig | null>(null)
const busy = ref(false)
const error = ref('')
const configError = ref('')
const retryConfig = ref(0)
const groupChat = ref<{ graphId: string; chat: AgentGroupChat } | null>(null)
const { busy: deleting, error: removalError, pending, request, cancel, confirm } = useNodeRemoval({
  target: () => ({ id: props.node.id, graphId: props.node.graph_id, name: name.value }),
  remove: () => props.remove(props.node),
})
const running = computed(() => props.node.state === 'working' || config.value?.state === 'working')

watch([() => props.ready, retryConfig], async ([ready], _, onCleanup) => {
  let active = true
  onCleanup(() => { active = false })
  if (!ready) return
  configError.value = ''
  try {
    const { node } = await getNodeInstanceConfig(props.node.id, props.node.graph_id)
    if (active) config.value = node
  } catch (cause) {
    if (active) configError.value = cause instanceof Error ? cause.message : String(cause)
  }
}, { immediate: true })

function close() {
  if (!busy.value && !deleting.value) emit('close')
}

async function run(action: () => Promise<unknown>) {
  if (busy.value || !props.ready) return
  busy.value = true
  error.value = ''
  try {
    await action()
    emit('close')
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : String(cause)
  } finally {
    busy.value = false
  }
}

async function beginRename() {
  view.value = 'rename'
  error.value = ''
  await nextTick()
  nameInput.value?.focus()
  nameInput.value?.select()
}

function submitRename() {
  const nextName = nameDraft.value.trim()
  if (nextName && nextName !== name.value) void run(() => props.rename(props.node, nextName))
}

function copyPath() {
  return run(async () => {
    const { path } = await getNodeInstancePath(props.node.id, props.node.graph_id)
    await copyText(path)
  })
}

function togglePrivacy() {
  const before = config.value
  if (!before) return
  return run(async () => {
    await setNodeInstanceVisibility(props.node.id, props.node.graph_id, before.private !== true)
    await props.refresh()
  })
}

function changeRemote(fields: Record<string, unknown>, runningMessage: string) {
  return run(async () => {
    const { node } = await getNodeInstanceConfig(props.node.id, props.node.graph_id)
    if (node.state === 'working') throw new Error(t(runningMessage))
    await updateNodeInstanceConfig(props.node.id, { fields }, props.node.graph_id)
    await props.refresh()
  })
}

function connectRemote(worker: RegisteredRemoteWorker, workingPath: string) {
  return changeRemote({ remote_enabled: true, remote_worker_id: worker.worker_id, working_path: workingPath }, 'nodeUi.stopBeforeRemoteChange')
}

function disconnectRemote() {
  return changeRemote({ remote_enabled: false, remote_worker_id: '', working_path: '' }, 'nodeUi.stopBeforeDisconnect')
}

async function deleteNode() {
  if (props.ready && await confirm()) emit('close')
}

function openChat(graphId: string, chat: AgentGroupChat) {
  emit('groupChatOpened', graphId, chat)
  groupChat.value = { graphId, chat }
  view.value = 'group-chat'
}
</script>

<template>
  <MobileActionSheet v-if="view === 'menu' || view === 'rename'" :open="true" :title="name" @update:open="!$event && close()">
    <form v-if="view === 'rename'" class="rename-form" @submit.prevent="submitRename">
      <label>
        {{ t('board.renameNode') }}
        <FormTextInput ref="nameInput" v-model="nameDraft" maxlength="240" required :disabled="busy" />
      </label>
      <ActionButton type="submit" variant="primary" block :disabled="busy || !ready || !nameDraft.trim() || nameDraft.trim() === name">
        {{ t(busy ? 'common.saving' : 'common.save') }}
      </ActionButton>
    </form>
    <div v-else-if="pending" class="deletion">
      <p>{{ t('nodeUi.deleteNodeConfirm', { name: pending.name }) }}</p>
      <div class="confirm-actions">
        <ActionButton :disabled="deleting" @click="cancel">{{ t('common.cancel') }}</ActionButton>
        <DangerButton :disabled="deleting || !ready" @click="deleteNode">
          {{ t(deleting ? 'nodeUi.deletingNode' : 'nodeUi.confirmDeleteNode') }}
        </DangerButton>
      </div>
      <p v-if="removalError" role="alert">{{ appErrorMessage(removalError) }}</p>
    </div>
    <div v-else class="node-actions">
      <ActionButton variant="menu" :disabled="busy || !ready" @click="emit('configure', node)">{{ t('nodeUi.nodeSettings') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="view = 'git'">{{ t('git.openGitView') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="view = 'group-picker'">{{ t('groupChat.start') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="beginRename">{{ t('board.renameNode') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="run(() => duplicate(node))">{{ t('nodeUi.duplicateNode') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="view = 'folder'">{{ t('nodeUi.openNodeFolder') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="copyPath">{{ t('nodeUi.copyNodePath') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready" @click="view = 'profile'">{{ t('nodeUi.saveProfile') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready || running || !config" @click="error = ''; view = 'remote'">{{ t('nodeUi.linkRemote') }}</ActionButton>
      <ActionButton variant="menu" :disabled="busy || !ready || !config" @click="togglePrivacy">
        {{ t(config?.private ? 'nodeUi.setPublic' : 'nodeUi.setPrivate') }}
      </ActionButton>
      <DangerButton class="delete-action" variant="menu" :disabled="busy || !ready" @click="request">{{ t('board.deleteNode') }}</DangerButton>
      <p v-if="configError" role="alert">
        {{ appErrorMessage(configError) }}
        <ActionButton compact :disabled="!ready" @click="retryConfig++">{{ t('nodeUi.retry') }}</ActionButton>
      </p>
    </div>
    <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
  </MobileActionSheet>
  <NodeProfileSaveDialog v-else-if="view === 'profile'" :graph-id="node.graph_id" :node-id="node.id" :node-name="name" @close="close" />
  <RemoteWorkerPicker v-else-if="view === 'remote'" :worker-id="config?.remote_worker_id" :working-path="config?.working_path"
    :operation-pending="busy" :operation-error="error" :connection-ready="ready"
    @select="connectRemote" @disconnect="disconnectRemote" @close="close" />
  <StartGroupChatDialog v-else-if="view === 'group-picker'" :projects="projects" :source-graph-id="node.graph_id" :source-node-id="node.id"
    @open="openChat" @close="close" />
  <GroupBoardPanel v-else-if="groupChat" :group="groupChat.chat" :graph-id="groupChat.graphId" :node-configs="groupChat.graphId === node.graph_id ? nodeConfigs : undefined" :ready="ready" chat-only
    :project-name="projects.find(project => project.id === groupChat?.graphId)?.name" @close="close" />
  <NodeGitDialog v-else-if="view === 'git'" :graph-id="node.graph_id" :node-id="node.id" :node-name="name" @close="close" />
  <NodeFolderDialog v-else-if="view === 'folder'" :graph-id="node.graph_id" :node-id="node.id" :node-name="name" @close="close" />
</template>

<style scoped>
.node-actions, .rename-form, .rename-form label, .deletion { display: grid; gap: 6px; }
.node-actions > button.menu { min-height: 44px; padding: 8px 10px; text-align: start; }
.node-actions .delete-action { margin-top: 4px; border-top: 1px solid var(--border-subtle); border-radius: 0; }
.rename-form input { min-height: 44px; }
.confirm-actions { display: flex; justify-content: flex-end; gap: 8px; }
p { margin: 0; overflow-wrap: anywhere; }
[role='alert'] { color: var(--ui-danger-text); }
</style>
