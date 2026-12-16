import { computed, ref, watch } from 'vue'
import type { ChatMessageRef } from '../../deviceChatApi'

export type DeviceChatDraftSnapshot = { key: string | null; text: string; replyTo: ChatMessageRef | null }

const replyKey = (key: string) => `${key}:reply-to`
const sameReply = (left: ChatMessageRef | null, right: ChatMessageRef | null) =>
  left?.sender === right?.sender && left?.id === right?.id

function parseReply(raw: string | null): ChatMessageRef | null {
  if (raw === null) return null
  const value: unknown = JSON.parse(raw)
  if (!value || typeof value !== 'object' || !('sender' in value) || !('id' in value)
    || typeof value.sender !== 'string' || !/^[a-f0-9]{64}$/.test(value.sender)
    || typeof value.id !== 'string' || !/^[a-f0-9]{32}$/.test(value.id)) throw new Error('Invalid chat draft reference')
  return { sender: value.sender, id: value.id }
}

export function useDeviceChatDraft(deviceId: () => string | undefined, roomId: () => string) {
  const key = computed(() => {
    const id = deviceId()
    return id ? `agentpark:device-chat-draft:${JSON.stringify([id, roomId()])}` : null
  })
  const value = ref('')
  const reference = ref<ChatMessageRef | null>(null)
  const problem = ref('')

  watch(key, draftKey => {
    value.value = ''
    reference.value = null
    problem.value = ''
    if (!draftKey) return
    try {
      value.value = window.localStorage.getItem(draftKey) ?? ''
      reference.value = parseReply(window.localStorage.getItem(replyKey(draftKey)))
    }
    catch { problem.value = '无法读取此会话的本地草稿。' }
  }, { immediate: true, flush: 'sync' })

  const text = computed({
    get: () => value.value,
    set(next: string) {
      value.value = next
      const draftKey = key.value
      if (!draftKey) return
      try {
        if (next) window.localStorage.setItem(draftKey, next)
        else window.localStorage.removeItem(draftKey)
        problem.value = ''
      } catch { problem.value = '无法在此浏览器保存草稿，关闭窗口后草稿可能丢失。' }
    },
  })

  const replyTo = computed({
    get: () => reference.value,
    set(next: ChatMessageRef | null) {
      reference.value = next
      if (!key.value) return
      try {
        if (next) window.localStorage.setItem(replyKey(key.value), JSON.stringify(next))
        else window.localStorage.removeItem(replyKey(key.value))
        problem.value = ''
      } catch { problem.value = '无法保存此会话的引用草稿。' }
    },
  })

  function clearSentDraft(submitted: DeviceChatDraftSnapshot) {
    if (!submitted.key) return
    const current = submitted.key === key.value
    if (current && value.value === submitted.text && sameReply(reference.value, submitted.replyTo)) {
      value.value = ''
      reference.value = null
    }
    try {
      // A later edit from another window may already be stored for this room.
      const referenceKey = replyKey(submitted.key)
      if ((window.localStorage.getItem(submitted.key) ?? '') === submitted.text
        && sameReply(parseReply(window.localStorage.getItem(referenceKey)), submitted.replyTo)) {
        window.localStorage.removeItem(submitted.key)
        window.localStorage.removeItem(referenceKey)
      }
      if (current) problem.value = ''
    } catch { if (current) problem.value = '消息已发送，但无法清除本地草稿。' }
  }

  return {
    text, replyTo, problem, clearSentDraft,
    snapshot: (): DeviceChatDraftSnapshot => ({ key: key.value, text: value.value, replyTo: reference.value }),
  }
}
