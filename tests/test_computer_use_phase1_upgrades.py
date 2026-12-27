"""Unit tests for Phase 1 general-purpose Computer Use capabilities."""
from __future__ import annotations

import json
from pathlib import Path
import time
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from src.computer_use.complex_mcp import ComplexPlan, ComplexTaskRunner, ComputerUseComplexStdioMcpServer
from src.computer_use.complex_mcp.camera_calibration import CameraCalibrator
from src.computer_use.complex_mcp.live_hold import hold_live_policy_round
from src.computer_use.complex_mcp.task_state import ComplexTask
from src.computer_use.complex_mcp.window_lease import WindowLease
from src.computer_use.complex_mcp.window_profile import WindowProfileStore
from src.computer_use.fast_actor.contracts import GoalCheckResult
from src.computer_use.realtime.capture import Frame
from src.computer_use.realtime.contracts import Box, InputSummary, LivePolicy, LocalReflex, SubPolicy, TimedAction
from src.computer_use.realtime.flash_detector import GridFlashTracker, flash_color_mask, measure_bar_fill_and_validity
from src.computer_use.realtime.flight_recorder import FlightRecorder
from src.computer_use.realtime.local_reflex import LocalReflexWatcher
from src.computer_use.realtime.session import CapturedView
from src.computer_use_settings import ComputerUseComplexSettings, ComputerUseSettings


def test_grid_flash_detector_triggers_localized_blue_glint_and_rejects_static_ambient() -> None:
    roi_box = Box(x=100, y=80, width=480, height=300)
    watcher = LocalReflexWatcher((640, 480))
    watcher.configure([
        LocalReflex(
            name='parry_blue',
            region=roi_box,
            trigger='blue_flash',
            threshold=0.14,
            control='mouse_right',
            cooldown_ms=300,
        ),
        LocalReflex(
            name='dodge_red',
            region=roi_box,
            trigger='red_flash',
            threshold=0.14,
            control='shift',
            cooldown_ms=300,
        ),
    ])

    # Static ambient frame with constant red strings on the left edge (small area) -> EMA absorbs it.
    base = np.full((480, 640, 4), 40, dtype=np.uint8)
    base[120:180, 120:155, :3] = [10, 15, 225]  # static red strings (BGR)
    t = 1.0
    for _ in range(15):
        hit = watcher.evaluate(base, t)
        assert hit is None
        t += 0.05

    # Sudden localized cyan-blue weapon parry glint (~44x44px inside 480x300 ROI = only ~1.3% global ratio!)
    blue_frame = base.copy()
    blue_frame[200:244, 320:364, :3] = [245, 215, 130]  # bright cyan-blue glint (BGR)
    mask = flash_color_mask(blue_frame[80:380:2, 100:580:2], 'blue_flash')
    assert float(mask.mean()) < 0.05  # global ratio alone would have failed threshold=0.14!
    hit = watcher.evaluate(blue_frame, t + 0.05)
    assert hit is not None
    assert hit.trigger == 'blue_flash'
    assert hit.control == 'mouse_right'


def test_hud_bar_validation_blocks_false_danger_and_gates_combat_reflexes() -> None:
    hp_box = Box(x=40, y=310, width=140, height=8)
    boss_box = Box(x=200, y=30, width=200, height=8)
    arena_box = Box(x=100, y=80, width=400, height=240)

    # 1. Scattered bright rock pixels (right half only, not left-anchored) must NOT look like a HUD bar.
    rock = np.full((360, 640, 4), 25, dtype=np.uint8)
    rock[310:318, 120:175, :3] = 220  # bright rock patch on right side of ROI
    fill, is_bar = measure_bar_fill_and_validity(rock[310:318, 40:180])
    assert fill > 0.30
    assert is_bar is False

    # FlightRecorder must NOT raise player_hp_danger when transitioning from scattered rock to dark rock.
    rec = FlightRecorder((640, 360), sample_interval_sec=0.08)
    rec.reset_round({'player_hp': hp_box})
    rec.record_frame(Frame(seq=1, captured=0.0, arrived=0.0, pixels=rock))
    time.sleep(0.09)
    dark = np.full((360, 640, 4), 20, dtype=np.uint8)
    rec.record_frame(Frame(seq=2, captured=0.1, arrived=0.1, pixels=dark))
    assert rec.danger_reason() == ''
    assert 'player_hp' not in rec.verified_bar_names()

    # 2. Explicit probe_rois={} clears stale combat ROIs cleanly!
    rec.reset_round({})
    assert rec._probe_rois == {}

    # 3. active_when_bar_region mutes reflexes when boss HUD is absent and instant-arms when boss HUD appears.
    watcher = LocalReflexWatcher((640, 360))
    watcher.configure([
        LocalReflex(
            name='gated_dodge',
            region=arena_box,
            trigger='red_flash',
            threshold=0.10,
            control='shift',
            active_when_bar_region=boss_box,
        ),
    ])
    no_boss = np.full((360, 640, 4), 30, dtype=np.uint8)
    # Warm up without boss bar
    assert watcher.evaluate(no_boss, 1.0) is None
    red_no_boss = no_boss.copy()
    red_no_boss[120:260, 150:420, :3] = [10, 10, 235]
    assert watcher.evaluate(red_no_boss, 1.05) is None  # muted because boss bar absent!

    # Now boss bar appears -> arm + red flash triggers immediately!
    with_boss = no_boss.copy()
    with_boss[30:38, 200:390, :3] = [230, 230, 230]  # white left-anchored boss bar
    assert watcher.evaluate(with_boss, 1.10) is None
    red_with_boss = with_boss.copy()
    red_with_boss[120:260, 150:420, :3] = [10, 10, 235]
    hit = watcher.evaluate(red_with_boss, 1.15)
    assert hit is not None and hit.control == 'shift'


