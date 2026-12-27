"""Unit tests for closed-loop camera calibration, 20Hz interact-prompt braking, spatial memory, and MCP freshness."""
from __future__ import annotations

import json
import os
import threading
import time
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from src.computer_use.complex_mcp import (
    ComplexPlan,
    ComplexTaskRunner,
    ComputerUseComplexStdioMcpServer,
)
from src.computer_use.complex_mcp.camera_calibration import CameraCalibrator
from src.computer_use.complex_mcp.live_hold import hold_live_policy_round
from src.computer_use.complex_mcp.task_state import ComplexTask
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.contracts import InputSummary, LivePolicy
from src.computer_use.realtime.flight_recorder import FlightRecorder
from src.computer_use.realtime.frame_metrics import measure_ui_prompt_score
from src.computer_use.realtime.session import CapturedView
from src.computer_use_settings import ComputerUseComplexSettings, ComputerUseSettings
from src.mcp.stdio_session_pool import StdioMcpSessionPool
from src.mcp.stdio_session_worker import StdioSessionKey


def test_camera_calibrator_ema_persistence_and_semantic_aim(tmp_path: Any) -> None:
    cal = CameraCalibrator('Phantom Blade Zero', store_dir=tmp_path)
    # Observe 150 counts shifting screen by 25% -> 600 counts/screen_x
    cal.observe_round(camera_dx=150, camera_dy=0, pan_shift_pct=25.0, tilt_shift_pct=0.0)
    assert cal.samples_x == 1
    assert 580.0 <= cal.counts_per_screen_x <= 630.0

    # Observe vertical tilt: +40 counts -> +20% tilt down -> 200 counts/screen_y (gentle alpha=0.25 -> ~155)
    cal.observe_round(camera_dx=0, camera_dy=40, pan_shift_pct=0.0, tilt_shift_pct=20.0)
    assert cal.samples_y == 1
    assert 145.0 <= cal.counts_per_screen_y <= 210.0

    # Stuck, moved (WASD parallax), non-overlapping large turns (|dx|>260), or sign-mismatched samples must be ignored.
    prev_x = cal.counts_per_screen_x
    cal.observe_round(camera_dx=200, camera_dy=0, pan_shift_pct=-20.0, tilt_shift_pct=0.0)
    cal.observe_round(camera_dx=200, camera_dy=0, pan_shift_pct=20.0, tilt_shift_pct=0.0, stuck=True)
    cal.observe_round(camera_dx=200, camera_dy=0, pan_shift_pct=10.0, tilt_shift_pct=0.0, moved=True)
    cal.observe_round(camera_dx=950, camera_dy=0, pan_shift_pct=22.0, tilt_shift_pct=0.0)
    assert cal.counts_per_screen_x == prev_x

    # Reload from disk preserves calibrated values.
    cal2 = CameraCalibrator('Phantom Blade Zero', store_dir=tmp_path)
    assert cal2.samples_x == 1
    assert cal2.counts_per_screen_x == pytest.approx(cal.counts_per_screen_x, abs=0.5)

    # look_at on left-top (0.2, 0.3) MUST resolve to negative dx and negative dy.
    p_left, meta_left = cal2.resolve_policy(LivePolicy(), look_at=[0.2, 0.3])
    assert p_left.camera_dx < 0 and p_left.camera_dy < 0
    assert meta_left and meta_left['camera']['mode'] == 'look_at'

    # look_at on right-bottom (0.85, 0.7) MUST resolve to positive dx and positive dy.
    p_right, _ = cal2.resolve_policy(LivePolicy(), look_at=[0.85, 0.7])
    assert p_right.camera_dx > 0 and p_right.camera_dy > 0

    # turn_deg [-90, 0] resolves to negative ~counts_per_90deg directly from counts_per_360.
    p_turn, meta_turn = cal2.resolve_policy(LivePolicy(), turn_deg=[-90.0, 0.0])
    assert p_turn.camera_dx == pytest.approx(-cal2.counts_per_90deg, abs=5.0)
    assert p_turn.camera_dy == 0
    assert meta_turn and meta_turn['camera']['mode'] == 'turn_deg'


