<script setup lang="ts">
import { computed, ref } from 'vue'
import { getActiveApiBase, requestApiJson } from '../../api'
import { t } from '../../i18n'
import ComputerUseExperiments, { type ImpactTiming, type MoveSummary } from './ComputerUseExperiments.vue'
import ActionButton from '../ActionButton.vue'
import FormTextInput from '../FormTextInput.vue'

type Binding = { control: string; gesture: string; context: string; meaning: string; evidence: string; requires: string | null }
type Row = { key: string; revision: string; application: string; updated: number } & (
  | { kind: 'bindings'; bindings: Binding[] }
  | { kind: 'maps'; surfaces: Record<string, string[]> }
  | { kind: 'learning'; latest: number; places: string[]; meter: string | null
    moves: MoveSummary[]; impact_timings: ImpactTiming[]
    prerequisites: { place:string; limitation:string; evidence:string }[]
    incidents: { evidence:string; response_effect:string; next_test:string; verify:string }[]
    reviews: { outcome: string; evidence: string; change: string; encounters: {actor:string;sequence:string}[] }[]
    journeys: { path: {place:string;attribution:string}[] }[]
    rules: { subject:string; prediction:string; eligible:boolean }[]
    mechanics: { id:number; hypothesis:string; experiment:string; criterion:string; verified:boolean
      control:string|null; intent:'avoid'|'prefer'|'observe'
      last:{source:'actor'|'player'|'statement'; before:number; after:number; evidence:string
        feedback:'support'|'contradict'|'unclear'; actual_press_ms:number|null}[] }[]
    cue_examples: {source:string; frames:number[]; cue:{pattern:string; hue:number; control:string; below:number|null; rise:number|null; fall:number|null}}[]
    entry_examples: {source:string; bars:number; cues:number}[]
    references: {question:string; note:string}[] }
)
type Library = { path: string; space: string; records: Row[] }
const props = defineProps<{space:string}>()
const msg = (key: string) => t('computerUse.' + key)
const library = ref<Library>()
const busy = ref(false)
const error = ref('')
const query = ref('')
const matches = (o: unknown) => JSON.stringify(o).toLowerCase().includes(query.value.trim().toLowerCase())
const rows = computed(() => library.value?.records.filter(matches) ?? [])
const changed = computed(() => library.value && props.space !== library.value.space)
async function refresh(payload?: object) {
  busy.value = true
  error.value = ''
  try {
    library.value = await requestApiJson(getActiveApiBase(), '/api/settings/computer-use/library',
      payload ? { method: 'POST', body: JSON.stringify(payload) } : {}) as Library
  } catch (e) {
    error.value = e instanceof Error ? e.message : String(e)
  } finally {
    busy.value = false
  }
}
function edit(row: Row, action: 'archive' | 'remove' | 'correct', index?: number) {
  if (busy.value || changed.value) return
  let meaning
  if (action === 'correct' && row.kind === 'bindings' && index != null) {
    meaning = window.prompt(msg('correct'), row.bindings[index]!.meaning)?.trim()
    if (!meaning || meaning === row.bindings[index]!.meaning) return
  } else if (!window.confirm(msg('confirmArchive'))) return
  const { kind, key, revision } = row
  void refresh({ action, kind, key, revision, index, meaning, space: props.space })
}
</script>
<template>
  <div class="library">
    <div class="tools">
      <ActionButton compact :disabled="busy" @click="refresh()">{{ msg(library ? 'refresh' : 'browse') }}</ActionButton>
      <FormTextInput v-if="library" v-model="query" type="search" :placeholder="msg('search')" />
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-if="changed">{{ msg('saveFirst') }}</p>
    <template v-if="library && !changed">
      <p>{{ library.path }}</p>
      <p v-if="!rows.length">{{ msg('noResults') }}</p>
      <details v-for="row in rows" :key="row.key + row.kind">
        <summary>
          <strong>{{ msg(row.kind) }}</strong> ·
          {{ row.kind === 'learning' ? `${msg('reviews')} ${row.latest}` : row.kind === 'maps' ? Object.keys(row.surfaces).join(' / ') : row.bindings.length }}
          <small>{{ row.application.slice(0, 10) }} · {{ new Date(row.updated).toLocaleString() }}</small>
        </summary>
        <template v-if="row.kind === 'bindings'">
          <div v-for="(b,i) in row.bindings" v-show="matches(b) || matches(row.application)" :key="i" class="item">
            <div><kbd>{{ b.control }}</kbd> {{ b.meaning }} · {{ b.context }} / {{ b.gesture }} {{ b.requires }}
              <p>{{ b.evidence }}</p>
            </div>
            <div class="tools">
              <ActionButton compact :disabled="busy" @click="edit(row,'correct',i)">{{ msg('correct') }}</ActionButton>
              <ActionButton compact :disabled="busy" @click="edit(row,'remove',i)">{{ msg('remove') }}</ActionButton>
            </div>
          </div>
        </template>
        <template v-else-if="row.kind === 'learning'">
          <p>{{ msg('reviews') }} {{ row.latest }} · {{ msg('journeys') }} {{ row.journeys.length }} · {{ msg('rules') }} {{ row.rules.length }}</p>
          <ComputerUseExperiments :moves="row.moves" :impacts="row.impact_timings" :query="matches(row.application) ? '' : query" />
          <p>{{ row.places.join(' / ') }}</p>
          <p v-if="row.meter">{{ msg('meter') }} · {{ row.meter }}</p>
          <details v-if="row.mechanics.length">
            <summary>{{ msg('mechanics') }} · {{ row.mechanics.length }}</summary>
            <section v-for="rule in row.mechanics" :key="rule.id">
              <p><strong>#{{ rule.id }} · {{ msg(rule.verified ? 'verified' : 'hypothesis') }}</strong>
                {{ rule.hypothesis }}</p>
              <p>{{ msg('intent.' + rule.intent) }} <kbd v-if="rule.control">{{ rule.control }}</kbd>
                · {{ rule.experiment }}</p>
              <p>{{ msg('criterion') }} · {{ rule.criterion }}</p>
              <p v-for="(trial, i) in rule.last" :key="i">
                {{ msg('source.' + trial.source) }} · {{ msg('feedback.' + trial.feedback) }}
                · {{ msg('replayFrames') }} {{ trial.before }}–{{ trial.after }}
                <span v-if="trial.actual_press_ms != null"> · {{ trial.actual_press_ms }} ms</span>
                · {{ trial.evidence }}
              </p>
            </section>
          </details>
          <details v-if="row.cue_examples.length || row.entry_examples.length">
            <summary>{{ msg('signals') }} {{ row.cue_examples.length }} · {{ msg('entries') }} {{ row.entry_examples.length }}</summary>
            <p>{{ msg('signalNote') }}</p>
            <p v-for="(item,i) in row.cue_examples" :key="'signal-'+i">
              #{{ i+1 }} · {{ item.cue.pattern }} · {{ item.cue.hue }}° · {{ item.cue.below ?? item.cue.rise ?? item.cue.fall }}
              → <kbd>{{ item.cue.control }}</kbd> · {{ item.source }} · {{ msg('frames') }} {{ item.frames.join(', ') }}
            </p>
            <details>
              <summary>{{ msg('entries') }}</summary>
              <p v-for="(item,i) in row.entry_examples" :key="'entry-'+i">
                {{ item.source }} · {{ msg('meter') }} × {{ item.bars }} · {{ msg('signals') }} × {{ item.cues }}
              </p>
            </details>
          </details>
          <p v-for="rule in row.rules" :key="rule.subject">{{ rule.subject }} · {{ msg(rule.eligible ? 'eligible' : 'shadow') }} · {{ rule.prediction }}</p>
          <p v-for="item in row.prerequisites" :key="item.place + item.limitation">{{ item.place }} · {{ item.limitation }} · {{ item.evidence }}</p>
          <details v-for="(e,i) in [...row.incidents].reverse()" :key="'incident-'+i">
            <summary>{{ msg('incident') }} · {{ e.evidence }}</summary>
            <p>{{ e.response_effect }}</p><p>{{ e.next_test }}</p><p>{{ e.verify }}</p>
          </details>
          <details v-for="(r,i) in [...row.reviews].reverse()" :key="i">
            <summary>#{{ row.latest-i }} · {{ r.outcome }} · {{ r.evidence }}</summary>
            <p v-for="e in r.encounters" :key="e.sequence">{{ e.actor }} · {{ e.sequence }}</p>
            <p>{{ r.change }}</p>
          </details>
          <details v-if="row.journeys.length">
            <summary>{{ msg('journeys') }}</summary>
            <p v-for="(j,i) in row.journeys" :key="i">{{ j.path.map(p => p.place + ' (' + p.attribution + ')').join(' → ') }}</p>
          </details>
          <details v-for="note in row.references" :key="note.question">
            <summary>{{ note.question }}</summary><p>{{ note.note }}</p>
          </details>
        </template>
        <template v-else>
          <p v-for="(labels,name) in row.surfaces" :key="name">{{ name }} · {{ labels.join(' / ') }}</p>
        </template>
        <ActionButton compact :disabled="busy" @click="edit(row,'archive')">{{ msg('archive') }}</ActionButton>
      </details>
    </template>
  </div>
</template>
<style scoped>
.library { font-size: 13px; overflow-wrap: anywhere; margin-top: 12px; }
.tools,.item { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.item { justify-content: space-between; padding: 8px 0; border-top: 1px solid var(--settings-line); }
p,small { color: var(--settings-muted,var(--text-secondary)); font-size: 12px; line-height: 1.6; margin: 4px 0; }
details { padding: 8px 10px; border: 1px solid var(--settings-line,var(--border-subtle)); border-radius: 8px; margin: 8px 0; }
summary { cursor:pointer; line-height:1.7; }
small { display:block; }
kbd { font-weight:600; }
[role=alert] { color:var(--accent-amber); }
</style>
