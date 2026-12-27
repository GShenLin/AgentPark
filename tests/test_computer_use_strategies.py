"""Unit tests for the 5 evaluated navigation/combat strategies."""
from __future__ import annotations

from pathlib import Path

import numpy as np

from src.computer_use.complex_mcp.camera_calibration import CameraCalibrator
from src.computer_use.complex_mcp.coach import _select_coach_images
from src.computer_use.complex_mcp.contracts import ComplexPlan, NavSegment
from src.computer_use.complex_mcp.local_nav import execute_nav_queue
from src.computer_use.complex_mcp.task_state import ComplexTask
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.contracts import InputSummary, LivePolicy
from src.computer_use.realtime.flight_recorder import FlightKeyframe, FlightRecorder
from src.computer_use.realtime.session import CapturedView


class _MockSess:
    def __init__(self, frames: list[np.ndarray]) -> None:
        self._frames = frames
        self._idx = 0
        self.policies: list[LivePolicy] = []
        self.nudges: list[tuple[int, int, int]] = []

    def latest_frame(self) -> Frame:
        px = self._frames[min(self._idx, len(self._frames) - 1)]
        return Frame(seq=self._idx + 1, captured=0.0, arrived=0.0, pixels=px)

    def apply_policy(self, policy: LivePolicy) -> int:
        self.policies.append(policy)
        return len(self.policies)

    def nudge_camera(self, dx: int, dy: int = 0, camera_ms: int = 90) -> None:
        self.nudges.append((dx, dy, camera_ms))

    def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
        return CapturedView(after_seq + 1, 16, 'image/jpeg', 'X==', 640, 360, InputSummary())


def test_exp1_compact_nav_image_selection_and_nav_queue(tmp_path: Path) -> None:
    kfs = [
        FlightKeyframe(0.0, 'start', 'X==', 'image/jpeg', 960, 540),
        FlightKeyframe(1.0, 'peak', 'X==', 'image/jpeg', 960, 540),
        FlightKeyframe(2.0, 'latest', 'X==', 'image/jpeg', 960, 540),
    ]
    # Normal nav round compresses to 1 latest frame; stuck/combat/scan retains all keyframes.
    assert len(_select_coach_images(kfs, {'stuck': False})) == 1
    assert len(_select_coach_images(kfs, {'stuck': True})) == 3
    assert len(_select_coach_images(kfs, {'bars': {'boss_hp': {'valid': True, 'fill': 0.9}}})) == 3

    plain = np.full((360, 640, 4), 55, dtype=np.uint8)
    plain[:, :, 3] = 255
    sess = _MockSess([plain])
    task = ComplexTask(
        task_id='cx-exp1', window={'id': 1, 'title': 'NavGame'}, goal='Nav',
        mode_hint='game', controls=('w', 'd', 'shift', 'move_relative'), record_path='', max_rounds=4,
    )
    res = execute_nav_queue(
        task,
        segments=[NavSegment(turn_deg=[-45.0, 0.0]), NavSegment(move=['w', 'shift'], move_steps=1.0)],
        live_session=sess, flight=FlightRecorder((640, 360), sample_interval_sec=0.08),
        calibrator=CameraCalibrator('NavGame', store_dir=tmp_path), auto_avoid=False,
    )
    assert res['segments_executed'] == 2 and res['stop_reason'] == 'queue_done'


def test_exp3_segformer_semantic_lane_prioritizes_stairs_over_walls() -> None:
    from src.computer_use.complex_mcp.semantic_lane import analyze_class_map_lanes

    # Synthetic ADE20K class map: stairs (53) on left half, solid rock wall (0) on right half.
    cls_map = np.zeros((64, 64), dtype=np.int16)
    cls_map[10:55, 6:30] = 53  # stairs on left
    cls_map[10:55, 32:60] = 0  # rock wall on right
    g = analyze_class_map_lanes(cls_map, target_x_hint=0.5)
    assert g.available is True
    assert g.open_x < 0.45
    assert g.clearer_side == 'a'
    assert g.stairs_ratio > 0.20
    assert g.blocked_ahead is False


