"""Navigation on dark repeating surfaces and safeguards for actual stalls."""
from types import SimpleNamespace as NS

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.camera_servo import CombatTelemetryAnalyzer
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_vision import DriveDetector
from src.computer_use.realtime.policy import Box, Signal, Tuning
from src.computer_use.realtime.scene_expansion import SceneExpansion, expanding_background
from tests.test_computer_use_live_cadence import scheduler_fixture


def texture():
    base = np.random.default_rng(4).integers(20, 32, (108, 192), dtype=np.uint8)
    base[::9] += 6
    return base


def zoom(base, amount):
    return cv2.warpAffine(base, cv2.getRotationMatrix2D((96, 52), 0, amount), (192, 108))


@pytest.mark.parametrize('turn', [False, True])
def test_visual_progress_keeps_forward_held_then_releases_at_wall(turn):
    writer, edges, _ = scheduler_fixture()
    base = texture()
    pixels = cv2.cvtColor(base, cv2.COLOR_GRAY2BGRA)
    ref = NS(rect=(0, 0, 192, 108), image_width=192, image_height=108,
             reference_image=cv2.imencode('.jpg', base)[1].tobytes(), pixels=pixels)
    scope = NS(area=Box(x=0, y=0, width=192, height=108), anchor=None, threshold=.8, status_region=None)
    writer.detector = DriveDetector(ref, scope, clock=lambda: writer.clock())
    writer.detector.publish(1, None)
    writer.pending = (1, Drive(view='pan', keys=['w'], travel=True))

    def tick(i):
        now = 1 + i * .03
        writer.clock = writer.feedback.clock = lambda: now
        if turn and i == 9:
            writer.detector.record_motion({'w'}, True, now)
        image = cv2.cvtColor(zoom(base, 1 + min(i, 31) * .01), cv2.COLOR_GRAY2BGRA)
        match, _ = writer.detector.detect(image)
        sig = Signal(revision=1, seq=i + 1, captured=now, arrived=now,
                     since=1., streak=2, match=match, controls=())
        writer.tick(sig, 1, Tuning(), lambda: False)
        return match

    for i in range(32):
        match = tick(i)
        assert edges == [('w', True)]
    assert max(match.sector_flow_px) < .38  # dense flow alone suggests a stall
    assert not match.stuck and edges == [('w', True)] and not writer.travel.stopped
    for i in range(32, 51):
        tick(i)
    assert edges == [('w', True), ('w', False)]
    assert writer.travel.stopped and writer.travel.stops == 1


@pytest.mark.parametrize('change', ['turn', 'switch', 'gap', 'backwards'])
def test_wall_requires_a_complete_motion_window_after_discontinuity(change):
    image = cv2.cvtColor(texture(), cv2.COLOR_GRAY2BGR)
    analyzer = CombatTelemetryAnalyzer(clock=lambda: now)
    for i in range(44):
        now = 1 + i * .03
        reading = analyzer.observe_frame(image, moving=True, motion_epoch=1)
    assert reading.stuck
    epoch = 2 if change == 'switch' else 1
    if change == 'turn':
        now += .03
        assert not analyzer.observe_frame(image, moving=True, motion_epoch=None).stuck
    now += {'gap': .2, 'backwards': -.06}.get(change, .03)
    for _ in range(15):
        reading = analyzer.observe_frame(image, moving=True, motion_epoch=epoch)
        assert not reading.stuck and reading.sector_flow_px is None
        now += .03
    now += .01
    assert analyzer.observe_frame(image, moving=True, motion_epoch=epoch).stuck


def test_geometry_rejects_pan_bob_flash_untextured_and_moving_foreground():
    a = texture()
    b, c = zoom(a, 1.08), zoom(a, 1.16)
    assert expanding_background(a, b, c)
    assert not expanding_background(a, b, a)
    assert not expanding_background(a, a, c)
    assert not expanding_background(a, a + 75, a)
    assert not expanding_background(a, np.roll(a, 3, 1), np.roll(a, 6, 1))
    blank = np.zeros_like(a)
    assert not expanding_background(blank, blank, blank)
    for image in [a, b, c]:
        image[:37] = 0
        image[:, :57] = image[:, 135:] = 0
    assert not expanding_background(a, b, c)


@pytest.mark.parametrize('break_kind', ['turn', 'switch', 'gap', 'backwards', 'none'])
def test_requires_one_continuous_epoch(break_kind):
    tracker = SceneExpansion()
    base = texture()
    for i in range(17):
        epoch = 2 if break_kind == 'switch' and i >= 9 else 1
        if break_kind == 'turn' and i == 9:
            epoch = None
        now = i * .03
        if break_kind == 'gap' and i >= 9:
            now += .2
        if break_kind == 'backwards' and i == 9:
            now -= .06
        tracker.record(zoom(base, 1 + i * .01), now, epoch)
    assert tracker.expanding() == (break_kind == 'none')


def test_review_highlights_multiple_measured_stops_only_while_relevant():
    view = NS(live_image=lambda frame: ('viewport', '', ''))
    history = ObservationHistory(view)

    def review(i, key, **extra):
        frame = NS(seq=i * 10, captured=float(i), pixels=texture())
        event = dict(frame=frame.seq - 1, policy=i, keys=[key], state='stopped', presses={})
        state = dict(view='pan', held=[], dispatched=[key], relative_counts=(0, 0),
                     stillness_updates=[event], **extra)
        history.observe(frame, state, None, [])
        return history.describe(frame, state, [])

    assert 'Repeated stops' not in review(1, 'w')
    assert 'Repeated stops' in review(2, 'w')
    message = review(3, 'w', active_reaction={'reason': 'stillness'})
    assert "Repeated stops with ['w'] across 3 consecutive policies" in message
    assert 'oldest first: [0.0, 0.0]' in message
    assert 'Repeated stops' not in review(4, 'a')
    assert 'Repeated stops' not in review(5, 'a', player_assisted=True)
    assert 'Repeated stops' not in review(6, 'a')
    assert 'Repeated stops' not in review(7, 'a', gauge_triggered=True, lowest_verified_fill=.5)


def test_navigation_explains_that_same_keys_alone_are_not_a_detour():
    tool = live_tool(['w', 'a', 's', 'd', 'move_relative'], in_combat=False)
    desc = tool['parameters']['properties']['drive']['properties']['on_stillness']['description']
    assert 'blocked keys' in desc and 'Omit if no safe detour is visible' in desc