def test_subpolicy_duration_floor_and_actions_done_return() -> None:
    heal_sub = SubPolicy(
        actions=[
            TimedAction(control='shift', at_ms=0, duration_ms=100),
            TimedAction(control='r', at_ms=220, duration_ms=120),
        ],
        repeat=False,
        duration_ms=500,  # Coach mistakenly requested 500ms; auto-floored to >= 340 + 450 = 790ms!
    )
    assert heal_sub.action_chain_ms() == 340
    assert heal_sub.duration_ms is not None and heal_sub.duration_ms >= 790

    done_sub = SubPolicy(
        actions=[TimedAction(control='r', at_ms=0, duration_ms=120)],
        repeat=False,
        min_duration_ms=900,
        return_when='actions_done',
    )
    watcher = LocalReflexWatcher((640, 360))
    frame = np.zeros((360, 640, 4), dtype=np.uint8)
    assert watcher.check_mode_return(done_sub, frame, now=1.5, entered_at=1.0) is None
    assert watcher.check_mode_return(done_sub, frame, now=2.0, entered_at=1.0) == 'actions_done'


def test_window_profile_playbook_resume_and_defensive_wait_stance(tmp_path: Path) -> None:
    # 1. WindowProfileStore persistence & cache-stable formatting.
    store = WindowProfileStore('TestGame', store_dir=tmp_path)
    assert store.merge_profile(
        controls_map={'heal': 'r', 'parry': 'mouse_right'},
        hud_rois={'player_hp': {'x': 85, 'y': 470, 'width': 138, 'height': 5}},
        notes=['Never dodge off stairwell lip'],
    )
    reloaded = WindowProfileStore('TestGame', store_dir=tmp_path)
    block = reloaded.format_prompt_block()
    assert 'heal=r' in block and 'player_hp' in block and 'Never dodge off stairwell lip' in block

    # 2. CameraCalibrator enforces sprint > walk monotonicity and ignores high-pan noisy moves.
    cal = CameraCalibrator('TestGame', store_dir=tmp_path)
    cal.observe_move_round(move=['w'], move_dur_sec=1.0, forward_flow=0.06, world_shift=0.1, stuck=False)
    assert cal.flow_rate_walk == pytest.approx(0.06, abs=1e-3)
    # Slow obstructed sprint must NOT invert flow_rate_sprint < flow_rate_walk!
    cal.observe_move_round(move=['w', 'shift'], move_dur_sec=1.0, forward_flow=0.04, world_shift=0.1, stuck=False)
    assert cal.flow_rate_sprint == 0.0
    # High-pan sprint must be ignored too.
    cal.observe_move_round(move=['w', 'shift'], move_dur_sec=1.0, forward_flow=0.12, world_shift=0.1, stuck=False, abs_pan_pct=35.0)
    assert cal.flow_rate_sprint == 0.0
    # Clean fast sprint is accepted!
    cal.observe_move_round(move=['w', 'shift'], move_dur_sec=1.0, forward_flow=0.10, world_shift=0.1, stuck=False, abs_pan_pct=5.0)
    assert cal.flow_rate_sprint > cal.flow_rate_walk

    # 3. WindowLease cleans up tmp file if os.replace fails.
    lease = WindowLease('999', owner='test', task_id='t1', lease_dir=tmp_path)
    lease.claim()
    assert list(tmp_path.glob('*.tmp')) == []
    lease.release()

    # 4. hold_live_policy_round applies defensive hold on wait_stance='defensive' and forwards empty probe_rois={}.
    class _Sess:
        def __init__(self) -> None:
            self.policies: list[LivePolicy] = []

        def apply_policy(self, policy: LivePolicy) -> int:
            self.policies.append(policy)
            return len(self.policies)

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            return CapturedView(after_seq + 1, 16, 'image/jpeg', 'X==', 640, 360, InputSummary())

    rec = FlightRecorder((640, 360), sample_interval_sec=0.08)
    rec.set_probe_rois({'player_hp': Box(x=10, y=10, width=100, height=8)})
    sess = _Sess()
    task = ComplexTask(
        task_id='cx-def', window={'id': 1, 'title': 'TestGame'}, goal='Fight',
        mode_hint='game', controls=('w', 'r'), record_path='', max_rounds=4,
    )
    _, fb = hold_live_policy_round(
        task, live_session=sess, flight=rec,
        policy=LivePolicy(move=['w'], repeat=True),
        probe_rois={}, hold_sec=0.18, last_seq=0, on_wait_stance='defensive',
    )
    assert rec._probe_rois == {}
    assert len(sess.policies) == 2
    assert sess.policies[-1].move == [] and sess.policies[-1].keep_reflexes is True


