import { ApiHttpError, getActiveApiBase, requestApiJson } from './api'
import { t } from './i18n'

export const MAX_CHAT_TARGETS = 16
export const MAX_CHAT_FILES = 5
export const CHAT_FILE_CHUNK = 256 * 1024

export interface ChatUpload { name: string; size: number }
export interface ChatAttachment { position: number; name: string; size: number; preview_type: string | null }
export interface ChatMessageRef { sender: string; id: string }
export type ChatQuote = { state: 'available'; text: string | null; attachments: number }
  | { state: 'recalled' | 'unavailable' }
export interface ChatDraft { id: string; text: string | null; attachments: ChatUpload[]; reply_to?: ChatMessageRef }
export type ChatTranslationLanguage = 'zh' | 'en'

export interface ChatDevice { peer_id: string; name: string; online: boolean }
export type ChatAvatar = 'device' | 'fox' | 'cat' | 'owl' | 'panda' | 'orbit' | 'leaf' | 'wave'
export interface ChatDirectory {
  me: string; ready: boolean; devices: ChatDevice[]; avatars?: Record<string, ChatAvatar>
  read_receipts_unavailable?: string[]
}
export interface ChatRoom { id: string; members: string[]; revision: number; owner_key: string; name: string; can_manage: boolean }
export interface ChatDelivery { target: string; state: 'pending' | 'delivered' | 'read' | 'failed' | 'cancelling' | 'cancelled' | 'recalled'; error: string | null; bytes_sent?: number }
export interface ChatMessage {
  recalled?: boolean; recall_pending?: number
  reply_to?: ChatMessageRef; quote?: ChatQuote
  seq: number; id: string; sender: string; text: string | null; received: number; deliveries: ChatDelivery[]; attachments: ChatAttachment[]
}
export interface ChatHistory { recall_version?: number; room: ChatRoom; messages: ChatMessage[]; next_before: number | null }
export interface ChatActivity { unread: number; latest_received?: number; unread_rooms?: { id: string; count: number; latest: number }[] }
export interface ChatInbox extends ChatActivity {
  rooms: { room: ChatRoom; unread: number; latest: { recalled?: boolean; text: string | null; attachments: number; received: number } | null }[]
  next_before: string | null
}

export class DeviceChatUnavailableError extends Error {
  readonly response: ApiHttpError

  constructor(response: ApiHttpError) {
    super('当前连接的 AgentPark 后端未提供设备聊天接口（HTTP 404）。请更新并重启该设备的 AgentPark 后端，然后重新打开页面。')
    this.name = 'DeviceChatUnavailableError'
    this.response = response
  }
}

async function api<T>(base: string, path: string, signal?: AbortSignal, method = 'GET', payload?: unknown): Promise<T> {
  try {
    return await requestApiJson(base, `/api/device-chat${path}`, {
      method, signal, ...(payload === undefined ? {} : { body: JSON.stringify(payload) }),
    }) as T
  } catch (error) {
    // These collection endpoints never return 404 for a missing room.
    const route = path.split('?')[0]
    if (method === 'GET' && (route === '/directory' || route === '/unread' || route === '/rooms')
      && error instanceof ApiHttpError && error.status === 404) {
      throw new DeviceChatUnavailableError(error)
    }
    if (method === 'PUT' && route === '/profile' && error instanceof ApiHttpError
      && (error.status === 404 || error.status === 405)) {
      throw new Error('当前设备的 AgentPark 后端尚未加载头像功能。请重启当前设备的 AgentPark 后再保存。')
    }
    if (method === 'GET' && route === '/profile' && error instanceof ApiHttpError
      && [403, 404, 405].includes(error.status)) {
      throw new Error(t('personal.avatarRequiresComputerUpdate'))
    }
    throw error
  }
}
export const chatName = (directory: ChatDirectory | null, id: string) =>
  directory?.devices.find(device => device.peer_id === id)?.name || id.slice(0, 12)
