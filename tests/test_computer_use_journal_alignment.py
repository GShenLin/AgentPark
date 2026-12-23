"""A decision can wait for verified player input without holding the device writer."""
from threading import Event, Thread
from time import perf_counter
from types import SimpleNamespace as NS

import pytest

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.progress import ProgressLedger
from src.computer_use.realtime.cooperation import CooperativePlay
from src.computer_use.realtime.engine import ReflexEngine
from src.computer_use.realtime.player_evidence import PlayerTimeline
from src.computer_use.realtime.visual_events import VisualEvents
from tests.test_computer_use_player_timeline import edge, sample


def make_engine():
    return ReflexEngine(10., NS(player_hold='none', confirmations=1), Event(), frame_age_limit=.35)


def test_waiting_reader_does_not_block_writer_or_chase_newer_frames():
    engine = make_engine()
    inputs = ActionInputs(dict(id=9), None)
    inputs.origin -= .1
    inputs.player = NS(shared_state=lambda: (2, frozenset()))
    partner = CooperativePlay(inputs, ['e'])
    partner.timeline.sample(sample(), 60)
    frame = NS(captured=inputs.origin+.08, seq=10)
    engine.latest_frame = frame
    engine.signal = NS(seq=10, streak=2, since=1, match=NS(status_revision=0))
    engine.scheduler = NS(partner=partner, pending=None, paused_at=None, onset=1, applied_seq=0,
                          reactions=NS(status_revision=0), search_settling=False, visual=VisualEvents(),
                          awaiting_feedback_frame=lambda _: False,
                          review_snapshot=lambda captured: partner.review(round((captured-inputs.origin)*1000)))

    def update():
        with engine.condition:
            if not engine.condition.wait_for(lambda: engine.requested_through == frame.captured, 1):
                engine.token.trigger('closed')
                return
            # The writer can still publish an input and a new image while the reader is waiting.
            partner.actor.record(87, 'a', True)
            engine.latest_frame = NS(captured=inputs.origin+.11, seq=11)
            engine.signal = NS(seq=11, streak=3, since=1, match=NS(status_revision=0))
        inputs.player.snapshot = lambda origin, cutoff: (cutoff(), sample(edge('e', 79), edge('e', 90, False)))[1]
        engine._control_context(inputs)

    thread = Thread(target=update, daemon=True)
    thread.start()
    try:
        history = ObservationHistory(None)
        view, _, state, _ = history.next_frame(engine, 9)
        assert view is frame and 'actor_actions' not in state
        player = state['player_actions']
        assert player['through_ms'] == player['frame_ms'] == 80
        assert player['actions'] == [dict(control='e', at_ms=79, duration_ms=1, continued=False, held=True)]
        following = partner.review(99)
        assert following['actor_actions']['actions'][0][1] == 87
        assert following['player_actions']['actions'][0]['continued']
        assert len(history.journal_wait_ms) == 1
    finally:
        engine.token.trigger('closed')
        with engine.condition:
            engine.condition.notify_all()
        thread.join(1)
    assert not thread.is_alive()


def test_covered_read_requires_no_probe_and_cancelled_or_old_frame_cannot_pass():
    engine = make_engine()
    flag = Event()
    now = engine.verified_through = perf_counter()
    with engine.condition:
        assert engine.cover_inputs(now, flag)
        assert engine.requested_through == 0.
        assert not engine.cover_inputs(now-1., flag)
        flag.set()
        assert not engine.cover_inputs(now, flag)
        flag.clear()
        engine.token.trigger('closed')
        assert not engine.cover_inputs(now, flag)


@pytest.mark.parametrize('bad', [dict(available=False), dict(available=True, truncated=True)])
def test_loss_of_probe_marks_the_whole_unverified_interval(bad):
    timeline = PlayerTimeline(['w'])
    timeline.sample(sample(), 10)
    timeline.sample(bad, 50)
    assert timeline.window(0, 10) is None
    assert timeline.window(11, 35)['incomplete']
    assert timeline.window(44, 50)['incomplete']
    timeline.sample(sample(), 80)
    assert timeline.window(51, 80) is None


def test_a_delayed_control_journal_does_not_establish_a_solo_demonstration():
    journal = PlayerTimeline(['w'])
    journal.sample(sample(edge('w', 10), edge('w', 35, False)), 55)
    history = ProgressLedger(None)
    history.observe('game', 1, ('image', '', 'A'), [], True)
    pair = history.observe('game', 2, ('image', '', 'B'), [], True, player_actions=journal.window(0, 60))
    assert pair.player_actions['through_ms'] == 55
    assert pair.demonstrated is None
