"""Learn from live incidents without requesting a pause or retaining a device reference."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import json
from threading import Event, Lock, Thread
from time import monotonic
from typing import Literal

from pydantic import Field

from src.runtime_cancellation import CancellationRequested, combine_cancel_sources, raise_if_cancel_requested
from ...realtime.move_playbook import CounterProposal
from ...realtime.policy import Contract
from ...realtime.visual_pattern import Design
from .evidence_schema import check_review_evidence
from .field_trials import DetectorBank
from .incident_diagnostics import (
    IncidentFailureTracker,
    active_failure_tracker,
    build_failed_incident_result,
    close_review_client,
    current_failure_tracker,
    notify_proven_evidence_rejection,
)
from .incident_prompt import PROMPT, _constrain_incident
from .motor_learning import Strike, INSTRUCTIONS as STRIKE_GUIDANCE
from .recording import Clip
from .reflex_feedback import HookProposal
from .replay import fingerprint
from .review import review_candidates, timeline
from .strike_conflicts import citable_false_alarm_frames


class IncidentLesson(Contract):
    state: Literal['danger', 'recovery', 'reset', 'unclear']
    evidence_frame: int = Field(ge=0)
    evidence: str = Field(min_length=1, max_length=160)
    response_effect: str = Field(min_length=1, max_length=140)
    next_test: str = Field(min_length=1, max_length=150)
    verify: str = Field(min_length=1, max_length=100)


class IncidentReview(IncidentLesson):
    false_alarms: list[int] = Field(default_factory=list)
    strikes: list[Strike] = Field(default_factory=list)
    designs: list[Design]
    hook_proposals: list[HookProposal] = Field(default_factory=list)
    counter_proposals: list[CounterProposal] = Field(default_factory=list)

    def check(self, frames, *, clip: Clip | None = None):
        bad: list[tuple[str, int]] = []
        if self.evidence_frame not in frames:
            bad.append(('evidence_frame', self.evidence_frame))
        for i, design in enumerate(self.designs):
            if design.example not in frames:
                bad.append((f'designs[{i}].example', design.example))
            if design.contact not in frames:
                bad.append((f'designs[{i}].contact', design.contact))
        if bad:
            invalid = sorted({val for _, val in bad})
            details = ', '.join(f'{field}={val}' for field, val in bad[:6])
            exc = ValueError(
                f'Incident review cites undisplayed frames. '
                f'Invalid={invalid}: {details}; ONLY use displayed_frame_ids={sorted(frames)}.'
            )
            tracker = current_failure_tracker()
            notify_proven_evidence_rejection(
                tracker,
                exc,
                [(field, 'undisplayed_frame') for field, _ in bad],
            )
            raise exc
        candidate_frames = (
            set(citable_false_alarm_frames(clip, frames, review_candidates(clip)))
            if clip is not None else None
        )
        tracker = current_failure_tracker()
        check_review_evidence(
            frames=frames,
            strikes=self.strikes,
            false_alarms=self.false_alarms,
            designs=self.designs,
            clip=clip,
            candidate_frames=candidate_frames,
            on_rejection=(
                (lambda rej_exc, rej_items: notify_proven_evidence_rejection(tracker, rej_exc, rej_items))
                if tracker is not None else None
            ),
        )


@lru_cache(maxsize=1)
def _incident_review_schema() -> dict:
    return IncidentReview.model_json_schema()


def analyze(client, clip: Clip, context: dict, cancel) -> IncidentReview:
    tracker = current_failure_tracker()
    if tracker is not None:
        tracker.mark_phase('review_prepare')
    # Keep mid-fight incident filmstrips compact (<=14 key frames) so hook proposals arrive before defeat.
    images, payload, frames = timeline(clip, max_frames=14)
    extra = {k: v for k, v in context.items() if k != 'cue_events'} if 'cue_events' in payload else context
    payload.update(extra)
    move_ids = [m['id'] for m in (context.get('move_catalog') or []) if isinstance(m, dict) and 'id' in m]
    constrain = _constrain_incident(frames, clip, context.get('controls'), move_ids)
    prompt_text = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))

    validated_state: tuple[IncidentReview, int, tuple[int, ...], tuple, tuple] | None = None

    def _validate_reviewed(reviewed: IncidentReview) -> None:
        nonlocal validated_state
        try:
            reviewed.check(frames, clip=clip)
        except Exception as exc:
            if tracker is not None:
                tracker.record_check_exception(exc)
            raise
        validated_state = (
            reviewed,
            reviewed.evidence_frame,
            tuple(reviewed.false_alarms),
            tuple(reviewed.strikes),
            tuple(reviewed.designs),
        )

    if tracker is not None:
        tracker.mark_phase('review_request')
    result = client.structured_review('review_incident', IncidentReview, PROMPT + STRIKE_GUIDANCE,
        'Review this previous encounter while play continues.', images=images, cancel=cancel,
        constrain=constrain,
        prompt_text=prompt_text,
        validate=_validate_reviewed)
    already_validated = (
        validated_state is not None
        and result is validated_state[0]
        and result.evidence_frame == validated_state[1]
        and tuple(result.false_alarms) == validated_state[2]
        and tuple(result.strikes) == validated_state[3]
        and tuple(result.designs) == validated_state[4]
    )
    if not already_validated:
        if tracker is not None:
            tracker.mark_phase('evidence_check')
        _validate_reviewed(result)
    return result


class IncidentLearner:
    """The worker only owns an isolated detector bank. Publish at a future decision boundary."""

    def __init__(self, factory, cancel, goal):
        self.factory, self.goal = factory, goal
        self.stop = Event()
        self.cancel = combine_cancel_sources(cancel, self.stop)
        self.lock = Lock()
        self.events: list[dict] = []
        self.active = self.ready = None
        self.latest = None
        self.latest_proposals: list[HookProposal] = []
        self.latest_counters: list[CounterProposal] = []
        self._thread: Thread | None = None
        self._staged_last: int | None = None

    def consult(self, episode, condition, bank: DetectorBank, index, context) -> DetectorBank:
        # Never hold the scheduler condition during analysis, image decoding, or client creation.
        with self.lock:
            if self.cancel.is_set():
                return bank
            if self.ready:
                event, next_bank, proposals, counters = self.ready
                with condition:
                    if event.get('status') == 'pending_handover':
                        poll = getattr(episode, 'poll_staged_install', None)
                        if callable(poll):
                            outcome = poll(next_bank, event['last'])
                        else:
                            episode.install(next_bank, event['last'])
                            outcome = 'committed'
                    else:
                        try_install = getattr(episode, 'try_install', None)
                        if callable(try_install):
                            outcome = 'committed' if try_install(next_bank, event['last']) else 'pending'
                        else:
                            episode.install(next_bank, event['last'])
                            outcome = 'committed'
                if outcome == 'pending':
                    event['status'] = 'pending_handover'
                    self._staged_last = event['last']
                    return bank
                self.ready = None
                self._staged_last = None
                if outcome == 'superseded':
                    event['status'] = 'superseded'
                else:
                    bank = next_bank
                    event.update(status='adopted', available_at=index)
                    if 'lesson' in event:
                        self.latest = dict(first=event['first'], last=event['last'], **event['lesson'])
                    self.latest_proposals = list(proposals)
                    self.latest_counters = list(counters)
            if self.active:
                return bank
            with condition:
                advance = getattr(episode.incidents, 'advance', None)
                if callable(advance):
                    advance(episode)
                if not episode.incidents.ready:
                    return bank
                clip = episode.incidents.ready.popleft()
            if clip.samples[0].frame <= episode.learned_through:
                raise ValueError('Overlapping incident windows cannot independently validate a detector.')
            event = dict(first=clip.samples[0].frame, last=clip.samples[-1].frame,
                         started_at=index, status='processing')
            self.events.append(event)
            self.active = event
            context = dict(context, goal=self.goal, previous=self.latest, detectors=bank.describe(),
                           move_catalog=bank.motor.index(),
                           controls=sorted(episode.short.controls),
                           viewport=list(episode.size),
                           cue_diagnostics=list(clip.cue_diagnostics),
                           pre_loss_bursts=list(clip.bursts)[-6:],
                           resource=episode.resource.name if episode.resource else None)
            complete_clip = getattr(episode, 'complete_shadow_clip', None)
            worker = Thread(target=self._review, args=(event, bank, clip, context, complete_clip), daemon=True,
                            name='desktop-incident-learner')
            self._thread = worker
            worker.start()
            return bank

    def _review(self, event, prior, clip, context, complete_clip=None):
        start = monotonic()
        tracker = IncidentFailureTracker()
        lesson = None
        hook_proposals_dump = None
        counter_proposals_dump = None
        proposals: list[HookProposal] = []
        counters: list[CounterProposal] = []
        result: dict | None = None
        bank = None
        try:
            raise_if_cancel_requested(self.cancel)
            tracker.mark_phase('prepare')
            if callable(complete_clip):
                clip = complete_clip(clip, cancel=self.cancel)
            raise_if_cancel_requested(self.cancel)
            bank = deepcopy(prior)
            designs = ()
            strikes, false_alarms = [], []
            if clip.losses or clip.forecasts or clip.trials:
                raise_if_cancel_requested(self.cancel)
                tracker.mark_phase('client_init')
                client = self.factory()
                primary_exc: BaseException | None = None
                try:
                    raise_if_cancel_requested(self.cancel)
                    tracker.mark_phase('review_request')
                    with active_failure_tracker(tracker):
                        assessment = analyze(client, clip, context, self.cancel)
                except BaseException as exc:
                    primary_exc = exc
                    raise
                finally:
                    close_review_client(client, tracker, primary_exc, cancel=self.cancel)
                raise_if_cancel_requested(self.cancel)
                tracker.mark_phase('learning', substage='extract_assessment')
                lesson = assessment.model_dump(
                    exclude={'designs', 'strikes', 'false_alarms', 'hook_proposals', 'counter_proposals'}
                )
                proposals = list(assessment.hook_proposals)
                counters = list(assessment.counter_proposals)
                if proposals:
                    hook_proposals_dump = [p.model_dump() for p in proposals]
                if counters:
                    counter_proposals_dump = [c.model_dump() for c in counters]
                strikes, false_alarms = assessment.strikes, assessment.false_alarms
                designs = assessment.designs
            raise_if_cancel_requested(self.cancel)
            tracker.mark_phase('learning', substage='fingerprint')
            digest = fingerprint(clip)
            raise_if_cancel_requested(self.cancel)
            tracker.mark_phase('learning', substage='motor_advance')
            motor_result = bank.motor.advance(clip, strikes, digest, false_alarms)
            raise_if_cancel_requested(self.cancel)
            tracker.mark_phase('learning', substage='detector_advance')
            changes = bank.advance(clip, designs, digest, self.cancel)
            raise_if_cancel_requested(self.cancel)
            ready_result: dict = {}
            if lesson is not None:
                ready_result['lesson'] = lesson
            if hook_proposals_dump:
                ready_result['hook_proposals'] = hook_proposals_dump
            if counter_proposals_dump:
                ready_result['counter_proposals'] = counter_proposals_dump
            ready_result['motor'] = motor_result
            ready_result.update(status='ready', changes=changes, source=digest)
            result = ready_result
        except CancellationRequested as exc:
            result = {'status': 'cancelled'}
            close_err = tracker.close_error_for(exc)
            if close_err:
                result['close_error'] = close_err
        except Exception as exc:
            result = build_failed_incident_result(
                exc,
                tracker,
                schema_provider=_incident_review_schema,
                review_model_name=IncidentReview.__name__,
            )
        finally:
            with self.lock:
                was_active = self.active is event
                if was_active:
                    self.active = None
                if self.stop.is_set():
                    if was_active and event.get('status') == 'processing':
                        event['status'] = 'cancelled'
                elif was_active:
                    if result is None:
                        result = {
                            'status': 'failed',
                            'error': 'UnknownError',
                            'failure': {
                                'stage': tracker.phase,
                                'kind': 'diagnostic_error',
                                'error_type': 'UnknownError',
                            },
                        }
                    elif result.get('status') == 'ready' and self.cancel.is_set():
                        result = {'status': 'cancelled'}
                    event.update(result, elapsed_ms=round((monotonic() - start) * 1000))
                    if result.get('status') == 'ready':
                        self.ready = event, bank, proposals, counters

    def close(self, *, grace_sec: float = 0.0):
        thread = None
        if grace_sec > 0 and not self.cancel.is_set():
            with self.lock:
                if self.active is not None:
                    thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(grace_sec)
        with self.lock:
            self.stop.set()
            if self.active:
                self.active['status'] = 'cancelled'
            if self.ready:
                self.ready[0]['status'] = 'undelivered'
            return list(self.events)

    def collect_after_play(self, episode, strategy):
        """Retain a completed analysis without claiming the Actor saw it or installing a live policy."""
        with self.lock:
            if not self.stop.is_set():
                raise RuntimeError('Close the incident worker before collecting results.')
            if not self.ready:
                return
            event, bank, _, _ = self.ready
            staged_last = self._staged_last
            self._staged_last = None
            if staged_last == event['last'] and episode.learned_through == event['last']:
                strategy.detectors = bank
                event['status'] = 'post_play'
                strategy.remember_incidents([event])
                self.ready = None
                return
            if staged_last == event['last'] and episode.learned_through > event['last']:
                event['status'] = 'superseded'
                self.ready = None
                return
            if event['first'] <= episode.learned_through:
                raise ValueError('Completed incident overlaps already learned footage.')
            strategy.detectors = bank
            episode.learned_through = event['last']
            event['status'] = 'post_play'
            strategy.remember_incidents([event])
            self.ready = None