export const chatTitle = (directory: ChatDirectory | null, room: ChatRoom) =>
  room.name || room.members.filter(id => id !== directory?.me).map(id => chatName(directory, id)).join('、')

const chatClock = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
const chatDate = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric' })
export function chatTimestamp(value: number) {
  const date = new Date(value)
  const today = new Date()
  if (date.toDateString() === today.toDateString()) return chatClock.format(date)
  return date.getFullYear() === today.getFullYear() ? chatDate.format(date) : date.toLocaleDateString('zh-CN')
}

export function deviceChatApi(base = getActiveApiBase(), signal?: AbortSignal, unreadRooms = false) {
  const roomPath = (id: string) => `/rooms/${encodeURIComponent(id)}`
  const attachmentPath = (room: string, seq: number, position: number) => `/api/device-chat${roomPath(room)}/attachments/${seq}/${position}`
  const transferPath = (room: string, id: string) => `${roomPath(room)}/transfers/${encodeURIComponent(id)}`
  const page = (before: string | number | null | undefined) => before == null ? '' : `?before=${encodeURIComponent(before)}`
  return {
    directory: () => api<ChatDirectory>(base, '/directory', signal),
    profile: () => api<{ avatar: ChatAvatar }>(base, '/profile', signal),
    setAvatar: (avatar: ChatAvatar) => api<{ avatar: ChatAvatar }>(base, '/profile', signal, 'PUT', { avatar }),
    openRoom: (peer_ids: string[]) => api<{ id: string }>(base, '/rooms', signal, 'POST', { peer_ids }),
    updateGroup: (room: string, revision: number, peer_ids: string[], name: string) =>
      api<{ room: ChatRoom }>(base, roomPath(room), signal, 'PATCH', { revision, peer_ids, name }),
    deleteRoom: (room: string) => api<{ id: string }>(base, roomPath(room), signal, 'DELETE'),
    inbox: (before?: string | null) => api<ChatInbox>(base, `/rooms${page(before)}${unreadRooms ? (before ? '&' : '?') + 'unread_rooms=true' : ''}`, signal),
    unread: () => api<ChatActivity>(base, unreadRooms ? '/unread?unread_rooms=true' : '/unread', signal),
    history: (id: string, before?: number | null) => api<ChatHistory>(base, roomPath(id) + page(before), signal),
    send: (room: string, room_revision: number, draft: ChatDraft, requestSignal = signal) => api<{ id: string }>(base,
      `${roomPath(room)}/messages`, requestSignal, 'POST', { ...draft, room_revision }),
    recall: (room: string, id: string) => api<{ id: string }>(base,
      `${roomPath(room)}/messages/${encodeURIComponent(id)}/recall`, signal, 'POST'),
    translate: (text: string, target_language: ChatTranslationLanguage, requestSignal: AbortSignal) =>
      api<{ translation: string }>(base, '/translate', requestSignal, 'POST', { text, target_language }),
    offer: (room: string, id: string, attachments: ChatUpload[], requestSignal: AbortSignal) =>
      api<{ offsets: number[] }>(base, transferPath(room, id), requestSignal, 'PUT', { attachments }),
    chunk: (room: string, id: string, position: number, offset: number, body: Blob, requestSignal: AbortSignal) =>
      requestApiJson(base, `/api/device-chat${transferPath(room, id)}/${position}/${offset}`, {
        method: 'PUT', signal: requestSignal, body, headers: { 'Content-Type': 'application/octet-stream' },
      }) as Promise<{ offsets: number[] }>,
    cancel: (room: string, id: string) => api<{ id: string }>(base, transferPath(room, id), signal, 'DELETE'),
    previewUrl: (room: string, seq: number, position: number) => `${base}${attachmentPath(room, seq, position)}?preview=true`,
    downloadUrl: (room: string, seq: number, position: number) => `${base}${attachmentPath(room, seq, position)}`,
    read: (room: string, through: number) => api(base, `${roomPath(room)}/read`, signal, 'PUT', { through }),
  }
}
