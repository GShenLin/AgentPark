"""A review explicitly supersedes a reaction at the next single-writer tick."""
import pytest

from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture


def active():
    writer, edges, tick = scheduler_fixture()
    cues = [dict(c, hold_ms=600) for c in RULES]
    writer.pending = 1, Drive(view='pan', keys=[], cues=cues)
    tick(1.)
    tick(1.01, 0)
    current = writer.review_snapshot()['active_reaction']
    assert current == dict(frame=1010, control='a', remaining_ms=600)
    return writer, edges, tick, Drive(view='pan', keys=['w'], cues=cues), current['frame']


def test_actor_can_refresh_a_stale_review_without_dropping_its_reaction_or_timed_base():
    writer, edges, tick = scheduler_fixture()
    cues = [dict(RULES[0], hold_ms=600, refresh_review=True)]
    writer.pending = 1, Drive(view='pan', keys=['w'], keys_ms=1900, review_ms=1600, cues=cues)
    before = writer.visual.review
    tick(1.)
    assert writer.awaiting_feedback_frame(1.15)
    tick(1.2, 0)
    fresh = writer.visual.review
    assert before.is_set() and not fresh.is_set()
    assert writer.applied_seq == 1200 and writer.visual.superseded_by == 'cue'
    assert not writer.awaiting_feedback_frame(1.21)
    assert writer.review_snapshot()['active_reaction']['frame'] == 1200
    assert writer.chunks.cue_events[0]['refresh_review']
    assert writer.awaiting_feedback_frame(1.22)
    tick(1.26, 0)
    assert writer.visual.review is fresh and not fresh.is_set()
    assert writer.down == {'a'}
    tick(1.83)
    assert writer.down == {'w'}
    tick(2.94)
    assert edges == [('w', True), ('w', False), ('a', True), ('a', False), ('w', True), ('w', False)]


def test_ordinary_cue_does_not_abort_the_in_flight_decision():
    writer, _, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=[], cues=RULES)
    before = writer.visual.review
    tick(1.)
    tick(1.1, 1)
    assert writer.visual.review is before and not before.is_set()
    assert 'refresh_review' not in writer.chunks.cue_events[0]


@pytest.mark.parametrize('end_pan', [False, True])
def test_response_can_end_current_pan_without_residual_motion_or_blocking_a_new_turn(end_pan):
    writer, _, tick = scheduler_fixture()
    moves = []
    writer.device.relative = lambda x, y: moves.append((x, y))
    cues = [dict(RULES[0], hold_ms=180, end_pan=end_pan, cooldown_ms=900)]
    writer.pending = 1, Drive(view='pan', keys=[], yaw=-1200, pitch=400, pan_ms=510, cues=cues)
    for i in range(0, 681, 10):
        tick(1 + i/1000, 0 if i == 270 else None)
    event = writer.chunks.cue_events[0]
    if end_pan:
        assert event['cancelled_pan_counts'] == (-300, 100)
        assert tuple(map(sum, zip(*moves))) == (-312, 104)
    else:
        assert 'cancelled_pan_counts' not in event
        assert tuple(map(sum, zip(*moves))) == (-612, 204)
    moves.clear()
    writer.pending = 2, Drive(view='pan', keys=[], yaw=1000, pan_ms=80, cues=cues)
    for i in range(0, 151, 10):
        tick(1.7 + i/1000, 0 if i == 20 else None, generation=2)
    assert writer.chunks.cue_events[-1]['state'] == 'cooldown'
    assert sum(x for x, _ in moves) == 80


def test_takeover_changes_controls_once_and_keeps_future_cues():
    w, edges, tick, replacement, frame = active()
    w.take_over_frame = frame
    w.pending = 2, replacement
    tick(1.08)
    assert w.down == {'a'}
    tick(1.1, generation=2)
    assert edges == [('a', True), ('a', False), ('w', True)]
    assert 'active_reaction' not in w.review_snapshot()
    assert w.chunks.cue_events[0]['state'] == 'withdrawn'
    tick(1.4, 0, generation=2)
    assert w.down == {'a'}
    assert w.take_over_frame is None


def test_old_takeover_does_not_cancel_a_new_reaction():
    w, edges, tick, replacement, frame = active()
    tick(1.06, 1)
    w.take_over_frame = frame
    w.pending = 2, replacement
    tick(1.1, generation=2)
    assert w.down == {'d'}
    assert w.review_snapshot()['active_reaction']['frame'] == 1060
    assert ('w', True) not in edges


def test_ordinary_policy_stays_behind_reaction_and_requires_explicit_takeover():
    w, _, tick, replacement, _ = active()
    w.pending = 2, replacement
    tick(1.1, generation=2)
    assert w.down == {'a'}
    tick(1.7, generation=2)
    assert w.down == {'w'}
    with pytest.raises(ValueError, match='takeover'):
        Decision(kind='maintain', summary='hold', take_over=True)
    assert Decision(kind='drive', summary='adapt', drive=replacement, take_over=True).take_over
