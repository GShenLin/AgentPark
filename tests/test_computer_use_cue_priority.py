"""Visual response ranking, finite priority and actor authority."""
import numpy as np
import pytest

from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets
from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture


def test_simultaneous_onsets_rank_highest_first_with_stable_ties():
    cues = [ColorCue(**RULES[0], priority=rank) for rank in (0, 2, 2, 1)]
    sensor = ColorOnsets(cues, 1.)
    img = np.zeros((24, 24, 3), dtype=np.uint8)
    assert sensor.observe(img, 1.) is None
    img[:, :, 1] = 255
    assert sensor.observe(img, 1.03) == 1
    assert [edge.index for edge in sensor.edges] == [1, 2, 3, 0]


def setup():
    writer, edges, tick = scheduler_fixture()
    cues = [dict(RULES[0], hold_ms=500, priority=2, priority_ms=240), dict(RULES[1], hold_ms=220),
            dict(RULES[1], hold_ms=190, priority=3)]
    policy = Drive(view='pan', keys=[], cues=cues)
    writer.pending = 1, policy
    tick(1.)
    tick(1.1, 0)
    return writer, edges, tick, policy


def test_lower_priority_does_not_consume_cooldown_or_replay_after_window():
    writer, edges, tick, _ = setup()
    tick(1.27, 1)
    snap = writer.review_snapshot()
    assert snap['active_reaction']['priority_remaining_ms'] == 70
    assert snap['priority_skips'] == [dict(frame=1270, control='d', cue_index=1, blocked_by_frame=1100)]
    assert writer.chunks.cue_events[-1]['state'] == 'lower_priority'
    tick(1.35)
    assert edges == [('a', True)]
    assert 'priority' not in writer.review_snapshot()['active_reaction']
    tick(1.38, 1)
    assert edges == [('a', True), ('a', False), ('d', True)]


def test_higher_priority_and_deliberate_actor_takeover_are_still_immediate():
    writer, edges, tick, policy = setup()
    tick(1.12, 2)
    assert edges[-1] == ('d', True)
    writer.take_over_frame = writer.review_snapshot()['active_reaction']['frame']
    writer.pending = 2, Drive(view='pan', keys=['w'], cues=policy.cues)
    tick(1.15, generation=2)
    assert edges[-2:] == [('d', False), ('w', True)]
    assert writer.chunks.cue_events[-1]['state'] == 'withdrawn'


@pytest.mark.parametrize('priority,ms', [(0, 10), (2, 501), (1, 0), (-1, 20)])
def test_priority_window_must_be_explicit_and_finite(priority, ms):
    with pytest.raises(ValueError):
        ColorCue(**RULES[0], priority=priority, priority_ms=ms, hold_ms=500)
