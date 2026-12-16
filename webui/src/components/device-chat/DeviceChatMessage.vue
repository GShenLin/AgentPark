<script setup lang="ts">
import { computed, nextTick, onScopeDispose, ref, watch } from 'vue'
import { appErrorMessage } from '../../appErrorMessage'
import { copyText } from '../../clipboard'
import { chatName, deviceChatApi, type ChatDirectory, type ChatMessage, type ChatMessageRef, type ChatQuote, type ChatTranslationLanguage } from '../../deviceChatApi'
import { t } from '../../i18n'
import { copyPreviewImage } from '../../imagePreviewActions'
import ActionButton from '../ActionButton.vue'
import DeviceChatAttachment from './DeviceChatAttachment.vue'
import DeviceChatAvatar from './DeviceChatAvatar.vue'
import DeviceChatMessageMenu from './DeviceChatMessageMenu.vue'
import DeviceChatQuote from './DeviceChatQuote.vue'
import DeviceChatRecallIcon from './DeviceChatRecallIcon.vue'
import DeviceChatReceipts from './DeviceChatReceipts.vue'
import { chatFileSize } from './deviceChatFiles'
import type { LocalMessage } from './deviceChatHistory'

const props = defineProps<{
  message: ChatMessage | LocalMessage; roomId: string; directory: ChatDirectory | null; cancelling: boolean; recalling: boolean
  repliesEnabled?: boolean; quote?: ChatQuote
}>()
const emit = defineEmits<{ cancel: [id: string]; recall: [id: string]; reply: [reference: ChatMessageRef] }>()
const api = deviceChatApi()
const localStatusDetails = { sending: '正在发送', queued: '等待送达', failed: '发送失败' }
const clock = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
function messageTime(received: number) {
  const date = new Date(received)
  return date.toDateString() === new Date().toDateString()
    ? clock.format(date) : `${date.toLocaleDateString('zh-CN')} ${clock.format(date)}`
}

const totalBytes = (message: ChatMessage) => message.attachments.reduce((sum, file) => sum + file.size, 0)

const recalled = computed(() => props.message.seq !== null && !!props.message.recalled)
const canRecall = computed(() => props.message.seq !== null && !recalled.value && props.message.sender === props.directory?.me)
const canReply = computed(() => props.repliesEnabled && props.message.seq !== null && !recalled.value)
const imageAttachments = computed(() => props.message.seq === null ? [] : props.message.attachments.filter(file => file.preview_type))
const canOpenMenu = computed(() => !recalled.value && (!!props.message.text || canReply.value || canRecall.value || imageAttachments.value.length > 0))
const menu = ref<{ x: number; y: number; trigger: HTMLElement; imagePosition: number | null } | null>(null)
const translation = ref<{ language: ChatTranslationLanguage; text: string } | null>(null)
const translationPanel = ref<HTMLElement | null>(null)
const translating = ref(false)
const feedback = ref('')
const actionError = ref('')
let translationRequest: AbortController | undefined
let imageCopyRequest: AbortController | undefined
let feedbackTimer: ReturnType<typeof setTimeout> | undefined
let touchPress: { id: number; x: number; y: number; timer: ReturnType<typeof setTimeout> } | undefined
let suppressTouchClick = false

function menuTarget(event: Event) {
  if (!canOpenMenu.value) return
  const image = event.target instanceof Element
    ? event.target.closest<HTMLElement>('[data-chat-image-position]') : null
  const images = imageAttachments.value
  const selected = image ? images.find(file => String(file.position) === image.dataset.chatImagePosition) : undefined
  const imagePosition = selected?.position ?? (images.length === 1 ? images[0]!.position : null)
  if (imagePosition === null && !props.message.text && !canReply.value && !canRecall.value) return
  return { trigger: image ?? event.currentTarget as HTMLElement, imagePosition }
}

