"""Simultaneous independent goal bars share one entry action and never substitute for one another."""
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live_memory import Recall
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.gauge import GaugeDetector, GaugeTrigger
from src.computer_use.realtime.policy import Box
from tests.test_computer_use_live_cadence import scheduler_fixture

LEFT = Box(x=0, y=0, width=100, height=15)
RIGHT = Box(x=130, y=0, width=100, height=15)


def image(left=0, right=0):
    bgr = np.zeros((18, 235, 3), np.uint8)
    bgr[7:9, :left] = 225
    bgr[9:12, 130:130+right] = 220
    return bgr


def goal():
    return GaugeTrigger(region=LEFT, additional_regions=[RIGHT], min_fill=.75,
                        action=dict(steps=[dict(control='mouse_left', duration_ms=1500)]),
                        release_on_loss_ms=200, stable_ms=150, depletion_step=.04)


def test_confirm_as_group_with_no_time_union_of_separate_bars():
    meter = GaugeDetector(goal(), 1., review_bgr=image())
    for i, p in enumerate([(96, 0), (90, 100), (0, 95), (85, 82)]):
        assert not meter.observe(image(*p), .1*i).entered
    result = meter.observe(image(93, 95), .4)
    assert result.entered and result.onset == pytest.approx(.3)
    assert [level.anchored_fill for level in result.levels] == [.93, .95]
    assert not result.visible_on_first_frame


def test_only_shared_absence_can_arm_the_group():
    meter = GaugeDetector(goal(), 1., review_bgr=image(99, 0))
    assert not meter.observe(image(0, 99), 1).entered
    assert not meter.observe(image(100, 99), 2).entered
    assert not meter.observe(image(100, 99), 3).entered
    meter.observe(image(), 4)
    meter.observe(image(90, 98), 5)
    assert meter.observe(image(93, 95), 6).entered


def test_progress_is_per_lane_single_action_loss_only_after_both_absent():
    writer, edges, tick = scheduler_fixture()
    config = goal()
    detector = GaugeDetector(config, 1., review_bgr=image())
    writer.pending = 1, Drive(view='pan', keys=[], on_gauge=config)
    def at(t, a, b):
        tick(t, gauge=detector.observe(image(a, b), t))

    at(1., 97, 86)
    at(1.02, 97, 86)
    assert edges == [('mouse_left', True)]
    at(1.05, 0, 67)
    at(1.23, 0, 65)
    snap = writer.review_snapshot()
    assert snap['lowest_verified_fill'] == .97 and snap['anchored_fill'] is None
    assert snap['additional_gauges'] == [dict(gauge_region=(130, 0, 100, 15),
                                               lowest_verified_fill=.67, anchored_fill=.65)]
    at(1.25, 79, 65)
    at(1.42, 75, 62)
    records = writer.stats()['verified_depletion']
    assert [(event['index'], event['before'], event['after']) for event in records] == [
        (1, .86, .67), (0, .97, .79)]
    assert writer.stats()['gauge_events'][0]['additional_fills'] == [.86]
    assert len(writer.stats()['gauge_events']) == 1
    at(1.56, 0, 62)
    at(1.74, 0, 60)
    assert edges == [('mouse_left', True)]
    at(1.82, 0, 0)
    at(2.03, 0, 0)
    assert edges[-1] == ('mouse_left', False)
    assert writer.stats()['gauge_losses'] and not writer.reactions.meters
    loss = writer.review_snapshot()['previous_gauge_loss']
    assert loss['levels'][0]['last_observed'] == .75
    assert loss['levels'][0]['lowest_confirmed'] == .79
    assert loss['levels'][0]['last_seen_ms'] == 610
    assert loss['levels'][1]['last_observed'] == .60
    assert loss['levels'][1]['last_seen_ms'] == 290
    assert loss['relocated'] is None


def test_recall_repositions_bars_without_mutating_entry_or_expanding_authority():
    entry = Drive(view='pan', keys=[], on_gauge=goal())
    selection = Recall(slot=0, phase='approach', gauge_regions=[RIGHT])
    changed = selection.resolve((entry,))
    assert changed.on_gauge.regions == (RIGHT,)
    assert entry.on_gauge.regions == (LEFT, RIGHT)
    assert changed.on_gauge.action == entry.on_gauge.action
    with pytest.raises(ComputerUseError, match='outside'):
        entry.authorize(SimpleNamespace(controls=['mouse_left'], area=LEFT))
    with pytest.raises(ValueError, match='own region'):
        GaugeTrigger.model_validate({**goal().model_dump(), 'additional_regions':[LEFT]})


@pytest.mark.parametrize(('phase','regions'), [('active',[LEFT]),('loop',[RIGHT]),
                                               ('approach',[LEFT,LEFT]),('arm',[])])
def test_no_ambiguous_recall_layout(phase, regions):
    with pytest.raises(ValueError):
        Recall(slot=0, phase=phase, gauge_regions=regions)