def test_exp4_event_driven_16ms_combat_handoff_and_auto_interact(tmp_path: Path) -> None:
    from src.computer_use.complex_mcp.event_handoff import trigger_combat_handoff_if_needed, trigger_prompt_handoff
    from src.computer_use.realtime.contracts import TimedAction

    plain = np.full((360, 640, 4), 50, dtype=np.uint8)
    plain[:, :, 3] = 255
    boss = plain.copy()
    boss[25:43, 195:425, :3] = 20
    boss[30:38, 200:420, :3] = [235, 235, 235]
    sess = _MockSess([boss])
    task = ComplexTask(
        task_id='cx-exp4', window={'id': 1, 'title': 'NavGame'}, goal='Boss',
        mode_hint='game', controls=('w', 'shift', 'space', 'mouse_left', 'mouse_right'), record_path='', max_rounds=4,
    )
    combat_pol = LivePolicy(
        move=['w'], opening_actions=[TimedAction(control='mouse_middle', at_ms=0, duration_ms=80)],
        actions=[TimedAction(control='mouse_left', at_ms=0, duration_ms=100)], repeat=True,
    )
    task.armed_combat_policy = combat_pol
    # Level-guard: when Boss HUD was ALREADY visible at round start, never cancel Coach's intentional reposition at t=0.0s!
    fired0, reason0 = trigger_combat_handoff_if_needed(
        task, frame_pixels=boss, live_session=sess, flight=FlightRecorder((640, 360), sample_interval_sec=0.08),
        stop_bar_rois={'boss_hp': {'x': 200, 'y': 30, 'width': 220, 'height': 8}},
        armed_combat_policy=combat_pol, hud_present_at_start=True,
    )
    assert fired0 is False and reason0 == '' and task.armed_combat_policy is combat_pol

    # Rising-edge: when absent at start and appears mid-move, fires immediately AND auto-disarms one-shot!
    fired, reason = trigger_combat_handoff_if_needed(
        task, frame_pixels=boss, live_session=sess, flight=FlightRecorder((640, 360), sample_interval_sec=0.08),
        stop_bar_rois={'boss_hp': {'x': 200, 'y': 30, 'width': 220, 'height': 8}},
        armed_combat_policy=combat_pol, hud_present_at_start=False,
    )
    assert fired is True and reason == 'auto_combat_handoff'
    assert task.armed_combat_policy is None
    assert sess.policies[-1].repeat is True and sess.policies[-1].opening_actions[0].control == 'mouse_middle'
    assert task.active_mode == 'auto_combat_handoff'

    prompt_reason = trigger_prompt_handoff(task, live_session=sess, on_prompt_key='space')
    assert prompt_reason == 'auto_interact:space'
    assert sess.policies[-1].opening_actions[0].control == 'space'


def test_exp5_local_odometry_detects_loops_and_unexplored_bearings() -> None:
    from src.computer_use.complex_mcp.local_odometry import LocalOdometryMap

    odo = LocalOdometryMap()
    # Walk forward, turn 180 deg, walk back to origin twice -> cell_visits >= 3 triggers loop_warning!
    for _ in range(2):
        odo.observe_motion(move=['w', 'shift'], move_actual_sec=0.8, world_shift=0.06, forward_flow=0.12)
        odo.observe_motion(camera_dx=1050, counts_per_360=2100.0)
        odo.observe_motion(move=['w', 'shift'], move_actual_sec=0.8, world_shift=0.06, forward_flow=0.12)
        odo.observe_motion(camera_dx=1050, counts_per_360=2100.0)
    tel = odo.telemetry()
    assert tel['cell_visits'] >= 3
    assert 'loop_warning' in tel
    assert 'RIGHT(+90)' in (tel.get('unexplored_dirs') or []) or 'LEFT(-90)' in (tel.get('unexplored_dirs') or [])


