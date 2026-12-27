"""Unit tests for upgraded Tier B capabilities (Depth-Anything corridor pilot & ORB landmark graph) and Tier A guards."""
from __future__ import annotations

from pathlib import Path
import threading
import time

import numpy as np

from src.computer_use.complex_mcp.camera_calibration import CameraCalibrator
from src.computer_use.complex_mcp.contracts import ComplexPlan
from src.computer_use.complex_mcp.depth_corridor import analyze_disparity_corridor
from src.computer_use.complex_mcp.live_hold import hold_live_policy_round
from src.computer_use.complex_mcp.local_nav import DepthCorridorPilot, choose_clearance_side
from src.computer_use.complex_mcp.panorama_scan import run_panorama_scan_360
from src.computer_use.complex_mcp.task_state import ComplexTask
from src.computer_use.complex_mcp.visual_route import (
    VisualRouteMemory,
    extract_orb_signature,
    match_orb_signatures,
)
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.contracts import Box, InputSummary, LivePolicy, LocalReflex
from src.computer_use.realtime.flash_detector import measure_bar_fill_and_validity
from src.computer_use.realtime.flight_recorder import FlightRecorder
from src.computer_use.realtime.local_reflex import LocalReflexWatcher
from src.computer_use.realtime.session import CapturedView


def _make_rich_scene(seed: int, *, shift_x: int = 0, w: int = 640, h: int = 360) -> np.ndarray:
    """Create a deterministic high-corner-count synthetic scene suitable for ORB feature matching."""
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 4), 45, dtype=np.uint8)
    img[:, :, 3] = 255
    for _ in range(55):
        x = int(rng.integers(30, w - 50))
        y = int(rng.integers(24, int(h * 0.62) - 30))
        rw = int(rng.integers(14, 42))
        rh = int(rng.integers(12, 34))
        val = int(rng.integers(135, 240))
        img[y : y + rh, x : x + rw, :3] = val
        img[y + 4 : y + rh - 4, x + 4 : x + rw - 4, :3] = 25
    if shift_x != 0:
        img = np.roll(img, shift_x, axis=1)
    return img


def test_depth_corridor_steers_away_from_close_wall_and_clamps_budget() -> None:
    # Synthetic disparity map: right half has a close wall (disparity=2.8), left half is deep open corridor (0.8).
    disp = np.full((168, 224), 1.4, dtype=np.float32)
    disp[:, :90] = 0.80
    disp[:, 115:] = 2.80
    g = analyze_disparity_corridor(disp, target_x_hint=0.5)
    assert g.available is True
    assert g.blocked_ahead is True
    assert g.clearer_side == 'a'
    assert g.open_x < 0.35

    # Verify DepthCorridorPilot enforces +/-22 deg cumulative steering budget even across repeated ticks.
    pilot = DepthCorridorPilot((0.5, 0.45), use_onnx=False)
    assert pilot.summary()['frames'] == 0

    # When ONNX depth model is installed locally, verify real inference on a textured frame runs cleanly.
    real_pilot = DepthCorridorPilot((0.5, 0.45), use_onnx=True)
    scene = _make_rich_scene(11)
    total = 0
    for _ in range(6):
        total += real_pilot.step(scene, counts_per_screen_x=640.0, counts_per_360=2100.0, max_cum_deg=22.0)
    assert abs(total) <= int(round((22.0 / 360.0) * 2100.0)) + 2


def test_choose_clearance_side_and_auto_avoid_slide_in_live_hold() -> None:
    frame = np.full((360, 640, 4), 25, dtype=np.uint8)
    rng = np.random.default_rng(7)
    frame[80:260, 40:300, :3] = rng.integers(10, 95, size=(180, 260, 3), dtype=np.uint8)
    frame[80:260, 340:600, :3] = 175
    assert choose_clearance_side(frame, use_onnx=False) == 'd'
    assert choose_clearance_side(frame, prefer_alt='d', use_onnx=False) == 'a'

    class _FrameSess:
        def __init__(self, px: np.ndarray) -> None:
            self.px = px
            self.policies: list[LivePolicy] = []

        def latest_frame(self) -> Frame:
            return Frame(seq=1, captured=0.0, arrived=0.0, pixels=self.px)

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            return CapturedView(after_seq + 1, 16, 'image/jpeg', 'X==', 640, 360, InputSummary())

    rec = FlightRecorder((640, 360), sample_interval_sec=0.08)
    sess = _FrameSess(frame)
    task = ComplexTask(
        task_id='cx-slide', window={'id': 1, 'title': 'Game'}, goal='Climb stairs',
        mode_hint='game', controls=('w', 'a', 'd', 'shift', 'move_relative'), record_path='', max_rounds=4,
    )

    def _trigger_stuck_once() -> None:
        time.sleep(0.12)
        rec.stuck_event.set()

    threading.Thread(target=_trigger_stuck_once, daemon=True).start()
    _, fb = hold_live_policy_round(
        task, live_session=sess, flight=rec,
        policy=LivePolicy(move=['w', 'shift'], move_ms=1100),
        probe_rois=None, hold_sec=1.3, last_seq=0,
        auto_avoid=True,
    )
    assert len(fb.get('auto_slides') or []) == 1
    assert fb.get('interrupted_by') is None


