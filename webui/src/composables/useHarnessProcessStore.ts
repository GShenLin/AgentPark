import { computed, ref, type ComputedRef, type Ref } from 'vue'
import { getActiveApiBase } from '../api'
import { listGraphHarnessProcesses, type HarnessProcess } from '../harnessApi'
import { subscribeAppEvents } from './useAppEventStream'

const FAST_POLL_MS = 2000
const STEADY_POLL_MS = 5000
const EVENT_DEBOUNCE_MS = 300
const ACTION_BOOST_MS = 6000
const TRANSITION_STATES = new Set(['starting', 'stopping'])
const REFRESH_EVENTS = new Set([
  'emit_enqueued',
  'node_session_enqueued',
  'node_dequeue',
  'node_input_committed',
  'executor_task_finished',
  'stream_gap',
])

interface GraphBucket {
  key: string
  graphId: string
  subscribers: Map<string, number>
  processes: Ref<Record<string, HarnessProcess>>
  error: Ref<string>
  timer: ReturnType<typeof setTimeout> | undefined
  debounceTimer: ReturnType<typeof setTimeout> | undefined
  microtaskQueued: boolean
  inFlight: boolean
  pendingRefresh: boolean
  boostUntil: number
  unsubscribeEvents: () => void
  onVisibilityChange: () => void
}

const buckets = new Map<string, GraphBucket>()

function bucketKey(graphId: string): string {
  return `${getActiveApiBase()}::${graphId}`
}

function isHidden(): boolean {
  return typeof document !== 'undefined' && (document.hidden === true || document.visibilityState === 'hidden')
}

function nextPollDelay(bucket: GraphBucket): number {
  if (Date.now() < bucket.boostUntil) return FAST_POLL_MS
  const map = bucket.processes.value
  for (const item of Object.values(map)) {
    if (TRANSITION_STATES.has(item.state)) return FAST_POLL_MS
  }
  return STEADY_POLL_MS
}

function schedule(bucket: GraphBucket, delayMs: number): void {
  if (bucket.timer !== undefined) clearTimeout(bucket.timer)
  bucket.timer = undefined
  if (bucket.subscribers.size === 0 || isHidden()) return
  bucket.timer = setTimeout(() => {
    bucket.timer = undefined
    void fetchBucket(bucket)
  }, delayMs)
}

async function fetchBucket(bucket: GraphBucket): Promise<void> {
  if (bucket.subscribers.size === 0 || isHidden()) return
  if (bucket.inFlight) {
    bucket.pendingRefresh = true
    return
  }
  const nodeIds = Array.from(bucket.subscribers.keys()).sort()
  if (nodeIds.length === 0) return

  bucket.inFlight = true
  try {
    const result = await listGraphHarnessProcesses(bucket.graphId, nodeIds)
    if (bucket.subscribers.size === 0) return
    const next: Record<string, HarnessProcess> = { ...bucket.processes.value }
    for (const item of result.processes || []) {
      next[item.node_id] = item
    }
    bucket.processes.value = next
    bucket.error.value = ''
  } catch (err) {
    if (bucket.subscribers.size > 0) {
      bucket.error.value = err instanceof Error ? err.message : String(err)
    }
  } finally {
    bucket.inFlight = false
    if (bucket.subscribers.size > 0 && !isHidden()) {
      const followUp = bucket.pendingRefresh
      bucket.pendingRefresh = false
      schedule(bucket, followUp ? 0 : nextPollDelay(bucket))
    }
  }
}

function createBucket(key: string, graphId: string): GraphBucket {
  const bucket: GraphBucket = {
    key,
    graphId,
    subscribers: new Map(),
    processes: ref<Record<string, HarnessProcess>>({}),
    error: ref(''),
    timer: undefined,
    debounceTimer: undefined,
    microtaskQueued: false,
    inFlight: false,
    pendingRefresh: false,
    boostUntil: 0,
    unsubscribeEvents: () => {},
    onVisibilityChange: () => {},
  }

  bucket.unsubscribeEvents = subscribeAppEvents(event => {
    const eventName = String(event.event || '').trim()
    if (!REFRESH_EVENTS.has(eventName)) return
    if (eventName !== 'stream_gap' && String(event.graph_id || '') !== graphId) return
    if (isHidden() || bucket.subscribers.size === 0) return
    if (bucket.debounceTimer !== undefined) clearTimeout(bucket.debounceTimer)
    bucket.debounceTimer = setTimeout(() => {
      bucket.debounceTimer = undefined
      void fetchBucket(bucket)
    }, EVENT_DEBOUNCE_MS)
  })

  bucket.onVisibilityChange = () => {
    if (isHidden()) {
      if (bucket.timer !== undefined) {
        clearTimeout(bucket.timer)
        bucket.timer = undefined
      }
      return
    }
    if (bucket.subscribers.size > 0) void fetchBucket(bucket)
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', bucket.onVisibilityChange)
  }
  buckets.set(key, bucket)
  return bucket
}

function disposeBucket(bucket: GraphBucket): void {
  if (bucket.timer !== undefined) clearTimeout(bucket.timer)
  if (bucket.debounceTimer !== undefined) clearTimeout(bucket.debounceTimer)
  bucket.unsubscribeEvents()
  if (typeof document !== 'undefined') {
    document.removeEventListener('visibilitychange', bucket.onVisibilityChange)
  }
  buckets.delete(bucket.key)
}

export interface HarnessProcessSubscription {
  state: ComputedRef<HarnessProcess | null>
  error: ComputedRef<string>
  release: () => void
}

export function subscribeHarnessProcess(graphId: string, nodeId: string): HarnessProcessSubscription {
  const key = bucketKey(graphId)
  let bucket = buckets.get(key)
  const isNewBucket = !bucket
  if (!bucket) bucket = createBucket(key, graphId)

  const prevCount = bucket.subscribers.get(nodeId) ?? 0
  bucket.subscribers.set(nodeId, prevCount + 1)

  // Coalesce many cards mounting in the same synchronous render tick into a single batch request.
  if (isNewBucket || !bucket.processes.value[nodeId]) {
    if (bucket.inFlight) {
      bucket.pendingRefresh = true
    } else if (!bucket.microtaskQueued) {
      bucket.microtaskQueued = true
      const targetBucket = bucket
      queueMicrotask(() => {
        targetBucket.microtaskQueued = false
        if (targetBucket.subscribers.size > 0 && !isHidden()) {
          void fetchBucket(targetBucket)
        }
      })
    }
  }

  const activeBucket = bucket
  let released = false
  return {
    state: computed(() => activeBucket.processes.value[nodeId] ?? null),
    error: computed(() => activeBucket.error.value),
    release() {
      if (released) return
      released = true
      const current = activeBucket.subscribers.get(nodeId) ?? 0
      if (current <= 1) activeBucket.subscribers.delete(nodeId)
      else activeBucket.subscribers.set(nodeId, current - 1)
      if (activeBucket.subscribers.size === 0) disposeBucket(activeBucket)
    },
  }
}

export function patchHarnessProcess(process: HarnessProcess): void {
  const bucket = buckets.get(bucketKey(process.graph_id))
  if (!bucket) return
  bucket.processes.value = { ...bucket.processes.value, [process.node_id]: process }
  bucket.error.value = ''
  bucket.boostUntil = Date.now() + ACTION_BOOST_MS
  if (!isHidden() && !bucket.inFlight) schedule(bucket, nextPollDelay(bucket))
}

export function __resetHarnessProcessStoreForTests(): void {
  for (const bucket of Array.from(buckets.values())) {
    disposeBucket(bucket)
  }
}
