"""General-purpose 3D/2D fluent navigation tests (stillness flow, camera detour, track travel, fuzzy graph)."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.fast_actor.route_memory import RouteMemory, RouteView
from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.policy import Box, Signal, Tuning
from tests.test_computer_use_live_cadence import scheduler_fixture


def test_rolling_stillness_survives_single_frame_noise_spike_and_reports_sector_flow():
    t = [0.0]
    observer = CombatTelemetryAnalyzer(clock=lambda: t[0])
    rng = np.random.default_rng(7)
    base = rng.integers(0, 256, (54, 96, 3), dtype=np.uint8)
    for i in range(25):
        t[0] = i * 0.03
        frame = base.copy()
        if i == 10:
            # Single-frame rain/particle/camera-bob spike must NOT reset rolling stillness window.
            frame = cv2.warpAffine(base, np.float32([[1, 0, 2.0], [0, 1, 0]]), (96, 54))
        reading = observer.observe_frame(frame, moving=True)
    assert reading.stuck is True
    assert reading.sector_flow_px is not None
    assert len(reading.sector_flow_px) == 3
    assert max(reading.sector_flow_px) < 0.35


def test_stillness_yaw_turns_camera_and_defers_refresh_until_detour_completes():
    writer, events, tick = scheduler_fixture()
    turns = []
    writer.device.relative = lambda dx, dy: turns.append((dx, dy))

    with pytest.raises(ValueError, match='stillness_yaw'):
        Drive(view='pan', keys=['w'], stillness_yaw=1200)
    drive = Drive(
        view='pan', keys=['w'], travel=True,
        on_stillness=dict(steps=[dict(control='s', duration_ms=300)]),
        stillness_yaw=1400,
    )
    with pytest.raises(ComputerUseError, match='authorized'):
        drive.authorize(NS(controls=['w', 's']))
    drive.authorize(NS(controls=['w', 's', 'move_relative']))
    assert 'stillness_yaw' not in live_tool(['w', 's'])['parameters']['properties']['drive']['properties']
    assert 'stillness_yaw' in live_tool(['w', 's', 'move_relative'])['parameters']['properties']['drive']['properties']

    writer.pending = 1, drive
    tick(1.0)
    match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
        offset=None, stuck=True, sector_flow_px=(0.1, 0.05, 0.9),
    )

    def push(ts, m=match):
        writer.clock = lambda: ts
        sig = Signal(revision=1, seq=round(ts * 1000), captured=ts, arrived=ts, since=1.0, streak=2, match=m, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    # Hit wall at t=1.60 -> stops 'w', starts 's' + 450ms yaw turn, defers urgent refresh until t=2.05.
    push(1.60)
    assert ('w', False) in events and ('s', True) in events
    assert writer.visual.urgent is False
    assert writer.awaiting_feedback_frame(1.80) is True
    assert writer.state_snapshot()['sector_flow_px'] == [0.1, 0.05, 0.9]
    assert writer.state_snapshot()['last_stillness']['yaw'] == 1400

    # Step through the 450ms turn at 50ms intervals.
    for step_t in (1.65, 1.70, 1.75, 1.80, 1.85, 1.90, 1.95, 2.00, 2.04):
        push(step_t, replace(match, stuck=False))
    assert sum(dx for dx, _ in turns) > 550
    assert writer.visual.urgent is False

    # After 450ms detour finishes (t=2.06), urgent refresh fires on the new post-turn view.
    push(2.06, replace(match, stuck=False))
    assert writer.visual.urgent is True
    assert any(ev['kind'] == 'stillness' for ev in writer.visual.pending())


def test_track_travel_does_not_brake_on_initial_large_arch_and_wakes_on_real_arrival():
    writer, events, tick = scheduler_fixture()
    drive = Drive(
        view='track', keys=['w'], travel=True,
        target=Box(x=100, y=80, width=140, height=160),
    )
    writer.pending = 1, drive
    tick(1.0)

    def push(ts, scale_ratio, box_h=0.30, offset_y=0.25):
        writer.clock = lambda: ts
        m = DriveMatch(
            score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
            offset=0.02, offset_y=offset_y, box_norm=(0.4, 0.4, 0.25, box_h),
            scale_ratio=scale_ratio,
        )
        sig = Signal(revision=1, seq=round(ts * 1000), captured=ts, arrived=ts, since=1.0, streak=2, match=m, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    # Large doorway box (box_h=0.30, near_feet=0.25) with scale_ratio=1.05 must NOT brake immediately.
    push(1.05, scale_ratio=1.05)
    assert 'w' in writer.down
    assert writer.state_snapshot()['arrived'] is False

    # Genuine visual growth (scale_ratio >= 1.65) brakes 'w' and publishes urgent arrived refresh.
    push(1.20, scale_ratio=1.70)
    assert 'w' not in writer.down
    assert writer.state_snapshot()['arrived'] is True
    assert writer.state_snapshot()['travel'] == 'arrived'
    assert writer.visual.urgent is True
    assert any(ev['kind'] == 'arrived' for ev in writer.visual.pending())

    # A smaller detection on the next image must not restart a completed approach.
    push(1.24, scale_ratio=1.02)
    assert 'w' not in writer.down
    assert writer.state_snapshot()['arrived'] and writer.aim_disabled
    assert sum(ev['kind'] == 'arrived' for ev in writer.visual.pending()) == 1
    writer.pending = 2, Drive(view='pan', travel=True, keys=['w'])
    writer.clock = lambda: 1.32
    tick(1.32, generation=2)
    assert 'w' in writer.down
    assert not writer.state_snapshot()['arrived'] and not writer.aim_disabled


def test_fuzzy_landmark_graph_matches_drifted_names_and_exports_known_places():
    mem = RouteMemory()
    rng = np.random.default_rng(11)
    img_a = rng.integers(0, 256, (180, 320, 3), dtype=np.uint8)
    img_b = rng.integers(0, 256, (180, 320, 3), dtype=np.uint8)
    rv_a = RouteView.capture(img_a, {'movement_ms': [('w', 0, 1200)], 'relative_counts': (120, 0)})
    rv_b = RouteView.capture(img_b, {'movement_ms': [('w', 0, 1200)], 'relative_counts': (0, 0)})

    assert mem.record(rv_a, rv_b, dict(
        measuring=False, live=True, input_at=2, after=2, effect='crossed', credited=True,
        from_place='红绸街下行石坡', place='红绸街双锣牌楼前', evidence='沿红绸街下坡到双锣牌楼',
        controls=('w',), attribution='agent',
    ))
    assert mem.record(rv_a, rv_b, dict(
        measuring=False, live=True, input_at=3, after=3, effect='crossed', credited=True,
        from_place='红绸街双锣牌楼前', place='雨院石坪', evidence='穿牌楼入雨院',
        controls=('w',), attribution='agent',
    ))
    assert '红绸街下行石坡' in mem.known_places()
    assert '雨院石坪' in mem.known_places()

    # Slightly drifted verifier name ('红绸街石坡') should fuzzy-match '红绸街下行石坡' and return 2-hop BFS!
    guidance = mem.path_guidance('红绸街石坡')
    assert guidance is not None
    assert guidance['matched_place'] == '红绸街下行石坡'
    assert guidance['path'] == ['红绸街下行石坡', '红绸街双锣牌楼前', '雨院石坪']
    assert guidance['next_hop']['to_place'] == '红绸街双锣牌楼前'


def test_tracking_lost_during_travel_never_fires_false_arrived():
    writer, events, tick = scheduler_fixture()
    drive = Drive(view='track', keys=['w'], travel=True, target=Box(x=100, y=80, width=80, height=80))
    writer.pending = 1, drive
    tick(1.0)
    lost_match = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None)
    for ts in (1.1, 1.5, 2.0, 2.1):
        writer.clock = lambda t=ts: t
        sig = Signal(revision=1, seq=round(ts * 1000), captured=ts, arrived=ts, since=1.0, streak=2, match=lost_match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)
    kinds = [ev['kind'] for ev in writer.visual.pending()]
    assert 'tracking_lost' in kinds
    assert 'arrived' not in kinds
    assert writer.state_snapshot()['arrived'] is False


def test_travel_track_caps_cumulative_yaw_to_prevent_360_drift_spin():
    writer, events, tick = scheduler_fixture()
    turns = []
    writer.device.relative = lambda dx, dy: turns.append(dx)
    drive = Drive(view='track', keys=['w'], travel=True, target=Box(x=100, y=80, width=80, height=80))
    writer.pending = 1, drive
    tick(1.0)
    # Simulate a tracker drifting continuously to the left (offset=-0.35).
    drift_match = DriveMatch(
        score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1,
        offset=-0.35, offset_y=0.0, box_norm=(0.15, 0.3, 0.1, 0.1), scale_ratio=1.0,
    )
    for step in range(40):
        ts = 1.05 + step * 0.05
        writer.clock = lambda t=ts: t
        sig = Signal(revision=1, seq=round(ts * 1000), captured=ts, arrived=ts, since=1.0, streak=2, match=drift_match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)
    assert abs(sum(turns)) < 900
    assert writer.aim_disabled is True
    assert any(ev['kind'] == 'tracking_diverged' for ev in writer.visual.pending())


def test_journal_persists_panorama_counts_per_revolution_and_reports_90deg(tmp_path):
    from src.computer_use.fast_actor.learning.archive import Archive
    from src.computer_use.fast_actor.learning.strategy import Strategy

    arch = Archive(tmp_path / 'profile.json', 'app_test')
    st = Strategy()
    st.counts_per_revolution = 2080
    arch.save(st)

    restored = Strategy()
    arch.restore(restored)
    assert restored.counts_per_revolution == 2080

    writer, events, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True)
    tick(1.0)
    m = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, counts_per_revolution=2080)
    writer.clock = lambda: 1.05
    writer.tick(Signal(revision=1, seq=1050, captured=1.05, arrived=1.05, since=1.0, streak=2, match=m, controls=()),
                1, Tuning(), lambda: False)
    snap = writer.state_snapshot()
    assert snap['counts_per_revolution'] == 2080
    assert snap['counts_per_90deg'] == 520


def test_non_combat_live_tool_omits_combat_only_schemas_while_preserving_entry():
    controls = ['w', 'a', 's', 'd', 'shift', 'move_relative', 'mouse_left', 'mouse_right']
    combat = live_tool(controls, records=1, saved_cues=True, learning=True, meter=True, signals=(1,), in_combat=True)
    nav = live_tool(controls, records=1, saved_cues=True, learning=True, meter=True, signals=(1,), in_combat=False)
    assert 'guard' in combat['parameters']['properties']
    assert 'move_counters' not in nav['parameters']['properties']
    assert 'on_no_depletion' not in nav['parameters']['properties']['drive']['properties']
    # The current entry contract lets traversal arm a guard before combat begins.
    assert nav['parameters']['properties']['guard'] == combat['parameters']['properties']['guard']
    assert 'recall' in nav['parameters']['properties']
    assert 'arm_now' in nav['parameters']['properties']
    assert 'on_gauge' in nav['parameters']['properties']['drive']['properties']


def test_flat_wall_tiny_camera_drift_triggers_stillness():
    t = [0.0]
    observer = CombatTelemetryAnalyzer(clock=lambda: t[0])
    rng = np.random.default_rng(19)
    wall = rng.integers(0, 256, (54, 96, 3), dtype=np.uint8)
    # Simulate tiny uniform flat-wall camera drift (~0.45 px over 0.48s = 0.028 px/frame, zero depth parallax).
    for i in range(18):
        t[0] = i * 0.03
        frame = cv2.warpAffine(wall, np.float32([[1, 0, i * 0.028], [0, 1, 0]]), (96, 54))
        reading = observer.observe_frame(frame, moving=True)
    assert reading.stuck is True


def test_stillness_resume_glides_forward_once_after_detour_and_hard_stops_on_second_wall():
    writer, events, tick = scheduler_fixture()
    writer.device.relative = lambda dx, dy: None
    with pytest.raises(ValueError, match='stillness_resume'):
        Drive(view='pan', keys=['w'], travel=True, stillness_resume=True)

    drive = Drive(
        view='pan', keys=['w'], travel=True,
        on_stillness=dict(steps=[dict(control='s', duration_ms=300)]),
        stillness_yaw=1200,
        stillness_resume=True,
    )
    writer.pending = 1, drive
    tick(1.0)
    stuck_m = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, stuck=True)
    clear_m = replace(stuck_m, stuck=False)

    def push(ts, m):
        writer.clock = lambda: ts
        sig = Signal(revision=1, seq=round(ts * 1000), captured=ts, arrived=ts, since=1.0, streak=2, match=m, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    # First wall hit at t=1.60 -> stops 'w', starts 's' + 450ms yaw turn.
    push(1.60, stuck_m)
    assert 'w' not in writer.down and 's' in writer.down
    for ts in (1.70, 1.85, 1.95):
        push(ts, clear_m)
    assert 'w' not in writer.down

    # At t=2.06 (detour+turn done), urgent refresh fires AND 'w' automatically resumes once!
    push(2.06, clear_m)
    assert writer.visual.urgent is True
    assert 'w' in writer.down
    assert writer.travel.resumed is True
    writer.visual.acknowledge()

    # If the newly turned direction hits a second wall even 5s later (while the post-detour
    # VLM review is still in flight), hard stop WITHOUT cancelling the pending review!
    push(7.10, stuck_m)
    assert 'w' not in writer.down
    assert writer.travel.stopped is True
    assert writer.stats()['stillness_stops'] == 2
    assert writer.visual.urgent is False


def test_stillness_yaw_never_snaps_back_after_initial_pan_completes():
    writer, events, tick = scheduler_fixture()
    sent_dx: list[int] = []
    writer.device.relative = lambda dx, dy: sent_dx.append(dx)

    drive = Drive(
        view='pan', keys=['w'], travel=True, yaw=1200, pan_ms=450,
        on_stillness=dict(steps=[dict(control='s', duration_ms=300)]),
        stillness_yaw=780,
        stillness_resume=True,
    )
    writer.pending = 1, drive
    tick(1.0)
    clear_m = DriveMatch(score=1.0, x=0, y=0, scale=1.0, anchor_score=1.0, generation=1, offset=None, stuck=False)
    stuck_m = replace(clear_m, stuck=True)

    def push(ts, m):
        writer.clock = lambda: ts
        sig = Signal(revision=1, seq=round(ts * 1000), captured=ts, arrived=ts, since=1.0, streak=2, match=m, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)

    # Complete initial 450ms pan (~540 counts).
    for i in range(1, 20):
        push(1.0 + i * 0.03, clear_m)
    initial_total = sum(sent_dx)
    assert initial_total >= 500
    sent_dx.clear()

    # Hit wall at t=2.0 -> stillness_yaw=780 should turn strictly positive (+351) and NEVER snap back negative!
    push(2.0, stuck_m)
    for i in range(1, 30):
        push(2.0 + i * 0.03, clear_m)
    assert sum(sent_dx) >= 330
    assert all(dx >= 0 for dx in sent_dx), f'Unexpected negative snap-back counts: {sent_dx}'


def test_macro_stillness_catches_oscillating_rock_wall_snag():
    t = [0.0]
    observer = CombatTelemetryAnalyzer(clock=lambda: t[0])
    rng = np.random.default_rng(77)
    wall = rng.integers(0, 256, (54, 96, 3), dtype=np.uint8)
    # Oscillate left/right by ±1.4 px with 0.6s period so 0.45s flow sees jitter yet 1.2s net progress is ~0.
    stuck_seen = False
    for i in range(52):
        t[0] = i * 0.03
        shift_x = 1.4 * np.sin(2.0 * np.pi * t[0] / 0.6)
        frame = cv2.warpAffine(wall, np.float32([[1, 0, shift_x], [0, 1, 0]]), (96, 54))
        reading = observer.observe_frame(frame, moving=True)
        stuck_seen = stuck_seen or reading.stuck
    assert stuck_seen is True





