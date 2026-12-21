"""A competing stripe cannot displace the tracked fill after entry."""
import numpy as np
import pytest

from src.computer_use.realtime.gauge import GaugeDetector, GaugeProgress, GaugeTrigger


def detector():
    cfg = GaugeTrigger(region=dict(x=0, y=0, width=100, height=20), min_fill=.7,
                       depletion_step=.03, release_on_loss_ms=300, action=dict(steps=[dict(control="a")]))
    meter = GaugeDetector(cfg, 1.)
    bgr = np.zeros((20, 100, 3), np.uint8)
    meter.observe(bgr, 0.)
    bgr[9:11, 2:98] = 230
    meter.observe(bgr, .1)
    assert meter.observe(bgr, .2).anchored_fill == .96
    return meter, bgr


@pytest.mark.parametrize("stripe", [(0, 7, 0, 100), (8, 12, 20, 92)])
def test_shortening_run_survives_brighter_competing_stripe_and_can_disappear(stripe):
    meter, bgr = detector()
    progress = GaugeProgress(meter.config, .96)
    progress.controls.add("w")
    bgr[9:11, 13:98] = 0
    y0, y1, x0, x1 = stripe
    bgr[y0:y1, x0:x1] = 255
    for i, t in enumerate((.3, .45, .7)):
        reading = meter.observe(bgr, t)
        assert reading.fill > .11
        assert reading.anchored_fill == .11
        assert not reading.lost
        credit = progress.update(reading, i, t)
    assert credit["after"] == .11
    bgr[9:11, :13] = 0
    assert meter.observe(bgr, .82).anchored_fill is None
    assert meter.observe(bgr, 1.13).lost
    assert not progress.update(meter.observe(bgr, 1.15), 4, 1.15)


def test_competing_run_alone_cannot_create_depletion_credit():
    meter, bgr = detector()
    progress = GaugeProgress(meter.config, .96)
    progress.controls.add("w")
    bgr[9:11] = 0
    bgr[0:3, 2:26] = 250
    bgr[9, 20:76] = 240
    assert not progress.update(meter.observe(bgr, .3), 1, .3)
    assert not progress.update(meter.observe(bgr, .6), 2, .6)
    assert meter.observe(bgr, .7).lost
    assert len(progress.history) == 0


def test_held_control_needs_a_separate_sustained_new_low_each_time():
    meter, bgr = detector()
    progress = GaugeProgress(meter.config, .96)
    progress.record_edge('mouse_right', True)

    def sample(at, length):
        bgr[9:11] = 0
        bgr[9:11, 2:2+length] = 230
        return progress.update(meter.observe(bgr, at), int(at*100), at)

    assert sample(.3, 83) is None
    first = sample(.6, 83)
    assert first['after'] == .83 and first['held'] == ['mouse_right']
    assert sample(1., 82) is None and sample(3., 82) is None
    assert sample(4., 62) is None and sample(4.1, 83) is None
    assert sample(4.4, 67) is None
    second = sample(4.7, 67)
    assert second['before'] == .83 and second['after'] == .67
    assert second['held'] == ['mouse_right'] and second['controls'] == ['mouse_right']
    progress.record_edge('mouse_right', False)
    assert sample(5., 45) is None and sample(5.5, 45) is None
    assert len(progress.history) == 2
