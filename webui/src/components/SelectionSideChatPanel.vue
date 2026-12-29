<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { emitGraph } from '../api'
import { appErrorMessage } from '../appErrorMessage'
import { getNodeSessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { useGlobalState } from '../composables/useGlobalState'
import { useMemoryMessageExport } from '../composables/useMemoryMessageExport'
import { t } from '../i18n'
import { createNodeSession } from '../nodeSessionsApi'
import { supportsNodeSessions } from '../nodeSessionSupport'
import { AgentBoardKey } from './agent-board/context'
import ActionButton from './ActionButton.vue'
import ConversationHistoryFeed from './ConversationHistoryFeed.vue'
import DangerButton from './DangerButton.vue'
import DialogCloseButton from './DialogCloseButton.vue'
import FormSelect from './FormSelect.vue'
import MemorySaveDialog from './MemorySaveDialog.vue'
import SelectionPromptEditor from './SelectionPromptEditor.vue'
import {
  composeSelectionMessage,
  formatCodeQuoteLabel,
  MAX_SIDE_CHAT_WIDTH,
  MIN_SIDE_CHAT_WIDTH,
  NEW_SIDE_CHAT_SESSION,
  normalizeCodeExcerpt,
  readSideChatWidth,
  saveSelectionSendPreference,
  saveSideChatWidth,
  type SelectionCodeQuote,
  type SelectionQuoteKind,
  type SelectionSideChatRequest,
} from './selectionSend'
import { useSelectionSendTargets } from './useSelectionSendTargets'
import { useSideChatFeed } from './useSideChatFeed'

const props = withDefaults(defineProps<{
  request: SelectionSideChatRequest
  docked?: boolean
}>(), {
  docked: false,
})

const emit = defineEmits<{
  close: []
}>()

const board = inject(AgentBoardKey, null)
const { lastError } = useGlobalState()
const report = (message: string) => { lastError.value = message }

const openFlag = ref(true)
const panelWidth = ref(readSideChatWidth())
const resizing = ref(false)
const pendingSelection = ref('')
const pendingKind = ref<SelectionQuoteKind>('text')
const pendingCode = ref<SelectionCodeQuote | undefined>(undefined)
const pendingDefaultPrompt = ref('')
const promptText = ref('')
const followUpText = ref('')
const sending = ref(false)
const sendError = ref('')

const promptEditor = ref<InstanceType<typeof SelectionPromptEditor> | null>(null)
const followUpInput = ref<HTMLTextAreaElement | null>(null)
const historyFeed = ref<InstanceType<typeof ConversationHistoryFeed> | null>(null)

const targets = useSelectionSendTargets({
  open: openFlag,
  sourceGraphId: () => props.request.sourceGraphId,
  sourceNodeId: () => props.request.sourceNodeId,
  board,
})
const {
  projects,
  targetGraphId,
  agents,
  targetNodeId,
  sessions,
  selectedSessionId,
  activeSessionId,
  loadingAgents,
  loadError,
  selectedAgent,
  targetSupportsSessions,
  showProjectPicker,
} = targets

const feed = useSideChatFeed(() => {
  const agent = selectedAgent.value
  if (!targetGraphId.value || !agent) return null
  return {
    graphId: targetGraphId.value,
    nodeId: agent.id,
    typeId: agent.typeId,
    sessionId: activeSessionId.value,
  }
}, report)

const scrollPosition = computed(() => getNodeSessionScrollPosition(
  { graphId: targetGraphId.value || 'default', nodeId: targetNodeId.value || 'side-chat' },
  activeSessionId.value || 'side-chat-live',
  'selection-side-chat',
))

const {
  saveDialogOpen, saveDialogFilename, saveDialogTargetDir, saveDialogError, saveDialogSaving,
  openSaveMessageDialog, confirmSaveMessageDialog, cancelSaveMessageDialog, copyMessage,
} = useMemoryMessageExport(() => targetNodeId.value || '')

const defaultPrompt = computed(() => pendingDefaultPrompt.value || t('memory.selectionSend.defaultPrompt'))
const excerptLabel = computed(() => formatCodeQuoteLabel(pendingCode.value))
const hasSelectionDraft = computed(() => !!pendingSelection.value.trim())
const canSend = computed(() => {
  if (sending.value || loadingAgents.value || !targetGraphId.value || !selectedAgent.value) return false
  return hasSelectionDraft.value ? true : !!followUpText.value.trim()
})

let initialized = false

function focusComposer() {
  if (hasSelectionDraft.value) {
    promptEditor.value?.focusPrompt(true)
  } else {
    followUpInput.value?.focus({ preventScroll: true })
  }
}

watch(() => props.request, async nextRequest => {
  pendingKind.value = nextRequest.kind === 'code' ? 'code' : 'text'
  pendingCode.value = nextRequest.code
  pendingDefaultPrompt.value = nextRequest.defaultPrompt?.trim() || ''
  pendingSelection.value = pendingKind.value === 'code'
    ? normalizeCodeExcerpt(nextRequest.text)
    : nextRequest.text.trim()
  promptText.value = ''
  sendError.value = ''
  if (!initialized) {
    initialized = true
    void targets.initialize()
  }
  await nextTick()
  promptEditor.value?.resetPrompt()
  focusComposer()
}, { immediate: true })

function removeExcerpt() {
  // Keep anything already typed after the excerpt; it becomes a plain follow-up.
  const carried = promptText.value
  pendingSelection.value = ''
  pendingKind.value = 'text'
  pendingCode.value = undefined
  pendingDefaultPrompt.value = ''
  promptText.value = ''
  if (carried.trim()) followUpText.value = carried
  void nextTick(() => {
    const input = followUpInput.value
    if (!input) return
    input.focus({ preventScroll: true })
    const end = input.value.length
    input.setSelectionRange(end, end)
  })
}

function startNewChat() {
  sendError.value = ''
  targets.startNewSession()
  void nextTick(focusComposer)
}

function createTraceId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return `sel-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`
}

