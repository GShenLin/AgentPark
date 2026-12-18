"""Contracts for continuous 125Hz live gameplay control."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import Field, model_validator

from ..contracts import ComputerUseError
from .action_space import ActionChunk, LiveDispatchControl, LiveMouseButton
from .policy import Box, Contract, Match

# A 3D game engine (e.g. UE5 HitStop ~100ms or shader/GC hitch ~160ms) can briefly pause
# frame delivery without losing the verified scene. Keep normal 30-60fps frames moving smoothly
# up to LIVE_EDGE_MAX_AGE, hold steady across brief hitches up to LIVE_FRAME_GAP_TOLERANCE,
# and still interrupt immediately on actual anchor loss or freezes beyond tolerance.
LIVE_EDGE_MAX_AGE = 0.180
LIVE_FRAME_GAP_TOLERANCE = 0.350
LIVE_START_TIMEOUT = 3.0
TRACKING_LOSS_TIMEOUT = 0.35
NAV_TRACKING_LOSS_TIMEOUT = 0.85
# Stationary search uses brisk ~90 deg Step-and-Hold (~0.71s per step, full 360 in 4 steps)
# so the camera scans rapidly without spinning past a spotted target during visual review.
SEARCH_SWEEP_RATE = 2800.0
SEARCH_STEP_COUNTS = 2000.0
MAX_SEARCH_YAW_RATE = 3600.0
MAX_POLICY_PITCH_COUNTS = 160.0
MAX_TRACK_RUNAWAY_COUNTS = 2200.0
FACING_ALIGN_HOLD_SEC = 0.34
FACING_YAW_THRESHOLD = 150.0


class WatchTrigger(Contract):
    """60fps local visual-change reflex inside a viewport region (e.g. bobber bite, QTE zone, prompt)."""

    region: Box
    control: LiveDispatchControl
    hold_ms: int = Field(default=80, ge=30, le=500)
    settle_ms: int = Field(default=600, ge=0, le=5000)
    threshold: float = Field(default=0.12, ge=0.03, le=0.60)


class Drive(Contract):
    view: Literal['search', 'track', 'pan'] = Field(
        description='search=sweep for target (omit target); track=lock onto visible target (MUST provide target box); pan=fixed or manual yaw/pitch (omit target).',
    )
    keys: list[LiveDispatchControl]
    target: Box | None = Field(
        default=None,
        description='REQUIRED when view="track" (visible box x,y,width,height >=12x12 inside viewport); MUST be omitted when view="pan" or "search".',
    )
    yaw: int = Field(default=0, ge=-4000, le=4000)
    pitch: int = Field(default=0, ge=-4000, le=4000)
    pitch_enabled: bool = False
    button: LiveMouseButton | None = None
    hold_ms: int = Field(default=70, ge=50)
    interval_ms: int = Field(default=300, ge=50)
    chunk: ActionChunk | None = None
    watch: WatchTrigger | None = None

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
        required = set(self.keys)
        if self.view in ('search', 'track') or self.yaw != 0 or self.pitch != 0:
            required.add('move_relative')
        if self.button:
            required.add(self.button)
        if self.chunk:
            required.update(self.chunk.controls_used())
        if self.watch:
            required.add(self.watch.control)
        if not required.issubset(scope.controls):
            raise ComputerUseError('Live decision exceeds authorized game controls.')
        if self.target:
            self.target.check(scope.area.width, scope.area.height)
        if self.watch:
            self.watch.region.check(scope.area.width, scope.area.height)


def select_attack_button(d: Drive, match: DriveMatch, *, found: bool, confirmed: bool, down: set[str]) -> str | None:
    if d.view == 'pan':
        return d.button
    box_h = match.box_norm[3] if match.box_norm is not None else 1.0
    in_melee = 'w' not in d.keys or d.button in down or box_h >= 0.12 or match.scale_ratio >= 1.35
    # Stationary melee waits for tighter center aim (<=0.24) to avoid whiffing sideways; moving chase allows <=0.38.
    aim_limit = 0.38 if 'w' in d.keys else 0.24
    return d.button if found and confirmed and match.offset is not None and abs(match.offset) <= aim_limit and in_melee else None


def resolve_wanted_controls(
    d: Drive,
    *,
    button: str | None,
    chunk_controls: set[str],
    suppress_move: bool,
    found: bool,
    is_reflex_chunk: bool,
    down: set[str],
    scope_controls,
    yaw_since_move: float,
    facing_align_until: float,
    next_press: float,
    release_at: float,
    now: float,
    match: DriveMatch | None = None,
) -> tuple[list[str], float]:
    """Compute wanted controls for this 125Hz tick, including camera-aligned attack facing and arrival auto-brake."""
    wanted: list[str] = []
    # 125Hz proximity auto-brake: during non-combat track approach ('w', no attack button), release 'w'
    # the moment the tracked station/landmark/pond rim reaches the player's feet or grows close so we never walk past it.
    box_h = match.box_norm[3] if (match is not None and match.box_norm is not None) else 0.0
    near_feet = match is not None and match.offset_y is not None and match.offset_y >= 0.24
    arrived = (
        d.view == 'track' and d.button is None and found and match is not None
        and (match.scale_ratio >= 1.40 or box_h >= 0.26 or near_feet)
    )
    if not suppress_move:
        wanted.extend(k for k in d.keys if not (arrived and k == 'w'))
        # 125Hz local obstacle sidestep: when running straight forward ('w') into a tree trunk or prop
        # (stuck=True, not arrived, no explicit strafe), glide around its edge instead of pushing blindly.
        if (
            not arrived and match is not None and match.stuck and 'w' in wanted
            and d.view != 'search' and d.yaw == 0
            and not {'a', 'd'}.intersection(wanted)
        ):
            sidestep = 'a' if (match.offset is not None and match.offset < 0) else 'd'
            if sidestep in scope_controls:
                wanted.append(sidestep)
            elif ('d' if sidestep == 'a' else 'a') in scope_controls:
                wanted.append('d' if sidestep == 'a' else 'a')
    can_align = (
        not suppress_move and not {'w', 'a', 's', 'd'}.intersection(d.keys)
        and 'w' in scope_controls and d.view != 'search' and d.button is not None
    )
    if can_align and button and button not in down and now >= next_press:
        if d.view == 'track' or abs(yaw_since_move) >= FACING_YAW_THRESHOLD:
            facing_align_until = max(facing_align_until, now + FACING_ALIGN_HOLD_SEC)
    if can_align and now < facing_align_until and 'w' not in wanted:
        wanted.append('w')
    for ctrl in sorted(chunk_controls):
        if ctrl.startswith('mouse_') and d.view == 'track' and not found and not is_reflex_chunk:
            continue
        if ctrl not in wanted:
            wanted.append(ctrl)
    if button and button not in wanted and (now < release_at if button in down else now >= next_press):
        wanted.append(button)
    return wanted, facing_align_until


def update_track_runaway(runaway_yaw: float, dx: int, offset_x: float) -> tuple[float, bool]:
    """Detect positive-feedback camera spin (e.g. tracker locked onto player/HUD) and abort."""
    if abs(offset_x) < 0.20 or dx * runaway_yaw < 0:
        return 0.0, False
    if abs(offset_x) >= 0.24:
        runaway_yaw += dx
        if abs(runaway_yaw) >= MAX_TRACK_RUNAWAY_COUNTS:
            return runaway_yaw, True
    return runaway_yaw, False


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
    watch_triggered: bool = False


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
        watch_triggered=getattr(scheduler, '_watch_fired', False),
        consecutive_searches=getattr(scheduler, '_consecutive_searches', 0),
        arrived=getattr(scheduler, '_arrived', False),
        policy_elapsed_s=round(max(0.0, scheduler.clock() - scheduler._policy_started_at), 1)
        if getattr(scheduler, '_policy_started_at', 0.0) else 0.0,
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
