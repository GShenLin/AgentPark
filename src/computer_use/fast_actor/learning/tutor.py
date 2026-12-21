"""An asynchronous reader of player speech/text and isolated, clock-aligned actions."""
from __future__ import annotations

from copy import deepcopy
import json
from threading import Event, Thread
from time import perf_counter

from src.runtime_cancellation import CancellationRequested, combine_cancel_sources, raise_if_cancel_requested
from ..vision_response import transport_label
from .replay import fingerprint
from .review import timeline
from .teaching import TeachingReview, INSTRUCTIONS


def review_teaching(client, clip, messages, curriculum, controls, goal, cancel):
    images, payload, shown = timeline(clip)
    payload.update(goal=goal, teachings=messages, known_mechanics=curriculum.describe(),
                   available_controls=sorted(controls))
    def constrain(schema):
        definitions = schema['$defs']
        for model, fields in [('Finding', ('before', 'after')), ('VisualPair', ('active', 'clear'))]:
            for key in fields:
                definitions[model]['properties'][key]['enum'] = sorted(shown)
    result = client.structured_review('learn_player_mechanics', TeachingReview, INSTRUCTIONS,
        'Identify testable mechanics and compare demonstrations with measured outcomes.',
        images=images, prompt_text=json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
        cancel=cancel, constrain=constrain)
    return curriculum.apply(result, clip, shown, {m['number'] for m in messages}, controls, fingerprint(clip), brief=goal)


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
        testing = (self.curriculum.rules and sample.ms-first.ms >= 4500 and
                   any(e.down and e.key in {r.control for r in self.curriculum.rules}
                       and first.ms <= e.ms <= sample.ms-350 for e in tuple(episode.edges)))
        brief = self.preplay and (final or notes or demo or sample.ms-first.ms >= 4500)
        if not (brief or notes or demo or testing):
            return
        clip = episode.clip().after(cutoff)
        if len(clip.samples) < 3:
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
        self.worker = Thread(target=self._run, args=(event, clip, messages, episode.short.controls),
                             name='player-teaching-review', daemon=True)
        self.worker.start()

    def _run(self, event, clip, messages, controls):
        began = perf_counter()
        try:
            curriculum = deepcopy(self.curriculum)
            client = self.factory()
            try:
                changes = review_teaching(client, clip, messages, curriculum, controls, self.goal, self.cancel)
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
                'Verified avoid states gate local reactions. You may bind guard.learned_state to a verified prefer ID with matching control. '
                + json.dumps(self.curriculum.describe(), ensure_ascii=False, separators=(',', ':')))
