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
from .guard_journal import GuardJournal
from .horizon_contracts import (
    Appointment, Reading, Trial, WRITER_TICK_MS,
    appointment_ref, build_guard_trial_event, build_offer_entry,
    guard_step_roles, is_preemptable_reflex, record_trial_bars,
    trial_first_primary_pressed,
)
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
        self.last_dispatched_prompt = None
        self.allow_experiment = False
        self.allow_refine = False
        self.guard_source = None
        self.guard_journal = GuardJournal()
        self.opportunities = self.guard_journal.recent
        self.measured_guard = False
        self.guard_explicit = False
        self.counter_explicit = False
        self.combat_active = False
        self.guard: GuardPlan | None = None
        self.standby_guard: GuardPlan | None = None
        self.standby_cues: tuple = ()
        self.appointment: Appointment | None = None
        self.last_terminal_view = -1
        self._policy_permissions: dict[int, tuple[bool, bool]] = {}

    def _sync_policy_permission(self, generation: int | None = None) -> None:
        gen = self.generation if generation is None else generation
        if not gen:
            return
        self._policy_permissions[gen] = (
            bool(self.combat_active or self.guard is not None),
            bool(self.guard is not None or self.allow_experiment),
        )
        while len(self._policy_permissions) > 4:
            oldest = min(self._policy_permissions)
            if oldest == gen:
                break
            del self._policy_permissions[oldest]

    def policy_combat_for(self, generation: int) -> bool:
        """Return combat authorization for an exact published generation without wildcards."""
        if not generation:
            return False
        if generation == self.generation:
            return bool(self.combat_active or self.guard is not None)
        perm = self._policy_permissions.get(generation)
        return bool(perm[0]) if perm is not None else False

    def policy_experiment_for(self, generation: int) -> bool:
        """Return experiment authorization for an exact published generation without wildcards."""
        if not generation:
            return False
        if generation == self.generation:
            return bool(self.guard is not None or self.allow_experiment)
        perm = self._policy_permissions.get(generation)
        return bool(perm[1]) if perm is not None else False

    def _cancel_appointment(self, reason: str, *, match_policy: int | None = None, **context) -> None:
        item = self.appointment
        if item is None or (match_policy is not None and item.generation != match_policy):
            return
        self.appointment = None
        self.guard_journal.cancel(item, reason, **context)

    def publish(self, generation: int, trial: Trial | None, *, on_loss: ActionChunk | None = None,
                captured_ms: int | None = None, intercept: Intercept | None = None,
                guard: GuardPlan | None = None, allow_experiment=False, allow_prompt=False, measuring=False,
                carried_standby=False, combat_active: bool | None = None, explicit_counters: bool = False):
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
        self._sync_policy_permission(self.generation)
        self.receipts[generation] = DispatchReceipt(generation, captured_ms)
        self.generation = generation
        self.allow_prompt = allow_prompt
        self.prompt = None
        self.counter_explicit = bool(explicit_counters)
        explicit_guard = guard is not None and not carried_standby
        keep_guard = guard is None and allow_experiment and self.guard is not None
        self.allow_experiment = allow_experiment and guard is None
        self.allow_refine = allow_experiment
        if not keep_guard:
            self.guard_source = None
            if (guard is None and allow_experiment and measuring
                    and self.standby_guard is not None and self.standby_guard.controls.issubset(self.controls)):
                self.guard = self.standby_guard
                self.measured_guard = True
                self.guard_explicit = False
            else:
                self.guard = guard
                self.measured_guard = bool(guard and measuring)
                self.guard_explicit = explicit_guard
        else:
            self.guard_explicit = False
            if measuring and self.guard and self.guard.learned_state is None:
                self.measured_guard = True
        self.guard_journal.sync_dispatched()
        self.combat_active = (
            bool(combat_active or self.guard is not None)
            if combat_active is not None
            else bool(self.guard is not None or allow_experiment or measuring)
        )
        self._sync_policy_permission(generation)
        self._cancel_appointment(
            'policy_published', policy=generation, captured_ms=captured_ms,
            next_guard_control=self.guard.control if self.guard else None, include_next_guard=True,
        )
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
            self.combat_active = True
            if self.guard and self.guard.learned_state is None:
                self.measured_guard = True
            elif self.guard is None:
                # Entering a measured combat encounter re-enables short-horizon defense & QTE watch
                # even if exploration travel previously deferred combat guards.
                self.allow_experiment = self.allow_refine = self.allow_prompt = True
                if self.standby_guard is not None and self.standby_guard.controls.issubset(self.controls):
                    self.guard = self.standby_guard
                    self.measured_guard = True
                    self.guard_explicit = False
            self._sync_policy_permission()
        # A new encounter retires predictions made before it, never the plan.
        if self.appointment and self.appointment.forecast.frame < frame:
            self._cancel_appointment('encounter_entered', policy=self.generation,
                                     frame=frame, measuring=bool(measuring))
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
            self._cancel_appointment('measured_choices_retired', match_policy=generation, policy=generation)
            self.guard = self.guard_source = None
            self.measured_guard = self.guard_explicit = self.counter_explicit = self.combat_active = False
            self.allow_experiment = self.allow_refine = True
            self._sync_policy_permission(generation)

    def retire_combat_observation(self, generation: int) -> None:
        """Retire combat predictions, appointments, and active guard when combat observation fails."""
        if generation != self.generation:
            if generation in self._policy_permissions:
                self._policy_permissions[generation] = (False, False)
            return
        self._cancel_appointment('combat_observation_lost', match_policy=generation, policy=generation)
        self.pending = self.prompt = self.on_loss = self.motion = self.motion_epoch = None
        self.guard = self.guard_source = None
        self.measured_guard = self.guard_explicit = self.counter_explicit = self.combat_active = False
        self.allow_experiment = self.allow_refine = False
        self._sync_policy_permission(generation)

    def note_terminal_view(self, frame: int, *, reason: str = 'prior_terminal_view') -> None:
        self.last_terminal_view = max(self.last_terminal_view, frame)
        if self.appointment and self.appointment.forecast.frame < frame:
            self._cancel_appointment(reason, policy=self.appointment.generation, frame=frame)
        if self.pending and self.pending.frame < frame:
            self.pending = None
        if self.prompt and (self.prompt[1].frame < frame or self.prompt[0].watch.source_frame < frame):
            self.prompt = None

    def retire_stale_policy(self, generation: int, *, reason: str = 'prior_terminal_view') -> None:
        """Retire unexecuted local reactions bound to a superseded observation without blocking fresh policies."""
        if generation != self.generation:
            if generation in self._policy_permissions:
                self._policy_permissions[generation] = (False, False)
            return
        self._cancel_appointment(reason, match_policy=generation, policy=generation)
        self.trial = self.pending = self.prompt = self.on_loss = self.motion = self.motion_epoch = None
        self.guard = self.guard_source = None
        self.measured_guard = self.guard_explicit = self.counter_explicit = self.combat_active = False
        self.allow_experiment = self.allow_refine = self.allow_prompt = False
        self._sync_policy_permission(generation)

    def clear_pending_prompt_for_watch(self, watch) -> bool:
        """Drop an unissued queued prompt hit belonging to a withdrawn or replaced Watch."""
        if watch is None or self.prompt is None:
            return False
        if self.prompt[0].watch.choice_key() == watch.choice_key():
            self.prompt = None
            return True
        return False

    def apply_tactical_guard(self, plan: GuardPlan | None, *, frame: int | None = None,
                             measuring: bool = False, keep_explicit_counters: bool = False) -> None:
        """Apply a short-horizon visual verdict consistently to guard and combat-counter state."""
        self.guard = plan
        self.measured_guard = bool(plan and measuring)
        self.guard_source = frame if plan is not None else None
        self.guard_explicit = plan is not None
        self.combat_active = bool(plan is not None or (keep_explicit_counters and self.counter_explicit))
        self._sync_policy_permission()
        if plan is None:
            self._cancel_appointment('tactical_guard_cleared', policy=self.generation, frame=frame)

    def offer_contact(self, f: Forecast, move: Move | TimingProposal, generation, captured, epoch, *,
                      age_ms=0, speculative_allowed: bool = True):
        custom = getattr(move, 'counter', None)
        use_custom = bool(
            self.combat_active and isinstance(custom, MoveCounter)
            and custom.authorized and custom.controls.issubset(self.controls)
        )
        plan = custom if use_custom else self.guard
        horizon = f.contact_ms - f.ms
        actor_frame = None if (use_custom or plan is None) else self.guard_source
        entry = build_offer_entry(f, generation, actor_frame=actor_frame,
                                  plan=plan, custom=custom, use_custom=use_custom)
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
            entry['status'] = ('no_policy' if not generation
                               else 'unarmed' if (self.allow_experiment and self.combat_active) else 'declined')
            return
        if not speculative_allowed and not f.validated:
            entry['status'] = 'standby_unconfirmed'
            return
        available = horizon-age_ms
        entry['available_ms'] = available
        if available < plan.latest_ms:
            entry['status'] = 'insufficient_lead'
            return
        pending = [e['lead_ms'] for e in self.history if e.get('reason') == 'timed_guard'
                   and e['move'] == f.move and e.get('impact_key') == f.impact_key and e['control'] == plan.control
                   and e.get('companion') == plan.companion and e['hold_ms'] == plan.hold_ms
                   and trial_first_primary_pressed(e)][-4:]
        target = move.experiment(plan, available_ms=available, pending=pending)
        # A request exactly on the deadline loses to any positive dispatch delay.
        reserve = min(2*WRITER_TICK_MS, plan.earliest_ms-plan.latest_ms, available-plan.latest_ms)
        lead = max(target, plan.latest_ms+reserve)
        entry.update(target_ms=target, slack_ms=lead-plan.latest_ms)
        contact = captured + horizon/1000
        due = contact-lead/1000
        prev = self.appointment
        if prev and prev.epoch is epoch and prev.due <= due:
            entry['status'] = 'earlier_pending'
            entry['blocked_by'] = appointment_ref(prev)
            return
        self.appointment = self.guard_journal.schedule(
            entry, f, generation=generation, epoch=epoch, due=due,
            end=contact - plan.latest_ms / 1000, lead=lead,
            plan=plan, per_move=use_custom, previous=prev,
        )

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

    def next_deadline(self, epoch, generation: int, seq: int, now: float, max_age: float) -> float | None:
        """Earliest clock time when a valid short-horizon reaction needs selection."""
        if not generation or generation != self.generation or epoch.is_set():
            return None
        earliest: float | None = None
        if self.prompt is not None:
            _, sample, captured, source = self.prompt
            if (source is epoch and sample.policy == generation and seq >= sample.frame
                    and 0.0 <= now - captured <= max_age):
                earliest = captured
        item = self.appointment
        if item is not None:
            plan = item.plan if item.plan is not None else self.guard
            if (plan is not None and item.epoch is epoch and item.generation == generation
                    and seq >= item.forecast.frame):
                earliest = item.due if earliest is None else min(earliest, item.due)
        seen = self.pending
        if seen is not None:
            if (seen.epoch is epoch and seen.generation == generation
                    and seq >= seen.frame and 0.0 <= now - seen.captured <= max_age):
                earliest = seen.captured if earliest is None else min(earliest, seen.captured)
        return earliest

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
        event = build_guard_trial_event(item, plan, signal, now, actor_frame=item.actor_frame)
        self.history.append(event)
        try:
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
            chunks.expire_overdue_reflex(now)
            active = chunks.reflex
            if is_preemptable_reflex(active, plan, item.per_move, now, chosen.control):
                event.update(preempted=active.reason, preempted_frame=active.event['frame'])
                chunks.take_over(active.event['frame'])
            response = chosen.response(self.directions)
            chunks.observed_response(
                response, 'timed_guard', now, event,
                step_roles=guard_step_roles(chosen),
                first_press_deadline=item.end,
            )
            return event['state'] == 'active'
        finally:
            self.guard_journal.record_dispatch(item, event)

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
        if generation == self.generation:
            # Confirmed damage immediately re-enables short-horizon defense & QTE watch
            # and arms the Actor's previously authorized standby guard without waiting 8s.
            self.combat_active = True
            if self.guard is None:
                self.allow_experiment = self.allow_refine = self.allow_prompt = True
                if self.standby_guard is not None and self.standby_guard.controls.issubset(self.controls):
                    self.guard = self.standby_guard
                    self.measured_guard = True
                    self.guard_explicit = False
            self._sync_policy_permission(generation)

    def confirm_loss(self, frame, generation, captured, epoch, *, sample_ms=None):
        self.wake_on_damage(generation)
        if self.on_loss and generation == self.generation and self.pending is None:
            self.pending = Reading(frame, None, self.on_loss, generation, captured, epoch, sample_ms=sample_ms)
            self.on_loss = None

    def offer_prompt(self, hit, sample, captured, epoch) -> bool:
        if hit.watch.source_frame < self.last_terminal_view:
            return False
        if (self.allow_prompt and sample.policy == self.generation and not epoch.is_set()
                and hit.watch.control in self.controls):
            self.prompt = hit, sample, captured, epoch
            return True
        return False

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
        self.last_dispatched_prompt = hit
        self.pending = None
        self._cancel_appointment('preempted_by_key_prompt', policy=sample.policy, frame=sample.frame, control=control)
        return True

    def observe_trial_bars(self, ms: int, resources, *, level: float | None = None) -> None:
        """Record pre/post-contact HUD bar and calibrated HP levels on pressed timed_guard trials."""
        self.guard_journal.sync_dispatched()
        record_trial_bars(self.history, ms, resources, level=level)

    def select(self, signal: Signal, epoch, chunks: ChunkRunner, now: float, max_age: float):
        chunks.expire_overdue_reflex(now)
        self.guard_journal.sync_dispatched()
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
