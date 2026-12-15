import { computed, ref, watch } from 'vue'

export type DeviceChatDraftSnapshot = { key: string | null; text: string }

export function useDeviceChatDraft(deviceId: () => string | undefined, roomId: () => string) {
  const key = computed(() => {
    const id = deviceId()
    return id ? `agentpark:device-chat-draft:${JSON.stringify([id, roomId()])}` : null
  })
  const value = ref('')
  const problem = ref('')

  watch(key, draftKey => {
    value.value = ''
    problem.value = ''
    if (!draftKey) return
    try { value.value = window.localStorage.getItem(draftKey) ?? '' }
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

  function clearSentDraft(submitted: DeviceChatDraftSnapshot) {
    if (!submitted.key || !submitted.text) return
    const current = submitted.key === key.value
    if (current && value.value === submitted.text) value.value = ''
    try {
      // A later edit from another window may already be stored for this room.
      if (window.localStorage.getItem(submitted.key) === submitted.text) window.localStorage.removeItem(submitted.key)
      if (current) problem.value = ''
    } catch { if (current) problem.value = '消息已发送，但无法清除本地草稿。' }
  }

  return {
    text, problem, clearSentDraft,
    snapshot: (): DeviceChatDraftSnapshot => ({ key: key.value, text: value.value }),
  }
}
