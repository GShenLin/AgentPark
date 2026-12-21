"""One cancelable pulse and a bounded, optionally overlapping approach."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from time import perf_counter
from typing import Protocol

from ..contracts import ComputerUseError
from ..timed_input import Edge, compile_timeline, take_due_edge
from .capture import MAX_FRAME_AGE
from .feedback import distribution
from .policy import Box, Policy, Signal, Tuning


class ReflexDevice(Protocol):
    verified_root: tuple[int, ...]
    def check(self) -> None: ...
    def verify_reflex(self, control: str, area: Box | None, player_hold: str) -> bool: ...
    def reflex_edge(self, control: str, down: bool) -> None: ...
    def relinquish_reflex(self, control: str) -> None: ...
    def relative(self, dx: int, dy: int) -> None: ...
    def limit_pointer(self, area: Box) -> None: ...


@dataclass(frozen=True)
class Pulse:
    revision: int
    end: float
    step: int


class Scheduler:
    def __init__(self, policy: Policy, device: ReflexDevice, inputs, origin, *, clock=perf_counter):
        self.policy = policy
        self.device = device
        self.inputs = inputs
        self.origin = origin
        self.clock = clock
        self.pulse: Pulse | None = None
        self.directions: dict[str, Pulse] = {}
        self.turn_edges: deque[Edge] = deque()
        self.turn_start = None
        self.turn_dx = self.turn_dy = self.turn_samples = self.coalesced = 0
        turn = policy.approach.turn if policy.approach else None
        if turn:
            device.limit_pointer(turn.area)
            self.turn_edges.extend(compile_timeline([dict(action='move_relative',
                dx=turn.dx, dy=turn.dy, at_ms=turn.at_ms, duration_ms=turn.duration_ms)]))
        self.movement_events = []
        self.approach_done = False
        self.approach_aborted = False
        self.ready = 0.
        self.latched = False
        self.last_seq = 0
        self.previous_revision = None
        self.stale = 0
        self.conflicts = 0
        self.last_onset = None
        self.actions = []
        self.releases = []

    def _record(self, name, step, down, at, planned):
        held = list(self.directions)
        if self.pulse:
            held.append(self.policy.control)
        self.inputs.dispatched(Edge(round((planned-self.origin)*1000), step, name, down),
                               round((at-self.origin)*1000), tuple(held))

    @property
    def next_deadline(self):
        deadlines = [p.end for p in (*self.directions.values(), self.pulse) if p]
        if self.turn_edges and self.turn_start is not None:
            deadlines.append(self.turn_start + self.turn_edges[0].at_ms/1000)
        return min(deadlines, default=None)

    @property
    def movement(self):
        return self.directions.get(self.policy.approach.key) if self.policy.approach else None

    @property
    def finished(self):
        return not self.held and len(self.actions) >= self.policy.max_actions

    @property
    def stop_reason(self):
        return 'approach_ended' if self.approach_aborted else None

    @property
    def held(self):
        return bool(self.directions) or self.pulse is not None

    def _move(self, name, down, revision, reason, *, end=None):
        self.device.reflex_edge(name, down)
        now = self.clock()
        if down:
            if end is None:
                end = now + self.policy.approach.max_ms/1000
            self.directions[name] = Pulse(revision, end, 0)
        else:
            del self.directions[name]
        stamp = round((now-self.origin)*1000)
        self.movement_events.append(dict(source='agent', control=name, down=down, at_ms=stamp, reason=reason))
        self._record(name, 0, down, now, now)
        return now

    def _end_movement(self, reason):
        self.turn_edges.clear()
        errors = []
        for key in reversed(list(self.directions)):
            try:
                self._move(key, False, self.directions[key].revision, reason)
            except Exception as exc:
                errors.append(f'{key}: {exc}')
        if errors:
            raise ComputerUseError('Failed to release movement: ' + '; '.join(errors))

    def _start_movement(self, signal, revision, tuning, cancelled):
        plan = self.policy.approach
        def available(key):
            if self.device.verify_reflex(key, self.policy.search, tuning.player_hold):
                return True
            self.conflicts += 1
            return False

        # Never begin a diagonal path as straight movement if the player is
        # already holding the other direction. Recheck at the second down edge.
        if not all(available(key) for key in plan.keys):
            return
        if self.clock()-signal.captured > MAX_FRAME_AGE or cancelled():
            return
        started = self._move(plan.key, True, revision, 'scene')
        if self.turn_edges:
            self.turn_start = started
        if plan.diagonal:
            key = plan.diagonal.key
            end = started + plan.diagonal.duration_ms/1000
            if (cancelled() or not available(key) or self.clock() >= end
                    or self.clock()-signal.captured > MAX_FRAME_AGE or cancelled()):
                self.approach_aborted = True
                self._end_movement('invalidated')
                return
            self._move(key, True, revision, 'diagonal', end=end)

    def _steer(self, signal, cancelled):
        due = self.turn_start + self.turn_edges[0].at_ms/1000
        if self.clock() < due:
            return
        self.device.check()
        now = self.clock()
        if (cancelled() or now >= self.movement.end or now-signal.captured > MAX_FRAME_AGE
                or now-due > MAX_FRAME_AGE):
            self.approach_aborted = True
            self._end_movement('turn_invalidated')
            return
        edge = take_due_edge(self.turn_edges, (now-self.turn_start)*1000)
        self.device.relative(edge.dx, edge.dy)
        self.turn_dx += edge.dx
        self.turn_dy += edge.dy
        self.turn_samples += 1
        self.coalesced += edge.coalesced
        self.inputs.dispatched(replace(edge, at_ms=round((due-self.origin)*1000)),
                               round((self.clock()-self.origin)*1000), tuple(self.directions))

    def _approach(self, signal, revision, tuning, cancelled, fresh):
        """Return True only after the handoff. Never re-start movement on a later miss."""
        if self.approach_aborted:
            return False
        if not self.policy.approach or self.approach_done:
            return True
        moving = self.movement
        if moving and (not fresh or signal.scene_streak < tuning.confirmations or moving.revision != revision
                       or self.clock() >= moving.end or cancelled()):
            self.approach_aborted = True
            self._end_movement('limit' if self.clock() >= moving.end else 'invalidated')
            return False
        if not fresh or signal.scene_streak < tuning.confirmations:
            return False
        confirmed = signal.streak >= tuning.confirmations
        diagonal = self.policy.approach.diagonal
        if diagonal and diagonal.key in self.directions:
            if confirmed or self.clock() >= self.directions[diagonal.key].end:
                self._move(diagonal.key, False, revision, 'cue' if confirmed else 'diagonal_ended')
        if confirmed:
            # Arrival wins over even an already-due camera edge. Never replay the tail.
            self.turn_edges.clear()
            if moving and not self.policy.approach.overlap_ms:
                self._end_movement('cue')
            self.approach_done = True
            return True
        if moving:
            if self.turn_edges:
                self._steer(signal, cancelled)
            return False
        if signal.streak or signal.seq <= self.last_seq:
            return False
        self._start_movement(signal, revision, tuning, cancelled)
        return False

    def _release_pulse(self):
        pulse = self.pulse
        if pulse is None:
            return
        self.device.reflex_edge(self.policy.control, False)
        self.pulse = None
        now = self.clock()
        self.releases.append(dict(source='agent', control=self.policy.control, down=False,
                                  at_ms=round((now-self.origin)*1000), step=pulse.step,
                                  late_ms=round((now-pulse.end)*1000, 3)))
        self._record(self.policy.control, pulse.step, False, now, pulse.end)

    def release(self):
        # A failed button release must never strand the movement key, or vice versa.
        errors = []
        if self.pulse:
            try:
                self._release_pulse()
            except Exception as exc:
                errors.append(f'{self.policy.control}: {exc}')
        if self.directions:
            self.approach_aborted = not self.approach_done
            try:
                self._end_movement('stop')
            except Exception as exc:
                errors.append(str(exc))
        if errors:
            raise ComputerUseError('Failed to release controls: ' + '; '.join(errors))

    def tick(self, signal: Signal | None, revision: int, tuning: Tuning, cancelled):
        if cancelled():
            self.release()
            return
        now = self.clock()
        if self.previous_revision != revision:
            self.latched = False
            self.previous_revision = revision
        fresh = (signal is not None and signal.revision == revision
                 and not tuning.paused and signal.captured <= signal.arrived <= now
                 and now-signal.captured <= MAX_FRAME_AGE)
        if self.approach_done and self.movement:
            if (not fresh or not signal.streak or self.movement.revision != revision
                    or now >= self.movement.end or now >= self.pulse.end):
                self._end_movement('overlap_ended')
        if not self._approach(signal, revision, tuning, cancelled, fresh):
            if signal is not None:
                self.last_seq = max(self.last_seq, signal.seq)
            return
        valid = fresh and signal.streak > 0
        if self.pulse is not None and (not valid or now >= self.pulse.end or self.pulse.revision != revision):
            self.release()
        try:
            self._pulse(signal, revision, tuning, cancelled, now, valid)
        finally:
            # Overlap is permitted only with a pulse that actually started.
            if self.approach_done and self.movement and not self.pulse:
                self.approach_aborted = True
                self._end_movement('handoff_rejected')

    def _pulse(self, signal, revision, tuning, cancelled, now, valid):
        if signal is None or signal.seq <= self.last_seq:
            return
        self.last_seq = signal.seq
        if not valid:
            if now-signal.captured > MAX_FRAME_AGE:
                self.stale += 1
            if signal.streak == 0 and signal.controls['player_available']:
                self.latched = False
            return
        if (self.pulse or now < self.ready or signal.streak < tuning.confirmations or
                (self.latched and not tuning.repeat) or len(self.actions) >= self.policy.max_actions):
            return
        if not self.device.verify_reflex(self.policy.control, self.policy.search, tuning.player_hold):
            self.conflicts += 1
            return
        if self.clock()-signal.captured > MAX_FRAME_AGE:
            self.stale += 1
            return
        if cancelled() or (self.movement and self.clock() >= self.movement.end):
            return
        step = len(self.actions) + int(bool(self.movement_events))
        self.device.reflex_edge(self.policy.control, True)
        at = self.clock()
        self.pulse = Pulse(revision, at+tuning.hold_ms/1000, step)
        if self.movement:
            end = min(self.movement.end, self.pulse.end, at+self.policy.approach.overlap_ms/1000)
            self.directions[self.policy.approach.key] = Pulse(revision, end, 0)
        self.latched = True
        self.ready = at+tuning.cooldown_ms/1000
        self.actions.append(dict(source='agent', control=self.policy.control, down=True,
                                 at_ms=round((at-self.origin)*1000), seq=signal.seq, revision=revision,
                                 step=step, frame_age_ms=round((at-signal.arrived)*1000, 3),
                                 compositor_age_ms=round((at-signal.captured)*1000, 3),
                                 initial_match_ms=None if signal.since == self.last_onset
                                 else round((at-signal.since)*1000, 3)))
        self.last_onset = signal.since
        self._record(self.policy.control, step, True, at, now)

    def stats(self):
        released = next((e['at_ms'] for e in self.movement_events
                         if not e['down'] and e['control'] == self.policy.approach.key), None)
        gap = self.actions[0]['at_ms']-released if self.actions and released is not None else None
        return dict(actions=len(self.actions), held=self.held, stale=self.stale, conflicts=self.conflicts,
                    turn=dict(dx=self.turn_dx, dy=self.turn_dy, samples=self.turn_samples, coalesced=self.coalesced),
                    handoff_gap_ms=gap,
                    movement_inputs=list(self.movement_events), approach_aborted=self.approach_aborted,
                    recent_inputs=sorted(self.actions[-6:]+self.releases[-6:], key=lambda x:x['at_ms']),
                    dispatch_age_ms=distribution(x['frame_age_ms'] for x in self.actions),
                    compositor_to_dispatch_ms=distribution(x['compositor_age_ms'] for x in self.actions),
                    first_match_to_dispatch_ms=distribution(x['initial_match_ms'] for x in self.actions
                                                            if x['initial_match_ms'] is not None))
