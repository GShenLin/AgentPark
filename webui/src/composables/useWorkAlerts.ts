import { androidConversationNotice } from '../mobile/androidNotifications'
import { computed, ref } from 'vue'
import { listNodeSessions, type SessionCompletionCursor, type SessionTarget } from '../nodeSessionsApi'
import { getUserInteraction } from '../userInteractionApi'
import { recordNodeUnread, useNodeUnread } from './useNodeUnread'
import { hasVisibleWorkConversation, isWorkConversationVisible, usesNativeWorkAlerts } from '../workAlertNodeWindow'
import { readCompletionPopupEnabled } from '../workAlertSettings'
import { audioReady, enableWorkAlertAudio, playWorkAlertTone, playCompletionTone } from './workAlertAudio'
import {
  normalizeWorkAlert,
  parseCompletionCursor,
  parseInteractionNotice,
  workAlertCopy,
  type WorkAlert,
  type WorkAlertNavigationRequest,
} from './workAlertParser'
export { enableWorkAlertAudio, initializeWorkAlertAudio } from './workAlertAudio'
export { workAlertCopy, type WorkAlert, type WorkAlertNavigationRequest } from './workAlertParser'

const alerts = ref<WorkAlert[]>([])
const navigationRequest = ref<WorkAlertNavigationRequest | null>(null)
const notificationPermission = ref<NotificationPermission>(
  typeof Notification === 'undefined' ? 'denied' : Notification.permission,
)
const seenAlertIds = new Set<string>()
const desktopNotifications = new Map<string, Notification>()
const readCompletionSequences = new Map<string, number>()
type TrackedSessionCompletion = {
  id: string
  graphId: string
  nodeId: string
  sessionId: string
  completionCursor: SessionCompletionCursor
}
const silentSessionCompletions = new Map<string, TrackedSessionCompletion>()
const sessionReadRefreshes = new Set<string>()
const TERMINAL_INTERACTION_EVENTS = new Set([
  'user_interaction_submitted', 'user_interaction_cancelled', 'user_interaction_expired',
])
const MAX_OTHER_ALERTS = 20
const MOBILE_QUERY = '(max-width: 760px)'

let navigationNonce = 0

function isMobileViewport() {
  return typeof window !== 'undefined' && window.matchMedia(MOBILE_QUERY).matches
}

export async function enableDesktopNotifications() {
  if (typeof Notification === 'undefined') return 'denied' as NotificationPermission
  if (Notification.permission === 'default') {
    notificationPermission.value = await Notification.requestPermission()
  } else {
    notificationPermission.value = Notification.permission
  }
  return notificationPermission.value
}

function showDesktopNotification(alert: WorkAlert) {
  if (isMobileViewport() || typeof Notification === 'undefined' || Notification.permission !== 'granted') return
  const { title, message } = workAlertCopy(alert)
  const notification = new Notification(`${alert.nodeName} · ${alert.graphId}`, {
    body: message || title,
    tag: alert.id,
    ...(alert.kind === 'work_persisted' ? { silent: true } : {}),
  })
  notification.onclick = () => {
    window.focus()
    if (!activateWorkAlert(alert)) notification.close()
  }
  if (alert.kind === 'user_interaction' || alert.kind === 'work_persisted') {
    desktopNotifications.set(alert.id, notification)
    notification.onclose = () => { desktopNotifications.delete(alert.id) }
  }
}

function nodeKey(graphId: string, nodeId: string) {
  return JSON.stringify([graphId, nodeId])
}

function completionKey(target: SessionTarget, sessionId: string, generation: string) {
  return JSON.stringify([target.graphId, target.nodeId, sessionId, generation])
}

function isReadCursor(
  target: SessionTarget,
  sessionId: string,
  cursor: SessionCompletionCursor | null,
) {
  return cursor !== null
    && cursor.sequence <= (readCompletionSequences.get(completionKey(target, sessionId, cursor.generation)) ?? 0)
}

function isReadCompletion(alert: Extract<WorkAlert, { kind: 'work_persisted' }>) {
  return isReadCursor(alert, alert.sessionId, alert.completionCursor)
}