function openMenu(event: MouseEvent | KeyboardEvent) {
  const target = menuTarget(event)
  if (!target) return
  event.preventDefault()
  event.stopPropagation()
  if (event.type === 'contextmenu' && (touchPress || ('pointerType' in event && event.pointerType === 'touch'))) return
  const { left, bottom } = target.trigger.getBoundingClientRect()
  menu.value = 'clientX' in event && (event.clientX || event.clientY)
    ? { x: event.clientX, y: event.clientY, ...target } : { x: left, y: bottom, ...target }
}

function closeMenu() {
  const trigger = menu.value?.trigger
  menu.value = null
  trigger?.focus({ preventScroll: true })
}

function cancelTouch() {
  clearTimeout(touchPress?.timer)
  touchPress = undefined
}

function startTouch(event: PointerEvent) {
  if (!event.isPrimary) return
  suppressTouchClick = false
  if (event.pointerType !== 'touch') return
  const target = menuTarget(event)
  if (!target) return
  cancelTouch()
  const { pointerId: id, clientX: x, clientY: y } = event
  touchPress = { id, x, y, timer: setTimeout(() => {
    touchPress = undefined
    suppressTouchClick = true
    menu.value = { x, y, ...target }
  }, 500) }
}

function moveTouch(event: PointerEvent) {
  if (touchPress?.id === event.pointerId && Math.hypot(event.clientX - touchPress.x, event.clientY - touchPress.y) > 10) cancelTouch()
}

function endTouch(event: PointerEvent) {
  if (touchPress?.id === event.pointerId) cancelTouch()
}

function stopLongPressClick(event: MouseEvent) {
  if (!suppressTouchClick || !event.detail) return
  suppressTouchClick = false
  event.preventDefault()
  event.stopPropagation()
}

function clearFeedback() {
  clearTimeout(feedbackTimer)
  feedback.value = ''
  actionError.value = ''
}

async function copyMessage() {
  closeMenu()
  clearFeedback()
  const text = props.message.text
  if (!text || recalled.value) return
  try {
    await copyText(text)
    if (recalled.value) return
    feedback.value = '已复制'
    feedbackTimer = setTimeout(() => { feedback.value = '' }, 2000)
  } catch (error) {
    if (!recalled.value) actionError.value = `复制失败：${appErrorMessage(error)}`
  }
}

async function copyImage() {
  const position = menu.value?.imagePosition
  closeMenu()
  const { seq } = props.message
  if (position == null || seq === null || recalled.value || imageCopyRequest) return
  clearFeedback()
  const request = new AbortController()
  imageCopyRequest = request
  try {
    await copyPreviewImage(api.previewUrl(props.roomId, seq, position), request.signal)
    if (request.signal.aborted) return
    feedback.value = t('image.copied')
    feedbackTimer = setTimeout(() => { feedback.value = '' }, 2000)
  } catch (error) {
    if (!request.signal.aborted) actionError.value = `${t('image.copyFailed')} ${appErrorMessage(error)}`
  } finally {
    imageCopyRequest = undefined
  }
}

async function translateMessage(language: ChatTranslationLanguage) {
  const trigger = menu.value?.trigger
  closeMenu()
  clearFeedback()
  const text = props.message.text
  if (!text || recalled.value || translating.value || translation.value?.language === language) return
  const request = new AbortController()
  translationRequest = request
  translating.value = true
  try {
    const result = await api.translate(text, language, request.signal)
    if (request.signal.aborted) return
    translation.value = { language, text: result.translation }
    await nextTick()
    if (trigger === document.activeElement) translationPanel.value?.scrollIntoView({ block: 'nearest' })
  } catch (error) {
    if (!request.signal.aborted) actionError.value = `翻译失败：${appErrorMessage(error)}`
  } finally {
    translationRequest = undefined
    translating.value = false
  }
}

function recallMessage() {
  closeMenu()
  if (canRecall.value && !props.recalling) emit('recall', props.message.id)
}

function replyToMessage() {
  closeMenu()
  if (canReply.value) emit('reply', { id: props.message.id, sender: props.message.sender })
}

watch(recalled, value => {
  if (!value) return
  closeMenu()
  cancelTouch()
  translationRequest?.abort()
  imageCopyRequest?.abort()
  translation.value = null
  clearFeedback()
})
onScopeDispose(() => {
  cancelTouch()
  translationRequest?.abort()
  imageCopyRequest?.abort()
  clearTimeout(feedbackTimer)
})
</script>

