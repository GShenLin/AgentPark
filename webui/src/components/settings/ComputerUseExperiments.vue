<script setup lang="ts">
import { computed } from 'vue'
import { t } from '../../i18n'

export type MoveSummary = {
  id: number
  name: string
  validated: boolean
  tracked_views: number
  observed_leads_ms: number[]
  verified_matches: number
  rejected: number
  timing_experiments: number
  recent_trials: { result: string; actual_ms: number }[]
}

export type ImpactTiming = {
  frame: number
  at_ms: number
  linked_move: number | null
  refuted: boolean
  replaced: boolean
  evidence: {
    response?: { control: string; companion?: string }
    press_lead_ms?: number
    gap_ms?: number
    overlap: boolean
  }
  finding: string
  next_test: string
  target_lead_ms?: number
  observed_horizon_ms?: number
}

const props = defineProps<{ moves: MoveSummary[]; impacts: ImpactTiming[]; query: string }>()
const msg = (key: string) => t('computerUse.experiment.' + key)
const filter = computed(() => props.query.toLowerCase().trim())
const matches = (...values: (string | number | undefined | null)[]) =>
  values.join(' ').toLowerCase().includes(filter.value)
const names = computed(() => new Map(props.moves.map(m => [m.id, m.name])))
const moves = computed(() => props.moves.filter(m => matches(m.name, m.id)))
const impacts = computed(() => props.impacts.filter(hit => matches(
  hit.frame, hit.linked_move, names.value.get(hit.linked_move ?? 0), msg(hit.finding), msg(hit.next_test),
  hit.evidence.response?.control, hit.evidence.response?.companion,
)).reverse())
</script>

<template>
  <details v-if="moves.length || impacts.length" class="experiments">
    <summary>{{ msg('moves') }} {{ moves.length }} · {{ msg('impacts') }} {{ impacts.length }}</summary>
    <p class="note">{{ msg('note') }}</p>
    <details v-if="impacts.length" open>
      <summary>{{ msg('latestFirst') }}</summary>
      <article v-for="(hit, i) in impacts" :key="i">
        <header>
          <strong>{{ msg('frame') }} {{ hit.frame }} · {{ (hit.at_ms / 1000).toFixed(2) }} s</strong>
          <span v-if="hit.linked_move != null">#{{ hit.linked_move }} {{ names.get(hit.linked_move) }}</span>
          <span v-if="hit.refuted || hit.replaced">{{ msg(hit.refuted ? 'refuted' : 'replaced') }}</span>
        </header>
        <div>
          <kbd v-if="hit.evidence.response">{{ [hit.evidence.response.companion, hit.evidence.response.control].filter(Boolean).join(' + ') }}</kbd>
          {{ msg(hit.finding) }}
          <span v-if="hit.evidence.press_lead_ms != null">
            · {{ msg(hit.evidence.press_lead_ms >= 0 ? 'before' : 'after') }} {{ Math.abs(hit.evidence.press_lead_ms) }} ms
          </span>
          <span v-if="hit.evidence.gap_ms != null"> · {{ msg('gap') }} {{ hit.evidence.gap_ms }} ms</span>
        </div>
        <p v-if="!hit.refuted && !hit.replaced">
          {{ msg(hit.next_test) }}
          <strong v-if="hit.target_lead_ms != null"> · {{ msg('proposed') }} {{ hit.target_lead_ms }} ms</strong>
          <span v-if="hit.observed_horizon_ms != null"> · {{ msg('horizon') }} {{ hit.observed_horizon_ms }} ms</span>
        </p>
      </article>
    </details>
    <details v-if="moves.length">
      <summary>{{ msg('identities') }}</summary>
      <article v-for="move in moves" :key="move.id">
        <header>
          <strong>#{{ move.id }} {{ move.name }}</strong>
          <span>{{ msg(move.validated ? 'identified' : 'collecting') }}</span>
        </header>
        <p>{{ msg('appearance') }} {{ move.observed_leads_ms.length }} · {{ msg('tracks') }} {{ move.tracked_views }}
          · {{ msg('matches') }} {{ move.verified_matches }} · {{ msg('rejects') }} {{ move.rejected }}
          · {{ msg('tests') }} {{ move.timing_experiments }}</p>
        <p v-if="move.recent_trials.length">{{ msg('outcomes') }}
          <span v-for="(trial, i) in move.recent_trials" :key="i"> · {{ msg(trial.result) }} {{ trial.actual_ms }} ms</span>
        </p>
      </article>
    </details>
  </details>
</template>

<style scoped>
.experiments { margin: 8px 0; border: 1px solid var(--settings-line); border-radius: 8px; padding: 8px 10px; }
summary { cursor: pointer; line-height: 1.7; }
details details { margin-top: 8px; }
article { padding: 9px 0; font-size: 12px; line-height: 1.7; border-top: 1px solid var(--settings-line); }
header { display: flex; gap: 8px; flex-wrap: wrap; justify-content: space-between; }
p { margin: 3px 0; color: var(--settings-muted,var(--text-secondary)); }
p strong { color: var(--text-primary); }
.note { font-size: 12px; line-height: 1.6; }
kbd { font-family: inherit; font-weight: 600; margin-right: 6px; }
</style>
