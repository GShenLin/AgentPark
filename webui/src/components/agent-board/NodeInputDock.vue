<script setup lang="ts">
import { computed, inject, ref, watch } from 'vue'
import { composeMessage } from '../../composables/messageAttachments'
import { useMessageAttachments } from '../../composables/useMessageAttachments'
import { useComposerWindowPaste } from '../../composables/useComposerWindowPaste'
import { useGlobalState } from '../../composables/useGlobalState'
import DangerButton from '../DangerButton.vue'
import { AgentBoardKey } from './context'
import { useNodeGoal } from './useNodeGoal'
import NodeMessageComposer from '../NodeMessageComposer.vue'
import { useVoiceComposer } from '../../voice/voiceComposer'
import { workspacePreferences } from '../../workspacePreferences'
import { withSkillSelection } from '../../skillMentions'
import { fileMentionNodeTypes } from '../../fileMentions'
import { beginMessageSend } from '../../messageSendTiming'

const injected = inject(AgentBoardKey, null)
if (!injected) {
  throw new Error('AgentBoard context not found')
}
const ctx = injected
const props = defineProps<{ windowPaste?: boolean; skillSelectionEnabled?: boolean }>()
const composer = ref<InstanceType<typeof NodeMessageComposer> | null>(null)
defineExpose({ focusInput: () => composer.value?.focusInput() })

const {
  lastError,
  nodeEditorInputText,
  nodeEditorAttachments,
  nodeEditorAttachmentDrafts,
  nodeTriggerInputs,
  nodeEditorSelectedSkills,
  nodeEditorSkillDrafts,
} = useGlobalState()

const attachments = useMessageAttachments({
  text: nodeEditorInputText, attachments: nodeEditorAttachments,
  context: () => `${ctx.currentGraphId.value}:${ctx.selectedNodeId.value}`,
  onError: message => { lastError.value = message },
})
const isUploadingFiles = attachments.isUploading
useComposerWindowPaste({
  active: () => !!props.windowPaste && !!ctx.selectedNodeId.value,
  text: nodeEditorInputText,
  paste: attachments.paste,
})
useVoiceComposer(() => ctx.selectedNodeId.value && ctx.currentGraphId.value ? {
  node: ctx.selectedNodeId.value, graph: ctx.currentGraphId.value,
  text: nodeEditorInputText.value, attachments: nodeEditorAttachments.value, uploading: isUploadingFiles.value, locked: sending.value,
} : null, text => { nodeEditorInputText.value = text })
const sending = ref(false)

const selectedNode = computed(() => {
  const id = String(ctx.selectedNodeId.value || '').trim()
  if (!id) return null
  return ctx.nodes.value.find((item) => item.id === id) || null
})

const hasDraftContent = computed(() => !!nodeEditorInputText.value.trim() || nodeEditorAttachments.value.length > 0)
const isNodeRunning = computed(() => (selectedNode.value ? ctx.isNodeRunning(selectedNode.value.id) : false))
const canSend = computed(() => !!selectedNode.value && (!nodeEditorSelectedSkills.value.length || hasDraftContent.value)
  && !(isNodeRunning.value && workspacePreferences.queueSend === 'wait'))
const isStopRequested = computed(() => {
  const id = String(selectedNode.value?.id || '').trim()
  return !!(id && ctx.nodeConfigs.value[id]?._stop_requested)
})
const audioInputEnabled = computed(() => selectedNode.value?.typeId === 'agent_node')
const skillTarget = computed(() => props.skillSelectionEnabled && selectedNode.value && fileMentionNodeTypes.has(selectedNode.value.typeId)
  ? { graphId: ctx.currentGraphId.value || 'default', nodeId: selectedNode.value.id } : null)
const { goalActive, goalEnabled, goalTitle, toggleGoal, persistGoalForSend } = useNodeGoal(ctx, () => selectedNode.value?.id || '')

function resetEditorInput() {
  nodeEditorInputText.value = ''
  nodeEditorAttachments.value = []
  nodeEditorSelectedSkills.value = []
}

function rememberEditorInput(nodeId: string | null | undefined, graphId: string) {
  const id = String(nodeId || '').trim()
  if (!id) return
  nodeTriggerInputs.value = {
    ...nodeTriggerInputs.value,
    [id]: String(nodeEditorInputText.value || ''),
  }
  nodeEditorAttachmentDrafts.value = {
    ...nodeEditorAttachmentDrafts.value,
    [id]: nodeEditorAttachments.value.map((attachment) => ({ ...attachment })),
  }
  nodeEditorSkillDrafts.value = { ...nodeEditorSkillDrafts.value, [skillDraftKey(graphId, id)]: [...nodeEditorSelectedSkills.value] }
}