<template>
  <article v-if="message.seq !== null && message.recalled" class="device-chat-recalled" role="status">
    <div class="recall-record">
      <DeviceChatRecallIcon />
      <span>{{ message.sender === directory?.me ? '你撤回了一条消息' : `${chatName(directory, message.sender)} 撤回了一条消息` }}</span>
      <time :datetime="new Date(message.received).toISOString()" :title="new Date(message.received).toLocaleString()">{{ messageTime(message.received) }}</time>
    </div>
    <small v-if="message.recall_pending" class="recall-sync">等待 {{ message.recall_pending }} 台设备同步</small>
  </article>
  <article v-else class="device-chat-message"
    :class="{ 'is-outgoing': message.sender === directory?.me }">
    <DeviceChatAvatar :avatar="directory?.avatars?.[message.sender]"
      :label="message.sender === directory?.me ? '本机头像' : chatName(directory, message.sender)" />
    <div class="device-chat-message-body">
      <div class="device-chat-bubble" :tabindex="canOpenMenu ? 0 : undefined"
        :aria-keyshortcuts="canOpenMenu ? 'Shift+F10' : undefined"
        @contextmenu="openMenu" @keydown.shift.f10="openMenu" @keydown.context-menu="openMenu"
        @pointerdown="startTouch" @pointermove="moveTouch" @pointerup="endTouch" @pointercancel="endTouch"
        @lostpointercapture="endTouch" @click.capture="stopLongPressClick">
        <DeviceChatQuote v-if="message.reply_to" class="bubble-quote" :reference="message.reply_to" :quote="quote" :directory="directory" />
        <div v-if="message.text" class="device-chat-text">{{ message.text }}</div>
        <template v-if="message.seq === null">
          <div v-for="(file, position) in message.attachments" :key="position" class="device-chat-transfer">
            {{ file.name }} · {{ chatFileSize(file.size) }}
          </div>
        </template>
        <template v-else>
          <DeviceChatAttachment v-for="file in message.attachments" :key="file.position" :file="file"
            :preview-url="file.preview_type ? api.previewUrl(roomId, message.seq, file.position) : null"
            :download-url="api.downloadUrl(roomId, message.seq, file.position)" />
          <template v-if="message.attachments.length && message.deliveries.some(delivery => delivery.state === 'pending')">
            <div v-for="delivery in message.deliveries.filter(item => item.state === 'pending')" :key="delivery.target" class="device-chat-transfer">
              <DeviceChatAvatar :avatar="directory?.avatars?.[delivery.target]" :label="chatName(directory, delivery.target)" />
              {{ directory?.devices.find(device => device.peer_id === delivery.target)?.online ? '待确认或传输中' : '等待设备上线' }} · {{ chatFileSize(delivery.bytes_sent ?? 0) }} / {{ chatFileSize(totalBytes(message)) }}
              <progress v-if="totalBytes(message)" :value="delivery.bytes_sent ?? 0" :max="totalBytes(message)" aria-label="设备间传输进度" />
            </div>
            <ActionButton compact :disabled="cancelling" @click="emit('cancel', message.id)">取消传输</ActionButton>
          </template>
        </template>
      </div>
      <div v-if="translation" ref="translationPanel" class="device-chat-translation" role="status">
        <small>{{ translation.language === 'zh' ? '中文译文' : '英文译文' }}</small>
        <div class="device-chat-text">{{ translation.text }}</div>
      </div>
      <div class="device-chat-message-meta">
        <time :datetime="new Date(message.received).toISOString()" :title="new Date(message.received).toLocaleString()">{{ messageTime(message.received) }}</time>
        <ActionButton v-if="canReply" compact class="device-chat-reply-action" @click="replyToMessage">引用回复</ActionButton>
        <span v-if="message.seq === null" class="device-chat-delivery" :title="localStatusDetails[message.state]">未送达</span>
        <DeviceChatReceipts v-else :deliveries="message.deliveries" :directory="directory" />
        <span v-if="translating" role="status">翻译中…</span>
        <span v-if="feedback" role="status">{{ feedback }}</span>
      </div>
      <div v-if="actionError" class="device-chat-action-error" role="alert">{{ actionError }}</div>
    </div>
    <DeviceChatMessageMenu v-if="menu && canOpenMenu" :anchor="menu" :has-text="!!message.text" :has-image="menu.imagePosition !== null" :can-reply="!!canReply" :can-recall="canRecall"
      :recalling="recalling" :translating="translating" @close="closeMenu" @blur="menu = null" @copy="copyMessage"
      @copy-image="copyImage" @translate="translateMessage" @recall="recallMessage" @reply="replyToMessage" />
  </article>