def test_ui_prompt_detector_distinguishes_keycap_from_paper_money_and_brakes_fast() -> None:
    # Dark world scene with broad white paper-money patches at the bottom (should have low UI edge score).
    base_frame = np.full((360, 640, 4), 45, dtype=np.uint8)
    base_frame[260:350, 100:540, :3] = 200  # broad light-gray paper money on ground
    base_score = measure_ui_prompt_score(base_frame, (640, 360))
    assert base_score < 0.001

    # Draw a crisp keycap badge ([Space] / [E] style: pure white strokes inside dark badge box in center band).
    prompt_frame = base_frame.copy()
    prompt_frame[165:195, 290:350, :3] = 15  # dark UI badge backing
    # White border & letter strokes inside badge
    prompt_frame[169:173, 296:344, :3] = 248
    prompt_frame[187:191, 296:344, :3] = 248
    prompt_frame[173:187, 296:300, :3] = 248
    prompt_frame[173:187, 340:344, :3] = 248
    prompt_frame[175:185, 312:316, :3] = 248
    prompt_frame[175:185, 324:328, :3] = 248
    prompt_score = measure_ui_prompt_score(prompt_frame, (640, 360))
    assert prompt_score > base_score + 0.002

    rec = FlightRecorder((640, 360), sample_interval_sec=0.12)
    rec.reset_round(monitor_move=True, move_duration_sec=3.0, grace_sec=0.2, monitor_prompt=True)
    rec.record_frame(Frame(seq=1, captured=0.0, arrived=0.0, pixels=base_frame))
    assert rec.is_prompt_detected() is False

    time.sleep(0.06)
    rec.record_frame(Frame(seq=2, captured=0.06, arrived=0.06, pixels=prompt_frame))
    assert rec.is_prompt_detected() is False  # needs 2 consecutive frames
    time.sleep(0.06)
    rec.record_frame(Frame(seq=3, captured=0.12, arrived=0.12, pixels=prompt_frame))
    assert rec.is_prompt_detected() is True

    # Verify hold_live_policy_round brakes immediately on prompt detection.
    class _MiniSess:
        def __init__(self) -> None:
            self.policies: list[LivePolicy] = []
            self.seq = 0

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            self.seq += 1
            return CapturedView(self.seq, self.seq * 16, 'image/jpeg', 'X==', 640, 360, InputSummary())

    rec2 = FlightRecorder((640, 360), sample_interval_sec=0.12)
    sess = _MiniSess()
    task = ComplexTask(
        task_id='cx-prompt', window={'id': 7, 'title': 'Game'}, goal='Approach well',
        mode_hint='game', controls=('w', 'e'), record_path='', max_rounds=4,
    )

    def _fire_prompt() -> None:
        time.sleep(0.09)
        rec2.prompt_event.set()

    threading.Thread(target=_fire_prompt, daemon=True).start()
    t0 = time.monotonic()
    _, fb = hold_live_policy_round(
        task,
        live_session=sess,
        flight=rec2,
        policy=LivePolicy(move=['w'], move_ms=3000),
        probe_rois=None,
        hold_sec=4.0,
        last_seq=0,
        stop_on_prompt=True,
    )
    assert (time.monotonic() - t0) < 0.8
    assert fb['interrupted_by'] == 'interact_prompt_detected'
    assert fb['prompt_detected'] is True
    assert sess.policies[-1].move == []


