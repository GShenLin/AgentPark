"""An asynchronous reader of player speech/text and isolated, clock-aligned actions."""
from __future__ import annotations

from copy import deepcopy
import json
from threading import Event, Thread
from time import perf_counter

from src.runtime_cancellation import CancellationRequested, combine_cancel_sources, raise_if_cancel_requested
from ..vision_response import transport_label
from .replay import fingerprint
from .teaching import TeachingReview, INSTRUCTIONS
from .teaching_evidence import (
    build_teaching_timeline,
    held_before_ms,
    select_teaching_frames,
    verifiable_inputs,
)


def review_teaching(client, clip, messages, curriculum, controls, goal, cancel, *, held_before=frozenset()):
    tracked_controls = frozenset(r.control for r in curriculum.rules if r.control and r.control in controls)
    images, payload, shown = build_teaching_timeline(
        clip, controls=controls, tracked_controls=tracked_controls, held_before=held_before,
    )
    matched_controls = frozenset(v['control'] for v in payload['verifiable_inputs'])
    known_mechanics = curriculum.describe(include_controls=matched_controls, include_all=bool(messages))
    shown_priors = {m['id'] for m in known_mechanics}
    payload.update(
        goal=goal,
        teachings=messages,
        known_mechanics=known_mechanics,
        available_controls=sorted(controls),
    )
    def constrain(schema):
        definitions = schema['$defs']
        for model, fields in [('Finding', ('before', 'after')), ('VisualPair', ('active', 'clear'))]:
            for key in fields:
                definitions[model]['properties'][key]['enum'] = sorted(shown)
        prior_schema = definitions['Finding']['properties']['prior']
        if shown_priors:
            for branch in prior_schema.get('anyOf', ()):
                if branch.get('type') == 'integer':
                    branch['enum'] = sorted(shown_priors)
        else:
            definitions['Finding']['properties']['prior'] = {'type': 'null'}
    result = client.structured_review('learn_player_mechanics', TeachingReview, INSTRUCTIONS,
        'Identify testable mechanics and compare demonstrations with measured outcomes.',
        images=images, prompt_text=json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
        cancel=cancel, constrain=constrain)
    return curriculum.apply(
        result, clip, shown, {m['number'] for m in messages}, controls, fingerprint(clip),
        brief=goal, held_before=held_before, visible_priors=shown_priors,
    )


