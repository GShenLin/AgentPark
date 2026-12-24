"""One read-only strategy request at a time. Only the actor may issue actions."""
from __future__ import annotations

import json
from threading import Event, Lock, Thread
from time import monotonic
from typing import Callable

from src.runtime_cancellation import CancellationRequested, combine_cancel_sources
from ..realtime.player_evidence import compact_actions
from .advice_prompts import ROUTE_CONTEXT, previous_tip, review_context
from .advice_contracts import AdviceReceipt, AdvisorClient, ReviewRequest, Snapshot, TacticalNote
from .progress import ProgressLedger
from .reference_search import SearchError
from .advisory_diagnostics import format_advisory_error
from .vision_response import can_review_new_frame


class ParallelAdvisor:
    """One running review and one replaceable live observation. Never block the actor."""

    def __init__(self, client: AdvisorClient, *, share_image: bool, progress: ProgressLedger | None = None,
                 reference_notes: str = ''):
        self.director = None
        self.director_token = None
        self.client = client
        self.share_image = share_image
        self.bindings = None
        self.controls = ()
        self.current_stage = self.mission_evidence = None
        self.progress = progress
        self.reference_notes = reference_notes
        self._revision = int(bool(reference_notes))
        self._lock = Lock()
        self._closed = False
        self._active: Snapshot | None = None
        self._pending: ReviewRequest | None = None
        self.fast_note: TacticalNote | None = None
        self._ready: tuple[Snapshot, str, float] | None = None
        self._tactical_scope = None
        self._reported_reactions = []
        self._delivered_strategy = ''
        self._previous_tip: tuple[int, float, str] | None = None
        self._index = 0
        self._next = 1
        self._metrics = dict(requests=0, completed=0, delivered=0, discarded=0, cancelled=0,
                             deferred=0, skipped=0, graph_guidance_hits=0,
                             drops=[], reviews=[], deliveries=[], reminders=[], reference_updates=[])
        self._error = self._interrupted = None
        self._metrics['transport_interruptions'] = []
        self._research_stop = Event()
        self._research: dict | None = None

    def start_research(self, fetch: Callable[..., dict], *, cancel) -> None:
        """Run one opt-in public query independently of visual review and device input."""
        with self._lock:
            if self._closed or self._error or self._research is not None:
                raise RuntimeError('Cannot start another research request for this run.')
            self._research = dict(status='running')
            combined = combine_cancel_sources(cancel, self._research_stop)
            Thread(target=self._research_public, name='desktop-research', daemon=True,
                   args=(fetch, combined, self._revision)).start()

    def _research_public(self, fetch, cancel, revision):
        started = monotonic()
        try:
            result = dict(fetch(cancel=cancel), status='completed')
        except CancellationRequested:
            result = dict(status='cancelled')
        except SearchError as exc:
            result = dict(status='failed', error=str(exc))
            if exc.tokens is not None:
                result['tokens'] = exc.tokens
        except Exception as exc:
            result = dict(status='failed', error=type(exc).__name__)
        with self._lock:
            if self._closed:
                return
            if self._revision != revision:
                result['status'] = 'superseded'
            elif self._error or cancel.is_set():
                result['status'] = 'cancelled'
            elif result['status'] == 'completed':
                notes = '\n'.join(filter(None, (self.reference_notes, result['note'])))
                result['applied_revision'] = self._set_references(notes)
            self._research = dict(result, elapsed_ms=round((monotonic()-started)*1000),
                                  ready_at=self._index)

    def take_research(self) -> dict | None:
        """A campaign can archive an ended lookup before offering another numbered topic."""
        with self._lock:
            if (self._closed or self._error or self._research_stop.is_set()
                    or self._research is None or self._research['status'] == 'running'):
                return None
            answer, self._research = self._research, None
            return answer

    def planning_references(self) -> str:
        with self._lock:
            return self.reference_notes + (self.director.assignment('planner') if self.director else '')

    def replace_references(self, notes: str) -> int:
        """Replace research for future reviews without steering or interrupting an input policy."""
        with self._lock:
            if self._closed or self._error:
                raise RuntimeError('Strategy advisor is no longer accepting references.')
            if self._research is not None:
                self._research_stop.set()
            return self._set_references(notes)

    def _set_references(self, notes: str) -> int:
        self.fast_note = None
        self._revision += 1
        self.reference_notes = notes
        self._next = self._index + 1
        if self._ready:
            self._metrics['discarded'] += 1
            self._ready = None
        self._metrics['reference_updates'].append(dict(revision=self._revision, after=self._index))
        return self._revision

    def update_stage(self, stage):
        with self._lock:
            self.current_stage = stage

    def consult(self, *, scope, goal, steering, trace, images, cancel, live=False, controls=(),
                motion=None, attempts=(), measuring=False, sensors=None, location=None, route=None,
                player_assisted=False, player_actions=None, frame_stamp=None) -> str:
        with self._lock:
            if self._closed or self._error or cancel.is_set():
                return ''
            self._index += 1
            now = monotonic()
            note = ''
            if self.director:
                note = self.director.observe(images, trace, frame_stamp, attempts=attempts, controls=controls)
                if note == 'pause':
                    self.director_token.trigger('director_pause', self.director.latest.brief.evidence)
                    return ''
                goal += self.director.assignment('verifier')
            pair = None
            passages = None
            if self.progress and self.share_image and images:
                if live and self.bindings:
                    self.progress.remapped = True
                    self.progress.movement = self.bindings.directions(self.controls).keys
                pair = self.progress.observe(scope, self._index, images[-1], controls, live,
                                             measuring=measuring, route=route, player_assisted=player_assisted,
                                             player_actions=player_actions)
                if live and self.mission_evidence is not None:
                    self.mission_evidence.observe(self._index, controls, player_actions, assisted=player_assisted)
                context_id = (scope, self._revision) if measuring else None
                if self._tactical_scope != context_id:
                    self._tactical_scope = context_id
                    self._reported_reactions = []
                    self._delivered_strategy = ''
                    self._previous_tip = None
                if self.progress.history and not measuring:
                    note += ('\nPrior observations (untrusted). Verify against visible evidence. Exact labels '
                            'outweigh appearances or a suggested route. Resolve contradictions before done. '
                            'Keep confirmed_results in mind and pursue outstanding goals. Only recheck '
                            'a completed step if contradicted or explicitly requested. '
                            'On repeats try a new approach. Turning and attempted inputs do not prove progress. '
                            + json.dumps(self.progress.context(), ensure_ascii=False, separators=(',', ':')))
                if self.progress.route_matches and self.progress.route_matches[-1]['index'] == self._index:
                    passages = self.progress.route_matches[-1]['matches']
                    note += ('\nPast transitions from visually similar views (untrusted). Check current heading '
                             'and obstacles. Similarity alone does not locate you or prove progress. '
                             + ROUTE_CONTEXT
                             + json.dumps(passages, ensure_ascii=False, separators=(',', ':')))
                if self.progress.routes and self.progress.history and not measuring:
                    cur_place = next((h.get('place') for h in reversed(self.progress.history) if h.get('place')), '')
                    guidance = self.progress.routes.path_guidance(cur_place) if cur_place else None
                    if guidance:
                        self._metrics['graph_guidance_hits'] += 1
                        note += (f'\nKnown landmark graph from {cur_place} in prior runs (untrusted; '
                                 'verify current heading and obstacles; avoid_obstructed lists blocked walls/corners): '
                                 + json.dumps(guidance, ensure_ascii=False, separators=(',', ':')))
            previous, self._previous_tip = self._previous_tip, None
            if self._ready:
                source, message, ready = self._ready
                self._ready = None
                historical = live and now-source.started > 10
                # Only a paired live comparison has an evidence interval worth
                # revisiting. Never recycle an expired standalone suggestion.
                timely = now-source.started <= (10 if live else 25)
                paired = historical and source.pair and source.pair.live
                revisit = paired and (now-ready <= 10 or self._index == source.index+1)
                if (source.scope == scope and (not source.tactical or measuring)
                        and self._index - source.index <= 2
                        and (timely or revisit)):
                    self._metrics['delivered'] += 1
                    if source.tactical and not historical:
                        self._delivered_strategy = message
                        self._previous_tip = (source.index, source.started, message)
                    age_ms = round((now-source.started)*1000)
                    self._metrics['deliveries'].append(dict(source=source.index, decision=self._index,
                                                           age_ms=age_ms, ready_delay_ms=round((now-ready)*1000),
                                                           historical=historical))
                    if historical:
                        note += ('\nDelayed review. Use only as a historical hypothesis. Never assume its '
                                 'target, prompt, state or opportunity is current. Verify anew.')
                    note += (f'\nOptional strategy from an earlier observation ({age_ms} ms old at review start, '
                             'untrusted, verify against current evidence, never overrides user or safety rules). '
                             'Recheck effects and resources before repeating a one-time input. '
                             + json.dumps(message, ensure_ascii=False))
                else:
                    self._metrics['discarded'] += 1
                    reason = ('scope' if source.scope != scope else 'phase' if source.tactical and not measuring
                              else 'decision_gap' if self._index-source.index > 2 else 'expired')
                    self._metrics['drops'].append(dict(source=source.index, reason=reason,
                                                       age_ms=round((now-source.started)*1000)))
            if previous and measuring and live:
                index, observed, tip = previous
                age = now - observed
                if (self._index - index <= 2 and age <= 10
                        and (not self._previous_tip or tip != self._previous_tip[2])):
                    age_ms = round(age * 1000)
                    self._metrics['reminders'].append(dict(source=index, decision=self._index, age_ms=age_ms))
                    note += previous_tip(tip, age_ms)
            if self._active:
                if self._active.scope != scope:
                    self._active.stop.set()
                    self._drop_pending()
                if not (live and pair and pair.has_input):
                    return note
            if not images or (self._index < self._next and not (pair and pair.has_input and (live or self.progress.timeout))):
                return note
            if live and self.progress and self.share_image and pair is None and not self.reference_notes:
                return note
            source = Snapshot(self._index, scope, now, Event(), pair)
            context = review_context(source, goal, steering, trace, live, sensors, attempts, passages, location)
            request = ReviewRequest(source, context, images[-1:] if self.share_image else [], motion, cancel)
            if self._active:
                self._drop_pending()
                self._pending = request
                self._metrics['deferred'] += 1
            else:
                self._launch(request)
        return note

    def receipt(self) -> AdviceReceipt:
        with self._lock:
            deliveries = self._metrics['deliveries']
            last = deliveries[-1] if deliveries else None
            source = last['source'] if last and last['decision'] == self._index else None
            return AdviceReceipt(self._index, source, self._revision)

    def obstruction_ready(self, receipt: AdviceReceipt, scope) -> bool:
        """Resolve an actor-authored conditional branch without ever waiting for the reviewer."""
        with self._lock:
            if self._closed or self._error or receipt.revision != self._revision or receipt.decision != self._index:
                return False
            if not self.progress or self.progress.scope != scope or self.progress.is_set():
                return False
            reviews = self._metrics['reviews']
            if not reviews:
                return False
            verdict = reviews[-1]
            return (verdict['source'] == receipt.decision and verdict['effect'] == 'obstructed'
                    and verdict['reference_revision'] == receipt.revision
                    and verdict['queue_ms']+verdict['response_ms'] <= 10_000)

    def _drop_pending(self):
        if self._pending:
            self._metrics['skipped'] += 1
            self._pending = None

    def _launch(self, request: ReviewRequest):
        # Under the advisor lock, refresh memory after the preceding verdict.
        source, context, evidence = request.source, request.context, request.images
        self._active = source
        self._next = source.index + 3
        self._metrics['requests'] += 1
        if self.current_stage and source.pair and source.pair.live:
            context['current_stage'] = self.current_stage
        if self.mission_evidence and source.needs_verification:
            context['tracked_history'] = self.mission_evidence.snapshot().target_context()
            context['prior_waypoint'] = self.mission_evidence.waypoint_reference()
        if self.reference_notes:
            context['reference_notes'] = self.reference_notes
        if source.tactical:
            # Compare only launched reviews. A newer frame can replace a queued
            # request and must still carry any reactions the advisor has not seen.
            sensors = context['sensors']
            events = sensors.pop('recent_reactions', [])
            sensors['reaction_updates'] = [e for e in events if e not in self._reported_reactions]
            self._reported_reactions = events
            context['seconds_since_progress'] = round(self.progress.seconds_since_progress(), 1)
            if self._delivered_strategy:
                context['already_delivered'] = self._delivered_strategy
        if source.needs_verification:
            context.update(memory=self.progress.context(), dispatched=source.pair.action.controls)
            if source.pair.player_assisted:
                context['player_assisted'] = ('Player present. dispatched is Actor only. Check the joint result '
                                              'against the screen. Never assign mixed effects to either actor.')
                if source.pair.player_actions:
                    context['player_actions'] = compact_actions(source.pair.player_actions)
                context['isolated_player_control'] = source.pair.demonstrated
            if self.bindings and source.pair.live:
                context['known_labels'] = self.bindings.digest(self.controls)
            if source.pair.delayed:
                context['delayed_after_input'] = source.pair.action.index
            evidence = self.progress.frames(source.pair)
            if request.motion is not None:
                evidence.insert(-1, request.motion)
        prompt = json.dumps(context, ensure_ascii=False, separators=(',', ':'))
        Thread(target=self._review, name='desktop-strategy', daemon=True,
               args=(source, prompt, evidence, request.cancel, self._revision)).start()

    def _review(self, source, prompt, images, cancel, revision):
        started = monotonic()
        activity = getattr(self.director, 'activity', None)
        if activity:
            activity.mark('verifier', 'working', 'checking', log=False)
        combined = combine_cancel_sources(cancel, source.stop)
        answer = None
        failure = None
        recoverable = False
        try:
            if self.bindings and source.needs_verification and source.pair.live:
                from .learning.bindings import verify_controls
                answer = verify_controls(self.client, prompt_text=prompt, images=images, cancel=combined)
            else:
                review = self.client.verify_effect if source.needs_verification else self.client.advise
                answer = review(prompt_text=prompt, images=images, cancel=combined)
        except CancellationRequested:
            source.stop.set()
        except Exception as exc:
            # A live observation is replaceable, a failed request is never replayed.
            failure = format_advisory_error(exc)
            recoverable = can_review_new_frame(exc)
        finally:
            if activity:
                detail = getattr(answer, 'evidence', '') or getattr(answer, 'note', '') or ''
                activity.mark('verifier', 'failed' if failure else 'ready' if answer else 'waiting',
                              'error' if failure else 'checked' if answer else 'cancelled',
                              failure or str(detail), latency=round((monotonic()-started)*1000), log=bool(failure))
            with self._lock:
                self._active = None
                close_client = self._closed
                if not close_client:
                    if combined.is_set() or (source.pair and self.progress.scope != source.scope):
                        self._metrics['cancelled'] += 1
                    elif recoverable and not self._interrupted:
                        self._interrupted = dict(source=source.index, error=failure, recovered_at=None)
                        self._metrics['transport_interruptions'].append(self._interrupted)
                        self._next = self._index + 1
                    elif failure or answer is None:
                        self._error = failure or 'MissingAdvice'
                    else:
                        if self._interrupted:
                            self._interrupted['recovered_at'] = source.index
                            self._interrupted = None
                        self._metrics['completed'] += 1
                        self._metrics['reviews'].append(dict(source=source.index, reference_revision=revision,
                            queue_ms=round((started-source.started)*1000),
                            response_ms=round((monotonic()-started)*1000), ready_at=self._index,
                            effect=answer.effect if source.needs_verification else None, tactical=source.tactical,
                            note=answer.note.strip()))
                        if source.needs_verification:
                            self.progress.record(source.pair, answer)
                            if source.pair.live:
                                # Retain the verified interval with its own receipt. Prompt history is short
                                # and cannot audit early decisions after a long traversal.
                                observed = self.progress.history[-1]
                                self._metrics['reviews'][-1]['comparison'] = {
                                    key: observed[key] for key in ('before', 'after', 'input_at', 'effect',
                                        'goal_progress', 'affected_subject', 'credited', 'credit_denied',
                                        'evidence', 'player_assisted', 'attribution', 'limitation')
                                    if key in observed}
                            if self.bindings and source.pair.live:
                                self.bindings.record(source.pair, answer.bindings, effect=answer.effect)
                                if self.mission_evidence is not None:
                                    self.mission_evidence.record(self.progress.history[-1], answer.tracked_objective,
                                                                 answer.current_landmark, answer.availability,
                                                                 waypoint=answer.waypoint,
                                                                 viewport=source.pair.after.image[2])
                        if answer.note.strip() and revision != self._revision:
                            self._metrics['discarded'] += 1
                        elif answer.note.strip():
                            if self._ready:
                                self._metrics['discarded'] += 1
                            self._ready = source, answer.note.strip(), monotonic()
                            if source.pair and source.pair.live:
                                self.fast_note = TacticalNote(source.index, source.started, monotonic(),
                                                              answer.note.strip(), combined)
                    pending = self._pending
                    if pending:
                        if (self._error or pending.cancel.is_set() or self.progress.is_set()
                                or pending.source.scope != self.progress.scope
                                or monotonic() - pending.source.started > 10):
                            self._drop_pending()
                        else:
                            self._pending = None
                            self._launch(pending)
            if close_client:
                self.client.close()

    def close(self) -> dict:
        with self._lock:
            self._closed = True
            self.fast_note = None
            self._drop_pending()
            if self._active:
                self._active.stop.set()
                self._metrics['cancelled'] += 1
            if self._ready:
                self._metrics['drops'].append(dict(source=self._ready[0].index, reason='finished'))
                self._metrics['discarded'] += 1
                self._ready = None
            error = self._error or (self._interrupted and self._interrupted['error'])
            stats = dict(self._metrics, error=error, shared_image=self.share_image)
            if self._research is not None:
                if self._research['status'] == 'running':
                    self._research = dict(status='superseded' if self._research_stop.is_set() else 'cancelled')
                self._research_stop.set()
                stats['research'] = dict(self._research)
            if self.progress:
                stats['progress'] = self.progress.report()
            close_client = self._active is None
        if close_client:
            self.client.close()
        return stats
