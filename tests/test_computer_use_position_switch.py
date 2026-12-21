"""Choose a control at visual confirmation under a single actor-owned timeline."""
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets, CueEdge
from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_live_cadence import REGION, RULES, scheduler_fixture


def rule(**updates):
    return ColorCue(**dict(dict(RULES[0], position_switch=dict(axis='x', at=.5, control='d')), **updates))


def screen(x, y=0):
    image = np.zeros((40, 40, 3), np.uint8)
    image[y:y+12, x:x+12, 1] = 255
    return image


@pytest.mark.parametrize('scale', [1., .5])
def test_moving_signal_uses_confirmation_frame_in_region_coordinates(scale):
    cue = rule(sustain_ms=80, region=dict(x=6, y=4, width=24, height=24))
    detector = ColorOnsets([cue], scale)
    step = round(1/scale)
    for t, x in [(1., 28), (1.02, 6)]:
        assert detector.observe(screen(x, 4)[::step, ::step], t) is None
    assert detector.observe(screen(18, 4)[::step, ::step], 1.12) == 0
    assert detector.edges == [CueEdge(0, 100, (.75, .25))]


@pytest.mark.parametrize(('axis', 'x', 'y', 'alternate'), [
    ('x', 6, 0, True), ('x', 0, 12, False), ('y', 12, 0, False), ('y', 0, 12, True),
])
def test_switch_dispatch_and_followup_share_one_cooldown(axis, x, y, alternate):
    cue = rule(position_switch=dict(axis=axis, at=.5, control='d'), follow_up=[dict(control='w', at_ms=100)])
    detector = ColorOnsets([cue], 1.)
    writer, sent, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=[], cues=[cue])
    tick(1.)
    detector.observe(screen(28), 1.)
    detector.observe(screen(x, y), 1.03)
    tick(1.03, extra_edges=tuple(detector.edges))
    key = 'd' if alternate else 'a'
    assert sent == [(key, True)]
    active = writer.review_snapshot()['active_reaction']
    assert active['centroid_xy'] == ((x+6)/24, (y+6)/24)
    assert active['control'] == key
    event = writer.chunks.cue_events[-1]
    assert event['alternate'] is alternate
    tick(1.14, extra_edges=(CueEdge(0, 0, (0., 0.) if alternate else (1., 1.)),))
    assert sent[-1] == ('w', True)
    assert writer.chunks.cue_events[-1]['state'] == 'cooldown'
    assert event['presses'] == {key: 1, 'w': 1}


def test_unavailable_control_and_illegal_overlap_are_rejected_before_dispatch():
    policy = Drive(view='pan', keys=[], cues=[rule()])
    with pytest.raises(ComputerUseError, match='authorized'):
        policy.authorize(SimpleNamespace(area=REGION, controls=['a']))
    policy.authorize(SimpleNamespace(area=REGION, controls=['a', 'd']))
    with pytest.raises(ValueError, match='Overlapping'):
        rule(follow_up=[dict(control='d')])
    with pytest.raises(ValueError, match='area rise'):
        rule(pattern='horizontal')
    with pytest.raises(ValueError, match='area rise'):
        rule(rise=None, fall=.1)
    with pytest.raises(ValueError, match='distinct'):
        rule(control='d')
