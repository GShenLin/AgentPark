"""Closed-loop 3D local navigation: monocular depth corridor steering and depth-guided obstacle slide."""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from ..realtime.contracts import LivePolicy
from .depth_corridor import CorridorGuidance, analyze_corridor


class DepthCorridorPilot:
    """4Hz monocular-depth corridor steering pilot keeping forward sprints centered on open 3D space.

    Replaces brittle 2D grayscale patch correlation (which drifted on repetitive stone walls) with
    metric-relative depth perception from CPU Depth-Anything-V2-Small (~42ms, zero GPU contention).
    """

    def __init__(self, target_xy: tuple[float, float] | None = None, *, use_onnx: bool = True) -> None:
        self.target_x_hint = max(0.12, min(0.88, float(target_xy[0]))) if target_xy is not None else 0.5
        self._use_onnx = bool(use_onnx)
        self.frames = 0
        self.steer_count = 0
        self._cum_steer_dx = 0
        self.last_guidance: CorridorGuidance | None = None

    def step(
        self,
        bgra: np.ndarray,
        *,
        counts_per_screen_x: float,
        counts_per_360: float = 2100.0,
        max_cum_deg: float = 22.0,
    ) -> int:
        """Analyze 3D depth corridor and return bounded camera_dx trim toward the deepest open lane."""
        g = analyze_corridor(bgra, target_x_hint=self.target_x_hint, use_onnx=self._use_onnx)
        self.last_guidance = g
        self.frames += 1
        if not g.available:
            return 0
        # Only steer when center lane is meaningfully closer to an obstacle than the deeper open corridor,
        # or when approaching an explicit off-center opening.
        depth_gain = g.front_disparity - g.best_disparity
        if depth_gain < 0.16 and not g.blocked_ahead:
            return 0
        err_x = g.open_x - 0.5
        if abs(err_x) < 0.05:
            return 0
        gain = 0.52 if g.blocked_ahead else 0.36
        raw = err_x * max(200.0, float(counts_per_screen_x)) * gain
        dx = int(round(max(-95.0, min(95.0, raw))))
        if abs(dx) < 12:
            return 0
        budget = int(round((max_cum_deg / 360.0) * max(800.0, float(counts_per_360))))
        clamped_next = max(-budget, min(budget, self._cum_steer_dx + dx))
        allowed_dx = clamped_next - self._cum_steer_dx
        if abs(allowed_dx) < 10:
            return 0
        self._cum_steer_dx = clamped_next
        self.steer_count += 1
        return allowed_dx

    def summary(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            'frames': self.frames,
            'steer_count': self.steer_count,
            'cum_steer_dx': self._cum_steer_dx,
        }
        if self.last_guidance is not None:
            out.update(self.last_guidance.to_brief())
        return out


def choose_clearance_side(bgra: np.ndarray, *, prefer_alt: str = '', use_onnx: bool = True) -> str:
    """Pick the deeper/more open lateral side ('a' left or 'd' right) using 3D depth when available."""
    if prefer_alt in ('a', 'd'):
        return 'd' if prefer_alt == 'a' else 'a'
    return analyze_corridor(bgra, use_onnx=use_onnx).clearer_side


def execute_obstacle_slide(
    task: Any,
    *,
    live_session: Any,
    flight: Any,
    base_policy: LivePolicy,
    counts_per_360: float,
    slide_side: str,
) -> dict[str, Any]:
    """Step laterally clear of a snagging boulder/flank, then advance diagonally and resume movement."""
    yaw_counts = int(round((8.0 / 360.0) * max(800.0, float(counts_per_360))))
    cam_dx = yaw_counts if slide_side == 'd' else -yaw_counts

    # Phase A: pure 240ms lateral step off the boulder/wall edge.
    live_session.apply_policy(
        LivePolicy(
            move=[slide_side],
            move_ms=240,
            camera_dx=cam_dx,
            camera_dy=0,
            camera_ms=140,
            keep_reflexes=True,
            keep_modes=True,
        )
    )
    task.wake_event.wait(timeout=0.26)
    if task.stop_event.is_set() or task.wake_event.is_set():
        return {'side': slide_side, 'resumed': False}

    # Phase B: 200ms diagonal step forward-past the cleared obstacle corner.
    diag_move = [slide_side, 'w'] if 'w' in base_policy.move else [slide_side]
    if 'shift' in base_policy.move and len(diag_move) < 3:
        diag_move.append('shift')
    live_session.apply_policy(
        LivePolicy(move=diag_move, move_ms=200, keep_reflexes=True, keep_modes=True)
    )
    task.wake_event.wait(timeout=0.22)
    if task.stop_event.is_set() or task.wake_event.is_set():
        return {'side': slide_side, 'resumed': False}

    # Clear both static-motion and forward-stall timers and resume forward locomotion.
    if flight is not None:
        flight.stuck_event.clear()
        with flight._lock:
            flight._low_motion_since = None
            flight._no_fwd_since = None
    resume_policy = base_policy.model_copy(
        update={'camera_dx': 0, 'camera_dy': 0, 'opening_actions': [], 'keep_reflexes': True, 'keep_modes': True}
    )
    live_session.apply_policy(resume_policy)
    return {'side': slide_side, 'resumed': True, 'at': round(time.monotonic(), 2)}
