"""Contracts for continuous 125Hz live gameplay control."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from .action_space import ActionChunk, LiveDispatchControl, LiveMouseButton
from .policy import Box, Contract, Match


class Drive(Contract):
    view: Literal['search', 'track', 'pan']
    keys: list[LiveDispatchControl]
    target: Box | None = None
    yaw: int = Field(default=0, ge=-4000, le=4000)
    pitch: int = Field(default=0, ge=-4000, le=4000)
    pitch_enabled: bool = False
    button: LiveMouseButton | None = None
    hold_ms: int = Field(default=70, ge=50)
    interval_ms: int = Field(default=300, ge=50)
    chunk: ActionChunk | None = None

    @model_validator(mode='after')
    def valid(self):
        if len(self.keys) != len(set(self.keys)) or any(set(pair) <= set(self.keys) for pair in ('ws', 'ad')):
            raise ValueError('Choose non-conflicting movement keys.')
        if (self.view == 'track') != (self.target is not None):
            raise ValueError('Only tracking requires a visible target.')
        if self.button and (self.view == 'search' or self.hold_ms >= self.interval_ms):
            raise ValueError('Button pulses are not allowed during search and need a release between pulses.')
        if self.button and self.button in self.keys:
            raise ValueError('Do not put the same mouse button in both keys and button.')
        if self.chunk and self.view == 'search' and any(c.startswith('mouse_') for c in self.chunk.controls_used()):
            raise ValueError('Mouse combat chunks are not allowed during search.')
        return self

    def authorize(self, scope):
        required = {'move_relative', *self.keys}
        if self.button:
            required.add(self.button)
        if self.chunk:
            required.update(self.chunk.controls_used())
        if not required.issubset(scope.controls):
            raise ComputerUseError('Live decision exceeds authorized game controls.')
        if self.target:
            self.target.check(scope.area.width, scope.area.height)


@dataclass(frozen=True)
class DriveMatch(Match):
    generation: int
    offset: float | None
    status_revision: int = 0
    offset_y: float | None = None
    box_norm: tuple[float, float, float, float] | None = None
    velocity: tuple[float, float] = (0.0, 0.0)
    scale_ratio: float = 1.0
    coasting: bool = False
    tracker_score: float = 0.0
    tracker_backend: str = 'none'
    tracker_provider: str = 'none'
    tracker_ms: float = 0.0
    flow_dx_norm: float = 0.0
    stuck: bool = False
    threat_flash: bool = False
    hit_detected: bool = False


def build_drive_snapshot(scheduler) -> dict:
    m = scheduler.last_match
    snap = dict(
        held=sorted(scheduler.down), searching=scheduler.searching, tracking=scheduler.visible,
        coasting=scheduler.coasting, turn_direction=scheduler.direction, interrupts=scheduler.interrupts,
        last_interrupt=scheduler.last_interrupt,
        needs_replan=scheduler.interrupts > 0 and (scheduler.drive is None or scheduler.scan_until is not None),
        pulses=scheduler.pulses, turns=scheduler.turns, active_chunk=scheduler.chunks.active_label,
        hit_events=scheduler.hit_events, threat_events=scheduler.threat_events,
        reflex_triggers=scheduler.chunks.reflex_triggers,
        calibrated_yaw_gain=round(scheduler.servo.calibrated_yaw_gain),
    )
    if m is not None:
        snap['tracker'] = m.tracker_backend
        snap['target_offset_xy'] = (
            [round(m.offset, 3), round(m.offset_y, 3) if m.offset_y is not None else 0.0]
            if m.offset is not None else None
        )
        snap['target_velocity'], snap['target_scale'], snap['stuck'] = list(m.velocity), m.scale_ratio, m.stuck
    return snap


def build_drive_stats(scheduler) -> dict:
    avg_tracker_ms = (
        round(scheduler._tracker_ms_sum / scheduler._tracker_ms_count, 2)
        if scheduler._tracker_ms_count else 0.0
    )
    m = scheduler.last_match
    return dict(
        mode='continuous', policies=scheduler.generation, held=scheduler.held,
        interrupts=scheduler.interrupts, last_interrupt=scheduler.last_interrupt,
        discarded_reviews=scheduler.reviews_discarded, max_pause_ms=round(scheduler.max_pause * 1000),
        turns=scheduler.turns, turns_with_other_input=scheduler.overlap, pulses=scheduler.pulses,
        chunks_completed=scheduler.chunks.chunks_completed, reflex_triggers=scheduler.chunks.reflex_triggers,
        hit_events=scheduler.hit_events, threat_events=scheduler.threat_events,
        stuck_events=scheduler.stuck_events, tracking_losses=scheduler.losses, reacquired=scheduler.recovered,
        tracker_backend=m.tracker_backend if m else 'none',
        tracker_provider=m.tracker_provider if m else 'none',
        avg_tracker_ms=avg_tracker_ms, calibrated_yaw_gain=round(scheduler.servo.calibrated_yaw_gain),
        calibration_samples=scheduler.calibrator.samples,
        max_turn_gap_ms=round(scheduler.max_turn_gap * 1000, 2), max_idle_ms=round(scheduler.max_idle * 1000, 2),
        turn_fraction=round(scheduler.turn_time / scheduler.active_time, 3) if scheduler.active_time else 0.0,
        max_turn_frame_age_ms=round(scheduler.max_age * 1000, 2),
    )
