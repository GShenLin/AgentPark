<script setup lang="ts">
import type { ClipboardMessage } from '../messageClipboard'
import { computed, provide, ref, watch } from 'vue'
import { sendSessionMessage, type NodeSession, type SessionTarget } from '../nodeSessionsApi'
import { createBrowserUuid } from '../utils/browserId'
import { memoryDeleteDisabled } from '../components/memoryActionPolicy'
import ConversationHistoryFeed from '../components/ConversationHistoryFeed.vue'
import { deleteConversationMessages, type ConversationDeletion } from '../composables/deleteConversationMessages'
import type { SessionScrollPosition } from '../composables/nodeSessionScrollPositions'
import { useNodeSessionChat } from '../composables/useNodeSessionChat'
import ExpandableTextarea from '../components/ExpandableTextarea.vue'
import MessageComposerLayout from '../components/MessageComposerLayout.vue'
import ActionButton from '../components/ActionButton.vue'
import DangerButton from '../components/DangerButton.vue'
import { t } from '../i18n'

const props = defineProps<{ target: SessionTarget; session: NodeSession; active: boolean; scrollPosition: SessionScrollPosition; readOnly?: boolean }>()
defineEmits<{ save: [string]; copy: [ClipboardMessage] }>()
provide(memoryDeleteDisabled, computed(() => !!props.readOnly))
const deleteError = ref('')
const draft = ref('')
const sending = ref(false)
const sendError = ref('')
const queued = ref(false)
let attempt: { text: string; traceId: string } | undefined
const { messages, loading, problem, live, loadTurnDetails, invalidateHistory, refresh, stop, stopping } = useNodeSessionChat(
  props.target, props.session.id, message => { problem.value = message },
)
const activityBlocks = computed(() => live.value?.active_turn_id ? live.value.activity_blocks : undefined)
watch([() => props.session.processing, () => props.session.unread_completion_id], refresh)

function refreshHistory() {
  invalidateHistory()
  refresh()
}

async function deleteMessage(selection: ConversationDeletion) {
  if (props.readOnly || !props.active) return
  deleteError.value = ''
  try {
    const ids = new Set(await deleteConversationMessages(props.target, selection, props.session.id))
    if (!ids.size) return
    messages.value = messages.value.filter(message => !ids.has(message.id ?? ''))
    refreshHistory()
  } catch (error) {
    deleteError.value = error instanceof Error ? error.message : String(error)
  }
}

async function send() {
  const text = draft.value.trim()
  if (props.readOnly || !props.active || props.session.archived || sending.value || !text) return
  sending.value = true
  sendError.value = ''
  queued.value = false
  try {
    if (attempt?.text !== text) attempt = { text, traceId: createBrowserUuid() }
    await sendSessionMessage(props.target, props.session.id, text, attempt.traceId)
    attempt = undefined
    draft.value = ''
    props.scrollPosition.top = undefined
    queued.value = true
    refreshHistory()
  } catch (error) {
    sendError.value = error instanceof Error ? error.message : String(error)
  } finally {
    sending.value = false
  }
}
</script>

<template>
  <div class="history-actions">
    <span v-if="session.archived">{{ t('mobile.archivedSession') }}</span>
    <ActionButton compact :disabled="loading" @click="refreshHistory">{{ t('common.refresh') }}</ActionButton>
  </div>
  <p v-if="deleteError" role="alert">{{ deleteError }}</p>
  <ConversationHistoryFeed :history-ready="active && !loading && !problem" :scroll-position="scrollPosition"
    :content="{ messages, loadTurnDetails, markdownPreview: true, compact: true, nodeId: target.nodeId, graphId: target.graphId, activityBlocks }"
    @save="$emit('save', $event)" @copy="$emit('copy', $event)" @delete="deleteMessage">
    <p v-if="loading" role="status">正在加载会话…</p>
    <p v-else-if="problem" role="alert">{{ problem }}</p>
    <p v-else-if="!messages.length">{{ t('mobile.emptyChat') }}</p>
  </ConversationHistoryFeed>
  <p v-if="readOnly">{{ t('deviceAccess.readOnly') }}</p>
  <form v-else-if="!session.archived" class="session-composer" @submit.prevent="send">
    <p v-if="sendError" role="alert">{{ sendError }}</p>
    <p v-else-if="queued" role="status">{{ t('mobile.messageQueued') }}</p>
    <MessageComposerLayout mobile submit :send-icon="!sending" :send-label="t(sending ? 'mobile.sending' : 'mobile.send')"
      :send-disabled="!active || sending || !draft.trim()">
      <ExpandableTextarea v-model="draft" inline-only :rows="1" min-height="44px" max-height="min(136px, 28dvh)"
        :aria-label="t('mobile.messagePlaceholder')" :placeholder="t('mobile.messagePlaceholder')" :disabled="!active || sending"
        @update:model-value="queued = false; sendError = ''" />
      <template #submit-actions>
        <DangerButton v-if="active && live?.active_turn_id" compact class="stop-node-btn" :disabled="stopping" @click="stop">
          {{ stopping ? t('common.stopping') : t('common.stop') }}
        </DangerButton>
      </template>
    </MessageComposerLayout>
  </form>
</template>

<style scoped>
.history-actions { display: flex; align-items: center; justify-content: space-between; padding: 6px 12px; color: var(--text-secondary); }
.history-actions button { margin-inline-start: auto; }
.session-composer { flex: none; padding: 4px 0 6px; }
.session-composer p { margin: 0 0 6px; font-size: 13px; }
</style>