def test_complex_plan_validates_semantic_camera_and_persists_landmark_memory() -> None:
    with pytest.raises(ValueError):
        ComplexPlan(status='continue', diagnosis='Both set', policy=LivePolicy(), look_at=[0.5, 0.5], turn_deg=[90.0, 0.0])
    with pytest.raises(ValueError):
        ComplexPlan(status='continue', diagnosis='Out of range', policy=LivePolicy(), look_at=[1.5, 0.5])

    class _FakeSvc:
        backend = object()
        windows = [{'id': 9, 'title': 'TestGame', 'app': 'test.exe', 'is_foreground': True}]

        def call(self, method: str, owner: str, args: dict[str, Any], cancel: Any) -> dict[str, Any]:
            if method == 'list_windows':
                return {'windows': list(self.windows)}
            if method == 'get_window_state':
                return {'observation_id': 'o1', 'width': 640, 'height': 360, 'screenshots': [{'mime_type': 'image/jpeg', 'base64_image': 'A=='}]}
            return {'activated': True}

        def actor_reference(self, owner: str, obs_state: dict[str, Any], cancel: Any) -> tuple[dict[str, Any], Any]:
            return self.windows[0], SimpleNamespace(image_width=640, image_height=360)

    class _Sess:
        policies: list[LivePolicy] = []

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.seq = 0

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

        def apply_policy(self, policy: LivePolicy) -> int:
            _Sess.policies.append(policy)
            return len(_Sess.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            self.seq += 1
            return CapturedView(self.seq, self.seq * 16, 'image/jpeg', 'B==', 640, 360, InputSummary())

    class _Coach:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self._plans = [
                ComplexPlan(
                    status='continue',
                    diagnosis='Aiming at circular well on left',
                    route='live_policy',
                    policy=LivePolicy(),
                    look_at=[0.25, 0.5],
                    memory_note='NW red-candle shrine is decoy; real well is east.',
                    review_after_sec=2,
                ),
                ComplexPlan(status='completed', diagnosis='Aligned', goal_evidence='Well centered'),
            ]

        def close(self) -> None:
            pass

        def plan_round(self, **kwargs: Any) -> ComplexPlan:
            self.calls.append(dict(kwargs))
            return self._plans.pop(0)

    _Sess.policies.clear()
    coach = _Coach()
    settings = ComputerUseSettings(complex=ComputerUseComplexSettings(max_rounds=5, verify_completion=False))
    runner = ComplexTaskRunner(
        service=_FakeSvc(),
        settings_loader=lambda: settings,
        session_factory=_Sess,
        coach_factory=lambda _cfg: coach,
    )
    server = ComputerUseComplexStdioMcpServer(runner=runner)
    try:
        res = json.loads(server.handle_line(json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'cu_complex_start', 'arguments': {'goal': 'Find well', 'window_hint': 'TestGame'}},
        })) or '{}')
        payload = json.loads(res['result']['content'][0]['text'])
        tid = payload['task_id']
        assert payload['server_pid'] == os.getpid()
        assert payload['code_stale'] is False

        for _ in range(40):
            st_res = json.loads(server.handle_line(json.dumps({
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'cu_complex_status', 'arguments': {'task_id': tid, 'include_image': False}},
            })) or '{}')
            st = json.loads(st_res['result']['content'][0]['text'])
            if st['state'] == 'completed':
                break
            time.sleep(0.08)
        assert st['state'] == 'completed'
        assert 'NW red-candle shrine is decoy' in st['landmark_notes'][0]
        assert any('NW red-candle shrine is decoy' in n for n in coach.calls[1].get('landmark_notes', []))
        # Resolved look_at=[0.25, 0.5] must send negative camera_dx to LiveGameSession!
        assert _Sess.policies[0].camera_dx < 0
    finally:
        runner.close_all()


