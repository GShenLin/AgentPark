import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { getActiveApiBase, requestApiJson } from '../../api'

export const satellites = ['observer', 'research', 'planner', 'actor', 'review', 'verifier'] as const
export type Role = typeof satellites[number] | 'director'
type NodeState = {
  model: string; action: string; state: 'ready' | 'working' | 'waiting' | 'failed' | 'off' | 'stopped'
  detail: string; assignment: string; since: number; frame: number | null; latency: number | null
}
export type MissionSession = {
  id: string; profile: string; provider: string; effort: string; web: string; phase: string; round: number
  started: number; updated: number; ended: boolean; reason: string; evidence: string; objective: string
  decisions: number; searches: number; nodes: Record<Role, NodeState>
  events: { at: number; role: Role; action: string; detail: string }[]
}
type Activity = { now: number; sessions: MissionSession[] }

export function duration(ms: number) {
  const secs = Math.max(0, Math.floor(ms / 1000))
  return [Math.floor(secs / 3600), Math.floor(secs / 60) % 60, secs % 60]
    .map(n => String(n).padStart(2, '0')).join(':')
}

export function timeOfDay(ms: number) {
  return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
}

export function useMissionActivity() {
  const snapshot = shallowRef<Activity>()
  const error = ref('')
  const selected = ref('')
  const clock = ref(0)
  const sessions = computed(() => snapshot.value?.sessions ?? [])
  const session = computed(() => sessions.value.find(s => s.id === selected.value)
    ?? sessions.value.find(s => !s.ended && s.phase !== 'disconnected') ?? sessions.value[0])
  const phase = computed(() => error.value ? 'offline' : session.value?.phase ?? (snapshot.value ? 'standby' : 'connecting'))
  const live = computed(() => !!session.value && !session.value.ended && !['offline', 'disconnected'].includes(phase.value))
  let timer: ReturnType<typeof setTimeout>
  let controller: AbortController | undefined
  function stop() {
    clearTimeout(timer)
    controller?.abort()
    controller = undefined
  }
  async function refresh() {
    stop()
    if (document.visibilityState === 'hidden') return
    const request = controller = new AbortController()
    const deadline = setTimeout(() => request.abort(), 7500)
    try {
      const data = await requestApiJson(getActiveApiBase(), '/api/settings/computer-use/activity',
        { signal: request.signal, cache: 'no-store' }) as Activity
      if (controller !== request) return
      if (!Array.isArray(data?.sessions) || !Number.isFinite(data.now)) throw new Error('Invalid activity response')
      snapshot.value = data
      clock.value = data.now
      error.value = ''
    } catch (e) {
      if (controller === request) error.value = e instanceof Error ? e.message : String(e)
    } finally {
      clearTimeout(deadline)
      if (controller === request) timer = setTimeout(refresh, live.value ? 1200 : 3500)
    }
  }
  onMounted(() => {
    document.addEventListener('visibilitychange', refresh)
    void refresh()
  })
  onUnmounted(() => {
    document.removeEventListener('visibilitychange', refresh)
    stop()
  })
  return { session, sessions, phase, live, error, clock, selected, refresh }
}
