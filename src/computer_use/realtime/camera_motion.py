"""Translate actor camera policies to relative counts. No device access."""
from __future__ import annotations

from math import ceil

from .camera_servo import CameraServo2D
from .pan_path import sample_path
from .drive_contracts import (
    Drive, DriveMatch, MAX_POLICY_PITCH_COUNTS, MAX_SEARCH_YAW_RATE, MAX_TRAVEL_TRACK_YAW_COUNTS,
    SEARCH_SWEEP_RATE, update_track_runaway,
)

MAX_CAMERA_STEP_SEC = .05
DEFAULT_COUNTS_PER_HALF = 260.0
TURN_ALIGN_DEG_THRESHOLD = 25.0
MAX_TURN_ALIGN_SEC = 0.36


def resolve_camera_intent(
    drive: Drive,
    *,
    viewport_width: int,
    counts_per_half: float | None = None,
    counts_per_revolution: int | None = None,
) -> tuple[Drive, float]:
    """Resolve visual aim_x / turn_deg into calibrated pan (yaw, pan_ms) and turn-before-walk gate (sec)."""
    if counts_per_revolution and counts_per_revolution > 0:
        lo_cph = counts_per_revolution * (25.0 / 360.0)
        hi_cph = counts_per_revolution * (65.0 / 360.0)
        default_cph = counts_per_revolution * (50.0 / 360.0)
        cph = (
            max(lo_cph, min(hi_cph, float(counts_per_half)))
            if counts_per_half is not None and counts_per_half > 0
            else default_cph
        )
    else:
        cph = (
            max(80.0, min(900.0, float(counts_per_half)))
            if counts_per_half is not None and counts_per_half > 0
            else DEFAULT_COUNTS_PER_HALF
        )
    cpd = (counts_per_revolution / 360.0) if counts_per_revolution else (cph * (360.0 / 50.0) / 360.0)

    resolved = drive
    if drive.view == 'pan' and drive.aim_x is not None:
        half_w = max(1.0, viewport_width / 2.0)
        offset_norm = max(-1.0, min(1.0, (drive.aim_x - half_w) / half_w))
        target_counts = round(offset_norm * cph)
        if abs(target_counts) < 12:
            resolved = drive.model_copy(update={'yaw': 0, 'aim_x': None})
        else:
            pan_ms = max(140, min(480, round(abs(target_counts) / 1.1)))
            yaw = max(-4000, min(4000, round(target_counts * 1000.0 / pan_ms)))
            resolved = drive.model_copy(update={'yaw': yaw, 'pan_ms': pan_ms, 'aim_x': None})
    elif drive.view == 'pan' and drive.turn_deg is not None:
        target_counts = round(drive.turn_deg * cpd)
        if abs(target_counts) < 12:
            resolved = drive.model_copy(update={'yaw': 0, 'turn_deg': None})
        else:
            pan_ms = max(160, min(650, round(abs(target_counts) / 1.15)))
            yaw = max(-4000, min(4000, round(target_counts * 1000.0 / pan_ms)))
            resolved = drive.model_copy(update={'yaw': yaw, 'pan_ms': pan_ms, 'turn_deg': None})

    # Rotation-movement sync: on sharp navigation turns (>= 25 deg), pivot camera first before
    # engaging forward walk so the character enters openings cleanly instead of arcing into walls.
    turn_align_sec = 0.0
    if (
        resolved.view == 'pan'
        and resolved.yaw
        and not resolved.turns
        and resolved.button is None
        and resolved.on_gauge is None
        and not (resolved.chunk and resolved.chunk.preempt_movement)
    ):
        total_counts = abs(resolved.yaw) * resolved.pan_ms / 1000.0
        if total_counts >= cpd * TURN_ALIGN_DEG_THRESHOLD:
            turn_align_sec = min(MAX_TURN_ALIGN_SEC, (resolved.pan_ms / 1000.0) * 0.65)
    return resolved, turn_align_sec


def _pan_delta(rate: int, target: int, sent: int) -> int:
    # A capture hitch must not collapse an entire pan into one device event.
    # Subsequent fresh ticks can deliver the balance before policy replacement.
    limit = ceil(abs(rate)*MAX_CAMERA_STEP_SEC)
    return max(-limit, min(limit, target - sent))


