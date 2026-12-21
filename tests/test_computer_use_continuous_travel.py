"""Device-free travel across long model responses, interruptions, and co-play."""
from dataclasses import replace

import pytest

from src.computer_use.fast_actor.live import live_tool
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.travel import timing_hint
from tests.test_computer_use_cooperation import shared_writer
from tests.test_computer_use_live_cadence import scheduler_fixture


def test_consecutive_long_reviews_need_a_single_press_and_release():
    writer, events, tick = scheduler_fixture()
    for i, t in enumerate((1., 4.94, 11.0, 14.72), 1):
        writer.pending = i, Drive(view='pan', keys=['w'], travel=True)
        tick(t, generation=i)
        assert writer.awaiting_feedback_frame(t+.25)
        assert not writer.awaiting_feedback_frame(t+.6)
        tick(t+2., generation=i)
    assert events == [('w', True)]
    assert [e['gap_ms'] for e in writer.stats()['movement_handoffs']] == [0]*3
    writer.pending = 5, Drive(view='pan', keys=[])
    tick(17., generation=5)
    writer.release()
    assert events == [('w', True), ('w', False)]


def test_hard_deadlines_are_measured_without_replaying_or_extending():
    writer, events, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True, keys_ms=800, review_ms=150)
    tick(1.)
    assert not writer.awaiting_feedback_frame(1.2)
    tick(1.8)
    tick(3.)
    assert events == [('w', True), ('w', False)]
    writer.pending = 2, Drive(view='pan', keys=['a'], travel=True)
    tick(4.5, generation=2)
    assert writer.state_snapshot()['last_movement_handoff'] == dict(previous=1, policy=2, gap_ms=2700)
    writer.pending = 3, Drive(view='pan', keys=[])
    tick(5., generation=3)
    writer.pending = 4, Drive(view='pan', keys=['a'], travel=True)
    tick(7., generation=4)
    assert len(writer.stats()['movement_handoffs']) == 1


def test_travel_requires_keys_and_respects_scope():
    with pytest.raises(ValueError, match='Travel'):
        Drive(view='pan', keys=[], travel=True)
    assert 'travel' not in live_tool(['move_relative'])['parameters']['properties']['drive']['properties']
    assert 'travel' in live_tool(['w'])['parameters']['properties']['drive']['properties']


def test_continuous_travel_yields_overlap_and_does_not_repress_on_player_release():
    writer, events, tick, player = shared_writer()
    writer.pending = 1, Drive(view='pan', keys=['w','d'], travel=True)
    tick(1.)
    player.add('w')
    tick(1.2)
    assert writer.down == {'d'} and ('w', False) not in events
    player.clear()
    tick(6.8)
    assert writer.down == {'d'} and events.count(('w', True)) == 1
    writer.release()
    assert writer.down == set() and events[-1] == ('d', False)


def test_missing_frame_does_not_erase_travel_or_create_a_handoff():
    writer, events, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True)
    tick(1.)
    writer.tick(None, 1, Tuning(), lambda: False)
    tick(1.02)
    assert events == [('w', True)]
    assert writer.drive.travel and not writer.travel.history


def test_preexisting_or_stale_stillness_cannot_stop_fresh_travel():
    writer, events, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=['w'], travel=True)
    tick(1.)
    match = DriveMatch(score=1., x=0, y=0, scale=1., anchor_score=1., generation=1,
                       offset=None, stuck=True)
    def update(t, m):
        writer.clock = lambda: t
        signal = Signal(revision=1, seq=round(t*1000), captured=t, arrived=t, since=1.,
                        streak=2, match=m, controls=())
        writer.tick(signal, 1, Tuning(), lambda: False)
    update(1.21, match)
    update(1.55, replace(match, generation=0))
    assert writer.down == {'w'}
    update(1.6, match)
    assert writer.down == set() and writer.stats()['stillness_stops'] == 1
    assert writer.state_snapshot()['travel'] == 'stopped_on_stillness'
    writer.clock = writer.feedback.clock
    tick(4.2)
    assert events == [('w', True), ('w', False)]
    writer.pending = 2, Drive(view='pan', keys=['w'], travel=True)
    tick(4.3, generation=2)
    assert writer.down == {'w'} and not writer.travel.stopped


def test_timing_estimate_uses_recent_observations_only():
    assert timing_hint([], 0) is None
    assert timing_hint([4200, 4900, 3000], 1700) == dict(
        samples=3, median_ms=4200, p90_ms=4900, estimated_wait_after_release_ms=2500)
    assert timing_hint([80000]*4+[2000]*12, None) == dict(samples=12, median_ms=2000, p90_ms=2000)
