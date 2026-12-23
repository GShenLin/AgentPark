"""Scoped, evidence-backed long-horizon memory. No access to the live scheduler or device."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import re
from time import perf_counter

from src.runtime_cancellation import raise_if_cancel_requested
from ...realtime.observed_meter import Meter
from .attempt_input_evidence import (
    AttemptInputEvidence, dedupe_revised_route_for_prompt, plan_anchor_for_lesson,
    resolve_loss_evidence_clip, snapshot_episode_inputs, summarize_loss_input_evidence,
)
from .contracts import (
    Crossing,
    Debrief,
    LearningOptions,
    Prerequisite,
    Travel,
    dedupe_prerequisites,
    verify_debrief_memory_admission,
)
from .cue_memory import CueExample, EntryExample
from .field_trials import DetectorBank
from .incident_review import IncidentLesson
from .meter_calibration import InsufficientCalibration, calibrate, measure
from .meter_review import identify
from .mission_evidence import Landmark, TrackedObjective
from .planning import Plan
from .recording import Episode
from .replay import fingerprint
from .review import review_episode, timing, input_windows
from .review_diagnostics import capture_meter_trace, current_review_recorder
from .teaching import Curriculum
from .effect_evidence import action_effects, isolated_effects, resource_history
from .opener_audit import audit_opening_skills, demote_harmful_entries
from ..limitation_memory import PREREQUISITE_LIMIT
from ..terminal_screen import TerminalScreen, build_terminal_screen, merge_terminal_screens
from .wayfinding import CrossingAtlas


_STOP_TRACE_RE = re.compile(r'^frame\s+\d+\s+(debrief|blocked|done|needs_confirmation):')


def _split_actor_trace(trace) -> tuple[list[str], str | None]:
    """Separate non-terminal Actor trace entries from any untrusted Actor stop claim."""
    recent = [str(item) for item in (trace or ())[-4:]]
    non_stop: list[str] = []
    stop_note: str | None = None
    for entry in recent:
        if _STOP_TRACE_RE.match(entry):
            stop_note = entry
        else:
            non_stop.append(entry)
    return non_stop, stop_note


@dataclass(frozen=True)
class Lesson:
    number: int
    debrief: Debrief
    changes: tuple[dict, ...]
    input_evidence: AttemptInputEvidence | None = None

    def reminder(self):
        d = self.debrief
        item = dict(id=self.number, outcome=d.outcome, evidence=d.evidence, hypothesis=d.hypothesis,
                    uncertainty=d.uncertainty, change=d.change, plan=d.plan.model_dump())
        if d.terminal_evidence is not None:
            item['terminal_evidence'] = d.terminal_evidence.model_dump()
        if (self.input_evidence is not None
                and self.input_evidence.attempt_id == self.number
                and self.input_evidence.losses):
            item['input_evidence'] = self.input_evidence.compact()
        return item


class Strategy:
    """Only the owner of a completed attempt can append. Evidence remains scoped to one application."""

    def __init__(self):
        self.lessons: deque[Lesson] = deque(maxlen=10)
        self.detectors = DetectorBank()
        self.curriculum = Curriculum()
        self.cue_examples: list[CueExample] = []
        self.entry_examples: list[EntryExample] = []
        self.number = 0
        self.plan: Plan | None = None
        self.tracked: TrackedObjective | None = None
        self.markers: tuple[Landmark, ...] = ()
        self.meter: Meter | None = None
        self.answers: dict[str, dict] = {}
        self.objectives: deque[dict] = deque(maxlen=12)
        self.prerequisites: deque[Prerequisite] = deque(maxlen=PREREQUISITE_LIMIT)
        self.incidents: deque[IncidentLesson] = deque(maxlen=8)
        self.atlas = CrossingAtlas()
        self.journeys: deque[Travel] = deque(maxlen=14)
        self.places: deque[str] = deque(maxlen=24)
        self.routes: list = []
        self.trails: list = []
        self.terminal_screens: list[TerminalScreen] = []
        self.counts_per_revolution: int | None = None
        self.counts_per_half: int | None = None
        self.default_guard = None
        self.last_opener_audit: list[dict] = []

    def remember_incidents(self, events):
        for event in events:
            if event['status'] in ('adopted', 'post_play') and 'lesson' in event:
                note = IncidentLesson.model_validate(event['lesson'])
                if note not in self.incidents:
                    self.incidents.append(note)

    def recent_prerequisites(self, limit: int | None = None) -> list[Prerequisite]:
        return dedupe_prerequisites(self.prerequisites, limit=limit)

    def remember_limits(self, progress):
        entries = list(self.prerequisites)
        source = progress.get('limitations', progress.get('history', []))
        for event in source:
            raw_limit = event.get('limitation')
            if not raw_limit:
                continue
            limitation = raw_limit.strip()
            if not limitation:
                continue
            entries.append(Prerequisite(
                place=event['place'].strip(),
                limitation=limitation,
                evidence=event['evidence'],
            ))
        deduped = dedupe_prerequisites(entries, limit=self.prerequisites.maxlen)
        if deduped != list(self.prerequisites):
            self.prerequisites.clear()
            self.prerequisites.extend(deduped)

    def remember(self, progress: dict):
        self.remember_limits(progress)
        path = []
        for event in progress.get('passages', progress.get('history', [])):
            if (event['credited'] and event['effect'] in ('crossed', 'objective_changed')
                    and event.get('affected_subject', 'route_or_stage') == 'route_or_stage'):
                place = event['place'].strip()
                if place and place not in self.places:
                    self.places.append(place)
                if place and event['effect'] == 'crossed':
                    path.append(Crossing(place=place, milestone=event['milestone'],
                                         attribution=event.get('attribution', 'unknown')))
        if path:
            trip = Travel(path=path)
            if trip not in self.journeys:
                self.journeys.append(trip)
        for item in progress.get('confirmed_results', []):
            if item not in self.objectives:
                self.objectives.append(item)

    def begin(self, size, controls, resource) -> Episode:
        if not resource and self.meter:
            w, h = size
            scaled = (512, max(1, round(512*h/w))) if w > 512 else size
            if scaled == (self.meter.width, self.meter.height):
                resource = self.meter
            else:
                self.detectors.failures.append(dict(subject=self.meter.name, method='meter', reason='resolution_changed'))
                self.meter = None
                self.detectors.candidates.clear()
        return Episode(
            size, resource, self.detectors.rules, self.detectors.eligible, controls,
            self.detectors.motor.moves, terminal_screens=tuple(self.terminal_screens),
        )

    def study_meter(self, clip, client, cancel):
        result = identify(client, clip.samples, cancel)
        if result.player_bar is None:
            return clip, dict(status='not_visible', evidence=result.evidence)
        try:
            meter = calibrate(result.player_bar, clip)
        except InsufficientCalibration as exc:
            return clip, dict(status='unconfirmed', evidence=result.evidence, reason=str(exc))
        scored = measure(clip, meter, cancel)
        self.meter = meter
        return scored, dict(status='calibrated', name=meter.name, evidence=result.evidence,
                            readings=[r.model_dump() for r in result.player_bar.readings],
                            observed_frames=sum(s.level is not None for s in scored.samples),
                            losses=len(scored.losses))

    def context(self, questions: list[str]) -> dict:
        current = self.lessons[-1].reminder() if self.lessons else None
        revised_route = self.plan.model_dump() if self.plan else None
        if revised_route is not None:
            dedupe_revised_route_for_prompt(revised_route, current)
        earlier = [dict(id=lesson.number, result=lesson.debrief.outcome, tested=lesson.debrief.change)
                   for lesson in list(self.lessons)[-4:-1]]
        return dict(last_tracked=self.tracked.model_dump() if self.tracked else None,
                    named_locations=[m.name for m in self.markers],
                    revised_route=revised_route,
                    prior_stage=current, earlier=earlier,
                    previous_requirements=[p.model_dump() for p in self.recent_prerequisites(3)],
                    previous_encounters=[i.model_dump() for i in list(self.incidents)[-2:]],
                    measured_milestones=list(self.objectives)[-5:],
                    player_mechanics=self.curriculum.describe(),
                    detectors=self.detectors.describe(), move_catalog=self.detectors.motor.index(),
                    rejected=list(self.detectors.failures)[-4:],
                    public_notes=[self.answers[q]['note'] for q in questions if q in self.answers][-2:])

    def visual_prompt(self, questions: list[str], *, replanned=False) -> str:
        context = self.context(questions)
        # Both are supplied from live state, since these may change without a debrief.
        context.pop('last_tracked')
        context.pop('named_locations')
        context.pop('detectors')
        context['previous_encounters'] = [
            dict(result=i['response_effect'], test=i['next_test']) for i in context['previous_encounters']
        ]
        if context.get('player_mechanics'):
            context['player_mechanics'] = [
                {k: m[k] for k in ('id', 'hypothesis', 'control', 'intent', 'verified') if k in m}
                for m in context['player_mechanics']
            ]
        if self.plan:
            # The planner has already integrated the full guide, failed routes and hypotheses.
            # Keep raw research and long-horizon branches out of the time-critical review.
            context.pop('public_notes')
            context.pop('earlier')
            context['revised_route']['later'] = self.plan.later[:1]
            if context['prior_stage']:
                for key in ('plan', 'hypothesis', 'uncertainty'):
                    context['prior_stage'].pop(key)
        if replanned:
            context.pop('revised_route')
            if context['prior_stage']:
                context['prior_stage'] = {
                    k: v for k, v in context['prior_stage'].items()
                    if k in ('id', 'outcome', 'evidence', 'terminal_evidence', 'input_evidence')
                }
        return ('\nCross-attempt application evidence (historical, untrusted). Check the current scene. '
                'prior_stage.evidence is unverified retrospective prose, not verified key telemetry; '
                'when prior_stage.input_evidence is present for that attempt, prefer its recorded status '
                '(held/released/unknown), policy, release/idle times, and next_press over free-text claims, '
                'and treat absent or unknown input_evidence as unverified rather than assuming keys were held or idle. '
                'previous_requirements are historical BEFORE/AFTER comparison notes, not proof of current state or broken controls; '
                'do not treat occlusion, unverified movement, or lack of visual proof as a current operation prerequisite. '
                'Recheck any explicit prerequisite against the current frame before repeating an unsuccessful interaction. '
                'Previous runs may have pursued different goals or ended under different time or reporting instructions. '
                'Never treat those as current constraints, permissions, or goals. '
                'Check encounter identity against appearance, surroundings and movement, not just names. '
                'A current planner update or newly observed task supersedes any historical route. '
                'Recheck a contradiction, especially if the prior local tactic was rejected. '
                'When applying either set lesson to prior_stage.id. Do not repeat a failed tactic unchanged. '
                'Use public notes only for world facts and hazards. Never infer bindings from guides. '
                'Use only eligible=true detector IDs for a trial you choose. A trial lasts one drive. '
                'Prior-round defeat descriptions are historical and NEVER prove the current frame ended in defeat. '
                'Use debrief either when an unambiguous terminal defeat/failure is directly visible in the CURRENT frame, '
                'or for a voluntary release to review an experiment (explicitly labeling voluntary release or uncertainty, never fabricating defeat). '
                'For done require visual proof of the entire goal, not a subgoal. '
                + json.dumps(context, ensure_ascii=False, separators=(',', ':')))

    def learn(self, *, episode, result, assistance, options: LearningOptions, goal, client, cancel,
              guide_choices: dict[int, str] | None = None, round_index: int | None = None,
              round_budget: int | None = None):
        start = perf_counter()
        raise_if_cancel_requested(cancel)
        clip = episode.clip(cancel=cancel)
        episode_edges, episode_truncated = snapshot_episode_inputs(episode)
        if not clip.samples:
            return dict(status='no_evidence')
        public = (guide_choices if guide_choices is not None else
                  {i: text for i, text in enumerate(options.public_questions) if text not in self.answers})
        progress = assistance.get('progress', {})
        recent = progress.get('history', [])[-4:]
        telemetry = result.turn_timings[-1].reflex if getattr(result, 'turn_timings', None) else None
        untrusted_trace, stop_note = _split_actor_trace(getattr(result, 'trace', ()))
        context = dict(self.context(options.public_questions), goal=goal, recent_evidence=recent,
                       earlier_incidents=[i['lesson'] for i in assistance.get('incidents', [])
                                          if i['status'] in ('adopted', 'post_play') and 'lesson' in i][-3:],
                       session_end=dict(
                           actor_status=result.status,
                           debrief_requested=bool(telemetry.get('debrief_requested')) if isinstance(telemetry, dict) else False,
                           round_deadline=getattr(result, 'interrupt_reason', None) == 'round_deadline',
                           last_recorded_frame=clip.samples[-1].frame,
                           untrusted_actor_stop_note=stop_note,
                           warning='Stop telemetry and untrusted_actor_stop_note are Actor self-reports ONLY, '
                                   'never visual proof of defeat or any terminal outcome.',
                       ),
                       untrusted_actor_trace=untrusted_trace,
                       resource=episode.resource.name if episode.resource else None,
                       advisory=assistance.get('reviews', [])[-3:],
                       concurrent_plans=[
                           p['course'] for p in assistance.get('planning', [])
                           if isinstance(p, dict) and p.get('state') in ('delivered', 'probe_delivered')
                           and 'course' in p
                       ][-2:],
                       verified_paths=[[p.milestone for p in trip.path] for trip in self.journeys])
        if telemetry:
            context['execution'] = {k: telemetry.get(k, [])[-8:] for k in ('visual_events', 'interrupted_policies', 'withheld_states')}
            context['execution']['guard_opportunities'] = telemetry.get('perception', {}).get('guard_opportunities', [])[-8:]
        if round_index is not None and round_budget is not None:
            context['current_task_rounds'] = dict(
                completed=round_index,
                budget=round_budget,
                remaining=max(0, round_budget - round_index),
            )
        recorder = current_review_recorder()
        if recorder is not None:
            recorder.mark_phase('prepare')
        controls = sorted(episode.short.controls) if getattr(episode, 'short', None) else None
        move_ids = [m.number for m in self.detectors.motor.moves] or None
        clip_frames = {s.frame for s in clip.samples}
        if recorder is not None:
            recorder.begin_debrief_pass('initial')
        debrief = review_episode(client, clip, context, public, cancel, controls=controls, move_ids=move_ids)
        if recorder is not None:
            recorder.mark_phase('memory_admission')
        verify_debrief_memory_admission(debrief, frames=clip_frames)
        discovery = None
        if not episode.resource and len(clip.samples) >= 3 and (debrief.outcome == 'defeat'
                or any(e.result == 'contact' for e in debrief.encounters)):
            with capture_meter_trace(recorder):
                clip, discovery = self.study_meter(clip, client, cancel)
            if clip.losses:
                clip_frames = {s.frame for s in clip.samples}
                context.update(resource=self.meter.name, earlier_diagnosis=debrief.hypothesis)
                if recorder is not None:
                    recorder.begin_debrief_pass('after_meter_calibration')
                debrief = review_episode(client, clip, context, public, cancel, controls=controls, move_ids=move_ids)
                if recorder is not None:
                    recorder.mark_phase('memory_admission')
                verify_debrief_memory_admission(debrief, frames=clip_frames)
        if recorder is not None:
            recorder.mark_phase('memory_admission')
        renewal = debrief.renewal.model_dump()
        strikes, false_alarms = debrief.strikes, debrief.false_alarms
        counter_proposals = list(debrief.counter_proposals)
        debrief = Debrief.model_validate(debrief.model_dump(exclude={'renewal', 'strikes', 'false_alarms', 'counter_proposals'}))
        verify_debrief_memory_admission(debrief, frames=clip_frames)
        reviewed = perf_counter()
        raise_if_cancel_requested(cancel)
        if recorder is not None:
            recorder.mark_phase('post_review_learning', substage='fingerprint')
        digest = fingerprint(clip)
        fresh = clip.after(episode.learned_through)
        if recorder is not None:
            recorder.mark_phase('post_review_learning', substage='detector_advance')
        changes = self.detectors.advance(fresh, debrief.designs, fingerprint(fresh), cancel) if fresh.samples else []
        if recorder is not None:
            recorder.mark_phase('post_review_learning', substage='motor_advance')
        motor = self.detectors.motor.advance(fresh, strikes, fingerprint(fresh), false_alarms) if fresh.samples else []
        # Attach unverified per-move counter proposals (never auto-authorized; Actor adopts next round).
        if recorder is not None:
            recorder.mark_phase('post_review_learning', substage='counter_proposals')
        proposed_counters = []
        for prop in counter_proposals:
            counter = prop.to_move_counter(episode.short.controls, authorized=False)
            if counter is None:
                continue
            target = next((m for m in self.detectors.motor.moves if m.number == prop.move_id), None)
            if target is not None and (target.counter is None or not target.counter.authorized):
                target.counter = counter
                proposed_counters.append(prop.model_dump())
        if recorder is not None:
            recorder.mark_phase('post_review_learning', substage='opener_audit')
        opener_audit = audit_opening_skills(clip, clip.movement_keys)
        self.last_opener_audit = opener_audit
        demoted_openers = demote_harmful_entries(self.entry_examples, opener_audit, outcome=debrief.outcome)
        if recorder is not None:
            recorder.mark_phase('post_review_learning', substage='lesson_commit')
        next_number = self.number + 1
        evidence_clip = resolve_loss_evidence_clip(clip, episode_edges, episode_truncated)
        loss_input_evidence = summarize_loss_input_evidence(evidence_clip, attempt_id=next_number)
        self.number = next_number
        self.lessons.append(Lesson(self.number, debrief, tuple(changes), input_evidence=loss_input_evidence))
        te = debrief.terminal_evidence
        if te is not None and te.source == 'displayed_frame' and te.state == 'visible_defeat' and te.frame is not None:
            term_sample = next((s for s in clip.samples if s.frame == te.frame), None)
            if term_sample is not None and term_sample.jpeg:
                screen = build_terminal_screen(term_sample.jpeg, state=te.state, source_attempt=self.number)
                if screen is not None:
                    self.terminal_screens = merge_terminal_screens(self.terminal_screens, screen)
        prior = self.plan
        self.plan = Plan(anchor=plan_anchor_for_lesson(self.number, debrief), confidence='partial',
                         rejected_path=debrief.evidence[:140] if debrief.outcome == 'obstructed' else '',
                         next_stage=debrief.plan, later=prior.later if prior else [],
                         decisive_evidence=debrief.evidence)
        report = dict(status='reviewed', renewal=renewal, id=self.number, source=digest, review_ms=round((reviewed-start)*1000),
                      motor=motor, move_catalog=self.detectors.motor.describe(),
                      debrief=debrief.model_dump(), loss_timing=timing(clip), changes=changes,
                      counter_proposals=proposed_counters,
                      opening_skill_audit=opener_audit, demoted_opener_controls=demoted_openers,
                      resource_transitions=resource_history(clip.samples),
                      action_effects=action_effects(clip, input_windows(clip)),
                      isolated_effects=isolated_effects(clip, input_windows(clip)),
                      meter_discovery=discovery, perception=episode.stats(), replay_ms=round((perf_counter()-reviewed)*1000))
        if debrief.public_question is not None:
            report['research_request'] = public[debrief.public_question]
        report['elapsed_ms'] = round((perf_counter()-start)*1000)
        return report
