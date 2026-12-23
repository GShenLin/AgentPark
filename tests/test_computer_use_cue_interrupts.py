"""A cue may resume only the deferred, still authorized part of a response."""
from types import SimpleNamespace

import pytest

from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.color_cues import ColorCue, CueEdge


def cue(control, **kw):
    return ColorCue(region=dict(x=0, y=0, width=80, height=16), hue=0, rise=.25,
                    control=control, **kw)


def fire(runner, rule, now):
    signal = SimpleNamespace(seq=round(1000*now), captured=now,
                             match=SimpleNamespace(generation=1, cue_levels=()))
    runner.respond_to_cue(rule, CueEdge(0), signal, now)
    for key in runner.active_controls(now)[0]:
        runner.record_press(key, origin=f'reflex:{runner.reflex.reason}', reflex=runner.reflex)


def interrupted(budget):
    r = ChunkRunner()
    first = cue('s', hold_ms=900, resume_within_ms=budget,
                follow_up=[dict(control='r', at_ms=50, count=3, every_ms=200)])
    second = cue('a', hold_ms=120)
    fire(r, first, 0.)
    assert r.active_controls(.06)[0] == {'s', 'r'}
    r.record_press('r', origin=f'reflex:{r.reflex.reason}', reflex=r.reflex)
    fire(r, second, .1)
    assert r.active_controls(.2)[0] == {'a'}
    return r, first, second


def test_interrupted_tail_does_not_replay_a_hold_or_past_press():
    r, _, _ = interrupted(200)
    assert r.active_controls(.23) == (set(), True)
    assert r.active_controls(.39)[0] == {'r'}
    assert r.active_controls(.5)[0] == set()
    assert r.active_controls(.59)[0] == {'r'}
    assert r.active_controls(.74) == (set(), False)
    event = r.cue_events[0]
    assert (event['state'], event['resumes']) == ('finished', 1)
    assert event['presses'] == {'s': 1, 'r': 1}  # only confirmed input edges


@pytest.mark.parametrize('budget,expected', [(0, 'interrupted'), (100, 'expired')])
def test_deferred_response_expires(budget, expected):
    r, _, _ = interrupted(budget)
    assert r.active_controls(.23) == (set(), False)
    assert r.cue_events[0]['state'] == expected
    assert not r.active_controls(.39)[0]


@pytest.mark.parametrize('reset', ['clear', 'replace'])
def test_new_policy_or_loss_invalidates_suspended_reaction(reset):
    r, _, second = interrupted(200)
    if reset == 'clear':
        r.clear()
    else:
        r.set_policy(None, [second], .21)
    assert r.cue_events[0]['state'] == 'cancelled'
    assert r.active_controls(.23) == (set(), False)
    assert r.active_controls(.39) == (set(), False)


def test_cooldowns_do_not_collide_between_distinct_sensors_with_same_action():
    r = ChunkRunner()
    fire(r, cue('shift', min_value=100), 1.)
    fire(r, cue('shift', min_value=150), 1.15)
    fire(r, cue('shift', min_value=100), 1.2)
    assert [e['triggered'] for e in r.cue_events] == [True, True, False]
