"""Continuous game controls. Only the engine's dispatch thread can write to the device."""
from __future__ import annotations

from dataclasses import dataclass
from threading import Event
from time import perf_counter
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from ..timed_input import Edge
from .policy import Box, Contract, Match

# A 3D game engine (e.g. UE5 HitStop ~100ms or shader/GC hitch ~160ms) can briefly pause
# frame delivery without losing the verified scene. Keep normal 30-60fps frames moving smoothly
# up to LIVE_EDGE_MAX_AGE, hold steady across brief hitches up to LIVE_FRAME_GAP_TOLERANCE,
# and still interrupt immediately on actual anchor loss or freezes beyond tolerance.
LIVE_EDGE_MAX_AGE = .180
LIVE_FRAME_GAP_TOLERANCE = .350
LIVE_START_TIMEOUT = 3.0


class Drive(Contract):
    view: Literal['search', 'track', 'pan']
    keys: list[Literal['w', 'a', 's', 'd', 'space']]
    target: Box | None = None
    yaw: int = Field(default=0, ge=-4000, le=4000)
    pitch: int = Field(default=0, ge=-4000, le=4000)
    button: Literal['mouse_left', 'mouse_right'] | None = None
    hold_ms: int = Field(default=70, ge=50)
    interval_ms: int = Field(default=300, ge=50)

    @model_validator(mode='after')
    def valid(self):
        if len(self.keys) != len(set(self.keys)) or any(set(pair) <= set(self.keys) for pair in ('ws','ad')):
            raise ValueError('Choose non-conflicting movement keys.')
        if (self.view == 'track') != (self.target is not None):
            raise ValueError('Only tracking requires a visible target.')
        if self.button and (self.view == 'search' or self.hold_ms >= self.interval_ms):
            raise ValueError('Button pulses are not allowed during search and need a release between pulses.')
        return self

    def authorize(self, scope):
        required = {'move_relative', *self.keys}
        if self.button:
            required.add(self.button)
        if not required.issubset(scope.controls):
            raise ComputerUseError('Live decision exceeds authorized game controls.')
        if self.target:
            self.target.check(scope.area.width, scope.area.height)


@dataclass(frozen=True)
class DriveMatch(Match):
    generation: int
    offset: float | None
    status_revision: int = 0


