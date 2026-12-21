"""Actor-selected layout transitions and cues scoped to a visible entry."""
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live_memory import Recall
from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.gauge import GaugeDetector, RemainingBar
from src.computer_use.realtime.policy import Box
from tests.test_computer_use_gauge_group import goal, image, LEFT, RIGHT
from tests.test_computer_use_live_cadence import scheduler_fixture

END = Box(x=260, y=0, width=100, height=15)
RULE = RemainingBar(region=END, min_fill=.15, max_delta=.12)


def frame(left=0, right=0, new=0, y=9):
    bgr = np.zeros((18, 360, 3), np.uint8)
    bgr[:, :235] = image(left, right)
    bgr[y:y+2, 260:260+new] = 220
    return bgr


def select(rule=RULE):
    entry = Drive(view='pan', keys=[], on_gauge=goal())
    return Recall(slot=0, phase='approach', remaining_bar=rule).resolve((entry,))


def test_relocation_keeps_action_and_never_credits_change_of_position():
    writer, edges, tick = scheduler_fixture()
    drive = select()
    detector = GaugeDetector(drive.on_gauge, 1., review_bgr=frame())
    writer.pending = 1, drive

    def at(t, *args):
        tick(t, gauge=detector.observe(frame(*args), t))

    at(1., 97, 86)
    at(1.02, 97, 86)
    at(1.03, 10, 59)
    at(1.05, 0, 0, 50)
    assert not writer.stats()['gauge_relocations']
    at(1.09, 0, 0, 50)
    assert writer.stats()['gauge_relocations'][0]['index'] == 1
    snap = writer.review_snapshot()
    assert snap['remaining_index'] == 1 and snap['gauge_fill'] == .5
    assert snap['gauge_region'] == (260, 0, 100, 15) and 'additional_gauges' not in snap
    at(1.27, 90, 75, 50)
    assert not writer.stats()['verified_depletion']
    at(1.28, 90, 75, 40)
    at(1.45, 90, 75, 38)
    event, = writer.stats()['verified_depletion']
    assert event['index'] == 1 and event['before'] == .50 and event['after'] == .40
    assert event['region'] == (260, 0, 100, 15)
    assert edges == [('mouse_left', True)] and len(writer.stats()['gauge_events']) == 1
    at(1.52, 90, 75)
    at(1.74, 90, 75)
    assert edges[-1] == ('mouse_left', False)
    assert len(writer.stats()['gauge_losses']) == 1


@pytest.mark.parametrize(('left','right','new','row','rule'), [
    (55, 57, 50, 8, RULE), (10, 60, 45, 9, RULE), (10, 60, 55, 2, RULE),
    (1, 17, 11, 9, RULE), (10, 60, 55, 9, None)])
def test_reject_ambiguous_wrong_fill_wrong_row_too_small_and_unauthorized(left, right, new, row, rule):
    det = GaugeDetector(select(rule).on_gauge, 1., review_bgr=frame())
    det.observe(frame(88, 89), 1.)
    det.observe(frame(88, 89), 1.02)
    det.observe(frame(left, right), 1.04)
    for ts in (1.08, 1.15, 1.30):
        reading = det.observe(frame(0, 0, new, row), ts)
        assert reading.remaining_index is None and not det.is_visible(reading)
    assert reading.lost


def test_occlusion_and_resumed_original_clear_the_pending_match():
    det = GaugeDetector(select().on_gauge, 1., review_bgr=frame())
    det.observe(frame(88, 89), 1.)
    det.observe(frame(88, 89), 1.02)
    det.observe(frame(10, 70), 1.04)
    for i, pair in enumerate([(0, 0), (0, 70), (0, 0)]):
        assert det.observe(frame(*pair, 65), 1.06+i*.02).remaining_index is None
    assert det.observe(frame(0, 0, 65), 1.12).remaining_index == 1


def test_binding_clears_stale_measurements_and_preserves_source():
    cue = ColorCue(region=LEFT, hue=0, tolerance=180, min_saturation=0,
                   control='mouse_right', rise=.08)
    drive = Drive(view='pan', keys=[], on_gauge=goal(), cues=[cue])
    changed = Recall(slot=0, phase='approach', bind_cues_to_gauge=True).resolve((drive,))
    cues = ColorOnsets(changed.cues, 1.)
    assert not drive.cues[0].during_gauge and changed.cues[0].during_gauge
    cues.observe(frame())
    assert cues.observe(frame(100)) is None
    cues.observe(frame(), gauge_visible=True)
    cues.observe(frame(100))
    assert cues.observe(frame(100), gauge_visible=True) is None
    cues.observe(frame(), gauge_visible=True)
    assert cues.observe(frame(100), gauge_visible=True) == 0


def test_layout_change_clears_old_rule_and_validates_replacement_and_scope():
    source = select()
    with pytest.raises(ComputerUseError, match='outside'):
        source.authorize(SimpleNamespace(controls=['mouse_left'], area=Box(x=0, y=0, width=235, height=18)))
    switched = Recall(slot=0, phase='approach', gauge_regions=[RIGHT]).resolve((source,))
    assert switched.on_gauge.remaining_bar is None and source.on_gauge.remaining_bar == RULE
    with pytest.raises(ValueError, match='multiple'):
        Recall(slot=0, phase='approach', gauge_regions=[LEFT], remaining_bar=RULE).resolve((source,))
    with pytest.raises(ValueError, match='layout'):
        Recall(slot=0, phase='active', remaining_bar=RULE)
    with pytest.raises(ValueError, match='new position'):
        select(RemainingBar(region=LEFT, min_fill=.15, max_delta=.1))


@pytest.mark.parametrize('width', [81, 86, 99])
def test_tail_of_new_bar_is_not_damage_in_old_region(width):
    # The new origin at 50 and old origin at 130 share pixels after migration.
    rule = RemainingBar(region=Box(x=50, y=0, width=100, height=15), min_fill=.15, max_delta=.12)
    det = GaugeDetector(select(rule).on_gauge, 1., review_bgr=frame())
    det.observe(frame(88, 94), 1.)
    det.observe(frame(88, 94), 1.02)
    det.observe(frame(0, width), 1.05)
    bgr = frame()
    bgr[9:11, 50:50+width] = 220
    first = det.observe(bgr, 1.09)
    assert first.additional[0].anchored_fill is None and first.remaining_index is None
    second = det.observe(bgr, 1.12)
    assert second.remaining_index == 1 and second.additional[0].anchored_fill == width/100


def test_nonoverlapping_rows_cannot_explain_an_old_bar():
    rule = RemainingBar(region=Box(x=50, y=0, width=100, height=15), min_fill=.15, max_delta=.12)
    det = GaugeDetector(select(rule).on_gauge, 1., review_bgr=frame())
    det.observe(frame(88, 94), 1.)
    det.observe(frame(88, 94), 1.02)
    det.observe(frame(0, 81), 1.05)
    bgr = frame(0, 1)
    bgr[7:9, 50:131] = 220
    for t in (1.09, 1.13):
        result = det.observe(bgr, t)
        assert result.additional[0].anchored_fill == .01 and result.remaining_index is None