def test_orb_landmark_graph_deduplicates_skips_dead_end_and_stops_on_boss_hud(tmp_path: Path) -> None:
    f_start = _make_rich_scene(101)
    f_dead = _make_rich_scene(202)
    f_mid = _make_rich_scene(303)
    f_boss = _make_rich_scene(404)
    # Yaw-shifted return to f_start (+50px horizontal shift) must match via ORB coherent inliers!
    f_start_shifted = _make_rich_scene(101, shift_x=50)
    inl, mdx, _mdy = match_orb_signatures(extract_orb_signature(f_start_shifted), extract_orb_signature(f_start))
    assert inl >= 25
    assert abs(mdx - 50.0) <= 10.0

    mem = VisualRouteMemory('OrbGame', store_dir=tmp_path)
    # Record a dead-end loop (start -> dead -> start) plus clean path (start -> mid -> boss).
    assert mem.record_transition(
        start_bgra=f_start, end_bgra=f_dead,
        policy=LivePolicy(move=['w'], move_ms=400, camera_dx=120),
        world_shift=0.12, forward_flow=0.10, stuck=False,
    ) is True
    # Repeated stuck/same-node observations at f_dead must NOT create duplicate nodes!
    assert mem.record_transition(
        start_bgra=f_dead, end_bgra=f_dead,
        policy=LivePolicy(move=['w'], move_ms=400),
        world_shift=0.10, forward_flow=0.10, stuck=False,
    ) is False
    assert mem.record_transition(
        start_bgra=f_start, end_bgra=f_mid,
        policy=LivePolicy(move=['w', 'shift'], move_ms=350, camera_dx=-50),
        world_shift=0.14, forward_flow=0.12, stuck=False,
    ) is True
    assert mem.record_transition(
        start_bgra=f_mid, end_bgra=f_boss,
        policy=LivePolicy(move=['w', 'shift'], move_ms=350),
        world_shift=0.14, forward_flow=0.12, stuck=False,
    ) is True
    mem.mark_goal_reached(f_boss)
    assert mem.node_count == 4
    assert mem.goal_count == 1

    # Reload from disk and verify yaw-shifted f_start matches and finds shortest 2-step path (skipping f_dead!).
    reloaded = VisualRouteMemory('OrbGame', store_dir=tmp_path)
    match = reloaded.match_frame(f_start_shifted)
    assert match is not None
    assert match['steps_remaining'] == 2
    assert match['inliers'] >= 20
    assert abs(match['align_dx_px'] - 50.0) <= 10.0

    # Replay stops immediately when verified boss_hp HUD bar appears on screen!
    boss_hud = f_mid.copy()
    boss_hud[25:43, 195:425, :3] = 20
    boss_hud[30:38, 200:420, :3] = [235, 235, 235]

    class _ReplaySess:
        def __init__(self) -> None:
            self.policies: list[LivePolicy] = []
            self.calls = 0

        def latest_frame(self) -> Frame:
            self.calls += 1
            return Frame(seq=self.calls, captured=0.0, arrived=0.0, pixels=boss_hud if self.calls >= 2 else f_start)

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

    task = ComplexTask(
        task_id='cx-replay', window={'id': 1, 'title': 'OrbGame'}, goal='Runback',
        mode_hint='game', controls=('w', 'shift', 'move_relative'), record_path='', max_rounds=4,
    )
    cal = CameraCalibrator('OrbGame', store_dir=tmp_path)
    rec = FlightRecorder((640, 360), sample_interval_sec=0.08)
    sess = _ReplaySess()
    res = reloaded.replay_from_match(
        task, match=match, live_session=sess, flight=rec, calibrator=cal,
        stop_bar_rois={'boss_hp': {'x': 200, 'y': 30, 'width': 220, 'height': 8}},
    )
    assert res['action'] == 'replay_route'
    assert res['stop_reason'] == 'combat_hud_appeared'
    assert sess.policies[0].camera_dx > 15  # auto-aligned from ORB median shift!
    assert sess.policies[-1].move == []