class DriveScheduler:
    """Apply each new policy on its first local evaluation, preserving unchanged inputs."""
    def __init__(self, device, inputs, origin, scope, *, clock=perf_counter):
        self.device, self.inputs, self.origin, self.scope, self.clock = device, inputs, origin, scope, clock
        self.stop_reason = self.next_deadline = self.started = self.onset = None
        self.pending = self.drive = None
        self.generation = self.applied_seq = self.last_seq = 0
        self.down = set()
        self.direction = 1
        self.last_tick = self.next_press = self.release_at = 0.
        self.x = self.y = 0.
        self.seen = self.turns = self.overlap = self.pulses = self.losses = self.recovered = 0
        self.visible = False
        self.searching = False
        self.last_turn = None
        self.invalidated = Event()
        self.paused_at = self.lost_at = self.scan_until = None
        self.resume_after = 0.
        self.status_revision = self.interrupts = self.reviews_discarded = 0
        self.last_interrupt = None
        self.max_pause = 0.
        self.max_turn_gap = self.max_age = self.active_time = self.turn_time = self.idle = self.max_idle = 0.

    @property
    def finished(self):
        return False

    @property
    def held(self):
        return bool(self.down)

    def _record(self, key, down=False, dx=0, dy=0):
        ms = round((self.clock()-self.origin)*1000)
        self.inputs.dispatched(Edge(ms, self.generation-1, key, down, dx, dy), ms, tuple(sorted(self.down)))

    def _up(self, key):
        self.device.reflex_edge(key, False)
        self.down.remove(key)
        self._record(key)

    def release(self):
        errors = []
        for key in sorted(self.down):
            try:
                self._up(key)
            except Exception as exc:
                errors.append(f'{key}: {exc}')
        if errors:
            raise ComputerUseError('Failed to release gameplay input: ' + ', '.join(errors))

    def _interrupt(self, now, reason):
        # Called only by the device writer under the engine condition. Invalidate
        # the in-flight decision, including a late terminal answer, before rearming.
        self.release()
        self.invalidated.set()
        self.invalidated = Event()
        self.interrupts += 1
        self.last_interrupt = reason
        if self.paused_at is None:
            self.paused_at = now
        self.resume_after = now + .10
        self.drive = self.pending = self.next_deadline = None
        self.last_turn = self.lost_at = self.scan_until = None
        self.x = self.y = 0.
        self.searching = self.visible = False
        self.seen = 0
        if reason == 'tracking_lost':
            # Scene identity is still verified. While the new review is in flight,
            # continue only the camera search, with no inherited keys or pulses.
            self.paused_at = None
            self.resume_after = now
            self.scan_until = now + 2.5
            self.drive = Drive(view='search', keys=[])
            self.searching = True
            self.applied_seq = self.last_seq
        else:
            self.onset = None

    def tick(self, signal, revision, tuning, cancelled):
        now = self.clock()
        if cancelled():
            self.stop_reason = 'cancelled'
            return
        if self.started is not None and self.scope.max_ms is not None and (now-self.started)*1000 >= self.scope.max_ms:
            self.stop_reason = 'duration'
            return
        timeout = 1.0 if self.paused_at is not None else LIVE_START_TIMEOUT
        if self.onset is None and now-(self.paused_at if self.paused_at is not None else self.origin) >= timeout:
            self.stop_reason = 'scene_lost'
            return
        scene_ok = bool(signal and signal.revision == revision and not tuning.paused
                        and signal.streak >= tuning.confirmations and signal.captured <= signal.arrived <= now)
        if not scene_ok or (self.onset is not None and signal.since != self.onset):
            if self.onset is not None:
                self._interrupt(now, 'scene_gap')
            return
        frame_age = now - signal.captured
        if frame_age > LIVE_FRAME_GAP_TOLERANCE:
            if self.onset is not None:
                self._interrupt(now, 'scene_gap')
            return
        if frame_age > LIVE_EDGE_MAX_AGE:
            # Brief engine hitch (e.g. HitStop / GC); hold steady until the next fresh frame arrives.
            return
        if signal.match.status_revision != self.status_revision:
            self.status_revision = signal.match.status_revision
            self._interrupt(now, 'status_changed')
            return
        if self.paused_at is not None:
            if signal.captured < self.resume_after:
                return
            self.max_pause = max(self.max_pause, now-self.paused_at)
            self.paused_at = None
        self.onset = signal.since
        match = signal.match
        if self.pending and match.generation == self.pending[0]:
            self.generation, self.drive = self.pending
            self.pending = None
            self.applied_seq = signal.seq
            self.seen = 0
            self.lost_at = self.scan_until = None
            if self.started is None:
                self.started = self.last_tick = now
            elif self.last_tick < self.resume_after:
                # Do not integrate camera displacement over the time spent replanning.
                self.last_tick = now
        if self.scan_until is not None and now >= self.scan_until:
            self.scan_until = self.drive = self.next_deadline = self.last_turn = None
            self.searching = False
            self.resume_after = now
            self.x = self.y = 0.
        d = self.drive
        if not d:
            return
        if signal.seq == self.last_seq and self.next_deadline and now < self.next_deadline:
            return
        if signal.seq != self.last_seq:
            self.last_seq = signal.seq
            self.seen = self.seen+1 if match.offset is not None else 0
        self._update(d, signal, now, cancelled)

    def _update(self, d, signal, now, cancelled):
        dt = min(now-self.last_tick, .050)
        self.last_tick = now
        self.next_deadline = now+.008
        offset = signal.match.offset
        found = offset is not None
        searching = d.view in ('search', 'track') and not found
        if searching and self.visible:
            self.losses += 1
        if d.view == 'track' and not found:
            if self.lost_at is None:
                self.lost_at = now
            elif now-self.lost_at >= .35:
                self._interrupt(now, 'tracking_lost')
                return
        else:
            self.lost_at = None
        if found and self.searching:
            self.recovered += 1
        self.visible, self.searching = found, searching
        yaw, pitch = d.yaw, d.pitch
        if searching:
            yaw = d.yaw if d.view == 'search' and d.yaw else self.direction*320
            pitch = 0
        elif found:
            # Offset is measured in half-view widths. Slow down into the center.
            yaw = 0 if abs(offset) < .06 else offset*(abs(d.yaw) or 650)
            pitch = 0
        if yaw:
            self.direction = 1 if yaw > 0 else -1
        if d.view == 'pan':
            button = d.button
        else:
            # Preserve an already confirmed hold across a fresh model box, but never across a miss.
            confirmed = self.seen >= 2 or d.button in self.down
            button = d.button if found and confirmed and abs(offset) <= .42 else None
        wanted = list(d.keys)
        if button and (now < self.release_at if button in self.down else now >= self.next_press):
            wanted.append(button)
        for key in sorted(self.down.difference(wanted)):
            self._up(key)
        for key in wanted:
            if key in self.down:
                continue
            if not self.device.verify_reflex(key, self.scope.area, 'none'):
                self.stop_reason = 'control_conflict'
                return
            if cancelled():
                self.stop_reason = 'cancelled'
                return
            edge_age = self.clock()-signal.captured
            if edge_age > LIVE_FRAME_GAP_TOLERANCE:
                self._interrupt(self.clock(), 'scene_gap')
                return
            if edge_age > LIVE_EDGE_MAX_AGE:
                return
            self.device.reflex_edge(key, True)
            self.down.add(key)
            self._record(key, True)
            if key == button:
                self.pulses += 1
                self.release_at = now+d.hold_ms/1000
                self.next_press = now+d.interval_ms/1000
        self.active_time += dt
        self.idle = 0 if yaw or pitch or self.down else self.idle+dt
        self.max_idle = max(self.max_idle, self.idle)
        if not yaw and not pitch:
            self.last_turn = None
            self.x = self.y = 0.
            return
        self.turn_time += dt
        self.x += dt*yaw
        self.y += dt*pitch
        dx, dy = round(self.x), round(self.y)
        if not dx and not dy:
            return
        self.device.check()
        if cancelled():
            self.stop_reason = 'cancelled'
            return
        edge_age = self.clock()-signal.captured
        if edge_age > LIVE_FRAME_GAP_TOLERANCE:
            self._interrupt(self.clock(), 'scene_gap')
            return
        if edge_age > LIVE_EDGE_MAX_AGE:
            return
        self.device.relative(dx, dy)
        self._record(None, dx=dx, dy=dy)
        self.x -= dx
        self.y -= dy
        self.turns += 1
        self.overlap += int(bool(self.down))
        self.max_age = max(self.max_age, self.clock()-signal.captured)
        if self.last_turn is not None:
            self.max_turn_gap = max(self.max_turn_gap, now-self.last_turn)
        self.last_turn = now

    def stats(self):
        return dict(mode='continuous', policies=self.generation, held=self.held,
                    interrupts=self.interrupts, last_interrupt=self.last_interrupt,
                    discarded_reviews=self.reviews_discarded, max_pause_ms=round(self.max_pause*1000),
                    turns=self.turns, turns_with_other_input=self.overlap, pulses=self.pulses,
                    tracking_losses=self.losses, reacquired=self.recovered,
                    max_turn_gap_ms=round(self.max_turn_gap*1000, 2), max_idle_ms=round(self.max_idle*1000, 2),
                    turn_fraction=round(self.turn_time/self.active_time, 3) if self.active_time else 0.,
                    max_turn_frame_age_ms=round(self.max_age*1000, 2))
