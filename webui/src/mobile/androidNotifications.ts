import { isCloudPortal } from '../portal/environment'

type ConversationNotice =
  | { kind: 'session'; graph: string; node: string; session: string; title: string; unread: 0 | 1 }
  | { kind: 'room'; room: string; unread: number }

let workspace = false
let enabled = false
let port: MessagePort | undefined
const pending = new Map<string, ConversationNotice | { kind: 'signedOut' }>()

export function installAndroidNotifications() {
  if (!/\bAgentParkNotifications\/1\b/.test(navigator.userAgent) || window !== window.top) return
  workspace = /^\/board\/[0-9a-f]{64}$/.test(location.pathname) || (!isCloudPortal() && location.pathname === '/')
  if (!workspace && location.pathname !== '/') return
  enabled = true
  window.addEventListener('message', event => {
    if (!event.isTrusted || event.source !== null || event.data !== 'agentpark:conversation-notifications'
      || event.ports.length !== 1) return
    port?.close()
    port = event.ports[0]!
    for (const notice of pending.values()) port.postMessage(JSON.stringify(notice))
    pending.clear()
  })
}

export function androidConversationNotice(notice: ConversationNotice) {
  if (!enabled || !workspace) return
  if (port) port.postMessage(JSON.stringify(notice))
  else {
    const key = notice.kind === 'room' ? notice.room : JSON.stringify([notice.graph, notice.node, notice.session])
    pending.set(key, notice)
  }
}

export function clearAndroidConversationNotices() {
  if (!enabled) return
  pending.clear()
  if (port) port.postMessage(JSON.stringify({ kind: 'signedOut' }))
  else pending.set('signedOut', { kind: 'signedOut' })
}

export function supportsAndroidConversationNotices() { return enabled && workspace }
