"""Short-horizon Actor inference. Its output is a conditional plan, never a device command."""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass, replace
import json
from threading import Event, Thread
from time import monotonic

from src.runtime_cancellation import CancellationRequested, combine_cancel_sources
from ...realtime.key_prompt import Watch
from ...realtime.move_clock import GuardPlan
from ..structured_review_trace import StructuredReviewExpired, capture_structured_review_trace
from .tactics_apply import evaluate_tactical_proposal
from .tactics_context import build_tactical_context
from .tactics_contracts import (
    INSTRUCTIONS,
    Choice,
    Interaction,
    TimingWindow,
    constrain_choice_schema,
)
from .tactics_diagnostics import (
    cancel_stage_from_trace,
    cancellation_metadata,
    classify_choose_failure,
    classify_stage_error,
    classify_structured_attempt_error,
    consume_client_close_error,
    error_label_from_failure,
    expiry_metadata,
    tick_obsolete_reason,
)

PROPOSAL_MAX_AGE_SECONDS = 10.0

__all__ = ['Choice', 'INSTRUCTIONS', 'Interaction', 'Proposal', 'TacticalActor', 'TimingWindow']


@dataclass(frozen=True)
class Proposal:
    epoch: Event
    started: float
    policy: int
    plan: GuardPlan | None
    event: dict
    watch: Watch | None
    source_segment: int | None = None
    source_anchor_present: bool = False


