"""A reaction may terminate only on a confirmed fresh observation or its own deadline."""
from types import SimpleNamespace

import pytest

from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.color_cues import ColorOnsets
from tests.test_computer_use_sustained_cues import rule, image


@pytest.mark.parametrize('edge', ['rise', 'fall'])
def test_visual_return_shortens_only_the_same_reaction_after_sustained_clearance(edge):
    rising = edge == 'rise'
    cue = rule(**{edge: .25}, hold_ms=3000, restart_loop=True,
               end_when=dict(level=.1 if rising else .9, stable_ms=200),
               recovery_ms=150, follow_up=[dict(control='r', at_ms=1100)],
               requires=dict(region=dict(x=0, y=24, width=100, height=20), hue=120, min_fraction=.6))
    sensor = ColorOnsets([cue], 1.)
    runner = ChunkRunner()
    base = ActionChunk(steps=[dict(control='q'), dict(control='d', at_ms=100)], repeat=True, repeat_from_ms=100)
    runner.set_policy(base, [cue], 0.)
    event = {}
    assert runner.trigger_reflex(cue.response(), 'test', 1., cue=cue, cooldown_ms=0, event=event)

    def read(t, n, present=True):
        sensor.observe(image(n if rising else 100-n, present), t)
        signal = SimpleNamespace(captured=t, match=SimpleNamespace(response_levels=tuple(sensor.response_levels.items())))
        runner.observe_clearance([cue], signal)
        return runner.active_controls(t)[0]

    assert read(1.05, 40) == {'a'}
    assert read(1.10, 3) == {'a'}
    assert read(1.25, 55) == {'a'}
    assert read(1.31, 9) == {'a'}
    assert read(1.45, 0, False) == {'a'}
    assert read(1.55, 0) == {'a'}
    assert read(1.72, 0) == {'a'}
    assert read(1.76, 0) == set()
    assert event['cleared_ms'] == 760
    assert read(1.90, 0) == set()
    assert read(1.92, 0) == {'d'}
    assert event['state'] == 'finished'
    assert 'r' not in read(2.12, 0)


def test_persistent_signal_cannot_extend_the_original_duration():
    cue = rule(rise=.2, hold_ms=800, end_when=dict(level=.05, stable_ms=200))
    runner = ChunkRunner()
    assert runner.trigger_reflex(cue.response(), 'test', 1., cue=cue, cooldown_ms=0)
    duplicate = {}
    assert not runner.trigger_reflex(cue.response(), 'test', 1.7, cue=cue, cooldown_ms=50, event=duplicate)
    assert duplicate['state'] == 'coalesced'
    assert runner.active_controls(1.79)[0] == {'a'}
    assert runner.active_controls(1.81)[0] == set()
    assert runner.reflex is None
    assert runner.trigger_reflex(cue.response(), 'test', 1.82, cue=cue, cooldown_ms=50)


def test_continuous_reaction_still_yields_to_another_rule():
    cue = rule(rise=.2, hold_ms=800, end_when=dict(level=.05, stable_ms=200))
    runner = ChunkRunner()
    event = {}
    assert runner.trigger_reflex(cue.response(), 'test', 1., cue=cue, cooldown_ms=0, event=event)
    other = rule(rise=.3, hold_ms=140)
    assert runner.trigger_reflex(other.response(), 'test', 1.1, cue=other, cooldown_ms=50)
    assert event['state'] == 'interrupted'


@pytest.mark.parametrize('overrides', [dict(pattern='left_bar'), dict(resume_within_ms=700),
                                       dict(hold_ms=40)])
def test_incompatible_response_is_rejected(overrides):
    with pytest.raises(ValueError):
        rule(rise=.1, end_when=dict(level=.05, stable_ms=60), **overrides)
