<script setup lang="ts">
import { appErrorMessage } from '../../appErrorMessage'
import { computed, nextTick, onMounted, onScopeDispose, ref, toRef } from 'vue'
import { ApiHttpError } from '../../api'
import { useAutosizeTextarea } from '../../composables/useAutosizeTextarea'
import { chatTitle, deviceChatApi, type ChatDirectory, type ChatDraft, type ChatHistory, type ChatMessage } from '../../deviceChatApi'
import ActionButton from '../ActionButton.vue'
import ConversationHeader from '../ConversationHeader.vue'
import ConversationComposerDock from '../ConversationComposerDock.vue'
import DeviceChatRoomSettings from './DeviceChatRoomSettings.vue'
import DeviceChatMessage from './DeviceChatMessage.vue'
import { useDeviceChatDraft, type DeviceChatDraftSnapshot } from './deviceChatDraft'
import { refreshOlderMessages, type LocalMessage } from './deviceChatHistory'
import { appendChatFiles, chatFileSize, uploadChatFiles } from './deviceChatFiles'

const props = defineProps<{ roomId: string; active: boolean; compact: boolean; directory: ChatDirectory | null }>()
const emit = defineEmits<{ backToList: []; close: []; read: [] }>()
const controller = new AbortController()
const api = deviceChatApi(undefined, controller.signal)
const directory = toRef(props, 'directory')
const history = ref<ChatHistory | null>(null)
const managingGroup = defineModel<boolean>('managingGroup', { default: false })
const feed = ref<HTMLElement | null>(null)
const older = ref<ChatMessage[]>([])
const olderCursor = ref<number | null>(null)
const paging = ref(false)
const { text, problem: draftProblem, clearSentDraft, snapshot: captureDraft } = useDeviceChatDraft(
  () => directory.value?.me, () => props.roomId,
)
const composer = ref<HTMLTextAreaElement | null>(null)
useAutosizeTextarea(composer, text)
const files = ref<File[]>([])
const picker = ref<HTMLInputElement | null>(null)
const fileError = ref('')
const sending = ref(false)
const error = ref('')
const sendError = ref('')
const pendingSend = ref<{ room: string; revision: number; draft: ChatDraft; files: File[]; preview: LocalMessage;
  textDraft: DeviceChatDraftSnapshot } | null>(null)
const awaitingHistory = ref<LocalMessage[]>([])
const uploaded = ref(0)
const cancelling = ref(false)
const cancelError = ref('')
const recallError = ref('')
const recalling = ref(new Set<string>())
let uploadController: AbortController | null = null
const uploadTotal = computed(() => pendingSend.value?.files.reduce((sum, file) => sum + file.size, 0) ?? 0)
let timer: ReturnType<typeof setTimeout>
let refreshing = false
let refreshAgain = false
let readThrough = 0
let acknowledged = 0
const storedMessages = computed(() => [...older.value, ...(history.value?.messages || [])])
const storedIds = computed(() => new Set(storedMessages.value
  .filter(message => message.sender === directory.value?.me).map(message => message.id)))
const messages = computed(() => {
  const local = [...awaitingHistory.value]
  if (pendingSend.value) local.push(pendingSend.value.preview)
  return [...storedMessages.value, ...local.filter(message => !storedIds.value.has(message.id))]
})
const latestIncoming = computed(() => {
  const me = directory.value?.me
  return me ? storedMessages.value.reduce((seq, message) => message.sender !== me ? message.seq : seq, 0) : 0
})
const canSend = computed(() => directory.value && history.value?.room.members.includes(directory.value.me))
const canEdit = computed(() => canSend.value && !sending.value && !cancelling.value && !pendingSend.value)
const label = computed(() => history.value ? chatTitle(directory.value, history.value.room) : '设备消息')
const cursor = computed(() => older.value.length ? olderCursor.value : history.value?.next_before)
const report = (e: unknown) => String((e as Error).message || e)

function atBottom() {
  return !feed.value || feed.value.scrollHeight - feed.value.scrollTop - feed.value.clientHeight < 40
}

function scrollToLatest() {
  if (feed.value) feed.value.scrollTop = feed.value.scrollHeight
}

async function markRead() {
  const room = history.value?.room.id
  if (!props.active || !room || document.hidden || !document.hasFocus() || managingGroup.value || !feed.value?.clientHeight || !atBottom()) return
  const through = latestIncoming.value
  if (through <= Math.max(readThrough, acknowledged)) return
  readThrough = through
  try {
    await api.read(room, through)
    acknowledged = Math.max(acknowledged, through)
    emit('read')
  } catch (e) {
    if (!controller.signal.aborted) error.value = report(e)
  } finally {
    if (readThrough === through) readThrough = 0
  }
}