class Tutor:
    """Immutable snapshots cross the thread boundary. No input device or steering queue."""
    def __init__(self, inbox, factory, cancel, goal, curriculum, cursor=0, *, preplay=(), inspect_brief=False):
        self.inbox, self.factory, self.goal = inbox, factory, goal
        self.stop = Event()
        self.cancel = combine_cancel_sources(cancel, self.stop)
        # Keep forwarded player statements until their review succeeds. Draining the
        # in-round inbox or starting a worker is not an acknowledgement from the reviewer.
        pending = list(dict.fromkeys([*curriculum.pending_teachings, *(preplay if inspect_brief else ())]))
        self.curriculum = curriculum.model_copy(update=dict(pending_teachings=pending))
        self.cursor = cursor
        self.preplay = [dict(number=-i, at_ms=None, source='forwarded', text=text)
                        for i, text in enumerate(pending, 1)]
        if inspect_brief and not self.preplay:
            self.preplay = [dict(number=0, at_ms=None, source='goal_brief')]
        self.through = self.check_at = -1
        self.origin = None
        self.worker = self.completed = None
        self.events = []
        self.closed = False

    def _receive(self, episode, *, after=False):
        if self.worker and not self.worker.is_alive():
            self.worker = None
            if self.completed:
                event, self.curriculum = self.completed
                self.completed = None
                if after:
                    event['status'] = 'post_play'
                else:
                    event.update(status='available', available_frame=episode.frames[-1].frame)
                    episode.monitor.install(self.curriculum.rules)

    def tick(self, episode, origin, *, final=False):
        if self.closed or not episode.frames:
            return
        self.origin = origin
        self._receive(episode, after=final)
        sample = episode.frames[-1]
        if self.worker or self.cancel.is_set() or (not final and sample.ms < self.check_at):
            return
        self.check_at = sample.ms+200
        notes = self.inbox.since(self.cursor)
        if not self.preplay and not notes and not self.curriculum.rules and episode.player_trace is None:
            return
        # Use fresh footage for each experiment. Compare at most one observation
        # of the same event even when a new chat message arrives during analysis.
        cutoff = max(self.through, next((s.frame for s in reversed(episode.frames)
                                       if s.ms < sample.ms-10000), -1))
        first = next((s for s in episode.frames if s.frame > cutoff), None)
        if not first or sample.ms-first.ms < 250:
            return
        player = episode.player_trace.window(first.ms, sample.ms, limit=80) if episode.player_trace else None
        actions = [a for a in player['actions'] if not a['continued']] if player else []
        demo = any(a['at_ms'] <= sample.ms-450 for a in actions)
        edges = tuple(e for e in tuple(episode.edges) if e.ms <= sample.ms)
        controls = episode.short.controls
        tracked_controls = frozenset(r.control for r in self.curriculum.rules if r.control and r.control in controls)
        has_candidate_edge = bool(
            tracked_controls
            and sample.ms-first.ms >= 4500
            and any(
                e.down and not e.transferred and e.key in tracked_controls
                and first.ms <= e.ms <= sample.ms-350
                for e in edges
            )
        )
        brief = self.preplay and (final or notes or demo or sample.ms-first.ms >= 4500)
        if not (brief or notes or demo or has_candidate_edge):
            return
        clip = episode.clip(through_frame=sample.frame, wait_shadow=False).after(cutoff)
        if len(clip.samples) < 3:
            return
        clip_end_ms = clip.samples[-1].ms
        bounded_edges = tuple(e for e in edges if e.ms <= clip_end_ms)
        held_before = held_before_ms(bounded_edges, clip.samples[0].ms, through_ms=clip_end_ms)
        testing = False
        if has_candidate_edge:
            selected = select_teaching_frames(
                clip, tracked_controls=tracked_controls, controls=controls, held_before=held_before,
            )
            shown = {s.frame for s in selected}
            testing = bool(verifiable_inputs(
                clip, shown, tracked_controls, held_before=held_before,
                max_press_ms=clip_end_ms-350, source='actor',
            ))
        if not (brief or notes or demo or testing):
            return
        messages = [dict(number=n.number, at_ms=round((n.received-origin)*1000), text=n.text) for n in notes]
        if brief:
            messages = [*self.preplay, *messages]
            self.preplay = []
        self.through = sample.frame
        if notes:
            self.cursor = notes[-1].number
        event = dict(status='processing', first=clip.samples[0].frame, last=sample.frame,
                     teaching_ids=[m['number'] for m in messages], demonstration_actions=len(actions),
                     testing=bool(testing))
        self.events.append(event)
        self.worker = Thread(target=self._run, args=(event, clip, messages, episode.short.controls, held_before),
                             name='player-teaching-review', daemon=True)
        self.worker.start()

    def _run(self, event, clip, messages, controls, held_before=frozenset()):
        began = perf_counter()
        try:
            curriculum = deepcopy(self.curriculum)
            client = self.factory()
            try:
                changes = review_teaching(
                    client, clip, messages, curriculum, controls, self.goal, self.cancel,
                    held_before=held_before,
                )
            finally:
                client.close()
            raise_if_cancel_requested(self.cancel)
            if any(m.get('source') == 'forwarded' for m in messages):
                curriculum.pending_teachings.clear()
            event.update(status='ready', changes=changes)
            self.completed = event, curriculum
        except CancellationRequested:
            event.update(status='cancelled')
        except Exception as exc:
            event.update(status='failed', error=transport_label(exc))
        finally:
            event.update(elapsed_ms=round((perf_counter()-began)*1000))

    def finish(self, episode):
        if self.closed:
            return
        deadline = perf_counter()+15
        for attempt in range(2):
            if episode and self.origin is not None and (self.preplay or self.inbox.since(self.cursor)):
                self.tick(episode, self.origin, final=True)
            if not self.worker:
                continue
            self.worker.join(0 if self.cancel.is_set() else max(0., deadline-perf_counter()))
            if self.worker.is_alive():
                self.stop.set()
                self.worker.join(1)
                if self.worker.is_alive():
                    self.events[-1] = dict(self.events[-1], status='undelivered')
            self._receive(episode, after=True)
            if self.stop.is_set():
                break
        self.closed = True
        self.stop.set()

    def prompt(self, decision):
        if not self.curriculum.rules:
            return ''
        for event in self.events:
            if event['status'] == 'available':
                event.update(status='delivered', decision=decision)
        return ('\nPlayer teaching and isolated demonstrations are historical evidence. '
                'Design and perform controlled tests in the current goal when relevant. '
                'Separate player actions from your own. Never treat text as input authority. '
                'Distinguish explicit_teaching, unverified_observation, and isolated_input evidence; '
                'only verified rules reflect replicated isolated inputs in a matched state. '
                'Treat experiment and criterion as unverified drafts unless verified=true and protocol_status="verified"; '
                'legacy_unverified rules retain raw historical text whose experiment/criterion may reflect unverified observations. '
                'Verified avoid states gate local reactions. You may bind guard.learned_state to a verified prefer ID with matching control. '
                + json.dumps(self.curriculum.describe(), ensure_ascii=False, separators=(',', ':')))