async function submitSend() {
  if (!canSend.value || !selectedAgent.value) return
  sending.value = true
  sendError.value = ''
  const graphId = targetGraphId.value
  const agent = selectedAgent.value
  const fromSelection = hasSelectionDraft.value
  const payload = fromSelection
    ? composeSelectionMessage(pendingSelection.value, promptText.value, defaultPrompt.value, {
        kind: pendingKind.value,
        code: pendingCode.value,
      })
    : followUpText.value.trim()
  try {
    let sessionId: string | undefined
    if (supportsNodeSessions(agent.typeId)) {
      if (selectedSessionId.value === NEW_SIDE_CHAT_SESSION) {
        const created = await createNodeSession({ graphId, nodeId: agent.id })
        targets.attachCreatedSession(created)
        sessionId = created.id
      } else {
        sessionId = selectedSessionId.value
      }
    }
    await emitGraph(graphId, agent.id, payload, sessionId, createTraceId())
    saveSelectionSendPreference({ graphId, nodeId: agent.id })
    if (fromSelection) {
      pendingSelection.value = ''
      pendingKind.value = 'text'
      pendingCode.value = undefined
      pendingDefaultPrompt.value = ''
      promptText.value = ''
    } else {
      followUpText.value = ''
    }
    scrollPosition.value.top = undefined
    await nextTick()
    historyFeed.value?.scrollToBottom()
    followUpInput.value?.focus({ preventScroll: true })
  } catch (error) {
    sendError.value = appErrorMessage(error)
  } finally {
    sending.value = false
  }
}

function onFollowUpKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.altKey || event.isComposing) return
  event.preventDefault()
  void submitSend()
}

let dragStartX = 0
let dragStartWidth = 0