def test_stdio_pool_recycles_session_when_local_module_source_changes(tmp_path: Any, monkeypatch: Any) -> None:
    pkg = tmp_path / 'src' / 'demo_mcp'
    pkg.mkdir(parents=True)
    mod_file = pkg / 'server.py'
    mod_file.write_text('VERSION = 1\n', encoding='utf-8')

    created: list[Any] = []

    class _FakePersistent:
        def __init__(self, key: Any, **kwargs: Any) -> None:
            self.key = key
            self.is_alive = True
            self.closed = False
            created.append(self)

        def close(self, *, join_timeout: float = 3.0) -> None:
            self.closed = True
            self.is_alive = False

    monkeypatch.setattr('src.mcp.stdio_session_pool.PersistentStdioSession', _FakePersistent)
    pool = StdioMcpSessionPool()
    key = StdioSessionKey(
        server_name='demo',
        command='python',
        args=('-m', 'src.demo_mcp'),
        cwd=str(tmp_path),
        env=(),
        elicitation_enabled=False,
    )
    s1, reused1 = pool._acquire(key, idle_timeout_seconds=60.0)
    assert reused1 is False
    s2, reused2 = pool._acquire(key, idle_timeout_seconds=60.0)
    assert reused2 is True and s2 is s1

    # Bump file mtime -> pool must recycle stale session and spawn a fresh one!
    os.utime(mod_file, (time.time() + 10.0, time.time() + 10.0))
    s3, reused3 = pool._acquire(key, idle_timeout_seconds=60.0)
    assert reused3 is False and s3 is not s1
    assert s1.closed is True


def test_encode_frame_jpeg_auto_lifts_dark_caves_only() -> None:
    import base64
    import io
    from PIL import Image
    from src.computer_use.realtime.session import encode_frame_jpeg

    def _decode_mean_luma(b64: str) -> float:
        arr = np.asarray(Image.open(io.BytesIO(base64.b64decode(b64))), dtype=np.float32)
        return float((0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]).mean() / 255.0)

    # Dark cave scene (luma ~0.09) must be visibly lifted for vision models (>= 0.25).
    dark_cave = np.full((180, 320, 4), 24, dtype=np.uint8)
    dark_cave[40:120, 100:220, :3] = [30, 34, 38]
    dark_b64, _, _ = encode_frame_jpeg(dark_cave, max_width=320, quality=80)
    assert _decode_mean_luma(dark_b64) >= 0.25

    # Pure black loading screen (luma ~0.004) must stay dark so Coach still detects loading/cutscenes.
    black_screen = np.full((180, 320, 4), 1, dtype=np.uint8)
    black_b64, _, _ = encode_frame_jpeg(black_screen, max_width=320, quality=80)
    assert _decode_mean_luma(black_b64) < 0.03

    # Dark cave with a mid-bright coffin/stone surface (~115) and a crisp white prompt glyph (~248):
    # soft shoulder must lift the cave without blowing the 115 surface into solid white 255.
    mixed_cave = np.full((180, 320, 4), 18, dtype=np.uint8)
    mixed_cave[30:90, 40:120, :3] = 115  # lit coffin / stone edge
    mixed_cave[100:115, 150:170, :3] = 248  # crisp white UI glyph
    mixed_b64, _, _ = encode_frame_jpeg(mixed_cave, max_width=320, quality=90)
    mixed_arr = np.asarray(Image.open(io.BytesIO(base64.b64decode(mixed_b64))), dtype=np.float32)
    coffin_luma = float(mixed_arr[45:75, 55:105].mean())
    glyph_luma = float(mixed_arr[103:112, 153:167].mean())
    assert coffin_luma < 238.0
    assert glyph_luma > coffin_luma + 8.0

    # Normal bright scene (luma ~0.50) must be untouched.
    bright_scene = np.full((180, 320, 4), 128, dtype=np.uint8)
    bright_b64, _, _ = encode_frame_jpeg(bright_scene, max_width=320, quality=80)
    assert abs(_decode_mean_luma(bright_b64) - 0.50) < 0.03