const skillDraftKey = (graphId: string, nodeId: string) => JSON.stringify([graphId, nodeId])

function loadEditorInput(nodeId: string | null | undefined, graphId: string) {
  const id = String(nodeId || '').trim()
  nodeEditorInputText.value = id ? String(nodeTriggerInputs.value[id] || '') : ''
  nodeEditorSelectedSkills.value = id ? [...(nodeEditorSkillDrafts.value[skillDraftKey(graphId, id)] ?? [])] : []
  nodeEditorAttachments.value = id
    ? (nodeEditorAttachmentDrafts.value[id] || []).map((attachment) => ({ ...attachment }))
    : []
}

function composePayload() {
  const message = composeMessage(nodeEditorInputText.value, nodeEditorAttachments.value, 'node_editor')
  return withSkillSelection(message, skillTarget.value ? nodeEditorSelectedSkills.value : [])
}

async function sendMessage() {
  const nodeId = selectedNode.value?.id
  if (!nodeId || !canSend.value || sending.value || isUploadingFiles.value) return
  const timing = beginMessageSend()
  sending.value = true
  const graphId = ctx.currentGraphId.value || 'default'
  const draftKey = skillDraftKey(graphId, nodeId)
  const signature = () => JSON.stringify([nodeEditorInputText.value, nodeEditorAttachments.value, nodeEditorSelectedSkills.value])
  const submittedDraft = signature()
  const payload = composePayload()
  lastError.value = null
  try {
    if (!isNodeRunning.value) await persistGoalForSend(nodeId, payload)
    await ctx.sendNodeMessage(nodeId, payload, timing)
    if (String(ctx.selectedNodeId.value || '') === nodeId && (ctx.currentGraphId.value || 'default') === graphId) {
      // Only clear the submitted draft; edits made while awaiting acceptance stay.
      if (signature() === submittedDraft) {
        resetEditorInput()
      }
      rememberEditorInput(nodeId, graphId)
    } else if (JSON.stringify([nodeTriggerInputs.value[nodeId] || '', nodeEditorAttachmentDrafts.value[nodeId] || [], nodeEditorSkillDrafts.value[draftKey] || []]) === submittedDraft) {
      nodeTriggerInputs.value = { ...nodeTriggerInputs.value, [nodeId]: '' }
      nodeEditorAttachmentDrafts.value = { ...nodeEditorAttachmentDrafts.value, [nodeId]: [] }
      nodeEditorSkillDrafts.value = { ...nodeEditorSkillDrafts.value, [draftKey]: [] }
    }
  } catch (e: any) {
    timing.mark('failed')
    lastError.value = String(e?.message || e)
  } finally { sending.value = false }
}

function openQueuedSession(sessionId: string) {
  const id = ctx.selectedNodeId.value
  if (id) void ctx.selectAndFocusNode(id, { sessionId, focusViewport: false }).catch(error => {
    lastError.value = error instanceof Error ? error.message : String(error)
  })
}

watch(
  [ctx.selectedNodeId, () => ctx.currentGraphId.value || 'default'],
  ([nodeId, graphId], [prevNodeId, prevGraphId]) => {
    if (nodeId === prevNodeId && graphId === prevGraphId) return
    if (prevGraphId) rememberEditorInput(prevNodeId, prevGraphId)
    loadEditorInput(nodeId, graphId)
  },
  { immediate: true },
)
</script>

<template>
  <NodeMessageComposer
    v-if="selectedNode"
    ref="composer"
    v-model:input-text="nodeEditorInputText"
    v-model:selected-skills="nodeEditorSelectedSkills"
    :target="{ graphId: ctx.currentGraphId.value || 'default', nodeId: selectedNode.id }"
    :skill-target="skillTarget"
    :attachments="nodeEditorAttachments"
    :can-send="canSend"
    :sending="sending"
    :running="isNodeRunning"
    :uploading="isUploadingFiles"
    :voice-enabled="audioInputEnabled"
    :goal-active="goalActive"
    :goal-enabled="goalEnabled"
    :goal-title="goalTitle"
    @drop-input="attachments.drop"
    @paste-input="attachments.paste"
    @remove-attachment="attachments.remove"
    @add-files="attachments.addFiles"
    @toggle-goal="toggleGoal"
    @send="sendMessage"
    @open-session="openQueuedSession"
  >
    <template #stop>
      <DangerButton v-if="isNodeRunning" compact class="stop-btn" @click="ctx.stopNodeWork(selectedNode.id).catch(() => null)">
        {{ isStopRequested ? 'Stopping' : 'Stop' }}
      </DangerButton>
    </template>
  </NodeMessageComposer>
</template>