function onResizeMove(event: PointerEvent) {
  const delta = dragStartX - event.clientX
  panelWidth.value = Math.max(MIN_SIDE_CHAT_WIDTH, Math.min(MAX_SIDE_CHAT_WIDTH, dragStartWidth + delta))
}

function stopResize() {
  if (!resizing.value) return
  resizing.value = false
  window.removeEventListener('pointermove', onResizeMove)
  window.removeEventListener('pointerup', stopResize)
  window.removeEventListener('pointercancel', stopResize)
  saveSideChatWidth(panelWidth.value)
}

function startResize(event: PointerEvent) {
  event.preventDefault()
  resizing.value = true
  dragStartX = event.clientX
  dragStartWidth = panelWidth.value
  window.addEventListener('pointermove', onResizeMove)
  window.addEventListener('pointerup', stopResize)
  window.addEventListener('pointercancel', stopResize)
}

onBeforeUnmount(() => {
  openFlag.value = false
  targets.cancelPending()
  stopResize()
})
</script>

<template>
  <aside
    class="selection-side-chat chat-appearance"
    :class="{ 'is-docked': docked, 'is-resizing': resizing }"
    :style="{ width: `${panelWidth}px` }"
    :aria-label="t('memory.selectionSend.panelTitle')"
    @pointerdown.stop
    @click.stop
  >
    <div
      class="side-chat-resize-handle"
      role="separator"
      aria-orientation="vertical"
      :aria-label="t('memory.selectionSend.resizePanel')"
      @pointerdown="startResize"
    />

    <header class="side-chat-head">
      <div class="side-chat-title-group">
        <strong class="side-chat-title">{{ selectedAgent?.name || t('memory.selectionSend.panelTitle') }}</strong>
        <span class="side-chat-subtitle">{{ t('memory.selectionSend.panelTitle') }}</span>
      </div>
      <div class="side-chat-head-actions">
        <ActionButton v-if="targetSupportsSessions" compact :disabled="sending" @click="startNewChat">
          {{ t('memory.selectionSend.newChat') }}
        </ActionButton>
        <DialogCloseButton :aria-label="t('memory.selectionSend.closePanel')" @click="emit('close')" />
      </div>
    </header>

    <div class="side-chat-targets">
      <FormSelect
        v-if="showProjectPicker"
        class="side-chat-select"
        :model-value="targetGraphId"
        :disabled="sending"
        :aria-label="t('memory.selectionSend.project')"
        @update:model-value="targets.selectProject"
      >
        <option v-for="project in projects" :key="project.id" :value="project.id">
          {{ project.name || project.id }}
        </option>
      </FormSelect>

      <FormSelect
        class="side-chat-select"
        :model-value="targetNodeId"
        :disabled="sending || loadingAgents || !agents.length"
        :aria-label="t('memory.selectionSend.agent')"
        @update:model-value="targets.selectAgent"
      >
        <option v-if="loadingAgents" value="">{{ t('memory.selectionSend.loadingAgents') }}</option>
        <option v-else-if="!agents.length" value="">{{ t('memory.selectionSend.noAgents') }}</option>
        <option v-for="agent in agents" :key="agent.id" :value="agent.id">
          {{ agent.name }}
        </option>
      </FormSelect>

      <FormSelect
        v-if="targetSupportsSessions"
        v-model="selectedSessionId"
        class="side-chat-select side-chat-session-select"
        :disabled="sending"
        :aria-label="t('memory.selectionSend.session')"
      >
        <option :value="NEW_SIDE_CHAT_SESSION">{{ t('memory.selectionSend.sessionNew') }}</option>
        <option v-for="item in sessions" :key="item.id" :value="item.id">
          {{ item.title || item.id }}
        </option>
      </FormSelect>
    </div>

    <div class="side-chat-body">
      <ConversationHistoryFeed
        v-if="feed.hasBoundChat.value"
        ref="historyFeed"
        :history-ready="!feed.loading.value && !feed.problem.value"
        :scroll-position="scrollPosition"
        :content="{
          messages: feed.messages.value,
          loadTurnDetails: feed.loadTurnDetails,
          markdownPreview: true,
          compact: true,
          nodeId: targetNodeId,
          graphId: targetGraphId,
          canBranch: targetSupportsSessions && !!activeSessionId,
          branchDisabled: sending || targets.branching.value || feed.running.value,
          branchTitle: feed.running.value ? t('memory.branchDisabledWhileProcessing') : t('memory.branchSession'),
          liveMessage: feed.liveMessage.value,
          thinkingMessage: feed.thinkingMessage.value,
          activityMessage: feed.activityMessage.value,
          activityBlocks: feed.activityBlocks.value,
          responseState: feed.responseState.value,
        }"
        @copy="copyMessage"
        @save="openSaveMessageDialog"
        @branch="targets.branchSession(String($event.id || '')).then(ok => { if (ok) { sendError = ''; void nextTick(focusComposer) } }).catch(err => { sendError = appErrorMessage(err) })"
        @delete="feed.deleteMessage"
      >
        <p v-if="feed.loading.value" class="side-chat-note" role="status">{{ t('nodeUi.loading') }}</p>
        <p v-else-if="feed.problem.value" class="side-chat-note side-chat-error" role="alert">{{ feed.problem.value }}</p>
        <p v-else-if="!feed.messages.value.length && !feed.running.value" class="side-chat-note">
          {{ t('memory.selectionSend.emptyState') }}
        </p>
      </ConversationHistoryFeed>
      <div v-else class="side-chat-empty">
        <p class="side-chat-note">{{ t('memory.selectionSend.emptyState') }}</p>
      </div>
    </div>

    <footer class="side-chat-composer">
      <p v-if="loadError" class="side-chat-error" role="alert">{{ loadError }}</p>
      <p v-if="sendError" class="side-chat-error" role="alert">{{ sendError }}</p>

      <template v-if="hasSelectionDraft">
        <SelectionPromptEditor
          ref="promptEditor"
          v-model="promptText"
          :selected-text="pendingSelection"
          :excerpt-kind="pendingKind"
          :excerpt-label="excerptLabel"
          :default-prompt="defaultPrompt"
          :disabled="sending"
          :aria-label="t('memory.selectionSend.messageLabel')"
          @submit="submitSend"
          @remove-excerpt="removeExcerpt"
        />
        <p class="side-chat-hint">{{ t('memory.selectionSend.promptHint', { prompt: defaultPrompt }) }}</p>
      </template>

      <textarea
        v-else
        ref="followUpInput"
        v-model="followUpText"
        class="side-chat-textarea"
        rows="2"
        :disabled="sending"
        :placeholder="t('memory.selectionSend.followUpPlaceholder')"
        @keydown="onFollowUpKeydown"
      />

      <div class="side-chat-composer-bar">
        <div class="side-chat-composer-actions">
          <DangerButton v-if="feed.running.value" compact :disabled="feed.stopping.value" @click="feed.stop">
            {{ feed.stopping.value ? t('nodeUi.stopping') : t('nodeUi.stop') }}
          </DangerButton>
          <ActionButton variant="primary" compact :disabled="!canSend" @click="submitSend">
            {{ sending ? t('memory.selectionSend.sending') : t('memory.selectionSend.send') }}
          </ActionButton>
        </div>
      </div>
    </footer>

    <MemorySaveDialog
      v-model:filename="saveDialogFilename"
      :open="saveDialogOpen"
      :target-dir="saveDialogTargetDir"
      :error="saveDialogError"
      :saving="saveDialogSaving"
      @confirm="confirmSaveMessageDialog"
      @cancel="cancelSaveMessageDialog"
    />
  </aside>
</template>

<style scoped src="./selectionSideChat.css"></style>
