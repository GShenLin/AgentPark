"""Regression tests for attack-facing alignment, runaway camera guard, and full-game controls."""
from __future__ import annotations

from src.computer_use.fast_actor.gameplay import Gameplay
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.action_space import LIVE_ALL_CONTROLS
from src.computer_use.realtime.drive_contracts import (
    Drive,
    DriveMatch,
    FACING_ALIGN_HOLD_SEC,
    FACING_YAW_THRESHOLD,
    MAX_TRACK_RUNAWAY_COUNTS,
    WatchTrigger,
    resolve_wanted_controls,
    update_track_runaway,
)
from src.computer_use.realtime.drive_vision import RegionWatchDetector
from src.computer_use.realtime.policy import Box


def test_track_attack_auto_aligns_facing_without_conflicting_explicit_movement():
    drive = Drive(
        view='track',
        keys=[],
        target=Box(x=20, y=20, width=20, height=20),
        button='mouse_left',
        hold_ms=65,
        interval_ms=260,
    )
    wanted, until = resolve_wanted_controls(
        drive,
        button='mouse_left',
        chunk_controls=set(),
        suppress_move=False,
        found=True,
        is_reflex_chunk=False,
        down=set(),
        scope_controls=('w', 'a', 's', 'd', 'move_relative', 'mouse_left'),
        yaw_since_move=0.0,
        facing_align_until=0.0,
        next_press=1.0,
        release_at=0.0,
        now=1.0,
    )
    assert 'w' in wanted and 'mouse_left' in wanted
    assert until >= 1.0 + FACING_ALIGN_HOLD_SEC - 1e-6

    # After the facing-alignment window expires and no new attack is due, 'w' releases cleanly.
    wanted_after, _ = resolve_wanted_controls(
        drive,
        button='mouse_left',
        chunk_controls=set(),
        suppress_move=False,
        found=True,
        is_reflex_chunk=False,
        down={'w'},
        scope_controls=('w', 'a', 's', 'd', 'move_relative', 'mouse_left'),
        yaw_since_move=0.0,
        facing_align_until=until,
        next_press=2.0,
        release_at=0.0,
        now=until + 0.01,
    )
    assert 'w' not in wanted_after

    # Explicit backstep/strafe in drive.keys must never be overridden with 'w'.
    backstep = Drive(
        view='track',
        keys=['s'],
        target=Box(x=20, y=20, width=20, height=20),
        button='mouse_left',
    )
    wanted_s, _ = resolve_wanted_controls(
        backstep,
        button='mouse_left',
        chunk_controls=set(),
        suppress_move=False,
        found=True,
        is_reflex_chunk=False,
        down=set(),
        scope_controls=('w', 'a', 's', 'd', 'move_relative', 'mouse_left'),
        yaw_since_move=500.0,
        facing_align_until=0.0,
        next_press=1.0,
        release_at=0.0,
        now=1.0,
    )
    assert 's' in wanted_s and 'w' not in wanted_s


def test_pan_attack_aligns_only_after_camera_turn():
    drive = Drive(view='pan', keys=[], button='mouse_left', hold_ms=65, interval_ms=260)
    wanted_still, _ = resolve_wanted_controls(
        drive,
        button='mouse_left',
        chunk_controls=set(),
        suppress_move=False,
        found=False,
        is_reflex_chunk=False,
        down=set(),
        scope_controls=('w', 'move_relative', 'mouse_left'),
        yaw_since_move=FACING_YAW_THRESHOLD - 10.0,
        facing_align_until=0.0,
        next_press=1.0,
        release_at=0.0,
        now=1.0,
    )
    assert 'w' not in wanted_still and 'mouse_left' in wanted_still

    wanted_turned, _ = resolve_wanted_controls(
        drive,
        button='mouse_left',
        chunk_controls=set(),
        suppress_move=False,
        found=False,
        is_reflex_chunk=False,
        down=set(),
        scope_controls=('w', 'move_relative', 'mouse_left'),
        yaw_since_move=FACING_YAW_THRESHOLD + 50.0,
        facing_align_until=0.0,
        next_press=1.0,
        release_at=0.0,
        now=1.0,
    )
    assert 'w' in wanted_turned and 'mouse_left' in wanted_turned


