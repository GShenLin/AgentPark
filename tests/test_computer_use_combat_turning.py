"""Regression tests for attack-facing alignment, runaway camera guard, and full-game controls."""
from __future__ import annotations

from src.computer_use.fast_actor.gameplay import Gameplay
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.action_space import LIVE_ALL_CONTROLS
from src.computer_use.realtime.drive_contracts import (
    Drive,
    FACING_ALIGN_HOLD_SEC,
    FACING_YAW_THRESHOLD,
    MAX_TRACK_RUNAWAY_COUNTS,
    resolve_wanted_controls,
    update_track_runaway,
)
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
    for _ in range(10):
        acc, aborted = update_track_runaway(acc, 180, 0.45)
        assert not aborted
    # Target converges near center -> resets runaway accumulator.
    acc, aborted = update_track_runaway(acc, 80, 0.12)
    assert acc == 0.0 and not aborted

    # Screen-locked target that never converges past 0.24 aborts at threshold.
    aborted = False
    for _ in range(25):
        acc, aborted = update_track_runaway(acc, 120, 0.40)
        if aborted:
            break
    assert aborted and abs(acc) >= MAX_TRACK_RUNAWAY_COUNTS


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
