from types import SimpleNamespace
import pytest

from src.computer_use.realtime.color_cues import ColorCue
from src.computer_use.realtime.drive_feedback import ReactionEvidence


def frame(at, fill):
    levels = ((0, fill),) if fill is not None else ()
    return SimpleNamespace(captured=at, match=SimpleNamespace(cue_levels=levels))


def meter(x=0):
    return ColorCue(region=dict(x=x, y=0, width=85, height=12), hue=0,
                    pattern='left_bar', below=.3, control='r', confirmations=3)


def test_observe_before_and_after_finished_response_only():
    history = ReactionEvidence()
    event = dict(state='active', presses={'r':1})
    cues = [meter()]
    history.begin(event, cues, frame(3., .2))
    history.observe(cues, frame(3.1, .4))
    event['state'] = 'finished'
    history.observe(cues, frame(3.3, .6))
    history.observe(cues, frame(3.4, .99))
    assert 'observed_bars' not in event
    history.observe(cues, frame(3.5, .55))
    assert event['observed_bars'] == {0:dict(before=.2, after=.6, at_ms=500)}
    assert history.event is None


def test_review_distinguishes_two_bars_even_when_color_and_direction_are_identical():
    from tests.test_computer_use_live_cadence import scheduler_fixture
    from src.computer_use.realtime.drive_contracts import Drive

    writer, _, tick = scheduler_fixture()
    writer.pending = 1, Drive(view='pan', keys=[], cues=[meter(), meter(50)])
    tick(1.)
    tick(1.1, cue=1)
    event = writer.review_snapshot()['recent_reactions'][0]
    assert event['region'] == (50, 0, 85, 12)
    assert event['cue_index'] == 1
    assert event['threshold'] == .3
    assert event['trigger'] == ('left_bar', 'below', 0)


@pytest.mark.parametrize('loss', ['clear','hidden','moved','cancelled','no_input','zero','new_cue'])
def test_never_attach_unrelated_bar_to_event(loss):
    history = ReactionEvidence()
    event = dict(state='finished', presses={'r':1})
    cues = [meter()]
    history.begin(event, cues, frame(3., .2))
    history.observe(cues, frame(3.2, .5))
    if loss == 'clear':
        history.clear()
    elif loss in ('hidden', 'zero'):
        history.observe(cues, frame(3.3, None if loss == 'hidden' else 0.))
    elif loss == 'moved':
        history.observe([meter(2)], frame(3.3, .6))
    elif loss == 'cancelled':
        event['state'] = 'cancelled'
    elif loss == 'no_input':
        event['presses'] = {}
    else:
        history.begin(dict(state='active', presses={}), cues, frame(3.3, .2))
    for at in (3.4, 3.5, 3.6):
        history.observe(cues, frame(at, .7))
    assert 'observed_bars' not in event