def test_foot_curb_blocked_detection_and_three_phase_backout_bypass(tmp_path: Path) -> None:
    from src.computer_use.complex_mcp.local_nav import execute_obstacle_slide
    from src.computer_use.complex_mcp.semantic_lane import analyze_class_map_lanes

    # Synthetic frame: center foot-band blocked by rock (0), right foot-band open floor (3).
    cls_map = np.zeros((64, 64), dtype=np.int16)
    cls_map[42:60, 44:63] = 3  # floor open on bottom-right
    g = analyze_class_map_lanes(cls_map, target_x_hint=0.5)
    assert g.foot_curb_blocked is True
    assert g.foot_open_side == 'd'
    assert g.clearer_side == 'd'
    brief = g.to_brief()
    assert brief.get('foot_curb_blocked') is True and brief.get('foot_open_side') == 'right'

    plain = np.full((360, 640, 4), 55, dtype=np.uint8)
    plain[:, :, 3] = 255
    sess = _MockSess([plain])
    task = ComplexTask(
        task_id='cx-curb', window={'id': 1, 'title': 'NavGame'}, goal='Bypass curb',
        mode_hint='game', controls=('w', 'a', 's', 'd', 'shift', 'move_relative'), record_path='', max_rounds=4,
    )
    info = execute_obstacle_slide(
        task, live_session=sess, flight=FlightRecorder((640, 360), sample_interval_sec=0.08),
        base_policy=LivePolicy(move=['w', 'shift']), counts_per_360=2100.0, slide_side='d', attempt=1,
    )
    assert info['resumed'] is True
    # Phase 0 backs out with 's', Phase A strafes 'd', Phase B advances diagonally 'd'+'w', then resumes 'w'+'shift'.
    assert sess.policies[0].move == ['s']
    assert sess.policies[1].move == ['d'] and sess.policies[1].move_ms >= 400
    assert 'd' in sess.policies[2].move and 'w' in sess.policies[2].move
    assert sess.policies[3].move == ['w', 'shift']


def test_nav_queue_closed_loop_lateral_bypass_extends_until_clear_or_aborts(tmp_path: Path) -> None:
    from src.computer_use.complex_mcp.semantic_lane import SemanticLaneGuidance

    plain = np.full((360, 640, 4), 55, dtype=np.uint8)
    plain[:, :, 3] = 255
    task = ComplexTask(
        task_id='cx-cl-bypass', window={'id': 1, 'title': 'NavGame'}, goal='Clear curb',
        mode_hint='game', controls=('w', 'a', 's', 'd', 'shift', 'move_relative'), record_path='', max_rounds=4,
    )
    cal = CameraCalibrator('NavGame', store_dir=tmp_path)
    segs = [NavSegment(move=['s'], move_steps=0.5), NavSegment(move=['d'], move_steps=0.5), NavSegment(move=['w', 'shift'], move_steps=1.0)]

    # Case 1: Blocked on initial check + 1st poll, clears on 2nd poll -> extends 'd', then runs 'w+shift'!
    calls = [0]
    def _clears_on_2nd(_px: np.ndarray) -> SemanticLaneGuidance:
        calls[0] += 1
        if calls[0] <= 2:
            return SemanticLaneGuidance(True, 0.8, 0.02, 0.05, 0.0, 'd', True, (), 0.1, 0.02, 0.35, True, 'd')
        return SemanticLaneGuidance(True, 0.5, 0.25, 0.25, 0.1, 'd', False, (), 0.2, 0.28, 0.30, False, 'd')

    sess1 = _MockSess([plain])
    res1 = execute_nav_queue(
        task, segments=segs, live_session=sess1, flight=FlightRecorder((640, 360), sample_interval_sec=0.08),
        calibrator=cal, auto_avoid=True, lane_analyzer=_clears_on_2nd,
    )
    assert res1['stop_reason'] == 'queue_done'
    assert res1['segments_executed'] == 3
    assert res1.get('bypass_ext_ms', 0) > 100
    assert sess1.policies[-1].move == ['w', 'shift']

    # Case 2: Never clears -> aborts before running blind Segment 3 into the stone wall!
    always_blocked = lambda _px: SemanticLaneGuidance(True, 0.8, 0.01, 0.02, 0.0, 'd', True, (), 0.05, 0.01, 0.30, True, 'd')
    sess2 = _MockSess([plain])
    res2 = execute_nav_queue(
        task, segments=segs, live_session=sess2, flight=FlightRecorder((640, 360), sample_interval_sec=0.08),
        calibrator=cal, auto_avoid=True, lane_analyzer=always_blocked,
    )
    assert res2['stop_reason'] == 'bypass_wall_not_cleared'
    assert res2['segments_executed'] == 2
    assert sess2.policies[-1].move == []
