import type { InjectionKey, Ref } from 'vue'
import type { MessageEnvelope } from '../api'
import { normalizeMemoryRole } from '../components/memoryFeedTools'
import { extractMemoryMessageText } from '../components/memoryMessageText'

export type OfflineHistoryAccess = { scope: string; expires_at: number }
export type OfflineChatTarget = { graphId: string; nodeId: string; sessionId: string; title: string; graph: string; node: string }
type OfflineMessage = { role: 'user' | 'assistant'; text: string; time?: string }
export type OfflineChat = OfflineChatTarget & {
  id: string; scope: string; deviceId: string; device: string; cachedAt: number
  messages: OfflineMessage[]; truncated: boolean
}

export const mobileOfflineHistory: InjectionKey<{
  access: Readonly<Ref<OfflineHistoryAccess | undefined>>
  open: () => void
  save: (target: OfflineChatTarget, messages: MessageEnvelope[]) => void
}> = Symbol('mobile-offline-history')

const accessKey = 'agentpark.android.offline-history-access'
const storeName = 'chats'
const scopeIndex = 'scope-cached-at'
const limit = 50
const textLimit = 256 * 1024

export function parseOfflineHistoryAccess(value: unknown): OfflineHistoryAccess | undefined {
  if (!value || typeof value !== 'object') return
  const { scope, expires_at: expiresAt } = value as Partial<OfflineHistoryAccess>
  if (typeof scope !== 'string' || !/^[a-f0-9]{64}$/.test(scope)
    || typeof expiresAt !== 'number' || !Number.isSafeInteger(expiresAt) || expiresAt * 1000 <= Date.now()) return
  return { scope, expires_at: expiresAt }
}

export function storedOfflineHistoryAccess() {
  try { return parseOfflineHistoryAccess(JSON.parse(localStorage.getItem(accessKey) ?? 'null')) }
  catch (error) { console.warn('Unable to read the offline chat authorization', error) }
}

export function rememberOfflineHistoryAccess(access: OfflineHistoryAccess | undefined) {
  try {
    if (access) localStorage.setItem(accessKey, JSON.stringify(access))
    else localStorage.removeItem(accessKey)
  } catch (error) { console.warn('Unable to update the offline chat authorization', error) }
}

function openDatabase() {
  return new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open('agentpark-mobile-offline', 1)
    request.onupgradeneeded = () => {
      request.result.createObjectStore(storeName, { keyPath: 'id' }).createIndex(scopeIndex, ['scope', 'cachedAt'])
    }
    request.onerror = () => reject(request.error)
    request.onsuccess = () => resolve(request.result)
  })
}

async function useStore<T>(mode: IDBTransactionMode, run: (store: IDBObjectStore) => () => T): Promise<T> {
  const db = await openDatabase()
  try {
    return await new Promise<T>((resolve, reject) => {
      const transaction = db.transaction(storeName, mode)
      transaction.onabort = () => reject(transaction.error ?? new Error('Offline history transaction aborted.'))
      const result = run(transaction.objectStore(storeName))
      transaction.oncomplete = () => resolve(result())
    })
  } finally { db.close() }
}

function scopeRange(scope: string) {
  return IDBKeyRange.bound([scope, 0], [scope, Number.MAX_SAFE_INTEGER])
}

export function readOfflineChats(access: OfflineHistoryAccess) {
  if (!parseOfflineHistoryAccess(access)) return Promise.resolve([] as OfflineChat[])
  return useStore('readonly', store => {
    const request = store.index(scopeIndex).getAll(scopeRange(access.scope), limit)
    return () => (request.result as OfflineChat[]).reverse()
  })
}

export function removeOfflineChats(scope: string) {
  return useStore('readwrite', store => {
    const cursor = store.index(scopeIndex).openKeyCursor(scopeRange(scope))
    cursor.onsuccess = () => {
      if (!cursor.result) return
      store.delete(cursor.result.primaryKey)
      cursor.result.continue()
    }
    return () => undefined
  })
}

export function saveOfflineChat(access: OfflineHistoryAccess, deviceId: string, device: string, target: OfflineChatTarget, history: MessageEnvelope[]) {
  if (!parseOfflineHistoryAccess(access)) return Promise.resolve()
  const id = JSON.stringify([access.scope, deviceId, target.graphId, target.nodeId, target.sessionId])
  const messages: OfflineMessage[] = []
  let remaining = textLimit
  let truncated = false
  for (let i = history.length - 1; i >= 0; i -= 1) {
    const record = history[i]!
    const role = normalizeMemoryRole(record.role ?? '')
    if (role !== 'user' && role !== 'assistant') continue
    const text = extractMemoryMessageText(record)
    if (!text.trim()) continue
    if (remaining === 0) { truncated = true; break }
    if (text.length > remaining) truncated = true
    messages.push({ role, text: text.slice(-remaining), time: record.created_at })
    remaining = Math.max(0, remaining - text.length)
  }
  return useStore('readwrite', store => {
    if (messages.length === 0) store.delete(id)
    else {
      const chat: OfflineChat = { ...target, id, scope: access.scope, deviceId, device, cachedAt: Date.now(),
        messages: messages.reverse(), truncated }
      store.put(chat)
      const cursor = store.index(scopeIndex).openKeyCursor(scopeRange(access.scope), 'prev')
      let count = 0
      cursor.onsuccess = () => {
        if (!cursor.result) return
        if (++count > limit) store.delete(cursor.result.primaryKey)
        cursor.result.continue()
      }
    }
    return () => undefined
  })
}