async function refresh() {
  if (controller.signal.aborted) return
  if (refreshing) { refreshAgain = true; return }
  if (paging.value) { timer = setTimeout(refresh, 2000); return }
  clearTimeout(timer)
  refreshing = true
  let retry = true
  try {
    const current = await api.history(props.roomId)
    const follow = !history.value || atBottom()
    if (older.value.length && history.value && current.recall_version !== history.value.recall_version) {
      const result = await refreshOlderMessages(api, props.roomId, current, older.value[0]!.seq)
      older.value = result.messages
      olderCursor.value = result.next_before
    } else if (older.value.length && history.value) {
      const first = current.messages[0]?.seq
      if (first) older.value = [...older.value, ...history.value.messages.filter(message => message.seq < first)]
    }
    history.value = current
    if (awaitingHistory.value.length) {
      awaitingHistory.value = awaitingHistory.value.filter(message => !storedIds.value.has(message.id))
    }
    if (pendingSend.value && sendError.value && storedIds.value.has(pendingSend.value.draft.id)) finishSend()
    error.value = ''
    await nextTick()
    if (follow) scrollToLatest()
    void markRead()
  } catch (e) {
    if (!controller.signal.aborted && e instanceof ApiHttpError && e.status === 404) {
      retry = false
      emit('backToList')
      return
    }
    if (!controller.signal.aborted) error.value = report(e)
  } finally {
    refreshing = false
    if (retry && !controller.signal.aborted) timer = setTimeout(refresh, refreshAgain ? 0 : 2000)
    refreshAgain = false
  }
}

async function loadOlder() {
  const room = history.value?.room.id
  const before = cursor.value
  if (!room || !before || paging.value || refreshing) return
  paging.value = true
  try {
    const result = await api.history(room, before)
    if (result.recall_version !== history.value?.recall_version) {
      void refresh()
      return
    }
    if (!feed.value) return
    const oldHeight = feed.value.scrollHeight
    older.value = [...result.messages, ...older.value]
    olderCursor.value = result.next_before
    await nextTick()
    if (feed.value) feed.value.scrollTop += feed.value.scrollHeight - oldHeight
  } catch (e) {
    if (!controller.signal.aborted) error.value = report(e)
  } finally { paging.value = false }
}

function finishSend() {
  if (pendingSend.value) clearSentDraft(pendingSend.value.textDraft)
  files.value = []
  pendingSend.value = null
  sendError.value = ''
}

async function send() {
  if (sending.value || cancelling.value) return
  sending.value = true
  sendError.value = ''
  try {
    if (!pendingSend.value) {
      const room = history.value?.room
      const sender = directory.value?.me
      const textDraft = captureDraft()
      const body = textDraft.text.trim()
      if (!room || !sender || (!body && !files.value.length) || !canSend.value) return
      fileError.value = ''
      const id = Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('')
      const selected = [...files.value]
      const attachments = selected.map(({ name, size }) => ({ name, size }))
      const draft = { id, text: body || null, attachments }
      uploaded.value = 0
      pendingSend.value = {
        room: room.id, revision: room.revision, draft, files: selected, textDraft,
        preview: { ...draft, seq: null, sender, received: Date.now(), state: 'sending' },
      }
      void nextTick(scrollToLatest)
    }
    const message = pendingSend.value
    message.preview.state = 'sending'
    if (props.active && !managingGroup.value && canSend.value) composer.value?.focus({ preventScroll: true })
    const transfer = new AbortController()
    uploadController = transfer
    await uploadChatFiles(api, message.room, message.draft.id, message.files, transfer.signal, bytes => { uploaded.value = bytes })
    if (transfer.signal.aborted) return
    await api.send(message.room, message.revision, message.draft, transfer.signal)
    if (transfer.signal.aborted) return
    if (!storedIds.value.has(message.draft.id)) {
      message.preview.state = 'queued'
      awaitingHistory.value.push(message.preview)
    }
    finishSend()
    void refresh()
  } catch (e) {
    if (!controller.signal.aborted && !uploadController?.signal.aborted) {
      const pending = pendingSend.value
      if (!pending) fileError.value = report(e)
      else if (storedIds.value.has(pending.draft.id)) finishSend()
      else {
        pending.preview.state = 'failed'
        sendError.value = report(e)
      }
    }
  } finally { uploadController = null; sending.value = false }
}