def test_bar_border_contrast_forward_stall_cooldown_and_pre_scan_pitch(tmp_path: Path) -> None:
    # 1. Sunlit rock rejected; real HUD bar with dark bottom backing accepted.
    rock = np.full((200, 400, 4), 190, dtype=np.uint8)
    rock[:, :, 3] = 255
    assert measure_bar_fill_and_validity(rock[41:47, 100:340], full_bgra=rock, bounds=(100, 41, 340, 47))[1] is False

    hud = np.full((200, 400, 4), 185, dtype=np.uint8)
    hud[47:54, 100:340, :3] = 55
    hud[41:47, 100:320, :3] = 235
    hud[:, :, 3] = 255
    assert measure_bar_fill_and_validity(hud[41:47, 100:340], full_bgra=hud, bounds=(100, 41, 340, 47))[1] is True

    # 2. Forward stall detects wall grinding even with camera pan jitter.
    base = np.zeros((180, 320, 4), dtype=np.uint8)
    base[:, :, 3] = 255
    for x in range(0, 320, 32):
        base[10:110, x : x + 14, :3] = 190
    shifted = np.roll(base, 5, axis=1)
    rec = FlightRecorder((320, 180), sample_interval_sec=0.08, stuck_motion_threshold=0.015, stuck_hold_sec=0.25)
    rec.reset_round(monitor_move=True, monitor_forward=True, move_duration_sec=5.0, grace_sec=0.05)
    for i in range(12):
        rec.record_frame(Frame(seq=i + 1, captured=i * 0.09, arrived=i * 0.09, pixels=base if (i % 2 == 0) else shifted))
        time.sleep(0.09)
    assert rec.is_stuck() is True
    assert any('no_fwd_progress' in ev for ev in rec.snapshot()[0]['events'])

    # 3. bar_below + switch_mode anti-double-consume cooldown floor + on_mode_exit cooldown.
    rule = LocalReflex(
        name='auto_heal', region=Box(x=40, y=310, width=140, height=8),
        trigger='bar_below', threshold=0.52, switch_mode='heal', cooldown_ms=450,
    )
    assert rule.cooldown_ms >= 3200
    watcher = LocalReflexWatcher((640, 360))
    watcher.configure([rule])
    low_hp = np.full((360, 640, 4), 25, dtype=np.uint8)
    low_hp[310:318, 40:96, :3] = 235
    hit1 = None
    for i in range(7):
        hit1 = hit1 or watcher.evaluate(low_hp, 10.0 + i * 0.02)
    assert hit1 is not None and hit1.switch_mode == 'heal'
    watcher.on_mode_exit('heal', 11.5)
    for i in range(8):
        assert watcher.evaluate(low_hp, 12.0 + i * 0.02) is None
    hit2 = None
    for i in range(7):
        hit2 = hit2 or watcher.evaluate(low_hp, 15.0 + i * 0.02)
    assert hit2 is not None and hit2.switch_mode == 'heal'

    # 4. Pre-scan pitch leveling + ComplexPlan contract checks.
    class _ScanSess:
        def __init__(self) -> None:
            self.policies: list[LivePolicy] = []
            self.seq = 0

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 1.0) -> CapturedView:
            self.seq = max(self.seq + 1, after_seq + 1)
            return CapturedView(self.seq, 16, 'image/jpeg', 'S==', 640, 360, InputSummary())

    cal = CameraCalibrator('ScanGame', store_dir=tmp_path)
    cal.calibrated_360 = True
    task = ComplexTask(
        task_id='cx-scan', window={'id': 1, 'title': 'ScanGame'}, goal='Survey',
        mode_hint='game', controls=('move_relative',), record_path='', max_rounds=4,
    )
    sess = _ScanSess()
    run_panorama_scan_360(task, live_session=sess, calibrator=cal, last_seq=0, pre_pitch_deg=25.0)
    assert sess.policies[0].camera_dy > 40

    p = ComplexPlan(status='continue', diagnosis='Test', route='live_policy', approach_target=[0.4, 0.5], policy=LivePolicy(move=['w']))
    assert p.approach_target == [0.4, 0.5]
