"""125Hz local ActionChunk timeline executor for combos, overlapping inputs, and combat reflexes."""
from __future__ import annotations

from collections import deque
import math
from typing import Literal

from .action_space import ActionChunk
from .chunk_holds import ChunkHoldTracker
from .chunk_state import ActiveChunkState
from .color_cues import ColorCue, CueEdge
from .drive_feedback import ReactionEvidence
from .prompt_gate import PromptGateReading
from .visual_events import ConfirmedStateChange


class ChunkRunner:
    """Evaluate active combat action chunks and urgent local defensive reflexes at tick rate."""

    def __init__(self) -> None:
        self.base: ActiveChunkState | None = None
        self.reflex: ActiveChunkState | None = None
        self.chunks_completed = 0
        self.reflex_triggers = 0
        self.last_reflex_reason: str | None = None
        self._last_reflex: dict[str, float] = {}
        self.cue_events = deque(maxlen=64)
        self.admissions: deque[dict] = deque(maxlen=64)
        self.evidence = ReactionEvidence()
        self.gauge_events = deque(maxlen=64)
        self.gauge_losses = deque(maxlen=64)
        self._suspended: ActiveChunkState | None = None
        self._recoveries: list[ActiveChunkState] = []
        self._holds = ChunkHoldTracker()

    def _cancel_deferred(self, status):
        if self._suspended:
            self._suspended.outcome(status)
            self._suspended = None

    def clear(self) -> None:
        self.evidence.clear()
        self._recoveries.clear()
        self._holds.clear_intercepts()
        if self.reflex:
            self.reflex.outcome('cancelled')
        self._cancel_deferred('cancelled')
        self._drop_wait('cancelled')
        self.base = None
        self.reflex = None

    def live_reflex(self, now: float) -> ActiveChunkState | None:
        """Read-only view of the active reflex at `now`, omitting overdue unstarted guards."""
        state = self.reflex
        if state is None or state.past_first_press_deadline(now):
            return None
        return state

    def active_label_at(self, now: float) -> str | None:
        """Read-only active chunk label at `now` without mutating runner state."""
        reflex = self.live_reflex(now)
        if reflex is not None:
            return f'reflex:{reflex.reason}'
        if self.base is not None:
            return 'chunk:repeat' if self.base.chunk.repeat else 'chunk:oneshot'
        return None

    def reaction_snapshot(self, now: float) -> dict | None:
        state = self.live_reflex(now)
        if not state or not state.event:
            return None
        if not state.cue:
            end = state.started_at + state.chunk.duration_ms / 1000
            return dict(frame=state.event['frame'], control=state.event['control'], reason=state.reason,
                        remaining_ms=max(0, round((end-now)*1000)))
        end = state.cleared_at if state.cleared_at is not None else state.started_at + state.chunk.duration_ms / 1000
        status = dict(frame=state.event['frame'], control=state.event['control'],
                      remaining_ms=max(0, round((end - now) * 1000) + state.cue.recovery_ms))
        if state.cue.position_switch:
            status['centroid_xy'] = state.event['centroid_xy']
        if priority := state.priority_at(now):
            status.update(priority=priority, priority_remaining_ms=round((state.priority_until - now)*1000))
        return status

    def take_over(self, frame: int, *, now: float | None = None) -> bool:
        """Only a live response seen on the actor's review frame can be withdrawn."""
        if now is not None:
            self.expire_overdue_reflex(now)
        state = self.reflex
        if state and state.event and state.event['frame'] == frame:
            state.outcome('withdrawn')
            self._cancel_deferred('withdrawn')
            self.reflex = None
            return True
        return False

    def _drop_wait(self, status: str):
        if self.base and self.base.admission and not self.base.admitted:
            self.base.admission['state'] = status

    @staticmethod
    def _stale_admission_fields(source_frame: int, change: ConfirmedStateChange, *,
                                observed_ms: int | None = None,
                                activated_ms: int | None = None) -> dict:
        fields: dict = dict(
            state='skipped_state_changed',
            reason=change.kind,
            source_frame=source_frame,
            confirmed_frame=change.frame,
            confirmed_policy=change.policy,
        )
        if change.onset_frame is not None:
            fields['onset_frame'] = change.onset_frame
        if observed_ms is not None:
            fields['observed_ms'] = observed_ms
        if change.onset_ms is not None:
            fields['onset_ms'] = change.onset_ms
        if change.confirmed_ms is not None:
            fields['confirmed_ms'] = change.confirmed_ms
        if change.received_ms is not None:
            fields['received_ms'] = change.received_ms
        if activated_ms is not None:
            fields['activated_ms'] = activated_ms
        return fields

    @staticmethod
    def _prompt_admission_fields(
        source_frame: int,
        reading: PromptGateReading,
        *,
        frame: int | None = None,
        first_absent_frame: int | None = None,
        first_absent_ms: int | None = None,
        observed_ms: int | None = None,
        confirmed_ms: int | None = None,
        received_ms: int | None = None,
        activated_ms: int | None = None,
    ) -> dict:
        outcome = 'skipped_prompt_changed' if reading.status == 'changed' else 'skipped_prompt_absent'
        reason = 'prompt_changed' if reading.status == 'changed' else 'prompt_absent'
        fields = reading.to_dict(
            source_frame=source_frame,
            first_absent_frame=first_absent_frame,
            first_absent_ms=first_absent_ms,
            confirmed_frame=frame,
            confirmed_ms=confirmed_ms,
            received_ms=received_ms,
            observed_ms=observed_ms,
            activated_ms=activated_ms,
        )
        return dict(state=outcome, reason=reason, **fields)

    def set_policy(self, chunk: ActionChunk | None, cues: list[ColorCue], now: float, *,
                   generation: int | None = None, wait_ms: int | None = None, measured: bool = False,
                   source_frame: int = -1, requires_unchanged: bool = False,
                   stale_change: ConfirmedStateChange | None = None,
                   prompt_control: str | None = None,
                   prompt_reading: PromptGateReading | None = None,
                   prompt_frame: int | None = None,
                   prompt_confirmed_ms: int | None = None,
                   prompt_received_ms: int | None = None,
                   observed_ms: int | None = None, activated_ms: int | None = None) -> str | None:
        owner = 'gauge' if measured else 'policy'
        if self._recoveries:
            self._recoveries = [s for s in self._recoveries if s.cue in cues]
        if self.reflex and self.reflex.reason in ('no_depletion', 'stillness'):
            self.reflex.outcome('superseded')
            self.reflex = None
        if self.reflex and self.reflex.cue and self.reflex.cue not in cues:
            self.reflex.outcome('cancelled')
            self.reflex = None
        if self._suspended and (self._suspended.cue not in cues or not self.base or self.base.chunk != chunk):
            self._cancel_deferred('cancelled')
        # Preserve phase when renewing the same loop. A changed wait budget on
        # an unstarted policy replaces its pending request, not a running loop.
        if (chunk and chunk.repeat and self.base and self.base.chunk == chunk
                and (self.base.admitted or self.base.wait_ms == wait_ms)):
            # An explicit renewal owns the loop, even when its phase is unchanged.
            self.base.reason = owner
            self.base.generation = generation
            return 'continued'
        self._drop_wait('superseded')
        if (chunk is not None and requires_unchanged and not chunk.repeat
                and stale_change is not None and source_frame >= 0 and stale_change.frame > source_frame):
            entry = dict(
                policy=generation,
                controls=sorted(chunk.controls_used()),
                presses={},
                **self._stale_admission_fields(
                    source_frame, stale_change, observed_ms=observed_ms, activated_ms=activated_ms,
                ),
            )
            if wait_ms is not None:
                entry['wait_ms'] = wait_ms
            self.admissions.append(entry)
            self.base = None
            return 'skipped_state_changed'
        if chunk is None:
            self.base = None
            return None
        requires_prompt = bool(prompt_control is not None and not chunk.repeat)
        if requires_prompt and prompt_reading is not None and prompt_reading.status in ('absent', 'changed'):
            fields = self._prompt_admission_fields(
                source_frame,
                prompt_reading,
                frame=prompt_frame,
                first_absent_frame=prompt_frame,
                first_absent_ms=prompt_confirmed_ms,
                observed_ms=observed_ms,
                confirmed_ms=prompt_confirmed_ms,
                received_ms=prompt_received_ms,
                activated_ms=activated_ms,
            )
            entry = dict(
                policy=generation,
                controls=sorted(chunk.controls_used()),
                presses={},
                **fields,
            )
            if wait_ms is not None:
                entry['wait_ms'] = wait_ms
            self.admissions.append(entry)
            self.base = None
            return fields['state']
        prompt_verified = (
            bool(prompt_reading is not None and prompt_reading.status == 'present')
            if requires_prompt else True
        )
        first_absent_frame = (
            prompt_frame
            if (requires_prompt and prompt_reading is not None and prompt_reading.absent_streak > 0)
            else None
        )
        first_absent_ms = prompt_confirmed_ms if first_absent_frame is not None else None
        admitted = self.reflex is None and not self._recoveries and prompt_verified
        self.base = ActiveChunkState(
            chunk, now, False, owner, admitted=admitted, wait_ms=wait_ms, generation=generation,
            source_frame=source_frame, requires_unchanged=requires_unchanged and not chunk.repeat,
            requires_prompt=requires_prompt, prompt_control=prompt_control if requires_prompt else None,
            prompt_verified=prompt_verified,
            prompt_first_absent_frame=first_absent_frame, prompt_first_absent_ms=first_absent_ms,
            observed_ms=observed_ms, activated_ms=activated_ms,
        )
        if not prompt_verified:
            return 'waiting_prompt'
        return 'armed' if admitted else 'waiting'

    def observe_prompt_gate(
        self,
        reading: PromptGateReading,
        *,
        frame: int,
        confirmed_ms: int | None = None,
        received_ms: int | None = None,
    ) -> tuple[str | None, dict | None]:
        """Apply a fresh prompt-gate reading to an unstarted prompt-dependent base chunk."""
        state = self.base
        if (state is None or not state.requires_prompt or state.has_dispatched_press
                or reading.control != state.prompt_control):
            return None, None
        if state.source_frame >= 0 and frame <= state.source_frame:
            return None, None
        if reading.status == 'present' or reading.absent_streak == 0:
            state.prompt_first_absent_frame = None
            state.prompt_first_absent_ms = None
        elif state.prompt_first_absent_frame is None:
            state.prompt_first_absent_frame = frame
            state.prompt_first_absent_ms = confirmed_ms
        details = reading.to_dict(
            source_frame=state.source_frame,
            first_absent_frame=state.prompt_first_absent_frame,
            first_absent_ms=state.prompt_first_absent_ms,
            confirmed_frame=frame,
            confirmed_ms=confirmed_ms,
            received_ms=received_ms,
            observed_ms=state.observed_ms,
            activated_ms=state.activated_ms,
        )
        if reading.status == 'present':
            state.prompt_verified = True
            return 'present', details
        if reading.status == 'verifying':
            state.prompt_verified = False
            return 'verifying', details
        fields = self._prompt_admission_fields(
            state.source_frame,
            reading,
            frame=frame,
            first_absent_frame=state.prompt_first_absent_frame,
            first_absent_ms=state.prompt_first_absent_ms,
            observed_ms=state.observed_ms,
            confirmed_ms=confirmed_ms,
            received_ms=received_ms,
            activated_ms=state.activated_ms,
        )
        if state.admission is not None:
            state.admission.update(fields)
        else:
            entry = dict(
                policy=state.generation,
                controls=sorted(state.chunk.controls_used()),
                presses={},
                **fields,
            )
            if state.wait_ms is not None:
                entry['wait_ms'] = state.wait_ms
            self.admissions.append(entry)
        self.base = None
        return fields['state'], {**details, 'reason': fields['reason']}

    def retire_unstarted_if_stale(self, change: ConfirmedStateChange) -> bool:
        """Drop an unstarted state-dependent base chunk if change occurred strictly after source_frame."""
        state = self.base
        if (state is None or not state.requires_unchanged or state.has_dispatched_press
                or state.source_frame < 0 or change.frame <= state.source_frame):
            return False
        fields = self._stale_admission_fields(
            state.source_frame, change, observed_ms=state.observed_ms, activated_ms=state.activated_ms,
        )
        if state.admission is not None:
            state.admission.update(fields)
        else:
            entry = dict(
                policy=state.generation,
                controls=sorted(state.chunk.controls_used()),
                presses={},
                **fields,
            )
            if state.wait_ms is not None:
                entry['wait_ms'] = state.wait_ms
            self.admissions.append(entry)
        self.base = None
        return True

    def _admit(self, now: float, *, occupied: bool):
        """Only the latest unstarted chunk may wait. Never rewind an interrupted sequence."""
        state = self.base
        if not state or state.admitted:
            return
        blocked_by_prompt = bool(state.requires_prompt and not state.prompt_verified)
        effective_occupied = occupied or blocked_by_prompt
        wait_state = 'waiting_prompt' if blocked_by_prompt else 'waiting'
        if effective_occupied and state.admission is None:
            state.admission = dict(policy=state.generation, state=wait_state, wait_ms=state.wait_ms,
                                   controls=sorted(state.chunk.controls_used()), presses={})
            self.admissions.append(state.admission)
        if state.admission is not None:
            state.admission['delay_ms'] = round((now-state.started_at)*1000)
            if state.wait_ms is not None and (state.wait_ms == 0 or now > state.started_at + state.wait_ms/1000):
                self._drop_wait('expired')
                self.base = None
                return
            if effective_occupied:
                state.admission['state'] = wait_state
                return
            state.started_at = now
            state.admission['state'] = 'started'
        state.admitted = True

    def _preempt(self, now):
        state = self.reflex
        if state is None:
            return
        state.outcome('interrupted')
        if state.pause_budget <= 0:
            return
        tail = state.chunk.pending_after((now - state.started_at) * 1000)
        if tail is not None:
            self._cancel_deferred('superseded')
            state.outcome('suspended')
            state.chunk = tail
            state.started_at = now
            self._suspended = state

    def cue_ready_at(self, cue: ColorCue) -> float | None:
        last = self._last_reflex.get(cue.model_dump_json())
        return last + cue.cooldown_ms/1000 if last is not None else None

    def expire_overdue_reflex(self, at: float) -> ActiveChunkState | None:
        """Retire the active reflex if its required first press missed its deadline."""
        state = self.reflex
        if state is None or not state.past_first_press_deadline(at):
            return None
        state.outcome('expired')
        if state.event is not None and state.first_press_deadline is not None:
            state.event['expired_after_deadline_ms'] = round((at - state.first_press_deadline) * 1000, 2)
        self.reflex = None
        return state

    def observed_response(self, chunk, reason, now, event, *, step_roles: tuple[tuple[int, str], ...] = (),
                          first_press_deadline: float | None = None):
        """A cue's recovery holds back the base policy, never a newly confirmed local reflex."""
        self.expire_overdue_reflex(now)
        state = self.reflex
        if state:
            if not state.allow_response(now, event):
                return
            state.outcome('finished')
            self.chunks_completed += 1
            self._recoveries.append(state)
            self.reflex = None
        if not self.trigger_reflex(chunk, reason, now, cooldown_ms=0, event=event, step_roles=step_roles,
                                   first_press_deadline=first_press_deadline):
            if event.get('state') == 'active':
                event['state'] = 'not_started'

    def trigger_reflex(self, chunk: ActionChunk, reason: str, now: float, *, cooldown_ms: int,
                       cue: ColorCue | None = None, event: dict | None = None,
                       effective_priority: int | None = None,
                       step_roles: tuple[tuple[int, str], ...] = (),
                       source_frame: int | None = None,
                       generation: int | None = None,
                       first_press_deadline: float | None = None) -> bool:
        # An active ColorCue must not self-interrupt its own ongoing hold/response mid-execution.
        self.expire_overdue_reflex(now)
        state = self.reflex
        if (cue and state and state.cue == cue and state.cleared_at is None
                and now < state.started_at + state.chunk.duration_ms / 1000):
            if event is not None:
                # A changed spatial selection shares the previous control's cooldown.
                switched = cue.position_switch and state.chunk.steps[0].control != chunk.steps[0].control
                cooling = now < state.started_at + cooldown_ms / 1000
                event['state'] = 'cooldown' if switched and cooling else 'coalesced'
            return False
        prio = (cue.priority if effective_priority is None else effective_priority) if cue else 0
        # An incoming attack-telegraph flash (rise, non-damped) always preempts a low-bar recovery/heal (below)
        # so drinking a potion never locks out a lethal parry or dodge.
        incoming_preempts_recovery = bool(
            cue and cue.rise is not None and (effective_priority is None or effective_priority > 0)
            and state and state.cue and state.cue.below is not None
        )
        if cue and state and state.priority_at(now) > prio and not incoming_preempts_recovery:
            if event is not None:
                event.update(state='lower_priority', active_priority=state.cue.priority,
                             blocked_by_frame=state.event['frame'] if state.event else None)
            return False
        parent_reflex: ActiveChunkState | None = None
        if reason == 'after_clear' and event is not None:
            parent_reflex = self._holds.resolve_followup_parent(event)
            if parent_reflex is not None and self._holds.was_transferred(parent_reflex):
                self._holds.mark_parent_transferred(event, parent_reflex, reason='transferred_to_player')
                return False
        cooldown_id = cue.model_dump_json() if cue else reason
        last = self._last_reflex.get(cooldown_id)
        if last is not None and now < last + cooldown_ms/1000:
            return False
        self._last_reflex[cooldown_id] = now
        # An edge on the policy's very first capture preempts its first tick.
        # A later edge must not rewind a policy already admitted in idle time.
        if self.base and self.base.started_at == now and not self.base.admission:
            self.base.admitted = False
        self._preempt(now)
        if cue and self._suspended and self._suspended.cue == cue:
            self._cancel_deferred('superseded')
        needs_retrigger = reason in ('timed_guard', 'confirmed_loss') or (cue is not None and cue.rise is not None)
        owner_gen = (
            generation if generation is not None
            else (event.get('policy') if isinstance(event, dict) and isinstance(event.get('policy'), int) else None)
        )
        self.reflex = ActiveChunkState(chunk, now, True, reason, cue=cue, event=event,
                                      pause_budget=cue.resume_within_ms / 1000 if cue else 0.,
                                      generation=owner_gen,
                                      retrigger=set(chunk.controls_used()) if needs_retrigger else set(),
                                      step_roles=step_roles, parent_reflex=parent_reflex,
                                      source_frame=-1 if source_frame is None else source_frame,
                                      first_press_deadline=first_press_deadline,
                                      cooldown_id=cooldown_id, cooldown_at=now, previous_cooldown_at=last)
        if reason == 'intercept':
            self._holds.register_intercept(self.reflex)
        if step_roles and event is not None:
            event.setdefault('primary_presses', {})
            event.setdefault('primary_yielded', [])
        if cue and prio:
            self.reflex.priority_until = now + (cue.priority_ms or chunk.duration_ms)/1000
        self.reflex_triggers += 1
        self.last_reflex_reason = reason
        return True

    def respond_to_cue(self, cue: ColorCue, edge: CueEdge, signal, now: float, *,
                       unavailable: frozenset[str] = frozenset(),
                       source_frame: int | None = None) -> dict:
        direction = 'below' if cue.below else 'rise' if cue.rise else 'fall'
        switch = cue.position_switch
        alternate = False
        if switch:
            if edge.centroid_xy is None:
                raise ValueError('Missing confirmation position for a spatial response.')
            alternate = edge.centroid_xy[0 if switch.axis == 'x' else 1] >= switch.at
        response = cue.response(alternate=alternate)
        control = response.steps[0].control
        reason = f'cue:{cue.hue}:{control}:{direction}:{cue.pattern}'
        region = cue.region
        event = dict(frame=signal.seq, policy=signal.match.generation, hue=cue.hue,
                     cue_index=edge.index, region=(region.x, region.y, region.width, region.height),
                     threshold=cue.below or cue.rise or cue.fall,
                     control=control, edge=direction, pattern=cue.pattern,
                     delay_ms=cue.delay_ms, recovery_ms=cue.recovery_ms, levels=signal.match.cue_levels,
                     age_ms=round((now-signal.captured)*1000, 2), presses={})
        if cue.sustain_ms:
            event['confirmed_ms'] = edge.confirmed_ms
        if cue.priority:
            event.update(priority=cue.priority, priority_ms=cue.priority_ms)
        if switch:
            event.update(centroid_xy=edge.centroid_xy, alternate=alternate)
        if unavailable and not unavailable.isdisjoint(response.controls_used()):
            event.update(triggered=False, state='learned_unavailable')
            self.cue_events.append(event)
            return event
        if edge.damped:
            event['spam_damped'] = True
        effective_cooldown = max(cue.cooldown_ms, response.duration_ms) if edge.damped else cue.cooldown_ms
        fired = self.trigger_reflex(response, reason, now, cooldown_ms=effective_cooldown, cue=cue, event=event,
                                    effective_priority=0 if edge.damped else None,
                                    source_frame=source_frame)
        event['triggered'] = fired
        event.setdefault('state', 'active' if fired else 'cooldown')
        self.cue_events.append(event)
        return event

    def observe_clearance(self, cues: list[ColorCue], signal) -> None:
        """Only current observations of the same rule can shorten a finite response."""
        state = self.reflex
        if not state or not state.cue or not state.cue.end_when or state.cleared_at is not None:
            return
        cue = state.cue
        if not state.started_at <= signal.captured < state.started_at + state.chunk.duration_ms / 1000:
            return
        # An actor may reorder cues while the original response remains active.
        if cue not in cues:
            state.clear_since = None
            return
        fraction = dict(signal.match.response_levels).get(cues.index(cue))
        rule = cue.end_when
        if fraction is None or (fraction > rule.level if cue.rise else fraction < rule.level):
            state.clear_since = None
            return
        if state.clear_since is None:
            state.clear_since = signal.captured
        if (signal.captured - state.clear_since) * 1000 >= rule.stable_ms:
            state.cleared_at = signal.captured
            if state.event is not None:
                state.event.update(cleared_ms=round((signal.captured-state.started_at)*1000),
                                   clear_level=round(fraction, 5))

    def set_hold_owner(self, key: str, reflex: ActiveChunkState | None, *,
                       participant: ActiveChunkState | None = None) -> None:
        self._holds.set_owner(key, reflex, participant=participant)

    def hold_owner(self, key: str) -> tuple[ActiveChunkState | None, ActiveChunkState | None]:
        return self._holds.owner(key)

    def pop_hold_owner(self, key: str) -> tuple[ActiveChunkState | None, ActiveChunkState | None]:
        return self._holds.pop_owner(key)

    def record_yield(self, key: str, reason: str, *, reflex: ActiveChunkState | None = None,
                     at: float | None = None) -> bool:
        """A requested or held reflex input may be occupied or transferred. Never count it as a press."""
        state = self.reflex if reflex is None else reflex
        return self._holds.record_yield(key, reason, state=state, active_reflex=self.reflex, at=at)

    def cancel_unstarted_followup(self, participant: ActiveChunkState, *,
                                  reason: str = 'transferred_to_player') -> ActiveChunkState | None:
        """Cancel an active unstarted after_clear linked to this exact transferred participant."""
        cancelled = self._holds.cancel_unstarted_followup(self.reflex, participant, reason=reason)
        if cancelled is not None:
            self.reflex = None
        return cancelled

    def record_press(self, key: str, *, origin: str, reflex: ActiveChunkState | None = None,
                     press_ms: int | None = None) -> None:
        self._holds.record_press(
            key, origin=origin, reflex=reflex, active_reflex=self.reflex, base=self.base, press_ms=press_ms,
        )

    def end_base(self, reason: str):
        self._drop_wait(reason)
        self.base = None

    def end_gauge_action(self) -> Literal['end_gauge_action', 'notice']:
        # No mutation of independent cues, scheduled trials or a newer drive.
        if self.base and self.base.reason == 'gauge':
            self.end_base('gauge_lost')
            return 'end_gauge_action'
        return 'notice'

    @staticmethod
    def _reflex_source_frame(state: ActiveChunkState) -> int:
        if isinstance(state.source_frame, int) and state.source_frame >= 0:
            return state.source_frame
        if state.event is not None:
            rechecked = state.event.get('rechecked_from')
            if isinstance(rechecked, int):
                return rechecked
            frame = state.event.get('frame')
            if isinstance(frame, int):
                return frame
        return -1

    def _release_unpressed_cooldown(self, state: ActiveChunkState) -> None:
        """Restore prior cooldown slot if a terminal-retired reflex never dispatched any real press."""
        if state.has_dispatched_press or not state.cooldown_id or state.cooldown_at is None:
            return
        if self._last_reflex.get(state.cooldown_id) != state.cooldown_at:
            return
        if state.previous_cooldown_at is None:
            self._last_reflex.pop(state.cooldown_id, None)
        else:
            self._last_reflex[state.cooldown_id] = state.previous_cooldown_at

    def retire_stale_reflexes(self, before_frame: int | None = None, *,
                              include_stillness: bool = False,
                              release_unpressed_cooldown: bool = False) -> list[ActiveChunkState]:
        """Retire reflexes predating before_frame without touching base chunks."""
        def _is_stale(state: ActiveChunkState) -> bool:
            if not include_stillness and state.reason == 'stillness':
                return False
            return before_frame is None or self._reflex_source_frame(state) < before_frame

        retired: list[ActiveChunkState] = []
        if self.reflex is not None and _is_stale(self.reflex):
            self.reflex.outcome('cancelled')
            retired.append(self.reflex)
            self.reflex = None
        if self._suspended is not None and _is_stale(self._suspended):
            retired.append(self._suspended)
            self._cancel_deferred('cancelled')
        if self._recoveries:
            kept: list[ActiveChunkState] = []
            for state in self._recoveries:
                if _is_stale(state):
                    retired.append(state)
                else:
                    kept.append(state)
            self._recoveries = kept
        if release_unpressed_cooldown:
            for state in retired:
                self._release_unpressed_cooldown(state)
        if retired and self.evidence.event is not None:
            ev_frame = self.evidence.event.get('frame')
            if (before_frame is None or any(state.event is self.evidence.event for state in retired)
                    or not isinstance(ev_frame, int) or ev_frame < before_frame):
                self.evidence.clear()
        return retired

    def retire_policy_for_terminal_view(
        self,
        before_frame: int,
        *,
        kept_cues: tuple[ColorCue, ...] | list[ColorCue] = (),
        keep_independent_reflexes: bool = False,
    ) -> list[ActiveChunkState]:
        """Retire a stale active policy's base chunk and stale/unauthorized reflexes while preserving fresh authorized continuations."""
        self._holds.clear_intercepts()
        self._drop_wait('cancelled')
        self.base = None

        def _keep(state: ActiveChunkState) -> bool:
            if self._reflex_source_frame(state) < before_frame:
                return False
            if state.cue is not None:
                return state.cue in kept_cues
            return keep_independent_reflexes and state.reason in ('hit_reflex', 'threat_reflex')

        retired: list[ActiveChunkState] = []
        if self.reflex is not None and not _keep(self.reflex):
            self.reflex.outcome('cancelled')
            retired.append(self.reflex)
            self.reflex = None
        if self._suspended is not None and not _keep(self._suspended):
            retired.append(self._suspended)
            self._cancel_deferred('cancelled')
        if self._recoveries:
            kept: list[ActiveChunkState] = []
            for state in self._recoveries:
                if _keep(state):
                    kept.append(state)
                else:
                    retired.append(state)
            self._recoveries = kept
        for state in retired:
            self._release_unpressed_cooldown(state)
        if self.evidence.event is not None:
            keep_evidence = (
                (self.reflex is not None and self.reflex.event is self.evidence.event)
                or (self._suspended is not None and self._suspended.event is self.evidence.event)
                or any(state.event is self.evidence.event for state in self._recoveries)
            )
            if not keep_evidence:
                self.evidence.clear()
        return retired

    def retire_combat(self, reason: str = 'observation_lost') -> bool:
        """Retire active combat chunks and non-stillness reflexes without touching traversal detours."""
        retired = False
        if self.base is not None:
            self.end_base(reason)
            retired = True
        if self.retire_stale_reflexes():
            retired = True
        if retired:
            self.evidence.clear()
        return retired

    def begin_gauge_action(self, chunk: ActionChunk, signal, now: float) -> None:
        self.end_base('gauge')
        self.base = ActiveChunkState(chunk, now, False, 'gauge',
                                     admitted=not self.suppressing_base, generation=signal.match.generation)
        self.reflex_triggers += 1
        self.last_reflex_reason = 'gauge'
        reading = signal.match.gauge
        self.gauge_events.append(dict(frame=signal.seq, policy=signal.match.generation,
                                      fill=round(reading.fill, 3), controls=sorted(chunk.controls_used()),
                                      additional_fills=[round(level.fill, 3) for level in reading.additional],
                                      visible_on_first_frame=reading.visible_on_first_frame,
                                      response_ms=round((now-reading.onset)*1000, 2),
                                      frame_age_ms=round((now-signal.captured)*1000, 2)))

    @staticmethod
    def _repeat_cycle(origin: float, now: float, start_ms: int, cycle_ms: int) -> int:
        """Exact 0-based repeat cycle index under absolute monotonic boundaries."""
        cycles = max(0, int(((now - origin) * 1000.0 - start_ms) // cycle_ms))
        while cycles > 0 and now < origin + (start_ms + cycles * cycle_ms) / 1000:
            cycles -= 1
        while now >= origin + (start_ms + (cycles + 1) * cycle_ms) / 1000:
            cycles += 1
        return cycles

    def _sample_state(self, state: ActiveChunkState, now: float) -> tuple[set[str], bool, bool]:
        """Return (active_controls, finished, preempt_movement)."""
        chunk = state.chunk
        if state.cleared_at is not None:
            state.active_step_roles = {}
            recovered = now >= state.recovery_end
            if recovered:
                self.chunks_completed += 1
            return set(), recovered, True
        if now < state.started_at:
            state.active_step_roles = {}
            return set(), False, chunk.preempt_movement
        starts_from = 0
        offset_ms = 0
        if chunk.repeat:
            repeat_origin_ms = 0 if state.skip_opening else chunk.repeat_from_ms
            if now >= state.started_at + repeat_origin_ms / 1000:
                cycle = chunk.cycle_ms - chunk.repeat_from_ms
                cycles = self._repeat_cycle(state.started_at, now, repeat_origin_ms, cycle)
                if cycles > state.completed_cycles:
                    self.chunks_completed += cycles - state.completed_cycles
                    state.completed_cycles = cycles
                if cycles or state.skip_opening:
                    starts_from = chunk.repeat_from_ms
                offset_ms = cycles * cycle - (chunk.repeat_from_ms if state.skip_opening else 0)
        elif now >= state.action_end:
            state.active_step_roles = {}
            if state.cue and now < state.recovery_end:
                return set(), False, True
            self.chunks_completed += 1
            return set(), True, False

        skip_beat0 = state.beat0_expired(now)
        active: set[str] = set()
        resolved_roles: dict[str, tuple[int, str]] = {}
        for idx, step in enumerate(chunk.steps):
            role = state.step_roles[idx] if idx < len(state.step_roles) else None
            if skip_beat0 and role is not None and role[0] == 0:
                continue
            if step.pressed_at(state.started_at, now, offset_ms=offset_ms, starts_from=starts_from):
                active.add(step.control)
                if role is not None:
                    resolved_roles[step.control] = role
        state.active_step_roles = resolved_roles
        if state is self.reflex:
            self._holds.sync_active_roles(state, resolved_roles)
        return active, False, chunk.preempt_movement

    @property
    def suppressing_base(self):
        return bool(self.reflex or self._recoveries)

    def _restart_loop(self, state, now):
        if (state.cue and state.cue.restart_loop and self.base and self.base.admitted
                and self.base.chunk.repeat and self.base.started_at <= state.started_at):
            self.base.started_at = now
            self.base.skip_opening = True
            self.base.completed_cycles = 0

    def _gate_admitted_prompt(self, state: ActiveChunkState, now: float) -> bool:
        """Gate an admitted prompt-dependent chunk before its first physical press."""
        first_at_sec = state.first_step_at_ms / 1000.0
        first_start = state.started_at + first_at_sec
        if not state.prompt_verified:
            if now >= first_start:
                if state.prompt_hold_since is None:
                    state.prompt_hold_since = first_start
                if state.admission is None:
                    state.admission = dict(
                        policy=state.generation,
                        state='waiting_prompt',
                        wait_ms=state.wait_ms,
                        controls=sorted(state.chunk.controls_used()),
                        presses={},
                    )
                    self.admissions.append(state.admission)
                state.admission['delay_ms'] = max(0, round((now - state.prompt_hold_since) * 1000))
                if state.wait_ms is not None and (
                    state.wait_ms == 0 or now > state.prompt_hold_since + state.wait_ms / 1000.0
                ):
                    state.admission['state'] = 'expired'
                    self.base = None
                    return False
                state.admission['state'] = 'waiting_prompt'
            return False
        if state.prompt_hold_since is not None:
            if now > first_start:
                origin = now - first_at_sec
                while origin + first_at_sec > now:
                    origin = math.nextafter(origin, -math.inf)
                state.started_at = origin
            if state.admission is not None:
                state.admission['delay_ms'] = max(0, round((now - state.prompt_hold_since) * 1000))
                state.admission['state'] = 'started'
            state.prompt_hold_since = None
        return True

    def active_controls(self, now: float) -> tuple[set[str], bool]:
        """Return (controls_to_hold_now, suppress_base_movement)."""
        self._holds.clear_popped_roles()
        if self._recoveries:
            for state in self._recoveries:
                if now >= state.recovery_end:
                    self._restart_loop(state, now)
            self._recoveries = [s for s in self._recoveries if now < s.recovery_end]
        if self.reflex is not None:
            if self.expire_overdue_reflex(now) is None:
                controls, finished, preempt = self._sample_state(self.reflex, now)
                if not finished:
                    self._admit(now, occupied=True)
                    return controls, preempt or bool(self._recoveries)
                self.reflex.outcome('finished')
                self._restart_loop(self.reflex, now)
                self.reflex = None
            pending = self._suspended
            if pending:
                pending.pause_budget -= now - pending.started_at
                if pending.pause_budget >= 0:
                    self.reflex, self._suspended = pending, None
                    pending.started_at = now
                    pending.outcome('resumed')
                    if pending.event is not None:
                        pending.event['resumes'] = pending.event.get('resumes', 0) + 1
                    self.last_reflex_reason = pending.reason
                    controls, _, preempt = self._sample_state(pending, now)
                    self._admit(now, occupied=True)
                    return controls, preempt or bool(self._recoveries)
                self._cancel_deferred('expired')
        if self._recoveries:
            self._admit(now, occupied=True)
            return set(), True
        self._admit(now, occupied=False)
        if self.base is not None and self.base.admitted:
            state = self.base
            if state.requires_prompt and not state.has_dispatched_press:
                if not self._gate_admitted_prompt(state, now):
                    return set(), False
            controls, finished, preempt = self._sample_state(state, now)
            if finished:
                self.base = None
                return set(), False
            return controls, preempt
        return set(), False

    @property
    def active_label(self) -> str | None:
        if self.reflex is not None:
            return f'reflex:{self.reflex.reason}'
        if self.base is not None:
            return 'chunk:repeat' if self.base.chunk.repeat else 'chunk:oneshot'
        return None
