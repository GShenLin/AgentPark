"""Closed-loop 3D local navigation: monocular depth corridor steering and depth-guided obstacle slide."""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from ..realtime.contracts import LivePolicy
from .depth_corridor import CorridorGuidance, analyze_corridor
from .semantic_lane import SemanticLanePilot, analyze_semantic_lane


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
    """Pick the more walkable lateral side ('a' left or 'd' right) using SegFormer foot-contact & lane semantics."""
    if prefer_alt in ('a', 'd'):
        return 'd' if prefer_alt == 'a' else 'a'
    if use_onnx:
        sem = analyze_semantic_lane(bgra, use_onnx=True)
        if sem.available:
            if sem.foot_curb_blocked or max(sem.foot_walk_l, sem.foot_walk_r) >= 0.10:
                return sem.foot_open_side
            if sem.best_walkable >= 0.06:
                return sem.clearer_side
    return analyze_corridor(bgra, use_onnx=use_onnx).clearer_side


def execute_obstacle_slide(
    task: Any,
    *,
    live_session: Any,
    flight: Any,
    base_policy: LivePolicy,
    counts_per_360: float,
    slide_side: str,
    attempt: int = 1,
) -> dict[str, Any]:
    """3-phase curb/obstacle bypass: back out slightly (S) -> wide lateral bypass (A/D) -> diagonal advance -> resume."""
    yaw_counts = int(round((8.0 / 360.0) * max(800.0, float(counts_per_360))))
    cam_dx = yaw_counts if slide_side == 'd' else -yaw_counts
    back_ms = 320 if attempt >= 2 else 180
    lat_ms = 640 if attempt >= 2 else 440

    # Phase 0: brief back-out off protruding knee-high curbs/boulders before strafing laterally.
    if 'w' in base_policy.move:
        live_session.apply_policy(LivePolicy(move=['s'], move_ms=back_ms, keep_reflexes=True, keep_modes=True))
        task.wake_event.wait(timeout=(back_ms / 1000.0) + 0.02)
        if task.stop_event.is_set() or task.wake_event.is_set():
            return {'side': slide_side, 'resumed': False, 'attempt': attempt}

    # Phase A: wide lateral bypass around the curb/stair-flank corner.
    live_session.apply_policy(
        LivePolicy(
            move=[slide_side],
            move_ms=lat_ms,
            camera_dx=cam_dx,
            camera_dy=0,
            camera_ms=160,
            keep_reflexes=True,
            keep_modes=True,
        )
    )
    task.wake_event.wait(timeout=(lat_ms / 1000.0) + 0.02)
    if task.stop_event.is_set() or task.wake_event.is_set():
        return {'side': slide_side, 'resumed': False, 'attempt': attempt}

    # Phase B: diagonal step forward-past the cleared obstacle corner.
    diag_move = [slide_side, 'w'] if 'w' in base_policy.move else [slide_side]
    if 'shift' in base_policy.move and len(diag_move) < 3:
        diag_move.append('shift')
    live_session.apply_policy(LivePolicy(move=diag_move, move_ms=260, keep_reflexes=True, keep_modes=True))
    task.wake_event.wait(timeout=0.28)
    if task.stop_event.is_set() or task.wake_event.is_set():
        return {'side': slide_side, 'resumed': False, 'attempt': attempt}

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
    return {'side': slide_side, 'resumed': True, 'attempt': attempt, 'at': round(time.monotonic(), 2)}