def test_turn_then_move_calibration_and_stagnant_circuit_breaker(tmp_path: Any) -> None:
    from src.computer_use.complex_mcp.live_hold import finalize_live_round_feedback

    cal = CameraCalibrator('PBZ-Test', store_dir=tmp_path)
    assert cal.samples_x == 0

    # Combined turn_then_move round with pure stationary turn_only_pan_pct must update samples_x!
    fb: dict[str, Any] = {'turn_only_pan_pct': 25.0, 'turn_only_tilt_pct': 0.0, 'pan_shift_pct': 30.0, 'world_shift': 0.08, 'stuck': False}
    turn_only, stagnant, stall_diag = finalize_live_round_feedback(
        resolved_policy=LivePolicy(move=['w'], move_ms=800, camera_dx=160, camera_ms=200),
        cam_meta={'mode': 'look_at'},
        calibrator=cal,
        feedback=fb,
        turn_only_rounds=0,
        stagnant_rounds=0,
    )
    assert cal.samples_x == 1
    assert turn_only == 0 and stagnant == 0 and stall_diag == ''

    # 6 consecutive stagnant locomotion rounds must trip the early pause circuit breaker.
    stagnant = 0
    stall_diag = ''
    for _ in range(6):
        fb_stuck: dict[str, Any] = {'pan_shift_pct': 0.0, 'tilt_shift_pct': 0.0, 'world_shift': 0.01, 'stuck': True}
        _, stagnant, stall_diag = finalize_live_round_feedback(
            resolved_policy=LivePolicy(move=['w'], move_ms=600),
            cam_meta=None,
            calibrator=cal,
            feedback=fb_stuck,
            turn_only_rounds=0,
            stagnant_rounds=stagnant,
        )
    assert stagnant == 6
    assert 'stalled for 6 consecutive rounds' in stall_diag


def test_runner_goal_update_clears_stale_landmarks_and_pending_hints() -> None:
    class _Svc:
        def call(self, method: str, owner: str, args: dict[str, Any], cancel: Any) -> dict[str, Any]:
            if method == 'list_windows':
                return {'windows': [{'id': 42, 'title': 'PBZ', 'app': 'PBZ.exe', 'is_foreground': True}]}
            return {}

    runner = ComplexTaskRunner(service=_Svc())
    task = ComplexTask(
        task_id='cx-existing',
        window={'id': 42, 'title': 'PBZ'},
        goal='Old goal',
        mode_hint='game',
        controls=('w', 'space'),
        record_path='',
        max_rounds=10,
        pending_hints=['stale old hint'],
        landmark_notes=['hallucinated pillar is ladder'],
    )
    runner._tasks[task.task_id] = task
    runner._active_task_id = task.task_id

    runner._tool_start({'goal': 'New corrected goal', 'window_hint': 'PBZ', 'restart': False})
    assert task.goal == 'New corrected goal'
    assert task.landmark_notes == []
    assert len(task.pending_hints) == 1
    assert 'Updated goal: New corrected goal' in task.pending_hints[0]


