"""125Hz local ActionChunk timeline executor for combos, overlapping inputs, and combat reflexes."""
from __future__ import annotations

from collections import deque
from typing import Literal

from .action_space import ActionChunk
from .chunk_state import ActiveChunkState
from .color_cues import ColorCue, CueEdge
from .drive_feedback import ReactionEvidence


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

    def _cancel_deferred(self, status):
        if self._suspended:
            self._suspended.outcome(status)
            self._suspended = None

    def clear(self) -> None:
        self.evidence.clear()
        self._recoveries.clear()
        if self.reflex:
            self.reflex.outcome('cancelled')
        self._cancel_deferred('cancelled')
        self._drop_wait('cancelled')
        self.base = None
        self.reflex = None

    def reaction_snapshot(self, now: float) -> dict | None:
        state = self.reflex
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

    def take_over(self, frame: int) -> bool:
        """Only the response seen on the actor's review frame can be withdrawn."""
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

    def set_policy(self, chunk: ActionChunk | None, cues: list[ColorCue], now: float, *,
                   generation: int | None = None, wait_ms: int | None = None, measured: bool = False) -> None:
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
            return
        self._drop_wait('superseded')
        self.base = (ActiveChunkState(chunk, now, False, owner, admitted=self.reflex is None and not self._recoveries,
                                      wait_ms=wait_ms, generation=generation) if chunk else None)

    def _admit(self, now: float, *, occupied: bool):
        """Only the latest unstarted chunk may wait. Never rewind an interrupted sequence."""
        state = self.base
        if not state or state.admitted:
            return
        if occupied and state.admission is None:
            state.admission = dict(policy=state.generation, state='waiting', wait_ms=state.wait_ms,
                                   controls=sorted(state.chunk.controls_used()), presses={})
            self.admissions.append(state.admission)
        if state.admission is not None:
            state.admission['delay_ms'] = round((now-state.started_at)*1000)
            if state.wait_ms is not None and (state.wait_ms == 0 or now > state.started_at + state.wait_ms/1000):
                self._drop_wait('expired')
                self.base = None
                return
            if occupied:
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

    def observed_response(self, chunk, reason, now, event):
        """A cue's recovery holds back the base policy, never a newly confirmed local reflex."""
        state = self.reflex
        if state:
            if not state.allow_response(now, event):
                return
            state.outcome('finished')
            self.chunks_completed += 1
            self._recoveries.append(state)
            self.reflex = None
        if not self.trigger_reflex(chunk, reason, now, cooldown_ms=0, event=event):
            event['state'] = 'not_started'

    def trigger_reflex(self, chunk: ActionChunk, reason: str, now: float, *, cooldown_ms: int,
                       cue: ColorCue | None = None, event: dict | None = None,
                       effective_priority: int | None = None) -> bool:
        # An active ColorCue must not self-interrupt its own ongoing hold/response mid-execution.
        state = self.reflex
        if (cue and state and state.cue == cue and state.cleared_at is None
                and now < state.started_at + state.chunk.duration_ms / 1000):
            if event is not None:
                event['state'] = 'coalesced'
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
        self.reflex = ActiveChunkState(chunk, now, True, reason, cue=cue, event=event,
                                      pause_budget=cue.resume_within_ms / 1000 if cue else 0.,
                                      retrigger=set(chunk.controls_used()) if needs_retrigger else set())
        if cue and prio:
            self.reflex.priority_until = now + (cue.priority_ms or chunk.duration_ms)/1000
        self.reflex_triggers += 1
        self.last_reflex_reason = reason
        return True

    def respond_to_cue(self, cue: ColorCue, edge: CueEdge, signal, now: float, *,
                       unavailable: frozenset[str] = frozenset()) -> dict:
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
                                    effective_priority=0 if edge.damped else None)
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

    def record_yield(self, key, reason):
        """A requested input may be occupied. A skipped pulse must never count as a press."""
        if not self.reflex or not self.reflex.event or key not in self.reflex.chunk.controls_used():
            return
        event = self.reflex.event
        if key not in event.get('yielded', {}):
            event['yielded'] = {**event.get('yielded', {}), key: reason}

    def record_press(self, key):
        if self.reflex and self.reflex.event and key in self.reflex.chunk.controls_used():
            counts = self.reflex.event['presses']
            counts[key] = counts.get(key, 0) + 1
        elif (not self.reflex and self.base and self.base.admission and self.base.admitted
              and key in self.base.chunk.controls_used()):
            counts = self.base.admission['presses']
            counts[key] = counts.get(key, 0) + 1

    def end_base(self, reason: str):
        self._drop_wait(reason)
        self.base = None

    def end_gauge_action(self) -> Literal['end_gauge_action', 'notice']:
        # No mutation of independent cues, scheduled trials or a newer drive.
        if self.base and self.base.reason == 'gauge':
            self.end_base('gauge_lost')
            return 'end_gauge_action'
        return 'notice'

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

    def _sample_state(self, state: ActiveChunkState, now: float) -> tuple[set[str], bool, bool]:
        """Return (active_controls, finished, preempt_movement)."""
        elapsed_ms = (now - state.started_at) * 1000.0
        chunk = state.chunk
        if state.skip_opening:
            elapsed_ms += chunk.repeat_from_ms
        if state.cleared_at is not None:
            recovered = now >= state.cleared_at + state.cue.recovery_ms / 1000
            if recovered:
                self.chunks_completed += 1
            return set(), recovered, True
        if elapsed_ms < 0.0:
            return set(), False, chunk.preempt_movement
        starts_from = 0
        if chunk.repeat and elapsed_ms >= chunk.repeat_from_ms:
            repeat_elapsed = elapsed_ms - chunk.repeat_from_ms
            cycle = chunk.cycle_ms - chunk.repeat_from_ms
            cycles = int(repeat_elapsed // cycle)
            if cycles > state.completed_cycles:
                self.chunks_completed += cycles - state.completed_cycles
                state.completed_cycles = cycles
            if cycles or state.skip_opening:
                starts_from = chunk.repeat_from_ms
            phase_ms = chunk.repeat_from_ms + repeat_elapsed % cycle
        else:
            if elapsed_ms >= chunk.duration_ms:
                if state.cue and elapsed_ms < chunk.duration_ms + state.cue.recovery_ms:
                    return set(), False, True
                self.chunks_completed += 1
                return set(), True, False
            phase_ms = elapsed_ms

        active = {
            step.control
            for step in chunk.steps
            if step.pressed(phase_ms, starts_from=starts_from)
        }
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

    def active_controls(self, now: float) -> tuple[set[str], bool]:
        """Return (controls_to_hold_now, suppress_base_movement)."""
        if self._recoveries:
            for state in self._recoveries:
                if now >= state.recovery_end:
                    self._restart_loop(state, now)
            self._recoveries = [s for s in self._recoveries if now < s.recovery_end]
        if self.reflex is not None:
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
        if self.base is not None:
            controls, finished, preempt = self._sample_state(self.base, now)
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
