<script setup lang="ts">
import { computed, ref } from 'vue'
import { t } from '../../i18n'
import type { SettingsDocument } from '../../settingsApi'
import MissionCore from './MissionCore.vue'
import { duration, satellites, timeOfDay, useMissionActivity, type Role } from './missionActivity'

const props = defineProps<{
  settings: Record<string, unknown>
  automatic?: SettingsDocument['automatic_actor']
  expert?: NonNullable<SettingsDocument['director_profiles']>[number]
}>()
const { session, sessions, phase, live, error, clock, selected, refresh } = useMissionActivity()
const screen = ref<HTMLDialogElement>()
const expanded = ref(false)
const focus = ref<Role>('director')
const log = ref(false)
const msg = (key: string) => t('mission.' + key)
const ink = {
  director: '#59f6ef', observer: '#50e4ff', research: '#ffc172', planner: '#bc9aff',
  actor: '#56f6b3', review: '#74afff', verifier: '#ff93c3',
}
const glyph = {
  observer: 'M1 12Q12 -4 23 12Q12 28 1 12Z M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0',
  research: 'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M3 12h18M12 3Q4 12 12 21Q20 12 12 3',
  planner: 'M7 18a2.5 2.5 0 1 1-5 0 2.5 2.5 0 1 1 5 0M7 18h10a3 3 0 0 0 0-6H7A3 3 0 0 1 7 6h12m-3-3 3 3-3 3',
  actor: 'M7 6h10Q20 6 21 11l1 6q0 5-6-1H8q-6 6-6 1l1-6Q4 6 7 6ZM6 11h4M8 9v4M15 12h.4m2-2h.4',
  review: 'M12 6Q8 3 2 5v14q6-2 10 1 4-3 10-1V5q-6-2-10 1v14M5 9l4 1m-4 3 4 1m6-4 4-1m-4 5 4-1',
  verifier: 'M12 2 3 6v5q0 7 9 11 9-4 9-11V6L12 2ZM8 12l3 3 5-6',
}
const traces = ['M272 78 H323 L390 145 H429', 'M272 230 H319 L353 196 H395', 'M272 382 H314 L367 329 V302 L414 255 H440']
const node = (r: Role) => session.value?.nodes[r]
const current = computed(() => node(focus.value))
const state = (r: Role) => {
  const n = node(r)
  if (!n) return r === 'observer' && !props.settings.ov25_observer ? 'off' : 'idle'
  if (n.state === 'working' && !live.value) return 'stopped'
  return n.state
}
const active = (r: Role) => live.value && state(r) === 'working'
function action(r: Role) {
  if (error.value || phase.value === 'disconnected') return msg(phase.value)
  const a = node(r)?.action
  if (!a || state(r) === 'stopped') return msg(state(r))
  return msg(a)
}
function model(r: Role): string {
  if (node(r)) return node(r)!.model
  if (r === 'observer') return props.settings.ov25_observer ? 'OneVision 2.5 · 4B' : ''
  const binding = props.settings[r] as { source: string; model: string } | undefined
  if (binding?.source === 'actor' && r !== 'actor') return model('actor')
  if (binding?.source === 'auto') return (r === 'director' ? props.expert : props.automatic)?.model || ''
  return binding?.model || ''
}
function select(role: Role) {
  focus.value = role
  log.value = false
}
function expand() {
  if (expanded.value) screen.value?.close()
  else {
    screen.value?.showModal()
    expanded.value = true
  }
}
const end = computed(() => live.value ? clock.value : session.value?.updated || 0)
const metrics = computed(() => [
  [msg('round'), session.value?.round ?? '—'],
  [msg('decisions'), session.value?.decisions ?? '—'],
  [msg('searches'), session.value?.searches ?? '—'],
  [msg('elapsed'), session.value ? duration(end.value - session.value.started) : '—'],
])
</script>