def _extend_lateral_bypass_until_clear(
    task: Any,
    *,
    live_session: Any,
    flight: Any,
    lateral_move: list[str],
    stop_bar_rois: dict[str, Any] | None,
    armed_combat_policy: LivePolicy | None,
    hud_at_start: bool,
    max_ext_sec: float = 1.2,
    analyzer: Any = None,
) -> tuple[int, bool, str]:
    """Closed-loop SegFormer check after a lateral bypass: extend A/D until front foot-band clears or abort safely."""
    from .event_handoff import trigger_combat_handoff_if_needed

    analyze_fn = analyzer or (lambda px: analyze_semantic_lane(px, use_onnx=True))
    cur_f = getattr(live_session, 'latest_frame', lambda: None)()
    if cur_f is None:
        return 0, True, ''
    g = analyze_fn(cur_f.pixels)
    if not g.available or (not g.foot_curb_blocked and (g.foot_walk_c >= 0.10 or g.center_walkable >= 0.10)):
        return 0, True, ''

    t0 = time.monotonic()
    deadline = t0 + max(0.2, float(max_ext_sec))
    live_session.apply_policy(
        LivePolicy(move=list(lateral_move), move_ms=int(round(max_ext_sec * 1000.0)) + 200, keep_reflexes=True, keep_modes=True)
    )
    cleared = False
    abort_reason = ''
    while time.monotonic() < deadline and not task.stop_event.is_set() and not task.wake_event.is_set():
        task.wake_event.wait(timeout=0.14)
        cur_f = getattr(live_session, 'latest_frame', lambda: None)()
        if stop_bar_rois and cur_f is not None:
            fired, handoff = trigger_combat_handoff_if_needed(
                task, frame_pixels=cur_f.pixels, live_session=live_session, flight=flight,
                stop_bar_rois=stop_bar_rois, armed_combat_policy=armed_combat_policy, hud_present_at_start=hud_at_start,
            )
            if fired:
                return int(round((time.monotonic() - t0) * 1000.0)), False, handoff
        if flight is not None and flight.is_stuck():
            abort_reason = 'bypass_side_blocked'
            break
        if cur_f is None:
            continue
        g = analyze_fn(cur_f.pixels)
        if not g.foot_curb_blocked and (g.foot_walk_c >= 0.11 or g.center_walkable >= 0.11):
            # Brief 180ms shoulder-clearance margin so hip clears the stone corner before turning forward.
            task.wake_event.wait(timeout=0.18)
            cleared = True
            break
    ext_ms = int(round((time.monotonic() - t0) * 1000.0))
    if not cleared:
        live_session.apply_policy(LivePolicy(move=[], keep_reflexes=True, keep_modes=True))
        return ext_ms, False, abort_reason or 'bypass_wall_not_cleared'
    return ext_ms, True, ''