export function acknowledgeSessionWorkAlerts(target: SessionTarget, sessionId: string, cursor: SessionCompletionCursor) {
  const key = completionKey(target, sessionId, cursor.generation)
  if (cursor.sequence <= (readCompletionSequences.get(key) ?? 0)) return
  readCompletionSequences.set(key, cursor.sequence)
  const silentKey = nodeKey(target.graphId, target.nodeId)
  const silentEntry = silentSessionCompletions.get(silentKey)
  if (silentEntry && silentEntry.sessionId === sessionId
    && isReadCursor(silentEntry, silentEntry.sessionId, silentEntry.completionCursor)) {
    silentSessionCompletions.delete(silentKey)
    useNodeUnread().acknowledge(silentEntry.graphId, silentEntry.nodeId, silentEntry.id)
  }
  alerts.value = alerts.value.filter(alert => {
    if (alert.kind !== 'work_persisted' || alert.graphId !== target.graphId
      || alert.nodeId !== target.nodeId || alert.sessionId !== sessionId || !isReadCompletion(alert)) return true
    closeDesktopNotification(alert.id)
    useNodeUnread().acknowledge(alert.graphId, alert.nodeId, alert.id)
    return false
  })
  const stillUnread = alerts.value.some(alert => alert.kind === 'work_persisted' && alert.graphId === target.graphId
    && alert.nodeId === target.nodeId && alert.sessionId === sessionId)
  if (!stillUnread) androidConversationNotice({ kind: 'session', graph: target.graphId, node: target.nodeId,
    session: sessionId, title: target.nodeId, unread: 0 })
}

function reconcileSessionWorkAlerts() {
  const unread = useNodeUnread()
  const targets: SessionTarget[] = []
  for (const alert of alerts.value) {
    if (alert.kind === 'work_persisted' && alert.completionCursor) targets.push(alert)
  }
  for (const [key, entry] of silentSessionCompletions) {
    if (unread.receipt(entry.graphId, entry.nodeId) !== entry.id) {
      silentSessionCompletions.delete(key)
      continue
    }
    targets.push(entry)
  }
  for (const target of targets) {
    const key = nodeKey(target.graphId, target.nodeId)
    if (sessionReadRefreshes.has(key)) continue
    sessionReadRefreshes.add(key)
    void listNodeSessions(target).then(({ sessions }) => {
      for (const session of sessions) {
        if (session.read_completion_cursor) acknowledgeSessionWorkAlerts(target, session.id, session.read_completion_cursor)
      }
    }).catch(error => {
      console.error('Failed to refresh session completion reminders.', error)
    }).finally(() => { sessionReadRefreshes.delete(key) })
  }
}

export function acknowledgeUserInteractionAlert(requestId: string) {
  const alertId = `user-interaction:${requestId}`
  seenAlertIds.add(alertId)
  dismissWorkAlert(alertId)
}

function reconcileUserInteractionAlerts() {
  for (const alert of alerts.value) {
    if (alert.kind !== 'user_interaction') continue
    void getUserInteraction(alert.requestId).then(request => {
      if (request.status !== 'pending' || request.desktop?.status === 'opened') {
        acknowledgeUserInteractionAlert(alert.requestId)
      }
    }).catch(error => {
      console.error('Failed to refresh the interaction reminder.', error)
    })
  }
}