<template>
  <dialog ref="screen" class="mission-screen" :aria-label="msg('title')" @close="expanded = false"></dialog>
  <Teleport :to="screen || 'body'" :disabled="!expanded">
    <div class="mission-panel" :class="{ expanded }" :data-phase="phase">
      <div class="mc-top">
        <svg width="25" height="27" viewBox="0 0 26 28" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
          <path d="M13 1 24 7v14l-11 6-11-6V7Z M6 10l7 4 7-4M6 15l7 4 7-4M13 6l3 2-3 2-3-2Z"/>
        </svg>
        <strong>{{ msg('title') }}</strong>
        <span class="mc-signal" :class="{ live, warn: error || ['paused','disconnected','failed'].includes(phase) }" role="status">
          <i></i>{{ msg(phase) }}
        </span>
        <select v-if="sessions.length > 1" v-model="selected" :aria-label="msg('sessions')">
          <option value="">{{ msg('auto') }}</option>
          <option v-for="s in sessions" :key="s.id" :value="s.id">{{ s.id.slice(0, 8) }} · {{ msg(s.phase) }}</option>
        </select>
        <button type="button" class="mc-expand" @click="expand" :aria-label="msg(expanded ? 'collapse' : 'expand')" :title="msg(expanded ? 'collapse' : 'expand')">
          <svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true">
            <path :d="expanded ? 'M3 9h6V3M21 9h-6V3M3 15h6v6M21 15h-6v6' : 'M3 9V3h6M21 9V3h-6M3 15v6h6M21 15v6h-6'"/>
          </svg>
        </button>
      </div>
      <div class="mc-stats">
        <span v-for="[label,value] in metrics" :key="label">{{ label }} <b>{{ value }}</b></span>
      </div>
      <div v-if="error" class="mc-notice" role="alert">{{ msg('offlineHelp') }} {{ error }}
        <button type="button" @click="refresh">{{ msg('retry') }}</button>
      </div>
      <div v-else-if="phase === 'disconnected'" class="mc-notice">{{ msg('stale') }}</div>
      <div v-else-if="session?.ended" class="mc-notice">{{ msg('historical') }} · {{ msg('reason') }} — {{ session.reason }}</div>
      <div v-if="session?.objective" class="mc-goal" :title="session.objective"><b>{{ msg('objective') }}</b><span>{{ session.objective }}</span></div>
      <div class="mc-map">
        <svg class="mc-wires" viewBox="0 0 1000 460" preserveAspectRatio="none" fill="none" aria-hidden="true">
          <g v-for="(r,i) in satellites" :key="r" :transform="i%2 ? 'translate(1000 0) scale(-1 1)' : undefined"
            :class="{ flow: active(r) }" :style="{ color: ink[r] }" stroke="currentColor">
            <path :d="traces[Math.floor(i/2)]" stroke-width="6" opacity=".08"/>
            <path :d="traces[Math.floor(i/2)]" stroke-width="1.35" opacity=".65"/>
            <path v-if="active(r)" :d="traces[Math.floor(i/2)]" class="mc-stream" stroke-width="2.6" stroke-dasharray="14 72"/>
            <circle cx="288" :cy="78 + Math.floor(i/2)*152" r="3" fill="currentColor"/>
          </g>
        </svg>
        <button type="button" data-node="director" class="mc-core" :aria-pressed="focus==='director' && !log" @click="select('director')">
          <MissionCore :active="active('director')" />
          <strong>{{ msg('director') }}</strong>
          <span class="mc-model">{{ model('director') }}</span>
          <span class="mc-action" :data-state="state('director')"><i></i>{{ action('director') }}</span>
        </button>
        <button v-for="r in satellites" type="button" :key="r" :data-node="r" class="mc-sat" :data-state="state(r)"
          :style="{ '--ink': ink[r] }" :aria-pressed="focus===r && !log" @click="select(r)">
          <span class="mc-body">
            <span class="mc-name">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round" aria-hidden="true"><path :d="glyph[r]"/></svg>
              <strong>{{ msg(r) }}</strong>
            </span>
            <span class="mc-action"><i></i>{{ action(r) }}</span>
            <span class="mc-line">{{ node(r)?.assignment || node(r)?.detail || model(r) || msg(r+'Help') }}</span>
          </span>
        </button>
      </div>
      <div class="mc-inspect" :style="{ '--ink': ink[focus] }">
        <div class="mc-tabs">
          <button type="button" :aria-pressed="!log" @click="log=false">{{ msg('overview') }}</button>
          <button type="button" :aria-pressed="log" @click="log=true">{{ msg('feed') }}</button>
          <small v-if="session">{{ msg('signal') }} {{ timeOfDay(session.updated) }}</small>
        </div>
        <div v-if="log" class="mc-scroll">
          <span v-if="!session?.events.length">{{ msg('noEvents') }}</span>
          <button v-for="(e,i) in session?.events.slice().reverse()" type="button" :key="i" class="mc-event" @click="select(e.role)">
            <time>{{ timeOfDay(e.at) }}</time><b :style="{color: ink[e.role]}">{{ msg(e.role) }}</b>
            <span>{{ msg(e.action) }} {{ e.detail }}</span>
          </button>
        </div>
        <div v-else class="mc-scroll">
          <div class="mc-heading">
            <strong>{{ msg(focus) }}</strong>
            <span v-if="focus === 'director'">{{ session?.provider || expert?.provider_id }}</span>
            <span>{{ model(focus) }}</span>
            <span v-if="focus==='director' && session">{{ session.effort }} · {{ session.profile }}</span>
          </div>
          <div v-if="current" class="mc-telemetry">
            <span>{{ action(focus) }}</span>
            <span>{{ msg('since') }} {{ duration(end-current.since) }}</span>
            <span v-if="current.frame != null">{{ msg('frame') }} #{{ current.frame }}</span>
            <span v-if="current.latency != null">{{ msg('latency') }} {{ current.latency }} ms</span>
          </div>
          <div v-else-if="phase==='standby'">{{ msg('idleHelp') }}</div>
          <div v-if="session?.objective"><b>{{ msg('objective') }}</b> {{ session.objective }}</div>
          <div v-if="current?.assignment"><b>{{ msg('task') }}</b> {{ current.assignment }}</div>
          <div v-if="focus==='director' && session?.evidence"><b>{{ msg('detail') }}</b> {{ session.evidence }}</div>
          <div v-if="current?.detail"><b>{{ msg('result') }}</b> {{ current.detail }}</div>
          <div v-if="!current?.assignment && !current?.detail">{{ msg(focus+'Help') }}</div>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped src="./missionControl.css"></style>
