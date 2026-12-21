"""Calibrate from images at a non-default position with no game or fixed HUD data."""
from threading import Event

import cv2
import numpy as np
import pytest

from src.computer_use.fast_actor.learning.meter_calibration import InsufficientCalibration, calibrate, measure
from src.computer_use.fast_actor.learning.meter_review import BarExample
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.realtime.resource_signal import ResourceHistory


def scene(level, *, split=False):
    img = np.zeros((160, 320, 3), np.uint8)
    if level is not None:
        cv2.rectangle(img, (145, 9), (158, 22), (220, 220, 220), 3)
        img[15:20, 170:170+round(level*120)] = (0, 225, 0)
    if split:
        img[15:20, 180:205] = 0
    return img


def evidence():
    episode = Episode((320, 160), None, (), frozenset(), ['q'])
    for i, value in enumerate((None, 1., 1., .8, .8, .8, .5, .5, None)):
        episode.sample(i, 60*i, scene(value), 0)
    proposal = BarExample(name='resource', kind='health', fill_hue=120,
        region=dict(left=525, top=90, right=907, bottom=131),
        marker=dict(left=440, top=36, right=510, bottom=153),
        readings=[dict(frame=i, fill=f) for i, f in [(2, 1.), (4, .8), (6, .5)]],
        absent=[0])
    return proposal, episode.clip()


def test_independent_hud_calibration_does_not_confuse_absence_with_a_loss():
    proposal, clip = evidence()
    meter = calibrate(proposal, clip)
    measured = measure(clip, meter, Event())
    assert [r.frame for r in measured.losses] == [3, 6]
    assert all(s.level is None for s in clip.samples)
    assert measured.samples[0].level is None
    assert meter.inspect(scene(.8, split=True), (320, 160)).obscured
    assert meter.inspect(scene(None), (320, 160)).level is None
    with pytest.raises(ValueError, match='resolution'):
        meter.inspect(scene(.6)[:90], (320, 90))


def test_unsupported_calibration_stays_unknown():
    p, clip = evidence()
    for patch in [dict(absent=[]), dict(absent=[1]), dict(fill_hue=0), dict(readings=p.readings[:2])]:
        with pytest.raises(InsufficientCalibration):
            calibrate(p.model_copy(update=patch), clip)


def test_brief_occlusion_defers_confirmation_but_marker_loss_breaks_it():
    for obscured in (True, False):
        history = ResourceHistory(.05)
        for i, value in enumerate((.9, .9, .6)):
            assert not history.observe(i, i*50, value)
        assert not history.observe(3, 150, None, obscured=obscured)
        result = history.observe(4, 200, .6)
        assert bool(result) is obscured
        if result:
            assert result.frame == 2 and result.confirmed_ms == 200
        with pytest.raises(ValueError):
            history.observe(5, 250, .7, obscured=True)