export function notifyWorkAlertGraphEvent(payload: Record<string, unknown>) {
  if (payload.stream_snapshot === true) return
  if (payload.event === 'stream_gap') {
    reconcileUserInteractionAlerts()
    reconcileSessionWorkAlerts()
    return
  }
  if (payload.event === 'node_sessions_changed') {
    const { graph_id: graphId, node_instance_id: nodeId, read_completion_cursors: receipts } = payload
    if (typeof graphId === 'string' && typeof nodeId === 'string' && receipts && typeof receipts === 'object') {
      for (const [sessionId, value] of Object.entries(receipts)) {
        const cursor = parseCompletionCursor(value)
        if (cursor) acknowledgeSessionWorkAlerts({ graphId, nodeId }, sessionId, cursor)
      }
    }
    return
  }
  if (payload.event === 'node_session_read') {
    const { graph_id: graphId, node_instance_id: nodeId, session_id: sessionId } = payload
    const cursor = parseCompletionCursor(payload.completion_cursor)
    if (cursor && typeof graphId === 'string' && typeof nodeId === 'string' && typeof sessionId === 'string') {
      acknowledgeSessionWorkAlerts({ graphId, nodeId }, sessionId, cursor)
    }
    return
  }
  const isTerminalNotice = payload.event === 'runtime_notice' && payload.source === 'user_interaction'
    && typeof payload.stage === 'string' && TERMINAL_INTERACTION_EVENTS.has(payload.stage)
  const isTerminalEvent = typeof payload.event === 'string' && TERMINAL_INTERACTION_EVENTS.has(payload.event)
  if (isTerminalNotice || isTerminalEvent || (payload.event === 'user_interaction_delivery' && payload.desktop_status === 'opened')) {
    const requestId = isTerminalNotice ? parseInteractionNotice(payload)?.request_id : payload.request_id
    if (typeof requestId === 'string' && requestId.trim()) acknowledgeUserInteractionAlert(requestId.trim())
    return
  }
  const alert = normalizeWorkAlert(payload)
  if (!alert || seenAlertIds.has(alert.id)) return
  const popupEnabled = alert.kind === 'work_persisted'
    ? readCompletionPopupEnabled(payload.completion_popup_enabled)
    : true
  seenAlertIds.add(alert.id)
  if (alert.kind === 'work_persisted') {
    // Completion audio is independent of popup visibility and read receipts.
    void playCompletionTone(alert.id, payload.completion_sound_mode).catch(error => {
      console.error('Failed to play task completion sound.', error)
    })
  }
  let nextAlerts = alerts.value
  if (alert.kind === 'work_persisted') {
    if (isReadCompletion(alert)) return
    if (!isWorkConversationVisible(alert.graphId, alert.nodeId, alert.sessionId)) {
      androidConversationNotice({ kind: 'session', graph: alert.graphId, node: alert.nodeId,
        session: alert.sessionId, title: alert.nodeName, unread: 1 })
    }
    recordNodeUnread(alert.graphId, alert.nodeId, alert.id)
    const silentKey = nodeKey(alert.graphId, alert.nodeId)
    if (!popupEnabled) {
      if (alert.completionCursor) {
        silentSessionCompletions.set(silentKey, {
          id: alert.id,
          graphId: alert.graphId,
          nodeId: alert.nodeId,
          sessionId: alert.sessionId,
          completionCursor: alert.completionCursor,
        })
      } else {
        silentSessionCompletions.delete(silentKey)
      }
      return
    }
    silentSessionCompletions.delete(silentKey)
    if (!alert.completionCursor && isWorkConversationVisible(alert.graphId, alert.nodeId, alert.sessionId)) return
  } else {
    // 普通提醒保留原有数量限制，但不能挤掉尚待查看的落盘结果。
    const otherAlerts = alerts.value.filter(item => item.kind !== 'work_persisted')
    const oldest = otherAlerts[0]
    if (otherAlerts.length >= MAX_OTHER_ALERTS && oldest) {
      nextAlerts = nextAlerts.filter(item => item.id !== oldest.id)
    }
  }
  alerts.value = [...nextAlerts, alert]
  if (alert.kind === 'work_persisted' && hasVisibleWorkConversation()) return
  if (alert.kind !== 'work_persisted') void playWorkAlertTone()
  if (alert.kind !== 'work_persisted' || !usesNativeWorkAlerts()) showDesktopNotification(alert)
}

export function dismissWorkAlert(alertId: string) {
  alerts.value = alerts.value.filter((alert) => alert.id !== alertId)
  closeDesktopNotification(alertId)
}

function closeDesktopNotification(alertId: string) {
  const notification = desktopNotifications.get(alertId)
  desktopNotifications.delete(alertId)
  notification?.close()
}

export function activateWorkAlert(alert: WorkAlert) {
  if (alert.kind !== 'work_persisted') return false
  const graphId = String(alert.graphId || '').trim()
  const nodeId = String(alert.nodeId || '').trim()
  if (!graphId || !nodeId) return false
  navigationRequest.value = {
    graphId,
    nodeId,
    sessionId: alert.sessionId,
    nonce: ++navigationNonce,
  }
  dismissWorkAlert(alert.id)
  return true
}

export function completeWorkAlertNavigation(nonce: number) {
  if (navigationRequest.value?.nonce === nonce) navigationRequest.value = null
}

export function useWorkAlerts() {
  return {
    alerts: computed(() => alerts.value),
    visibleAlerts: computed(() => hasVisibleWorkConversation() ? alerts.value.filter(alert => alert.kind !== 'work_persisted') : alerts.value),
    latestAlert: computed(() => alerts.value[alerts.value.length - 1] || null),
    navigationRequest: computed(() => navigationRequest.value),
    audioReady: computed(() => audioReady.value),
    notificationPermission: computed(() => notificationPermission.value),
    dismissWorkAlert,
    activateWorkAlert,
    completeWorkAlertNavigation,
    enableWorkAlertAudio,
    enableDesktopNotifications,
  }
}
