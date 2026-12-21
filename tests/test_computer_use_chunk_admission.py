"""A local reaction must not silently consume a new policy's opening inputs."""
import pytest

from src.computer_use.realtime.drive import Drive
from tests.test_computer_use_live_cadence import RULES, scheduler_fixture


CUES = [dict(c, hold_ms=600) for c in RULES]
COMBO = dict(steps=[dict(control='mouse_left'), dict(control='w', at_ms=110, duration_ms=220)])


def waiting(wait_ms=None, *, immediate=False):
    writer, sent, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=[], cues=CUES)
    tick(1.)
    if not immediate:
        tick(1.01, 0)
    writer.pending = 2, Drive(view='pan', keys=[], cues=CUES, chunk=COMBO, chunk_wait_ms=wait_ms)
    tick(1.1, 0 if immediate else None, generation=2)
    return writer, sent, tick


@pytest.mark.parametrize('immediate', [False, True])
def test_first_available_tick_starts_a_new_chunk_at_zero(immediate):
    writer, sent, tick = waiting(900, immediate=immediate)
    old = writer.review_snapshot()['chunk_waits'][0]
    assert old['state'] == 'waiting' and old['policy'] == 2
    tick(1.45, generation=2)
    assert sent == [('a', True)]
    tick(1.71, generation=2)
    assert sent == [('a', True), ('a', False), ('mouse_left', True)]
    tick(1.83, generation=2)
    assert writer.down == {'w'}
    tick(2.1, generation=2)
    assert not writer.down
    event = writer.stats()['chunk_waits'][0]
    assert event['state'] == 'started' and event['delay_ms'] == 610
    assert event['presses'] == {'mouse_left': 1, 'w': 1}
    assert old['state'] == 'waiting' and old['presses'] == {}


@pytest.mark.parametrize('wait', [0, 300, 500])
def test_late_chunk_expires_as_a_whole(wait):
    writer, sent, tick = waiting(wait)
    tick(1.65, generation=2)
    tick(1.82, generation=2)
    assert sent == [('a', True), ('a', False)]
    assert writer.review_snapshot()['chunk_waits'][0]['state'] == 'expired'
    with pytest.raises(ValueError, match='requires a chunk'):
        Drive(view='pan', keys=[], chunk_wait_ms=wait)


@pytest.mark.parametrize('how', ['replacement', 'interrupt', 'takeover'])
def test_pending_input_cannot_survive_supersession_or_interruption(how):
    writer, sent, tick = waiting()
    if how == 'interrupt':
        writer.release()
        assert not writer.chunks.base
    else:
        if how == 'takeover':
            writer.take_over_frame = 1010
        writer.pending = 3, Drive(view='pan', keys=['d'], cues=CUES)
        tick(1.19, generation=3)
        assert writer.down == ({'d'} if how == 'takeover' else {'a'})
        tick(1.8, generation=3)
        assert writer.down == {'d'}
    event = writer.stats()['chunk_waits'][0]
    assert event['state'] == ('cancelled' if how == 'interrupt' else 'superseded')
    assert ('mouse_left', True) not in sent and ('w', True) not in sent


def test_release_retires_unstarted_chunks_and_active_reactions():
    writer, _, tick = waiting()
    writer.release()
    assert writer.stats()['chunk_waits'][0]['state'] == 'cancelled'
    assert writer.stats()['cue_events'][0]['state'] == 'cancelled'
    assert not writer.chunks.base and not writer.chunks.reflex and not writer.down


def test_further_interruptions_dont_replay_a_started_tap():
    writer, sent, tick = waiting()
    tick(1.62, generation=2)
    tick(1.64, 1, generation=2)
    tick(2.26, generation=2)
    assert sent.count(('mouse_left', True)) == 1 and not writer.down
    assert len(writer.stats()['chunk_waits']) == 1