class CameraMotion:
    """Keep a timed pan's requested displacement independent of capture and tick cadence."""

    def __init__(self, *, track_pitch: bool):
        self.servo = CameraServo2D()
        self.track_pitch = track_pitch
        self.direction = 1
        self.reset()

    def reset(self):
        self.servo.reset()
        self.pan_ended = False
        self.yaw_sent = self.pitch_sent = 0
        self.track_yaw_net = 0
        self.track_search_sent = 0
        self.runaway = self.x = self.y = 0.
        self._stillness_turn: tuple[float, float, int] | None = None
        self._stillness_sent = 0
        self._stillness_step_active = False

    def cancel_stillness_turn(self) -> None:
        self._stillness_turn = None
        self._stillness_step_active = False

    def trigger_stillness_turn(self, yaw: int, *, elapsed: float, pan_ms: int = 450) -> None:
        if not yaw:
            return
        # End any prior policy pan so it never snaps the camera back into the wall after the escape turn.
        self.pan_ended = True
        self._stillness_turn = (elapsed, elapsed + max(0.08, pan_ms / 1000.0), int(yaw))
        self._stillness_sent = 0

    def end_pan(self, drive: Drive) -> tuple[int, int] | None:
        """Discard only the unsent displacement of this policy. Never change the sent counts."""
        if drive.view != 'pan' or self.pan_ended:
            return None
        x, y, *_ = sample_path(drive, drive.turn_end_ms/1000)
        remaining = (x - self.yaw_sent, y - self.pitch_sent)
        self.pan_ended = True
        return remaining if any(remaining) else None

    def step(self, drive: Drive, match: DriveMatch, *, dt: float, elapsed: float, now: float,
             searching: bool, search_step: float) -> tuple[int, int, bool]:
        if self._stillness_turn is not None:
            t0, t1, rate = self._stillness_turn
            active = elapsed < t1
            target = round(rate * max(0.0, min(elapsed, t1) - t0))
            dx = _pan_delta(rate, target, self._stillness_sent)
            self._stillness_sent += dx
            if rate:
                self.direction = 1 if rate > 0 else -1
            if not active and dx == 0:
                self._stillness_turn = None
            self._stillness_step_active = bool(dx)
            return dx, 0, bool(dx or active)
        self._stillness_step_active = False
        if drive.view == 'pan':
            if self.pan_ended:
                return 0, 0, False
            # Compute the absolute target first. The final partial tick matters
            # for short pans, and the first tick belongs to this policy only.
            x, y, vx, vy, yaw, active = sample_path(drive, elapsed)
            dx = _pan_delta(vx, x, self.yaw_sent)
            dy = _pan_delta(vy, y, self.pitch_sent)
            if yaw:
                self.direction = 1 if yaw > 0 else -1
            return dx, dy, bool(dx or dy or active)

        if searching:
            if drive.view == 'search' and not drive.keys and abs(self.yaw_sent) >= search_step:
                yaw = self.x = 0.
            elif drive.view == 'track' and abs(self.track_search_sent) >= search_step:
                # Cap track-loss reacquisition sweep to ~90 deg so fast combat animations
                # never trigger multi-revolution helicopter camera spins (-5000..-7000 counts).
                yaw = self.x = 0.
            else:
                default_rate = min(SEARCH_SWEEP_RATE, 1400.0) if drive.view == 'track' else SEARCH_SWEEP_RATE
                rate = drive.yaw if drive.view == 'search' and drive.yaw else self.direction * default_rate
                yaw = max(-MAX_SEARCH_YAW_RATE, min(MAX_SEARCH_YAW_RATE, rate))
            pitch = drive.pitch if drive.view == 'search' else 0
            if abs(self.pitch_sent) >= MAX_POLICY_PITCH_COUNTS:
                pitch = self.y = 0.
        elif match.offset is not None:
            cmd = self.servo.compute(match.offset, match.offset_y, velocity=match.velocity,
                                     override_yaw_gain=float(drive.yaw), override_pitch_gain=float(drive.pitch),
                                     pitch_enabled=bool(drive.pitch_enabled and self.track_pitch),
                                     coasting=match.coasting, now=now)
            yaw, pitch = cmd.yaw_rate, cmd.pitch_rate
        else:
            # Keep the heading during a short occlusion while approaching.
            yaw = pitch = 0.
        if yaw:
            self.direction = 1 if yaw > 0 else -1
        if not yaw and not pitch:
            self.x = self.y = 0.
            return 0, 0, False
        self.x += dt * yaw
        self.y += dt * pitch
        return round(self.x), round(self.y), True

    def sent(self, drive: Drive, match: DriveMatch, dx: int, dy: int) -> bool:
        """Update from acknowledged input. Return true on divergent target tracking."""
        if self._stillness_step_active:
            self._stillness_step_active = False
            return False
        if drive.view != 'pan':
            self.x -= dx
            self.y -= dy
        if drive.view == 'pan' or (drive.view == 'search' and not drive.keys):
            self.yaw_sent += dx
        elif drive.view == 'track' and match.offset is None:
            self.track_search_sent += dx
        elif drive.view == 'track' and match.offset is not None:
            self.track_search_sent = 0
        if drive.view != 'track' or match.offset is None:
            self.pitch_sent += dy
        elif dx:
            self.track_yaw_net += dx
            if drive.travel and abs(self.track_yaw_net) >= MAX_TRAVEL_TRACK_YAW_COUNTS:
                return True
            self.runaway, lost = update_track_runaway(self.runaway, dx, match.offset)
            return lost
        return False
