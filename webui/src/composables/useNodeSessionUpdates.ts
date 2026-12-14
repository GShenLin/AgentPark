import { onScopeDispose, ref, watch, type Ref } from 'vue'
import { listNodeSessions, type NodeSession, type SessionTarget } from '../nodeSessionsApi'
import { subscribeAppEvents } from './useAppEventStream'

const lifecycleEvents = new Set([
  'executor_task_submitted', 'executor_task_finished', 'executor_task_failed',
  'work_persisted_alert', 'node_session_read', 'node_session_enqueued', 'node_sessions_changed',
])

/** Events invalidate the list; the backend snapshot remains authoritative for every row. */
export function useNodeSessionUpdates(
  target: Ref<SessionTarget>, canRefresh: () => boolean, apply: (sessions: NodeSession[]) => void,
) {
  const revision = ref(0)
  const problem = ref('')
  let applied = 0
  const refresh = () => { revision.value += 1 }
  onScopeDispose(subscribeAppEvents(event => {
    if (event.event === 'stream_gap' || event.event === 'stream_snapshot'
      || (event.graph_id === target.value.graphId && event.node_instance_id === target.value.nodeId
        && lifecycleEvents.has(String(event.event)))) refresh()
  }))

  watch([target, canRefresh, revision], async ([node, permitted, requested], _, onCleanup) => {
    if (!permitted || requested === applied) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    try {
      const result = await listNodeSessions(node, controller.signal)
      if (!controller.signal.aborted) {
        applied = requested
        apply(result.sessions)
        problem.value = ''
      }
    } catch (error) {
      if (!controller.signal.aborted) problem.value = error instanceof Error ? error.message : String(error)
    }
  })
  return { refresh, problem }
}
