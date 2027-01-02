import { onScopeDispose, ref, shallowRef } from 'vue'
import type { MessageEnvelope } from '../api'
import { readSessionHistory, readSessionLive, stopSessionTurn, type SessionLive, type SessionTarget } from '../nodeSessionsApi'
import { subscribeAppEvents } from './useAppEventStream'

const ACTIVE_LIVE_POLL_MS = 450
const INITIAL_LIVE_POLL_MS = 1100
const IDLE_LIVE_POLL_MS = 4000
const LIVE_WAKE_EVENTS = new Set([
  'emit_enqueued',
  'node_session_enqueued',
  'node_dequeue',
  'node_input_committed',
  'executor_task_finished',
  'work_persisted_alert',
  'stream_gap',
])

export function useNodeSessionChat(
  target: SessionTarget,
  sessionId: string,
  report: (message: string) => void,
  onHistory?: (messages: MessageEnvelope[]) => void,
  isActive?: () => boolean,
) {
  // History is replaced as a snapshot and is never edited in place while the
  // composer is active. Avoid proxying every nested metadata/tool payload: a
  // large history otherwise makes unrelated draft keystrokes pay the deep
  // reactivity cost.
  const messages = shallowRef<MessageEnvelope[]>([])
  const renderedCompletionId = ref<string | null>(null)
  const live = ref<SessionLive | null>(null)
  const loading = ref(true)
  const problem = ref('')
  const stopping = ref(false)
  const controller = new AbortController()
  let historyVersion: string | undefined
  let historyRevision = 0
  let timer: ReturnType<typeof setTimeout> | undefined
  let polling = false
  let refreshRequested = false

  const isDocumentHidden = () =>
    typeof document !== 'undefined' && (document.hidden === true || document.visibilityState === 'hidden')
  const isPaused = () => isDocumentHidden() || (isActive ? !isActive() : false)

  function refresh() {
    if (isPaused()) return
    if (polling) {
      refreshRequested = true
      return
    }
    clearTimeout(timer)
    timer = undefined
    void poll()
  }

  async function poll() {
    if (controller.signal.aborted || isPaused()) return
    polling = true
    const signal = controller.signal
    try {
      const snapshot = await readSessionLive(target, sessionId, signal)
      if (signal.aborted) return
      if ((snapshot.node_id && snapshot.node_id !== target.nodeId)
        || (snapshot.graph_id && snapshot.graph_id !== target.graphId)) {
        console.error('Session live snapshot target mismatch.', {
          expected: { graphId: target.graphId, nodeId: target.nodeId, sessionId },
          received: { graphId: snapshot.graph_id, nodeId: snapshot.node_id, traceId: snapshot.trace_id },
        })
        return
      }
      const previous = live.value
      if (snapshot.active_turn_id && snapshot.live_message
        && (previous?.active_turn_id !== snapshot.active_turn_id || !previous.live_message)) {
        live.value = snapshot
      }
      if (snapshot.history_version !== historyVersion || previous?.active_turn_id !== snapshot.active_turn_id
        || (!!snapshot.unread_completion_id && renderedCompletionId.value !== snapshot.unread_completion_id)) {
        const revision = historyRevision
        const history = await readSessionHistory(target, sessionId, signal)
        if (signal.aborted) return
        if (revision === historyRevision) {
          messages.value = history
          historyVersion = snapshot.history_version
          renderedCompletionId.value = snapshot.unread_completion_id
          onHistory?.(history)
        }
      }
      if (snapshot.unread_completion_id === null) renderedCompletionId.value = null
      live.value = snapshot
      problem.value = ''
    } catch (error) {
      if (!signal.aborted) problem.value = error instanceof Error ? error.message : String(error)
    } finally {
      polling = false
      if (!signal.aborted) {
        loading.value = false
        if (!isPaused()) {
          const snapshot = live.value
          const active = !!snapshot?.active_turn_id || snapshot?.node_state === 'working'
          const delay = refreshRequested
            ? 0
            : active
              ? ACTIVE_LIVE_POLL_MS
              : snapshot === null
                ? INITIAL_LIVE_POLL_MS
                : IDLE_LIVE_POLL_MS
          refreshRequested = false
          timer = setTimeout(poll, delay)
        }
      }
    }
  }

  async function stop() {
    const turnId = live.value?.active_turn_id
    if (!turnId || stopping.value) return
    stopping.value = true
    try { await stopSessionTurn(target, sessionId, turnId) }
    catch (error) { report(error instanceof Error ? error.message : String(error)) }
    finally { stopping.value = false }
  }

  const onVisibilityChange = () => {
    if (isDocumentHidden()) {
      clearTimeout(timer)
      timer = undefined
      return
    }
    refresh()
  }
  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange)
  }

  const unsubscribe = subscribeAppEvents(event => {
    const eventName = String(event.event || '').trim()
    if (!LIVE_WAKE_EVENTS.has(eventName)) return
    if (eventName === 'stream_gap') {
      refresh()
      return
    }
    if (event.graph_id !== target.graphId || event.node_instance_id !== target.nodeId) return
    if (event.session_id && event.session_id !== sessionId) return
    refresh()
  })
  onScopeDispose(() => {
    unsubscribe()
    if (typeof document !== 'undefined') document.removeEventListener('visibilitychange', onVisibilityChange)
    controller.abort()
    clearTimeout(timer)
  })
  void poll()
  return {
    messages, renderedCompletionId, live, loading, problem, stopping, stop, refresh,
    invalidateHistory() { renderedCompletionId.value = null; historyVersion = undefined; historyRevision += 1 },
    loadTurnDetails: (turnId: string) => readSessionHistory(target, sessionId, controller.signal, turnId),
  }
}
