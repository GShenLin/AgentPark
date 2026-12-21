"""Run an actor-selected branch on a fresh, independently evaluated prediction."""
from __future__ import annotations

from collections import deque
from typing import Callable

from ..contracts import ComputerUseError
from .action_space import ActionChunk, ChunkAction
from .move_clock import GuardPlan, Forecast, Move
from .move_playbook import MoveCounter
from .impact import TimingProposal
from .anticipation import Prediction
from .chunk_runner import ChunkRunner
from .directions import Directions
from .interception import Intercept, Interception
from .horizon_contracts import Appointment, Reading, Trial, WRITER_TICK_MS, GuardJournal
from .policy import Signal
from .policy_receipts import DispatchReceipt


class ShortHorizon:
    """Only called under the engine condition. No network, raw image processing, or device."""

    def __init__(self, eligible: frozenset[int], controls, record: Callable):
        self.directions = Directions()
        self.state_reading = None
        self.resource_blocks = frozenset()
        self.eligible = eligible
        self.controls = frozenset(controls)
        self.record = record
        self.generation = 0
        self.receipts: dict[int, DispatchReceipt] = {}
        self.trial: Trial | None = None
        self.on_loss: ActionChunk | None = None
        self.pending: Reading | None = None
        self.history: deque[dict] = deque(maxlen=64)
        self.motion: Interception | None = None
        self.motion_epoch = None
        self.motion_stats = deque(maxlen=64)
        self.allow_prompt = False
        self.prompt = None
        self.allow_experiment = False
        self.allow_refine = False
        self.guard_source = None
        self.guard_journal = GuardJournal()
        self.opportunities = self.guard_journal.recent
        self.measured_guard = False
        self.guard: GuardPlan | None = None
        self.standby_guard: GuardPlan | None = None
        self.standby_cues: tuple = ()
        self.appointment: Appointment | None = None

    def publish(self, generation: int, trial: Trial | None, *, on_loss: ActionChunk | None = None,
                captured_ms: int | None = None, intercept: Intercept | None = None,
                guard: GuardPlan | None = None, allow_experiment=False, allow_prompt=False, measuring=False):
        if guard and not guard.controls.issubset(self.controls):
            raise ComputerUseError('Guard exceeds authorized controls.')
        if intercept and not intercept.controls_used().issubset(self.controls):
            raise ComputerUseError('Intercept exceeds authorized controls.')
        if on_loss and (on_loss.repeat or not on_loss.controls_used().issubset(self.controls)):
            raise ComputerUseError('A confirmed loss response must be authorized and finite.')
        if trial is not None:
            trial.authorize(self.controls, self.eligible)
        if generation in self.receipts:
            raise ValueError('Duplicate published policy generation.')
        self.receipts[generation] = DispatchReceipt(generation, captured_ms)
        self.generation = generation
        self.allow_prompt = allow_prompt
        self.prompt = None
        keep_guard = guard is None and allow_experiment and self.guard is not None
        self.allow_experiment = allow_experiment and guard is None
        self.allow_refine = allow_experiment
        if not keep_guard:
            self.guard_source = None
            if (guard is None and allow_experiment and measuring
                    and self.standby_guard is not None and self.standby_guard.controls.issubset(self.controls)):
                self.guard = self.standby_guard
                self.measured_guard = True
            else:
                self.guard = guard
                self.measured_guard = bool(guard and measuring)
        elif measuring and self.guard and self.guard.learned_state is None:
            self.measured_guard = True
        self.appointment = None
        self.trial = trial
        self.on_loss = on_loss
        self.pending = None
        self.motion = Interception(intercept) if intercept else None
        self.motion_epoch = None
        if intercept:
            self.motion_stats.append(dict(policy=generation, samples=0, onsets=0))

    def entered(self, frame, *, measuring=False):
        # Both Actor branches may pre-arm the same contact experiment on approach.
        # Only that experiment adopts the new measurement, not a learned state rule.
        if measuring:
            if self.guard and self.guard.learned_state is None:
                self.measured_guard = True
            elif self.guard is None:
                # Entering a measured combat encounter re-enables short-horizon defense & QTE watch
                # even if exploration travel previously deferred combat guards.
                self.allow_experiment = True
                self.allow_refine = True
                self.allow_prompt = True
                if self.standby_guard is not None and self.standby_guard.controls.issubset(self.controls):
                    self.guard = self.standby_guard
                    self.measured_guard = True
        # A new encounter retires predictions made before it, never the plan.
        if self.appointment and self.appointment.forecast.frame < frame:
            self.appointment = None
        if self.pending and self.pending.frame < frame:
            self.pending = None
        if self.prompt and self.prompt[1].frame < frame:
            self.prompt = None

    def retire_measured_choices(self, generation):
        # A guard selected during this measurement cannot schedule new experiments
        # on its disappearance. No effect on issued actions or independent bindings.
        if generation != self.generation:
            return
        if self.prompt and self.prompt[0].watch.measured:
            self.prompt = None
        if self.measured_guard:
            self.guard = self.guard_source = self.appointment = None
            self.measured_guard = False
            self.allow_experiment = True
            self.allow_refine = True

    def offer_contact(self, f: Forecast, move: Move | TimingProposal, generation, captured, epoch, *, age_ms=0):
        custom = getattr(move, 'counter', None)
        combat_active = self.guard is not None or self.allow_experiment
        use_custom = (
            combat_active
            and isinstance(custom, MoveCounter)
            and custom.authorized
            and custom.controls.issubset(self.controls)
        )
        plan = custom if use_custom else self.guard
        horizon = f.contact_ms-f.ms
        entry = dict(frame=f.frame, move=f.move, policy=generation, horizon_ms=horizon, actor_frame=self.guard_source)
        entry['plan_source'] = 'per_move' if use_custom else 'guard' if plan else 'none'
        if plan:
            entry['control'] = plan.control
        if use_custom:
            entry['per_move_counter'] = True
            if custom.multi_beat:
                entry.update(beats=len(custom.beats), guard_controls=sorted({b.control for b in custom.beats}))
        self.guard_journal.offer(entry)
        if isinstance(move, TimingProposal):
            identity = move.evidence.key
            entry.update(impact_key=identity, proposed_lead_ms=move.target_lead_ms)
        else:
            identity = move.number
        if f.identity != identity or generation != self.generation or epoch.is_set():
            entry['status'] = 'obsolete'
            return
        if not plan:
            entry['status'] = 'no_policy' if not generation else 'unarmed' if self.allow_experiment else 'declined'
            return
        available = horizon-age_ms
        entry['available_ms'] = available
        if available < plan.latest_ms:
            entry['status'] = 'insufficient_lead'
            return
        pending = [e['lead_ms'] for e in self.history if e.get('reason') == 'timed_guard'
                   and e['move'] == f.move and e.get('impact_key') == f.impact_key and e['control'] == plan.control
                   and e.get('companion') == plan.companion and e['hold_ms'] == plan.hold_ms and e['presses']][-4:]
        target = move.experiment(plan, available_ms=available, pending=pending)
        # A request exactly on the deadline loses to any positive dispatch delay.
        reserve = min(2*WRITER_TICK_MS, plan.earliest_ms-plan.latest_ms, available-plan.latest_ms)
        lead = max(target, plan.latest_ms+reserve)
        entry.update(target_ms=target, slack_ms=lead-plan.latest_ms)
        contact = captured + horizon/1000
        due = contact-lead/1000
        if self.appointment and self.appointment.epoch is epoch and self.appointment.due <= due:
            entry['status'] = 'earlier_pending'
            return
        entry.update(status='scheduled', lead_ms=lead)
        self.appointment = Appointment(f, generation, epoch, due, contact-plan.latest_ms/1000, lead,
                                       plan=plan, per_move=use_custom)

    def unavailable(self, epoch, now, max_age):
        if self.state_reading:
            source, at, unavailable = self.state_reading
            if source is epoch and not epoch.is_set() and 0 <= now-at <= max_age:
                return unavailable | self.resource_blocks
        return self.resource_blocks

    def imminent_guard(self, now: float, window_s: float = 0.32) -> bool:
        """True when a scheduled timed_guard is about to fire, so base attack/block loops yield."""
        item = self.appointment
        if not item or item.epoch.is_set() or (item.plan is None and self.guard is None):
            return False
        return -0.02 <= item.due - now <= window_s

    def _dispatch_guard(self, signal, epoch, chunks, now, max_age):
        item = self.appointment
        plan = (item.plan if item and item.plan is not None else self.guard)
        if not item or not plan:
            return False
        stale = (item.epoch is not epoch or epoch.is_set() or item.generation != signal.match.generation
                 or signal.seq < item.forecast.frame or not 0 <= now-signal.captured <= max_age)
        if now < item.due and not stale:
            return False
        self.appointment = None
        f = item.forecast
        event = dict(frame=f.frame, policy=item.generation, reason='timed_guard', rule=None, actor_frame=self.guard_source,
                     experimental=not f.validated, sample_ms=f.ms, move=f.move, predicted_ms=f.contact_ms, lead_ms=item.lead,
                     hold_ms=plan.hold_ms, control=plan.control, companion=plan.companion, state='active', presses={},
                     scheduler_delay_ms=round((now-item.due)*1000, 2))
        if item.per_move:
            event['per_move_counter'] = True
            if isinstance(plan, MoveCounter) and plan.multi_beat:
                event.update(beats=len(plan.beats), guard_controls=sorted({b.control for b in plan.beats}))
        if f.impact_key:
            event['impact_key'] = f.impact_key
        resources = getattr(signal.match, 'resources', None) or ()
        bars = {r.index: r.level for r in resources if r.level is not None}
        if bars:
            event['bars_before'] = bars
        self.history.append(event)
        self.guard_journal.trials.append(event)
        if stale or now > item.end:
            event['state'] = 'stale' if stale else 'late'
            return False
        blocked = self.unavailable(epoch, now, max_age)
        chosen = plan
        if plan.primary_controls & blocked:
            if plan.fallback and not (plan.fallback.controls & blocked):
                chosen = plan.fallback
                event.update(control=chosen.control, companion=chosen.companion,
                             hold_ms=chosen.hold_ms, used_fallback=True)
            else:
                event['state'] = 'learned_unavailable'
                return False
        active = chunks.reflex
        if (plan.interrupt or item.per_move) and active and active.event:
            cue_yieldable = (
                active.cue is not None
                and (
                    active.cue.below is not None
                    or (now - active.started_at) * 1000 >= (
                        active.cue.priority_ms if active.cue.priority_ms is not None
                        else min(350.0, active.chunk.duration_ms * 0.5)
                    )
                )
            )
            if (active.reason in ('after_clear', 'intercept', 'visual_trial', 'confirmed_loss')
                    or (active.reason == 'timed_guard' and active.event.get('presses'))
                    or active.repeated_tail(now, chosen.control)
                    or cue_yieldable):
                event.update(preempted=active.reason, preempted_frame=active.event['frame'])
                chunks.take_over(active.event['frame'])
        response = chosen.response(self.directions)
        chunks.observed_response(response, 'timed_guard', now, event)
        return event['state'] == 'active'

    def offer_entry(self, entries, sample, captured, epoch):
        plan = self.guard
        if (not plan or not plan.learned_state or entries.get(plan.learned_state) != plan.control
                or self.pending or self.appointment or sample.policy != self.generation or epoch.is_set()):
            return
        response = plan.response(self.directions)
        self.pending = Reading(sample.frame, None, response, self.generation, captured, epoch,
                               sample_ms=sample.ms, mechanic=plan.learned_state)

    def observe_motion(self, sample, captured, epoch, *, metered):
        if self.motion is None or sample.policy != self.generation:
            return
        if self.motion_epoch is None:
            self.motion_epoch = epoch
        if epoch is not self.motion_epoch:
            self.motion = None
            return
        choice = self.motion.observe(sample.motion, sample.ms, loss=sample.loss is not None,
                                     available=not metered or (sample.level is not None and sample.level > 0))
        self.motion_stats[-1].update(samples=self.motion.samples, onsets=self.motion.onsets)
        if choice and self.pending is None:
            self.pending = Reading(sample.frame, None, choice.chunk, self.generation, captured, epoch,
                                   choice, sample.ms)

    def offer(self, prediction: Prediction, generation: int, captured: float, epoch):
        if (self.pending is None and self.trial and generation == self.generation
                and self.trial.rule == prediction.rule):
            self.pending = Reading(prediction.frame, prediction.rule, self.trial.response,
                                   generation, captured, epoch)

    def wake_on_damage(self, generation: int) -> None:
        if generation == self.generation and self.guard is None:
            # Confirmed damage immediately re-enables short-horizon defense & QTE watch
            # and arms the Actor's previously authorized standby guard without waiting 8s.
            self.allow_experiment = True
            self.allow_refine = True
            self.allow_prompt = True
            if self.standby_guard is not None and self.standby_guard.controls.issubset(self.controls):
                self.guard = self.standby_guard
                self.measured_guard = True

    def confirm_loss(self, frame, generation, captured, epoch, *, sample_ms=None):
        self.wake_on_damage(generation)
        if self.on_loss and generation == self.generation and self.pending is None:
            self.pending = Reading(frame, None, self.on_loss, generation, captured, epoch, sample_ms=sample_ms)
            self.on_loss = None

    def offer_prompt(self, hit, sample, captured, epoch):
        if (self.allow_prompt and sample.policy == self.generation and not epoch.is_set()
                and hit.watch.control in self.controls):
            self.prompt = hit, sample, captured, epoch

    def _dispatch_prompt(self, signal, epoch, chunks, now, max_age):
        hit, sample, captured, source = self.prompt
        self.prompt = None
        control = hit.watch.control
        event = dict(frame=sample.frame, sample_ms=sample.ms, policy=sample.policy, rule=None,
                     actor_frame=hit.watch.source_frame, reason='key_prompt', control=control,
                     onset=hit.onset, center=hit.center, score=hit.score, margin=hit.margin,
                     presses={}, state='active', age_ms=round((now-captured)*1000, 2))
        self.history.append(event)
        if (epoch is not source or epoch.is_set() or signal.match.generation != sample.policy
                or signal.seq < sample.frame or not 0 <= now-captured <= max_age):
            event['state'] = 'stale'
            return False
        if control in self.unavailable(epoch, now, max_age):
            event['state'] = 'learned_unavailable'
            return False
        chunk = ActionChunk(preempt_movement=True,
                            steps=[ChunkAction(control=control, duration_ms=hit.watch.hold_ms)])
        if not chunks.trigger_reflex(chunk, 'key_prompt', now, cooldown_ms=0, event=event):
            event['state'] = 'not_started'
            return False
        self.pending = self.appointment = None
        return True

    def observe_trial_bars(self, ms: int, resources, *, level: float | None = None) -> None:
        """Record pre/post-contact HUD bar and calibrated HP levels on pressed timed_guard trials."""
        if not self.history:
            return
        levels = {r.index: r.level for r in (resources or ()) if r.level is not None}
        if not levels and level is None:
            return
        for event in reversed(self.history):
            if event.get('reason') != 'timed_guard':
                continue
            pred = event.get('predicted_ms')
            if pred is None or ms - pred > 500:
                break
            if not event.get('presses'):
                continue
            if levels:
                if 'bars_before' not in event and ms <= pred:
                    event['bars_before'] = dict(levels)
                elif 'bars_before' in event and 'bars_after' not in event and ms >= pred + 180:
                    event['bars_after'] = dict(levels)
                    event['bar_deltas'] = {
                        k: round(levels[k] - event['bars_before'][k], 4)
                        for k in event['bars_before'] if k in levels
                    }
            if level is not None:
                if 'hp_before' not in event and ms <= pred:
                    event['hp_before'] = round(level, 4)
                elif 'hp_before' in event and 'hp_after' not in event and ms >= pred + 180:
                    event['hp_after'] = round(level, 4)
                    event['hp_delta'] = round(level - event['hp_before'], 4)

    def select(self, signal: Signal, epoch, chunks: ChunkRunner, now: float, max_age: float):
        if self.prompt and self._dispatch_prompt(signal, epoch, chunks, now, max_age):
            return
        if self._dispatch_guard(signal, epoch, chunks, now, max_age):
            self.pending = None
            return
        seen, self.pending = self.pending, None
        if not seen:
            return
        chunk = seen.response
        reason = seen.choice.reason if seen.choice else ('visual_trial' if seen.rule is not None else 'confirmed_loss')
        if seen.mechanic:
            reason = 'learned_state'
        event = dict(frame=seen.frame, policy=seen.generation, rule=seen.rule, reason=reason,
                     control=chunk.steps[0].control,
                     state='active', presses={}, age_ms=round((now-seen.captured)*1000, 2))
        self.history.append(event)
        if seen.mechanic:
            event['mechanic'] = seen.mechanic
        if seen.sample_ms is not None:
            event['sample_ms'] = seen.sample_ms
        if seen.choice:
            event.update(seen.choice.evidence)
        if (epoch is not seen.epoch or (seen.mechanic and epoch.is_set()) or signal.match.generation != seen.generation
                or signal.seq < seen.frame or not 0 <= now-seen.captured <= max_age):
            event['state'] = 'stale'
        elif not self.unavailable(epoch, now, max_age).isdisjoint(chunk.controls_used()):
            event['state'] = 'learned_unavailable'
        elif reason == 'after_clear' and chunks.reflex:
            event.update(state='busy', blocked_by=chunks.reflex.reason)
        else:
            if (reason != 'after_clear' and chunks.reflex and chunks.reflex.reason == 'after_clear'):
                chunks.take_over(chunks.reflex.event['frame'])
            chunks.observed_response(chunk, reason, now, event)
            if reason == 'intercept' and event['state'] == 'active':
                self.motion.started(event)