class TacticalActor:
    """Allow fresh advice alongside an in-flight observation. Only perception publishes choices."""
    def __init__(self, factory, goal, advisor, bindings):
        self.factory, self.goal, self.advisor, self.bindings = factory, goal, advisor, bindings
        self.stop = Event()
        self.workers = []
        self.completed = deque()
        self.proposal = None
        self.accepted_frame = -1
        self.epoch = self.seen = self.armed_epoch = None
        self.observed_policy = -1
        self.seen_visual = self.seen_impacts = self.seen_unarmed = 0
        self.last_empty_at = 0.0
        self.watch = None
        self.events = []

    def tick(self, episode, sample, epoch, cancel, *, notices: tuple[dict, ...] = (), impacts=()):
        if self.stop.is_set() or cancel.is_set() or epoch.is_set():
            return
        self.workers = [worker for worker in self.workers if worker.is_alive()]
        while self.completed:
            candidate = self.completed.popleft()
            frame = candidate.event['frame']
            obsolete_reason = tick_obsolete_reason(
                candidate.epoch is not epoch,
                monotonic() - candidate.started > PROPOSAL_MAX_AGE_SECONDS,
                frame <= self.accepted_frame,
            )
            if obsolete_reason is not None:
                candidate.event['status'] = 'obsolete'
                candidate.event['expiry'] = expiry_metadata('tick', obsolete_reason)
                continue
            if self.proposal:
                self.proposal.event['status'] = 'superseded'
            self.proposal = candidate
            self.accepted_frame = frame
            if candidate.plan is None:
                self.last_empty_at = monotonic()
        note = self.advisor.fast_note
        if note and (note.cancel.is_set() or monotonic()-note.ready > 10):
            note = None
        if note is self.seen:
            note = None
        if len(self.workers) >= 2 or (self.workers and not note and epoch is self.epoch):
            return
        unarmed = sum(
            1 for o in getattr(episode.short, 'opportunities', ())
            if o.get('status') in ('unarmed', 'no_policy')
        )
        empty_proposal = self.proposal is not None and self.proposal.plan is None
        encounter_wake = (
            empty_proposal
            and episode.short.guard is None
            and episode.short.allow_experiment
            and (
                sample.policy != self.observed_policy
                or bool(notices)
                or sample.loss is not None
                or unarmed > self.seen_unarmed
                or (bool(getattr(sample, 'subjects', ())) and monotonic() - self.last_empty_at >= 3.0)
            )
        )
        if epoch is self.epoch and not note and self.proposal and not encounter_wake:
            return
        if notices:
            self.seen_visual = notices[-1]['number']
        new_impacts = impacts[self.seen_impacts:]
        if epoch is self.epoch and not note and not new_impacts and not encounter_wake:
            if self.observed_policy == sample.policy and not notices:
                return
            if episode.short.guard or not episode.short.allow_experiment:
                self.observed_policy = sample.policy
                return
        self.seen_unarmed = unarmed
        self.observed_policy = sample.policy
        self.epoch = epoch
        allowed = episode.short.controls
        labels = [b for b in self.bindings.context(allowed)
                  if b[0] in ('play', 'combat') and b[1] in allowed and b[1] != 'move_relative'
                  and b[4] in ('observed', 'label')]
        if not episode.clock.moves and not any(b[0] == 'combat' and b[2] == 'press' for b in labels):
            return
        if not labels:
            self.events.append(dict(frame=sample.frame, status='no_known_binding'))
            return
        if note:
            self.seen = note
        bindings = dict(enumerate(labels, 1))
        now = monotonic()
        event = dict(frame=sample.frame, policy=sample.policy, status='running',
                     advice_source=note.source if note else None,
                     delivery_ms=round(1000*(now-note.ready)) if note else None,
                     observation_age_ms=round(1000*(now-note.started)) if note else None)
        self.events.append(event)
        if new_impacts:
            self.seen_impacts = len(impacts)
        context = build_tactical_context(
            goal=self.goal,
            bindings=bindings,
            allowed=allowed,
            note=note,
            episode=episode,
            sample=sample,
            event=event,
            new_impacts=new_impacts,
            notices=notices,
        )
        tracker = getattr(episode, 'observation_validity', None)
        source_segment = getattr(sample, 'segment', None)
        source_anchor_present = bool(
            getattr(sample, 'level', None) is not None
            or getattr(sample, 'obscured', False)
            or (tracker is not None and tracker.has_combat_observation(source_segment))
        )
        combined = combine_cancel_sources(cancel, self.stop, epoch, *([note.cancel] if note else []))
        worker = Thread(
            target=self._choose,
            args=(sample, epoch, now, context, event, combined, source_segment, source_anchor_present),
            name='actor-timing-choice', daemon=True,
        )
        self.workers.append(worker)
        worker.start()

    def _choose(self, sample, epoch, started, context, event, cancel,
                source_segment: int | None = None, source_anchor_present: bool = False):
        stage = 'request'
        review_slot = None
        result = None
        context_issue = None
        close_exc = None
        try:
            def constrain(schema):
                constrain_choice_schema(schema, context)
            client = self.factory()
            try:
                with capture_structured_review_trace(
                    classify_structured_attempt_error,
                    should_stop_retry=lambda: monotonic() - started > PROPOSAL_MAX_AGE_SECONDS,
                ) as review_slot:
                    result = client.structured_review(
                        'choose_timing_trial', Choice, INSTRUCTIONS,
                        'Design one conditional guard experiment or explain why to defer.',
                        images=[('Current viewport', 'image/jpeg', base64.b64encode(sample.jpeg).decode('ascii'))],
                        prompt_text=json.dumps(context, ensure_ascii=False, separators=(',', ':')),
                        cancel=cancel, constrain=constrain,
                    )
            finally:
                try:
                    client.close()
                except Exception as exc:
                    close_exc = exc
                if close_exc is None:
                    close_exc = consume_client_close_error(client)
            if cancel.is_set():
                stage = 'post_review'
                raise CancellationRequested('View changed')
            if close_exc is not None:
                trace = review_slot.trace if review_slot is not None else None
                failure = classify_stage_error('client_close', 'client_close_error', close_exc)
                event.update(status='failed', error=error_label_from_failure(failure, close_exc), failure=failure)
                if trace is not None:
                    event['review'] = trace.to_receipt()
                return
            stage = 'context_validation'
            advice = context.get('advice')
            if result.used_note and not (isinstance(advice, str) and advice.strip()):
                context_issue = ('used_note_without_advice', 'used_note')
                raise ValueError('No advice received.')
            known = {m['id'] for m in context['moves']}
            if len(set(result.recall)) != len(result.recall):
                context_issue = ('duplicate_recall', 'recall')
                raise ValueError('Invalid recall set.')
            if not set(result.recall) <= known:
                context_issue = ('unknown_recall_move', 'recall')
                raise ValueError('Invalid recall set.')
            stage = 'plan_build'
            plan = result.experiment.plan(context['labels']) if result.experiment else None
            stage = 'interaction_build'
            watch = result.interaction.watch(context['labels'], sample.frame) if result.interaction else None
            event.update(
                status='ready' if plan or watch else 'deferred',
                recall=result.recall,
                reason=result.reason,
                interaction=dict(control=watch.control, controls=list(watch.active_controls),
                                 area=watch.area.model_dump(), hold_ms=watch.hold_ms) if watch else None,
                used_note=result.used_note,
                plan=plan.model_dump() if plan else None,
            )
            if review_slot is not None and review_slot.trace is not None:
                event['review'] = review_slot.trace.to_receipt()
            self.completed.append(Proposal(
                epoch, started, sample.policy, plan, event, watch,
                source_segment=source_segment,
                source_anchor_present=source_anchor_present,
            ))
        except CancellationRequested:
            trace = review_slot.trace if review_slot is not None else None
            event['status'] = 'cancelled'
            event['cancellation'] = cancellation_metadata(
                cancel_stage_from_trace(trace, stage), stop=self.stop, epoch=epoch,
            )
            if trace is not None:
                event['review'] = trace.to_receipt()
            if close_exc is not None:
                event['cleanup_error'] = classify_stage_error('client_close', 'client_close_error', close_exc)
        except StructuredReviewExpired:
            trace = review_slot.trace if review_slot is not None else None
            event['status'] = 'obsolete'
            event['expiry'] = expiry_metadata('retry', 'stale_timeout')
            if trace is not None:
                event['review'] = trace.to_receipt()
            if close_exc is not None:
                event['cleanup_error'] = classify_stage_error('client_close', 'client_close_error', close_exc)
        except Exception as exc:
            trace = review_slot.trace if review_slot is not None else None
            cached_failure = review_slot.consume_classified_failure(exc) if (stage == 'request' and review_slot is not None) else None
            failure = classify_choose_failure(
                stage=stage, exc=exc, result=result,
                bindings=context['labels'], trace=trace, context_issue=context_issue,
                cached_failure=cached_failure,
            )
            event.update(
                status='failed',
                error=error_label_from_failure(failure, exc),
                failure=failure,
            )
            if trace is not None:
                event['review'] = trace.to_receipt()
            if close_exc is not None and close_exc is not exc:
                event['cleanup_error'] = classify_stage_error('client_close', 'client_close_error', close_exc)
        finally:
            if review_slot is not None:
                review_slot.clear_error_ref()
            event['elapsed_ms'] = round((monotonic()-started)*1000)

    def retire_stale_for_terminal_view(self, frame: int, *, reason: str = 'prior_terminal_view') -> None:
        """Retire pre-terminal watch (measured or unmeasured) and proposal without touching learning state."""
        if self.watch is not None and self.watch.source_frame < frame:
            self.watch = None
        if self.proposal is not None and self.proposal.event['frame'] < frame:
            p = self.proposal
            self.proposal = None
            p.event['status'] = 'expired_encounter'
            p.event['expiry'] = expiry_metadata('apply', reason)

    def apply(self, short, epoch, generation, frame, *, retrieval=None, after=-1, terminal_after=-1, measuring=False,
              segment: int | None = None, anchor_present: bool | None = None):
        # Under the engine condition. Never modify an appointment already being timed.
        # Short-Actor choices may have been prepared on approach. Bind them
        # when the measurement actually starts, even if no new model reply arrives.
        terminal_cutoff = max(terminal_after, getattr(short, 'last_terminal_view', -1))
        if measuring and self.armed_epoch is epoch:
            if self.watch and not self.watch.measured:
                self.watch = replace(self.watch, measured=True)
            if short.guard_source is not None:
                short.measured_guard = True
        if self.watch and (
            (self.watch.measured and self.watch.source_frame < after)
            or self.watch.source_frame < terminal_cutoff
        ):
            old_watch = self.watch
            self.watch = None
            short.clear_pending_prompt_for_watch(old_watch)
        if self.armed_epoch is not epoch:
            old_watch = self.watch
            self.watch = None
            short.clear_pending_prompt_for_watch(old_watch)
            if short.guard_source is not None:
                short.apply_tactical_guard(None)
        p = self.proposal
        decision = evaluate_tactical_proposal(
            p, short, epoch, generation,
            retrieval=retrieval,
            after=after,
            terminal_cutoff=terminal_cutoff,
            segment=segment,
            anchor_present=anchor_present,
            elapsed_sec=(monotonic() - p.started) if p is not None else 0.0,
            max_age_sec=PROPOSAL_MAX_AGE_SECONDS,
        )
        if decision.action == 'skip':
            return
        self.proposal = None
        if decision.action == 'reject':
            if decision.clear_watch:
                old_watch = self.watch
                self.watch = None
                short.clear_pending_prompt_for_watch(old_watch)
            if decision.revoke_guard:
                short.apply_tactical_guard(
                    None, frame=p.event['frame'], measuring=measuring,
                    keep_explicit_counters=(p.policy != generation),
                )
            if decision.status == 'expired_observation':
                p.event.update(
                    status='expired_observation',
                    expiry=decision.expiry,
                    guard_armed=False,
                    guard_applied=decision.revoke_guard,
                    guard_active=short.guard is not None,
                    watching=bool(self.watch),
                    applied_policy=generation,
                    applied_frame=frame,
                )
            else:
                p.event['status'] = decision.status
                if decision.expiry is not None:
                    p.event['expiry'] = decision.expiry
            return
        if decision.apply_recall:
            retrieval.recall(p.event['recall'], frame)
        self.armed_epoch = epoch
        old_watch = self.watch
        self.watch = replace(p.watch, measured=measuring) if decision.install_watch else None
        if old_watch is not None and self.watch != old_watch:
            short.clear_pending_prompt_for_watch(old_watch)
        if decision.apply_guard:
            short.apply_tactical_guard(
                p.plan, frame=p.event['frame'], measuring=measuring,
                keep_explicit_counters=(p.policy != generation),
            )
        guard_armed = bool(decision.apply_guard and p.plan)
        guard_retained = bool(not decision.apply_guard and short.guard is not None)
        if guard_armed or self.watch:
            status = 'armed'
        elif guard_retained:
            status = 'guard_retained'
        elif p.plan is not None and not decision.apply_guard:
            status = 'declined'
        else:
            status = 'deferred'
        p.event.update(status=status, guard_armed=guard_armed, guard_applied=decision.apply_guard,
                       guard_active=short.guard is not None, watching=bool(self.watch),
                       applied_policy=generation, applied_frame=frame)

    def close(self):
        self.stop.set()
        deadline = monotonic()+.25
        for worker in self.workers:
            worker.join(max(0., deadline-monotonic()))
        return [
            dict(e, status='cancelled', cancellation=dict(stage='close', reason='actor_closed'))
            if e['status'] == 'running' else dict(e)
            for e in self.events
        ]
