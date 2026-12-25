"""Unit tests for the streamlined realtime motor and FastDesktopActor."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import io

import numpy as np
from PIL import Image
import pytest

from src.computer_use.contracts import ComputerUseError, ControlBusy
from src.computer_use.fast_actor.contracts import (
    FastActorConfig,
    FastActorDecision,
    GoalCheckResult,
    LiveDecision,
)
from src.computer_use.fast_actor.live_runner import resolve_live_controls
from src.computer_use.fast_actor.loop import FastDesktopActor
from src.computer_use.realtime.contracts import (
    Box,
    LIVE_ALL_CONTROLS,
    LivePolicy,
    LocalReflex,
    TimedAction,
    inline_schema,
)
from src.computer_use.realtime.input_driver import InputDriver
from src.computer_use.realtime.local_reflex import LocalReflexWatcher
from src.computer_use.realtime.session import encode_frame_jpeg
from src.computer_use_settings import ComputerUseSettings


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, sec: float) -> None:
        self.now += sec


class FakeReflexDevice:
    def __init__(self) -> None:
        self.events: list[tuple[str, bool]] = []
        self.rel: list[tuple[int, int]] = []
        self.busy_controls: set[str] = set()
        self.area: Box | None = None

    def check(self) -> None:
        return None

    def key(self, key: str, down: bool) -> None:
        self.events.append((key, down))

    def relative(self, dx: int, dy: int) -> None:
        self.rel.append((dx, dy))

    def limit_pointer(self, area: Box) -> None:
        self.area = area

    def verify_reflex(self, control: str, area: Box | None, player_hold: str) -> bool:
        if control in self.busy_controls:
            raise ControlBusy('busy')
        return True

    def reflex_edge(self, control: str, down: bool) -> None:
        self.events.append((control, down))

    def relinquish_reflex(self, control: str) -> None:
        return None


def test_live_policy_validation_and_schema():
    policy = LivePolicy(
        move=['w', 'shift'],
        camera_dx=120,
        camera_ms=160,
        actions=[TimedAction(control='mouse_left', at_ms=0, duration_ms=80)],
        repeat=True,
    )
    policy.check_controls(frozenset(LIVE_ALL_CONTROLS))
    schema = inline_schema(LiveDecision)
    assert '$defs' not in schema
    assert schema['type'] == 'object'
    assert 'policy' in schema['properties']

    with pytest.raises(ValueError):
        LivePolicy(move=['w', 's'])

    with pytest.raises(ComputerUseError):
        policy.check_controls(frozenset(['w']))


def test_input_driver_movement_combo_camera_and_repeat():
    clock = FakeClock(10.0)
    dev = FakeReflexDevice()
    driver = InputDriver(dev, Box(x=0, y=0, width=1280, height=720), frozenset(LIVE_ALL_CONTROLS), clock=clock)

    policy = LivePolicy(
        move=['w'],
        camera_dx=100,
        camera_dy=-20,
        camera_ms=100,
        actions=[
            TimedAction(control='mouse_left', at_ms=0, duration_ms=50),
            TimedAction(control='mouse_right', at_ms=60, duration_ms=50),
        ],
        repeat=True,
        repeat_gap_ms=40,
    )
    driver.apply_policy(policy)
    assert ('w', True) in dev.events

    # Step 200ms in 10ms increments -> first cycle completes + repeats, camera sums to (100, -20).
    for _ in range(22):
        driver.tick()
        clock.advance(0.01)

    total_dx = sum(dx for dx, _ in dev.rel)
    total_dy = sum(dy for _, dy in dev.rel)
    assert total_dx == 100
    assert total_dy == -20
    assert dev.events.count(('mouse_left', True)) >= 2
    assert dev.events.count(('mouse_right', True)) >= 1

    # Updating policy keeping 'w' should NOT bounce 'w'.
    w_downs_before = dev.events.count(('w', True))
    driver.apply_policy(LivePolicy(move=['w', 'shift']))
    assert dev.events.count(('w', True)) == w_downs_before
    assert ('shift', True) in dev.events

    driver.release_all()
    assert ('w', False) in dev.events
    assert ('shift', False) in dev.events


def test_input_driver_yields_on_control_busy():
    clock = FakeClock(0.0)
    dev = FakeReflexDevice()
    dev.busy_controls.add('w')
    driver = InputDriver(dev, Box(x=0, y=0, width=640, height=360), frozenset(LIVE_ALL_CONTROLS), clock=clock)
    driver.apply_policy(LivePolicy(move=['w']))
    summary = driver.harvest_summary()
    assert 'w' in summary.player_yielded


def test_local_reflex_red_flash_triggers_once_with_cooldown():
    watcher = LocalReflexWatcher((100, 100))
    watcher.configure(LocalReflex(
        region=Box(x=10, y=10, width=40, height=40),
        trigger='red_flash',
        threshold=0.2,
        control='mouse_right',
        hold_ms=100,
        cooldown_ms=500,
    ))
    dark = np.zeros((100, 100, 4), dtype=np.uint8)
    red = np.zeros((100, 100, 4), dtype=np.uint8)
    red[:, :, 2] = 240  # R channel in BGRA

    # Arm on baseline dark frame, then fire on red flash.
    assert watcher.evaluate(dark, 1.0) is None
    hit = watcher.evaluate(red, 1.02)
    assert hit is not None
    assert hit.control == 'mouse_right'
    # Still in cooldown.
    assert watcher.evaluate(red, 1.2) is None
    # Re-arm after cooldown on dark frame, then trigger again.
    assert watcher.evaluate(dark, 1.6) is None
    assert watcher.evaluate(red, 1.65) is not None


def test_local_reflex_bar_below_and_opening_actions():
    watcher = LocalReflexWatcher((100, 100))
    watcher.configure([
        LocalReflex(
            region=Box(x=10, y=80, width=80, height=10),
            trigger='bar_below',
            threshold=0.65,
            control='r',
            hold_ms=100,
            cooldown_ms=3000,
            pause_actions_ms=800,
        )
    ])
    half_hp = np.zeros((100, 100, 4), dtype=np.uint8)
    half_hp[80:90, 10:42, :3] = 220  # 40% fill -> below 65%
    # 6-frame (~100ms) debounce ignores transient particle flickers before triggering.
    for i in range(5):
        assert watcher.evaluate(half_hp, 1.0 + i * 0.02) is None
    hit = watcher.evaluate(half_hp, 1.10)
    assert hit is not None
    assert hit.control == 'r'
    assert hit.pause_actions_ms == 800

    # Black loading screen (0% fill) must NOT trigger heal.
    black = np.zeros((100, 100, 4), dtype=np.uint8)
    for i in range(7):
        assert watcher.evaluate(black, 5.0 + i * 0.02) is None

    # Opening actions execute once before repeating combat actions start.
    clock = FakeClock(0.0)
    dev = FakeReflexDevice()
    driver = InputDriver(dev, Box(x=0, y=0, width=960, height=540), frozenset(LIVE_ALL_CONTROLS), clock=clock)
    driver.apply_policy(LivePolicy(
        opening_actions=[TimedAction(control='mouse_middle', at_ms=0, duration_ms=50)],
        actions=[TimedAction(control='mouse_left', at_ms=0, duration_ms=50)],
        repeat=True,
        repeat_gap_ms=40,
    ))
    for _ in range(30):
        driver.tick()
        clock.advance(0.01)
    assert dev.events.count(('mouse_middle', True)) == 1
    assert dev.events.count(('mouse_left', True)) >= 2


def test_encode_frame_jpeg_downscales():
    frame = np.zeros((1080, 1920, 4), dtype=np.uint8)
    frame[:, :, 1] = 128
    b64, w, h = encode_frame_jpeg(frame, max_width=1280)
    assert w == 1280
    assert h == 720
    raw = base64.b64decode(b64)
    img = Image.open(io.BytesIO(raw))
    assert img.size == (1280, 720)


def test_resolve_live_controls_and_settings_validation():
    assert resolve_live_controls('all') == LIVE_ALL_CONTROLS
    assert resolve_live_controls(['w', 'mouse_left', 'w']) == ('w', 'mouse_left')
    with pytest.raises(ComputerUseError):
        resolve_live_controls(['invalid_key'])

    defaults = ComputerUseSettings()
    assert defaults.desktop_steps == 12
    assert defaults.live_review_interval_ms == 250
    with pytest.raises(ValueError):
        ComputerUseSettings(provider_id='krill', model='')
