"""The image used to choose a trigger may precede its publication by several seconds."""
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_vision import DriveDetector
from src.computer_use.realtime.gauge import GaugeDetector, GaugeTrigger
from tests.test_computer_use_actor_plans import AREA, game
from tests.test_computer_use_live import live


def config(confirmations=2):
    return GaugeTrigger(region=dict(x=10, y=40, width=80, height=12), confirmations=confirmations,
                        action=dict(steps=[dict(control='mouse_left')]), depletion_step=.03,
                        release_on_loss_ms=200)


def scene(visible):
    image = np.zeros((96, 128, 3), np.uint8)
    if visible:
        image[43:46, 12:88] = 240
    return image


@pytest.mark.parametrize('count', [1, 2, 5])
def test_appearance_during_reasoning_still_needs_all_fresh_confirmations(count):
    meter = GaugeDetector(config(count), 1, review_bgr=scene(False))
    for index in range(count):
        reading = meter.observe(scene(True), 8 + .02*index)
        assert reading.entered == (index == count-1)
    assert reading.onset == 8 and reading.visible_on_first_frame
    assert reading.anchored_fill == .95
    assert not meter.observe(scene(False), 10).lost
    assert meter.observe(scene(False), 10.3).lost


def test_positive_review_is_neither_confirmation_nor_permission_to_repeat():
    meter = GaugeDetector(config(), 1, review_bgr=scene(True))
    assert not meter.observe(scene(True), 1).entered
    assert not meter.observe(scene(True), 2).entered
    meter.observe(scene(False), 3)
    assert not meter.observe(scene(True), 4).entered
    hit = meter.observe(scene(True), 4.02)
    assert hit.entered and hit.onset == 4 and not hit.visible_on_first_frame


def test_initial_flash_discarded_before_real_edge():
    meter = GaugeDetector(config(), 1, review_bgr=scene(False))
    assert not meter.observe(scene(True), 1).entered
    meter.observe(scene(False), 1.03)
    assert not meter.observe(scene(True), 2).entered
    hit = meter.observe(scene(True), 2.02)
    assert hit.entered and not hit.visible_on_first_frame and hit.onset == 2


def test_prepare_uses_the_review_viewport_and_requires_current_frames(game):
    service, device = game
    scope = live(service)
    detector = DriveDetector(service.observations[scope.observation_id], scope)
    pixels = cv2.cvtColor(device.pixels, cv2.COLOR_BGR2BGRA)
    x, y = AREA['x'], AREA['y']
    # A stripe at window-local coordinates must not seed the viewport detector.
    pixels[43:46, 12:88, :3] = 240
    pixels[y+40:y+52, x+10:x+90, :3] = 0
    patch = detector.prepare(SimpleNamespace(pixels=pixels), Drive(view='pan', keys=[], on_gauge=config()))
    assert patch.gauge.armed
    detector.publish(1, patch)
    pixels[y+43:y+46, x+12:x+88, :3] = 240
    assert not detector.detect(pixels)[0].gauge.entered
    reading = detector.detect(pixels)[0].gauge
    assert reading.entered and reading.visible_on_first_frame
    assert reading.anchored_fill == .95