def test_track_runaway_guard_catches_non_converging_spin_and_resets_on_center():
    acc = 0.0
    for _ in range((int(MAX_TRACK_RUNAWAY_COUNTS) - 1) // 180):
        acc, aborted = update_track_runaway(acc, 180, 0.45)
        assert not aborted
    # Inside the hysteresis band, tracking neither adds to nor resets the turn.
    assert acc > 0
    assert update_track_runaway(acc, 80, 0.12) == (acc, False)
    acc, aborted = update_track_runaway(acc, 80, 0.11)
    assert acc == 0.0 and not aborted

    # A screen-locked target aborts exactly at the configured threshold.
    acc, aborted = update_track_runaway(acc, int(MAX_TRACK_RUNAWAY_COUNTS) - 1, 0.40)
    assert not aborted
    acc, aborted = update_track_runaway(acc, 1, 0.14)
    assert aborted and acc == MAX_TRACK_RUNAWAY_COUNTS


def test_full_profession_controls_authorized_in_gameplay_and_live_schema():
    controls = [
        'w', 'a', 's', 'd', 'space', 'shift', 'ctrl',
        'e', 'f', 'i', 'u', 'z', 'x', 'c', 'v', 'j', 'm', 'tab', 'escape',
        '1', '2', '3', '4', '5', '6', '7', '8',
        'move_relative', 'mouse_left', 'mouse_right',
    ]
    assert set(controls).issubset(LIVE_ALL_CONTROLS)
    scope = Gameplay(
        observation_id='obs-1',
        area=Box(x=0, y=0, width=1280, height=720),
        controls=controls,
    )
    assert scope.live
    schema = live_tool(scope.controls)
    key_enum = schema['parameters']['properties']['drive']['properties']['keys']['items']['enum']
    for key in ('f', 'i', 'u', 'z', 'x', 'escape', '5'):
        assert key in key_enum


def test_live_continuous_mode_works_without_move_relative_and_no_anchor():
    scope = Gameplay(
        observation_id='obs-no-cam',
        area=Box(x=0, y=0, width=1280, height=720),
        controls=['mouse_left', 'f', 'e'],
    )
    assert scope.live and scope.anchor is None
    schema = live_tool(scope.controls)
    props = schema['parameters']['properties']['drive']['properties']
    assert props['view']['enum'] == ['pan']
    assert 'target' not in props and 'yaw' not in props and 'watch' in props
    Drive(
        view='pan',
        keys=[],
        watch=WatchTrigger(region=Box(x=500, y=300, width=120, height=120), control='mouse_left'),
    ).authorize(scope)


def test_region_watch_detector_waits_for_settle_and_triggers_after_two_frames():
    import numpy as np

    now = [10.0]
    det = RegionWatchDetector(
        Box(x=10, y=10, width=40, height=40),
        scale=1.0,
        settle_ms=500,
        threshold=0.12,
        clock=lambda: now[0],
    )
    calm = np.full((100, 100, 3), 40, dtype=np.uint8)
    burst = calm.copy()
    burst[10:50, 10:50] = 220

    # During settle window, even a burst is ignored.
    now[0] = 10.3
    assert not det.observe(burst)
    # First frame after settle records baseline.
    now[0] = 10.6
    assert not det.observe(calm)
    # 1-frame flash does not trigger; 2nd consecutive frame triggers and latches.
    assert not det.observe(burst)
    assert det.observe(burst)
    assert det.observe(calm)


def test_non_combat_track_approach_auto_brakes_on_arrival():
    drive = Drive(view='track', keys=['w'], target=Box(x=100, y=100, width=40, height=40))
    far = DriveMatch(1.0, 0, 0, 1.0, 1.0, 1, 0.0, box_norm=(0.45, 0.45, 0.08, 0.12), scale_ratio=1.1)
    near = DriveMatch(1.0, 0, 0, 1.0, 1.0, 1, 0.0, box_norm=(0.35, 0.30, 0.25, 0.45), scale_ratio=1.8)
    wanted_far, _ = resolve_wanted_controls(
        drive, button=None, chunk_controls=set(), suppress_move=False, found=True,
        is_reflex_chunk=False, down=set(), scope_controls=('w', 'move_relative'),
        yaw_since_move=0.0, facing_align_until=0.0, next_press=0.0, release_at=0.0, now=1.0, match=far,
    )
    wanted_near, _ = resolve_wanted_controls(
        drive, button=None, chunk_controls=set(), suppress_move=False, found=True,
        is_reflex_chunk=False, down={'w'}, scope_controls=('w', 'move_relative'),
        yaw_since_move=0.0, facing_align_until=0.0, next_press=0.0, release_at=0.0, now=1.1, match=near,
    )
    assert 'w' in wanted_far and 'w' not in wanted_near