async function cancelTransfer(room: string, id: string, upload = false) {
  if (cancelling.value) return
  cancelling.value = true
  cancelError.value = ''
  if (upload) uploadController?.abort()
  try {
    await api.cancel(room, id)
    if (upload) { pendingSend.value = null; sendError.value = '' }
  } catch (e) {
    if (!controller.signal.aborted) cancelError.value = report(e)
  } finally { cancelling.value = false }
}

async function recallMessage(id: string) {
  if (recalling.value.has(id)) return
  recalling.value.add(id)
  recallError.value = ''
  try {
    await api.recall(props.roomId, id)
    await refresh()
  } catch (e) {
    if (!controller.signal.aborted) recallError.value = report(e)
  } finally { recalling.value.delete(id) }
}

function addFiles(added: File[]) {
  if (!canEdit.value || !added.length) return
  try { files.value = appendChatFiles(files.value, added); fileError.value = '' }
  catch (e) { fileError.value = report(e) }
}

function chooseFiles(event: Event) {
  const input = event.target as HTMLInputElement
  addFiles(Array.from(input.files ?? []))
  input.value = ''
}

function paste(event: ClipboardEvent) {
  const images = Array.from(event.clipboardData?.files ?? []).filter(file => file.type.startsWith('image/'))
  if (!images.length) return
  event.preventDefault()
  addFiles(images)
}

function dragOver(event: DragEvent) {
  if (!event.dataTransfer?.types.includes('Files')) return
  event.preventDefault()
  event.stopPropagation()
  event.dataTransfer.dropEffect = !managingGroup.value && canEdit.value ? 'copy' : 'none'
}

function drop(event: DragEvent) {
  const dropped = Array.from(event.dataTransfer?.files ?? [])
  if (!dropped.length) return
  event.preventDefault()
  event.stopPropagation()
  if (!managingGroup.value) addFiles(dropped)
}

function enter(event: KeyboardEvent) {
  if (event.shiftKey || event.isComposing) return
  event.preventDefault()
  void send()
}

function closeGroupManagement() {
  managingGroup.value = false
  void refresh()
}

onMounted(() => {
  document.addEventListener('visibilitychange', markRead)
  window.addEventListener('focus', markRead)
  void refresh()
})
onScopeDispose(() => {
  controller.abort()
  uploadController?.abort()
  clearTimeout(timer)
  document.removeEventListener('visibilitychange', markRead)
  window.removeEventListener('focus', markRead)
})
</script>

