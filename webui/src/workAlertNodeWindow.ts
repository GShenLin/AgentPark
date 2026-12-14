import { onScopeDispose, shallowReactive, watch } from 'vue'
import { getActiveApiBase } from './api'

type NodeTarget = { graphId: string; nodeId: string; sessionId?: string | null }
const visibleConversations = shallowReactive(new Map<symbol, NodeTarget>())

export function hasVisibleWorkConversation() {
  return visibleConversations.size > 0
}

export function isWorkConversationVisible(graphId: string, nodeId: string, sessionId: string) {
  return Array.from(visibleConversations.values()).some(target => target.graphId === graphId && target.nodeId === nodeId
    && (target.sessionId === undefined || target.sessionId === sessionId))
}

function isLocalDesktop() {
  if (typeof window === 'undefined' || typeof document === 'undefined'
    || typeof navigator === 'undefined' || !window.location) return false
  if (!navigator.platform.startsWith('Win')) return false
  const page = new URL(window.location.href)
  const api = new URL(getActiveApiBase() || page.origin, page.origin)
  return page.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(page.hostname)
    && api.origin === page.origin && api.pathname === '/' && !api.search && !api.hash
}

/** Native delivery belongs to the backend, including when no browser is running. */
export function usesNativeWorkAlerts() {
  return isLocalDesktop()
}

/** Track the shown conversation and report local desktop presence for native delivery. */
export function useWorkAlertPresence(getTarget: () => NodeTarget | null) {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  const key = Symbol('work conversation')
  let socket: WebSocket | null = null
  let retry: ReturnType<typeof setTimeout> | null = null
  let disposed = false
  let suspended = false
  let retryDelay = 1000
  const host = window.agentParkNodeWindow
  let windowVisible = !host
  const report = () => {
    const target = !suspended && windowVisible && document.visibilityState === 'visible' ? getTarget() : null
    if (target) visibleConversations.set(key, target)
    else visibleConversations.delete(key)
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify({ target: target && { graph_id: target.graphId, node_id: target.nodeId } }))
    }
  }
  const connect = () => {
    if (disposed || suspended || socket || !isLocalDesktop()) return
    const url = new URL('/api/desktop/node-windows/focus', window.location.href)
    url.protocol = 'ws:'
    const current = new WebSocket(url)
    socket = current
    current.onopen = () => {
      if (socket !== current) return
      retryDelay = 1000
      report()
    }
    current.onerror = () => console.error('AgentPark 智能体查看状态连接失败，后台可能无法判断当前正在查看的智能体。')
    current.onclose = () => {
      if (socket !== current) return
      socket = null
      if (!disposed && !suspended) {
        retry = setTimeout(() => { retry = null; connect() }, retryDelay)
        retryDelay = Math.min(retryDelay * 2, 10000)
      }
    }
  }
  const disconnect = () => {
    if (retry !== null) clearTimeout(retry)
    retry = null
    const current = socket
    socket = null
    current?.close()
  }
  const update = () => { connect(); report() }
  const hide = () => { suspended = true; visibleConversations.delete(key); disconnect() }
  const show = () => { suspended = false; update() }
  const stopWindowVisibility = host?.onVisibilityChanged(visible => {
    windowVisible = visible
    report()
  })
  window.addEventListener('pagehide', hide)
  window.addEventListener('pageshow', show)
  document.addEventListener('visibilitychange', report)
  watch(getTarget, report, { flush: 'post' })
  update()
  onScopeDispose(() => {
    disposed = true
    visibleConversations.delete(key)
    disconnect()
    stopWindowVisibility?.()
    window.removeEventListener('pagehide', hide)
    window.removeEventListener('pageshow', show)
    document.removeEventListener('visibilitychange', report)
  })
}
