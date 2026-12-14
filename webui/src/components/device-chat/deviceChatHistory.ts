import type { ChatDraft, ChatHistory, ChatMessage } from '../../deviceChatApi'

export type LocalMessage = ChatDraft & {
  seq: null; sender: string; received: number; state: 'sending' | 'queued' | 'failed'
}

// Polling only the newest page leaves previously loaded messages stale after
// a remote recall. Reload the visible history window on a recall version change.
export async function refreshOlderMessages(
  api: { history: (room: string, before: number) => Promise<ChatHistory> },
  room: string, current: ChatHistory, oldest: number,
) {
  let before = current.next_before
  let messages: ChatMessage[] = []
  while (before !== null && before > oldest) {
    const page = await api.history(room, before)
    if (page.recall_version !== current.recall_version) {
      throw new Error('消息撤回状态正在更新，将自动重试。')
    }
    messages = [...page.messages, ...messages]
    before = page.next_before
  }
  return { messages, next_before: before }
}