</template>

<style scoped>
.device-chat-message {
  display: flex; align-items: flex-start; align-self: flex-start; gap: 9px;
  max-width: min(86%, 720px); min-width: 0; flex: none;
}
.device-chat-message.is-outgoing { align-self: flex-end; flex-direction: row-reverse; }
.device-chat-message-body { min-width: 0; }
.device-chat-bubble {
  width: fit-content; max-width: 100%; box-sizing: border-box; padding: 9px 14px;
  border: 1px solid var(--border-light); border-radius: 5px 14px 14px;
  background: color-mix(in srgb, var(--bg-primary) 92%, var(--text-primary)); color: var(--text-primary);
}
.is-outgoing .device-chat-bubble {
  margin-inline-start: auto; border-radius: 14px 5px 14px 14px;
  background: var(--accent-blue-soft);
}
.device-chat-bubble[tabindex]:focus-visible { outline: 2px solid var(--ui-control-focus); outline-offset: 2px; }
.device-chat-translation {
  margin-top: 4px; padding: 7px 12px; border-radius: 9px; color: var(--text-primary); background: var(--bg-secondary);
}
.device-chat-translation small { color: var(--text-secondary); }
.device-chat-action-error { margin-top: 4px; font-size: 12px; color: var(--ui-danger-text); overflow-wrap: anywhere; }
@media (pointer: coarse) {
  .device-chat-bubble[tabindex] { user-select: none; -webkit-touch-callout: none; }
}
.device-chat-text { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14px; line-height: 1.55; }
.bubble-quote { margin-block-end: 6px; }
.device-chat-message-meta { display: flex; align-items: baseline; flex-wrap: wrap; gap: 4px 8px; margin-top: 4px; font-size: 11px; color: var(--text-secondary); }
.is-outgoing .device-chat-message-meta { justify-content: flex-end; }
.device-chat-message-meta time { font-variant-numeric: tabular-nums; }
.device-chat-reply-action.action-button {
  min-height: 22px; padding-inline: 5px; border: 0; background: transparent;
  border-radius: 4px; color: var(--text-secondary); font-size: inherit;
}
.device-chat-reply-action.action-button:hover:not(:disabled) { color: var(--text-primary); background: var(--bg-secondary); }
@media (pointer: coarse) {
  .device-chat-reply-action.action-button { min-height: 34px; padding-inline: 8px; font-size: 12px; }
}
.device-chat-transfer { --device-avatar-size: 20px; display: flex; align-items: center; flex-wrap: wrap; gap: 6px; font-size: 12px; }
.device-chat-transfer progress { max-width: 100%; }
.recall-record svg { flex: none; font-size: 14px; }
.device-chat-recalled {
  align-self: center;
  max-width: 100%;
  box-sizing: border-box;
  padding-block: 4px;
  color: var(--chat-muted);
  text-align: center;
}
.recall-record {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 7px;
  font-size: 12px;
  line-height: 1.5;
}
.recall-record span { min-width: 0; overflow-wrap: anywhere; }
.recall-record time {
  flex: none;
  padding-inline-start: 8px;
  border-inline-start: 1px solid var(--chat-line);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
}
.recall-sync {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  margin-top: 5px;
  font-size: 11px;
}
.recall-sync::before {
  content: '';
  width: 5px;
  height: 5px;
  border: 1px solid currentColor;
  border-radius: 50%;
}
</style>