def test_playbook_persists_across_rounds_and_max_rounds_resume() -> None:
    class _Svc:
        backend = object()
        windows = [{'id': 7, 'title': 'PlaybookGame', 'app': 'game.exe', 'is_foreground': True}]

        def call(self, method: str, owner: str, args: dict[str, Any], cancel: Any) -> dict[str, Any]:
            if method == 'list_windows':
                return {'windows': list(self.windows)}
            if method == 'get_window_state':
                return {'width': 640, 'height': 360, 'screenshots': [{'mime_type': 'image/jpeg', 'base64_image': 'J=='}]}
            return {'activated': True}

        def actor_reference(self, owner: str, obs_state: dict[str, Any], cancel: Any) -> tuple[dict[str, Any], Any]:
            return self.windows[0], SimpleNamespace(image_width=640, image_height=360)

    class _FakeSess:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.seq = 0

        def start(self) -> None:
            pass

        def close(self) -> None:
            pass

        def apply_policy(self, policy: LivePolicy) -> int:
            return 1

        def wait_for_frame(self, after_seq: int = 0, timeout_sec: float = 2.0) -> CapturedView:
            self.seq = max(self.seq + 1, after_seq + 1)
            return CapturedView(self.seq, 16, 'image/jpeg', 'F==', 640, 360, InputSummary())

    class _Coach:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def close(self) -> None:
            pass

        def plan_round(self, **kwargs: Any) -> ComplexPlan:
            self.calls.append(dict(kwargs))
            if len(self.calls) >= 3:
                return ComplexPlan(status='completed', diagnosis='Done', goal_evidence='Cleared')
            return ComplexPlan(
                status='continue', diagnosis=f'Round {len(self.calls)}', route='live_policy',
                policy=LivePolicy(move=['w'], move_ms=80), review_after_sec=2,
            )

        def verify_goal(self, **kwargs: Any) -> GoalCheckResult:
            return GoalCheckResult(achieved=True, reason='OK')

    coach = _Coach()
    cfg = ComputerUseSettings(complex=ComputerUseComplexSettings(max_rounds=2, verify_completion=False))
    runner = ComplexTaskRunner(
        service=_Svc(), settings_loader=lambda: cfg, session_factory=_FakeSess, coach_factory=lambda _c: coach,
    )
    server = ComputerUseComplexStdioMcpServer(runner=runner)
    long_playbook = ('PERSISTENT_BOSS_ROI={"x":85,"y":470,"width":138,"height":5} ' + ('RULE ' * 40)).strip()
    try:
        res1 = json.loads(server.handle_line(json.dumps({
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
            'params': {'name': 'cu_complex_start', 'arguments': {
                'goal': 'Beat Boss', 'window_hint': 'PlaybookGame', 'playbook': long_playbook,
            }},
        })) or '{}')
        tid = json.loads(res1['result']['content'][0]['text'])['task_id']
        for _ in range(50):
            st_raw = json.loads(server.handle_line(json.dumps({
                'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                'params': {'name': 'cu_complex_status', 'arguments': {'task_id': tid, 'include_image': False}},
            })) or '{}')
            st = json.loads(st_raw['result']['content'][0]['text'])
            if st['state'] == 'stopped':
                break
            time.sleep(0.08)
        assert st['state'] == 'stopped'
        assert len(coach.calls) == 2
        assert coach.calls[0]['persistent_brief'] == long_playbook
        assert coach.calls[1]['persistent_brief'] == long_playbook

        # Resume with restart=False -> preserves task_id, persistent_brief, and extends max_rounds!
        res2 = json.loads(server.handle_line(json.dumps({
            'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
            'params': {'name': 'cu_complex_start', 'arguments': {
                'goal': 'Beat Boss', 'window_hint': 'PlaybookGame', 'restart': False,
            }},
        })) or '{}')
        resumed = json.loads(res2['result']['content'][0]['text'])
        assert resumed['action'] == 'resumed' and resumed['task_id'] == tid
        for _ in range(50):
            st_raw = json.loads(server.handle_line(json.dumps({
                'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                'params': {'name': 'cu_complex_status', 'arguments': {'task_id': tid, 'include_image': False}},
            })) or '{}')
            st = json.loads(st_raw['result']['content'][0]['text'])
            if st['state'] == 'completed':
                break
            time.sleep(0.08)
        assert st['state'] == 'completed'
        assert coach.calls[2]['persistent_brief'] == long_playbook
    finally:
        runner.close_all()