def test_360_turn_ruler_closure_and_move_steps_pace_ruler(tmp_path: Any) -> None:
    from PIL import Image
    from src.computer_use.complex_mcp.nav_ruler import draw_vision_ruler_overlay, estimate_forward_expansion

    cal = CameraCalibrator('PBZ-Ruler', store_dir=tmp_path)
    cal.apply_360_measurement(counts_per_360=2080.0, measured_cpx=820.0, confidence=0.65)
    assert cal.calibrated_360 is True
    assert cal.counts_per_360 == pytest.approx(2080.0, abs=1.0)
    assert cal.counts_per_90deg == pytest.approx(520.0, abs=1.0)
    # Indoor parallax cpx=820 must be clamped within realistic HFOV (<= 115/360 * 2080 = ~664.4).
    assert cal.counts_per_screen_x <= 665.0

    # Subsequent noisy indoor rounds must NEVER corrupt calibrated counts_per_360.
    cal.observe_round(camera_dx=200, camera_dy=0, pan_shift_pct=15.0, tilt_shift_pct=0.0)
    assert cal.counts_per_360 == pytest.approx(2080.0, abs=1.0)

    # 360 closure residual refines counts_per_360 gently (+10% overshoot -> reduces counts_per_360 slightly).
    err_deg = cal.observe_360_closure(total_dx=2080, closure_lag_pct=10.0, closure_corr=0.7)
    assert err_deg > 0
    assert cal.counts_per_360 < 2080.0

    # Semantic move_steps compiles to calibrated move_ms (sprint faster than walk).
    p_walk, meta_w = cal.resolve_policy(LivePolicy(move=['w']), move_steps=4.0)
    p_sprint, meta_s = cal.resolve_policy(LivePolicy(move=['w', 'shift']), move_steps=4.0)
    assert p_walk.move_ms == 2000 and p_sprint.move_ms == 1120
    assert meta_w and meta_w['move']['steps'] == 4.0
    assert meta_s and meta_s['move']['mode'] == 'sprint'

    # Move odometry calibrates sprint speed ratio and detects blocked vs clear movement.
    odo_clear = cal.observe_move_round(move=['w'], move_dur_sec=1.0, forward_flow=0.03, world_shift=0.08, stuck=False, requested_steps=2.0)
    odo_sprint = cal.observe_move_round(move=['w', 'shift'], move_dur_sec=1.0, forward_flow=0.06, world_shift=0.14, stuck=False, requested_steps=4.0)
    odo_stuck = cal.observe_move_round(move=['w'], move_dur_sec=1.0, forward_flow=0.0, world_shift=0.005, stuck=True, requested_steps=2.0)
    assert odo_clear and odo_clear['status'] == 'clear'
    assert odo_sprint and odo_sprint['status'] == 'clear'
    assert odo_stuck and odo_stuck['status'] == 'blocked_or_snagged'
    assert cal.ms_per_step_sprint < cal.ms_per_step_walk

    # Forward expansion detects outward radial shift (left goes left, right goes right) and rejects pure pan.
    rng = np.random.default_rng(7)
    base = rng.uniform(20, 220, size=(36, 64)).astype(np.float32)
    forward = base.copy()
    forward[:, :30] = base[:, 2:32]   # left half shifts left
    forward[:, 34:] = base[:, 32:62]  # right half shifts right
    panned = np.roll(base, -4, axis=1)  # pure right camera pan
    assert estimate_forward_expansion(base, forward) > 0.04
    assert estimate_forward_expansion(base, panned) < 0.01

    # Vision ruler overlay preserves image dimensions cleanly (both top X and left Y rulers).
    img = Image.new('RGB', (960, 540), (40, 45, 50))
    ruled = draw_vision_ruler_overlay(img, hfov_deg=85.0)
    assert ruled.size == (960, 540)