<template>
  <section class="device-chat-conversation chat-appearance" :class="{ 'is-compact': compact }" @pointerdown.stop @click.stop @dragover="dragOver" @drop="drop">
    <ConversationHeader class="device-chat-header" :title="managingGroup ? '管理群聊' : label" :closable="compact" close-label="关闭设备消息" @close="emit('close')">
      <ActionButton v-if="compact && !managingGroup" compact @click="emit('backToList')">返回列表</ActionButton>
      <ActionButton v-if="managingGroup" compact @click="closeGroupManagement">返回对话</ActionButton>
    </ConversationHeader>
    <DeviceChatRoomSettings v-if="managingGroup && history && directory" :room="history.room" :directory="directory"
      @saved="closeGroupManagement" @cancel="closeGroupManagement" />
    <div v-show="!managingGroup" ref="feed" class="device-chat-feed" @scroll.passive="markRead">
      <p v-if="error" role="alert">{{ appErrorMessage(error) }}</p>
      <p v-if="recallError" role="alert">撤回失败：{{ appErrorMessage(recallError) }}</p>
      <p v-if="cancelError" role="alert">取消传输失败：{{ appErrorMessage(cancelError) }}</p>
      <p v-if="!history && !error">正在加载…</p>
      <p v-else-if="history && !messages.length">还没有消息，发一条开始聊天吧。</p>
      <ActionButton v-if="cursor" compact :disabled="paging" @click="loadOlder">加载更早的消息</ActionButton>
      <DeviceChatMessage v-for="message in messages" :key="`${message.sender}:${message.id}`"
        :message="message" :room-id="roomId" :directory="directory" :cancelling="cancelling"
        :recalling="recalling.has(message.id)" @cancel="cancelTransfer(roomId, $event)" @recall="recallMessage" />
    </div>
    <ConversationComposerDock v-if="history && !managingGroup">
      <template #status>
        <p v-if="sendError" role="alert">{{ appErrorMessage(sendError) }}<br />
          重试会使用同一个消息 ID；如果群成员已变更，请取消重试并核对成员。</p>
        <p v-else-if="!canSend">本机已不在群聊中，可以查看历史但不能发送。</p>
        <small v-else-if="!directory?.ready">设备互联未连接，消息将留在本机队列。</small>
      </template>
      <p v-if="draftProblem" role="alert">{{ draftProblem }}</p>
      <p v-if="fileError" role="alert">{{ appErrorMessage(fileError) }}</p>
      <form @submit.prevent="send">
        <div v-if="pendingSend?.files.length" class="device-chat-transfer">
          保存到发送设备：{{ chatFileSize(uploaded) }} / {{ chatFileSize(uploadTotal) }}
          <progress v-if="uploadTotal" :value="uploaded" :max="uploadTotal" aria-label="上传到发送设备的进度" />
          <ActionButton compact :disabled="cancelling" @click="cancelTransfer(pendingSend.room, pendingSend.draft.id, true)">取消上传</ActionButton>
        </div>
        <ul v-if="files.length" class="device-chat-draft-files">
          <li v-for="(file, index) in files" :key="index">
            {{ file.name }} · {{ chatFileSize(file.size) }}
            <ActionButton compact :disabled="!canEdit" :aria-label="`移除 ${file.name}`" @click="files.splice(index, 1); fileError = ''">移除</ActionButton>
          </li>
        </ul>
        <div class="device-chat-compose">
          <input ref="picker" type="file" multiple hidden @change="chooseFiles" />
          <ActionButton compact :disabled="!canEdit" title="每条最多 5 个附件" @click="picker?.click()">附件</ActionButton>
          <!-- 暂时锁定待发送的草稿时仍保留输入焦点。 -->
          <textarea ref="composer" v-model="text" rows="1" maxlength="8000" aria-label="设备消息" placeholder="输入设备消息…"
            :disabled="!canSend" :readonly="!canEdit" @keydown.enter="enter" @paste="paste"></textarea>
          <ActionButton variant="primary" type="submit" :disabled="sending || cancelling || (!pendingSend && (!canSend || (!text.trim() && !files.length)))">
            {{ sending ? '发送中…' : pendingSend ? '重试' : '发送' }}
          </ActionButton>
          <ActionButton v-if="pendingSend && !pendingSend.files.length && sendError && !sending" compact @click="pendingSend = null; sendError = ''">取消重试</ActionButton>
        </div>
      </form>
    </ConversationComposerDock>
  </section>
</template>

<style scoped>
.device-chat-conversation { flex: 1; min-height: 0; min-width: 0; display: flex; flex-direction: column; position: relative; }
.device-chat-feed {
  display: flex; flex-direction: column; gap: 18px; flex: 1; overflow: auto;
  padding: 20px max(24px, calc((100% - 1080px) / 2)); background: var(--bg-primary);
}
.device-chat-feed > p { align-self: center; margin: 6px 0; color: var(--text-secondary); }
.device-chat-feed > button { align-self: center; }
.device-chat-transfer { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; font-size: 12px; }
.device-chat-transfer progress { max-width: 100%; }
.device-chat-compose { display: flex; align-items: flex-end; gap: 8px; }
.device-chat-draft-files { margin: 0 0 6px; padding-inline-start: 20px; overflow-wrap: anywhere; }
.device-chat-compose textarea {
  flex: 1;
  min-width: 0;
  min-height: 44px;
  max-height: min(224px, 28dvh);
  box-sizing: border-box;
  field-sizing: content;
  resize: none;
  overflow-y: auto;
  padding: 9px 10px;
  font: inherit;
  line-height: 1.5;
  color: var(--text-primary);
  background: var(--bg-primary);
  border: 1px solid var(--border-light);
  border-radius: 8px;
}
.device-chat-compose textarea:focus-visible { outline: 2px solid var(--ui-control-focus); outline-offset: -2px; }
#app .device-chat-conversation.is-compact .device-chat-feed { padding: 12px 12px 20px; gap: 12px; }
#app .device-chat-conversation.is-compact .conversation-composer-dock { padding: 8px 12px max(12px, env(safe-area-inset-bottom)); }
.is-compact :deep(.device-chat-message) { max-width: 94%; --device-avatar-size: 30px; }
.is-compact .device-chat-compose { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; }
.is-compact .device-chat-compose textarea { grid-area: 1 / 1 / 2 / -1; max-height: min(168px, 24dvh); font-size: 16px; }
.is-compact .device-chat-compose button { min-height: 36px; }
.is-compact .device-chat-compose button[type='submit'] { grid-column: 3; }
</style>