def execute_nav_queue(
    task: Any,
    *,
    segments: list[Any],
    live_session: Any,
    flight: Any,
    calibrator: Any,
    lease: Any = None,
    stop_on_prompt: bool = False,
    prompt_roi: Any = None,
    auto_avoid: bool = True,
    stop_bar_rois: dict[str, Any] | None = None,
    armed_combat_policy: LivePolicy | None = None,
    on_prompt_key: str | None = None,
    lane_analyzer: Any = None,
) -> dict[str, Any]:
    """Execute 1-3 deterministic chained navigation segments back-to-back with zero LLM pause."""
    from .event_handoff import is_combat_hud_present, trigger_combat_handoff_if_needed, trigger_prompt_handoff

    started = time.monotonic()
    executed = 0
    stop_reason = 'queue_done'
    slides: list[str] = []
    bypass_ext_ms = 0
    cp360 = float(getattr(calibrator, 'counts_per_360', 2100.0))
    init_f = getattr(live_session, 'latest_frame', lambda: None)()
    hud_at_start = is_combat_hud_present(
        init_f.pixels if init_f is not None else None, flight=flight, stop_bar_rois=stop_bar_rois
    )

    seg_list = list(segments[:3])
    for idx, seg in enumerate(seg_list):
        if task.stop_event.is_set() or task.wake_event.is_set():
            stop_reason = 'interrupted'
            break
        if lease is not None and not lease.check_owner()[0]:
            live_session.apply_policy(LivePolicy())
            stop_reason = 'lease_preempted'
            break
        base = LivePolicy(move=list(seg.move), keep_reflexes=True, keep_modes=True)
        resolved, _ = calibrator.resolve_policy(
            base, look_at=seg.look_at, turn_deg=seg.turn_deg, move_steps=seg.move_steps
        )
        cam_dur = (resolved.camera_ms / 1000.0) if (resolved.camera_dx or resolved.camera_dy) else 0.0
        move_dur = (resolved.move_ms / 1000.0) if (resolved.move and resolved.move_ms) else (0.45 if resolved.move else 0.0)
        turn_first = bool(resolved.move) and cam_dur > 0 and (abs(resolved.camera_dx) >= 60 or abs(resolved.camera_dy) >= 60)
        total_sec = (cam_dur + 0.08 + move_dur) if turn_first else max(cam_dur, move_dur)
        total_sec = max(0.22, total_sec + 0.12)

        if flight is not None:
            flight.reset_round(
                monitor_move=bool(resolved.move),
                monitor_forward=('w' in resolved.move),
                move_duration_sec=total_sec,
                grace_sec=max(0.30, (cam_dur + 0.30) if turn_first else 0.30),
                monitor_prompt=bool(stop_on_prompt) and bool(resolved.move),
                prompt_roi=prompt_roi,
            )
        live_session.apply_policy(resolved)
        executed += 1
        cpx = float(getattr(calibrator, 'counts_per_screen_x', 620.0))
        sem_pilot = (
            SemanticLanePilot(tuple(seg.approach_target) if seg.approach_target else (0.5, 0.45))
            if ('w' in resolved.move and total_sec >= 0.70)
            else None
        )
        deadline = time.monotonic() + total_sec
        next_sem = time.monotonic() + ((cam_dur + 0.20) if turn_first else 0.16)
        slid_this = False
        while time.monotonic() < deadline and not task.stop_event.is_set() and not task.wake_event.is_set():
            if stop_on_prompt and flight is not None and getattr(flight, 'is_prompt_detected', lambda: False)():
                stop_reason = trigger_prompt_handoff(task, live_session=live_session, on_prompt_key=on_prompt_key)
                break
            if flight is not None and getattr(flight, 'danger_reason', lambda: '')():
                live_session.apply_policy(LivePolicy(move=[], keep_reflexes=True, keep_modes=True))
                stop_reason = 'player_hp_danger'
                break
            cur_f = getattr(live_session, 'latest_frame', lambda: None)()
            if stop_bar_rois and cur_f is not None:
                fired, handoff_reason = trigger_combat_handoff_if_needed(
                    task, frame_pixels=cur_f.pixels, live_session=live_session, flight=flight,
                    stop_bar_rois=stop_bar_rois, armed_combat_policy=armed_combat_policy,
                    hud_present_at_start=hud_at_start,
                )
                if fired:
                    stop_reason = handoff_reason
                    break
            if sem_pilot is not None and cur_f is not None and time.monotonic() >= next_sem:
                next_sem = time.monotonic() + 0.14
                sdx = sem_pilot.step(cur_f.pixels, counts_per_screen_x=cpx, counts_per_360=cp360)
                if sdx != 0 and callable(getattr(live_session, 'nudge_camera', None)):
                    live_session.nudge_camera(sdx, 0, 100)
            if auto_avoid and 'w' in resolved.move and flight is not None and flight.is_stuck():
                if not slid_this:
                    side = choose_clearance_side(cur_f.pixels) if cur_f is not None else 'd'
                    execute_obstacle_slide(
                        task, live_session=live_session, flight=flight,
                        base_policy=resolved, counts_per_360=cp360, slide_side=side,
                        attempt=len(slides) + 1,
                    )
                    slides.append(side)
                    slid_this = True
                else:
                    live_session.apply_policy(LivePolicy(move=[], keep_reflexes=True, keep_modes=True))
                    stop_reason = 'stuck_obstacle'
                    break
            task.wake_event.wait(timeout=min(0.05, max(0.015, deadline - time.monotonic())))
        if stop_reason != 'queue_done':
            break
        # Closed-loop corner clearance: after a pure lateral bypass followed by a forward segment,
        # extend A/D until SegFormer confirms front foot-band is actually clear (or abort instead of hitting wall).
        is_pure_lat = ('a' in resolved.move or 'd' in resolved.move) and ('w' not in resolved.move and 's' not in resolved.move)
        next_is_fwd = (idx + 1 < len(seg_list)) and ('w' in (seg_list[idx + 1].move or []))
        if is_pure_lat and next_is_fwd and auto_avoid:
            ext_ms, cleared, abort_r = _extend_lateral_bypass_until_clear(
                task, live_session=live_session, flight=flight, lateral_move=list(resolved.move),
                stop_bar_rois=stop_bar_rois, armed_combat_policy=armed_combat_policy,
                hud_at_start=hud_at_start, analyzer=lane_analyzer,
            )
            bypass_ext_ms += ext_ms
            if not cleared:
                stop_reason = abort_r
                break

    out: dict[str, Any] = {
        'route': 'live_policy',
        'action': 'nav_queue',
        'segments_executed': executed,
        'stop_reason': stop_reason,
        'auto_slides': slides,
        'elapsed_sec': round(time.monotonic() - started, 2),
    }
    if bypass_ext_ms > 0:
        out['bypass_ext_ms'] = bypass_ext_ms
    return out