def test_player_hp_danger_early_wakeup_and_5hz_forward_flow() -> None:
    from src.computer_use.realtime.contracts import Box

    # Build two frames where player_hp white bar drops from 90% to 35%.
    full_hp = np.full((360, 640, 4), 25, dtype=np.uint8)
    full_hp[310:322, 40:220, :3] = 240  # ~90% of Box(x=40, y=310, width=200, height=12)
    low_hp = np.full((360, 640, 4), 25, dtype=np.uint8)
    low_hp[310:322, 40:110, :3] = 240   # ~35%

    rec = FlightRecorder((640, 360), sample_interval_sec=0.08)
    hp_box = Box(x=40, y=310, width=200, height=12)
    rec.reset_round({'player_hp': hp_box}, monitor_move=False)
    rec.record_frame(Frame(seq=1, captured=0.0, arrived=0.0, pixels=full_hp))
    assert rec.danger_reason() == ''
    time.sleep(0.09)
    rec.record_frame(Frame(seq=2, captured=0.09, arrived=0.09, pixels=low_hp))
    assert 'player_hp_danger:player_hp' in rec.danger_reason()

    # Verify hold_live_policy_round wakes immediately on danger WITHOUT cancelling active combat reflexes.
    class _CombatSess:
        def __init__(self) -> None:
            self.policies: list[LivePolicy] = []

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            return CapturedView(after_seq + 1, 16, 'image/jpeg', 'X==', 640, 360, InputSummary())

    task = ComplexTask(
        task_id='cx-boss', window={'id': 1, 'title': 'PBZ'}, goal='Fight boss',
        mode_hint='game', controls=('w', 'r', 'mouse_left'), record_path='', max_rounds=4,
    )

    rec2 = FlightRecorder((640, 360), sample_interval_sec=0.08)
    sess2 = _CombatSess()

    def _trigger_danger() -> None:
        time.sleep(0.08)
        with rec2._lock:
            rec2._danger_reason = 'player_hp_danger:player_hp(0.90->0.35)'
            rec2.danger_event.set()

    threading.Thread(target=_trigger_danger, daemon=True).start()
    t1 = time.monotonic()
    _, fb2 = hold_live_policy_round(
        task,
        live_session=sess2,
        flight=rec2,
        policy=LivePolicy(move=['w'], repeat=True),
        probe_rois={'player_hp': hp_box},
        hold_sec=8.0,
        last_seq=0,
    )
    assert (time.monotonic() - t1) < 1.0
    assert fb2['interrupted_by'] == 'player_hp_danger'
    assert 'player_hp_danger' in fb2['danger_reason']
    # Must NOT have overwritten active combat policy with an empty LivePolicy!
    assert len(sess2.policies) == 1

    # Verify 5Hz frame-by-frame forward_flow accumulates across sequential expanding frames.
    rec3 = FlightRecorder((640, 360), sample_interval_sec=0.08)
    rec3.reset_round(monitor_move=True, move_duration_sec=3.0, grace_sec=0.0)
    rng = np.random.default_rng(11)
    f_a = rng.integers(20, 220, size=(360, 640, 4), dtype=np.uint8)
    f_b = f_a.copy()
    f_b[:, :300, :] = f_a[:, 20:320, :]
    f_b[:, 340:, :] = f_a[:, 320:620, :]
    rec3.record_frame(Frame(seq=1, captured=0.0, arrived=0.0, pixels=f_a))
    time.sleep(0.09)
    rec3.record_frame(Frame(seq=2, captured=0.09, arrived=0.09, pixels=f_b))
    snap, _ = rec3.snapshot()
    assert snap['forward_flow'] > 0.02


def test_panorama_scan_360_captures_four_cardinal_views_and_restores_front() -> None:
    from src.computer_use.complex_mcp.panorama_scan import run_panorama_scan_360

    class _ScanSess:
        def __init__(self) -> None:
            self.policies: list[LivePolicy] = []
            self.seq = 0

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            self.seq += 1
            return CapturedView(self.seq, self.seq * 20, 'image/jpeg', f'IMG{self.seq}==', 640, 360, InputSummary())

    cal = CameraCalibrator('ScanGame', counts_per_screen_x=750.0)
    sess = _ScanSess()
    task = ComplexTask(
        task_id='cx-scan',
        window={'id': 11, 'title': 'ScanGame'},
        goal='Survey room',
        mode_hint='game',
        controls=('w', 'a', 's', 'd'),
        record_path='',
        max_rounds=5,
    )
    last_seq, kfs, fb = run_panorama_scan_360(task, live_session=sess, calibrator=cal, last_seq=0)
    assert last_seq == 5
    assert [kf.reason for kf in kfs] == ['scan_front_0deg', 'scan_right_p90deg', 'scan_back_180deg', 'scan_left_m90deg']
    assert fb['action'] == 'scan_360'
    assert fb['heading_restored_to'] == 'FRONT (0 deg)'
    # 1 initial freeze + 4 clockwise 90-degree turns = 5 applied policies.
    assert len(sess.policies) == 5
    assert all(p.camera_dx > 0 for p in sess.policies[1:])
