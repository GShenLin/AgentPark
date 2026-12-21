"""Transient motion and an enduring change are different visual signals."""
import numpy as np
import pytest

from src.computer_use.realtime.color_cues import ColorOnsets, ColorCue


def rule(**kw):
    return ColorCue(region=dict(x=0, y=0, width=100, height=20), hue=120, control='a',
                    window_ms=100, sustain_ms=150, **kw)


def image(coverage, marker=True):
    frame = np.zeros((45, 100, 3), np.uint8)
    frame[:20, :coverage, 1] = 240
    if marker:
        frame[24:, :, 1] = 255
    return frame


@pytest.mark.parametrize('edge', ['rise', 'fall'])
def test_confirm_after_continuous_visibility_and_rearm_against_original_baseline(edge):
    sensor = ColorOnsets([rule(**{edge:.25})], 1.)

    def detect(t, amount):
        return sensor.observe(image(amount if edge == 'rise' else 100-amount), t)
    assert detect(0., 0) is None
    assert detect(.03, 60) is None
    assert detect(.10, 0) is None
    assert detect(.16, 30) is None
    assert detect(.21, 42) is None
    assert detect(.30, 40) is None
    assert detect(.32, 40) == 0 and sensor.confirmed_ms == 160
    assert detect(.37, 88) is None
    assert detect(.55, 88) is None
    assert detect(.57, 0) is None
    assert detect(.59, 30) is None
    assert detect(.69, 40) is None
    assert detect(.76, 34) == 0 and sensor.confirmed_ms == 170


def test_missing_secondary_marker_cancels_confirmation():
    cue = rule(rise=.15, requires=dict(region=dict(x=0, y=24, width=100, height=20), hue=120,
                                      min_fraction=.6))
    sensor = ColorOnsets([cue], 1.)
    assert sensor.observe(image(0), 0.) is None
    assert sensor.observe(image(50), .05) is None
    assert sensor.observe(image(60, marker=False), .14) is None
    assert sensor.observe(image(60), .23) is None
    assert sensor.observe(image(60), .43) is None
    assert sensor.observe(image(90), .47) is None
    assert sensor.observe(image(90), .64) == 0
    with pytest.raises(ValueError):
        rule(below=.5, pattern='left_bar')
