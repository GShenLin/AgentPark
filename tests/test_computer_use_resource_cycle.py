"""Window-free tests for resource transitions, control selection and cross-run review."""
from dataclasses import replace
import json
from threading import Event
from types import SimpleNamespace as NS

import numpy as np
import pytest

from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.review import timeline
from src.computer_use.fast_actor.learning.teaching import Curriculum
from src.computer_use.fast_actor.learning.tutor import Tutor
from src.computer_use.realtime.bar_state import BarReading
from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets
from src.computer_use.realtime.drive import Drive, DriveMatch
from src.computer_use.realtime.learned_state import StateMonitor
from src.computer_use.realtime.policy import Signal, Tuning
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.player_teaching import TeachingInbox
from tests.test_computer_use_live_cadence import scheduler_fixture
from tests.test_computer_use_teaching import footage, edges, proposal


def bar(**overrides):
    args = dict(region=dict(x=0, y=0, width=100, height=12), hue=120,
                pattern='left_bar', below=.5, confirmations=2, control='a',
                requires=dict(region=dict(x=0, y=14, width=15, height=12),
                              min_fraction=.9, hue=0),
                depletion=dict(resume_at=.9, avoid=['mouse_left']))
    return ColorCue(**{**args, **overrides})


def read(sensor, fill, hud=True):
    pixels = np.zeros((30, 100, 3), np.uint8)
    pixels[:12, :fill, 1] = 240
    if hud:
        pixels[14:26, :15, 2] = 240
    sensor.observe(pixels)
    edge = sensor.observe(pixels)
    return sensor.readings[0], edge


def test_empty_requires_independent_visible_marker_and_refill_has_own_exit():
    sensor = ColorOnsets([bar()], 1.)
    assert read(sensor, 98)[0].state == 'above'
    empty, edge = read(sensor, 0)
    assert (empty.state, empty.level, edge) == ('empty', 0, 0)
    for fill in (2, 45, 65, 89):
        state, edge = read(sensor, fill)
        assert state.state == 'refilling' and state.unavailable == ('mouse_left',)
        assert edge is None
    assert read(sensor, 92)[0].unavailable == ()
    hidden, edge = read(sensor, 0, False)
    assert edge is None and hidden.state == 'unknown' and hidden.level is None
    plain = ColorOnsets([bar(requires=None, depletion=None)], 1.)
    read(plain, 98)
    hidden, edge = read(plain, 0)
    assert edge is None and hidden.level is None
    with pytest.raises(ValueError, match='independent marker'):
        bar(requires=None)
    with pytest.raises(ValueError, match='available controls'):
        bar(depletion=dict(avoid=['a'], resume_at=.9))


def test_fresh_actor_rule_applies_to_base_and_releases_only_the_affected_control():
    writer, events, _ = scheduler_fixture()
    writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *args: None)
    writer.short.publish(1, None)
    writer.pending = 1, Drive(view='pan', keys=['w'], button='mouse_left', hold_ms=200, interval_ms=300)
    sensor = ColorOnsets([bar()], 1.)
    def tick(t, fill):
        reading, _ = read(sensor, fill)
        writer.clock = lambda: t
        match = DriveMatch(1., 0, 0, 1., None, 1, None, resources=(reading,))
        signal = Signal(round(1000*t), t, t, 1, match, {}, None, 0)
        writer.tick(signal, 1, Tuning(), lambda: False)
    tick(1., 100)
    tick(1.05, 0)
    tick(1.4, 70)
    assert writer.down == {'w'} and events.count(('mouse_left', True)) == 1
    assert writer.stats()['withheld_states'][0]['controls'] == ['mouse_left']
    tick(1.5, 95)
    assert writer.down == {'w', 'mouse_left'} and events.count(('w', True)) == 1


def test_review_separates_actual_input_effects_from_an_idle_loss():
    clip = footage()
    loss = Loss(8, 800, 840, .5, .2)
    samples = tuple(replace(s, loss=loss if s.frame == 8 else None,
                    resources=(BarReading(0, (0, 0, 100, 12), 1 if s.frame < 3 else .2,
                                          'above' if s.frame < 3 else 'low'),)) for s in clip.samples)
    _, data, _ = timeline(replace(clip, samples=samples, inputs=edges()))
    assert data['action_effects'][0]['bars'][0]['after'] == .2
    assert data['timed_losses'][0]['actor_gap']['idle_before_loss_ms'] == 455
    assert data['timed_losses'][0]['resources_at_loss'][0]['state'] == 'low'
    assert [e['state'] for e in data['resource_transitions']] == ['above', 'low']


@pytest.mark.parametrize('explicit', [True, False])
def test_intermission_teaching_is_a_hypothesis_only(explicit):
    note = 'Panel is unavailable until recharge'
    options = LearningOptions(teachings=[note] if explicit else [])
    clip = footage()
    episode = NS(frames=list(clip.samples), short=NS(controls={'f'}), edges=[], monitor=StateMonitor(),
                 player_trace=None, clip=lambda *, through_frame=None, wait_shadow=True: clip)
    class Reviewer:
        def structured_review(self, name, contract, *args, prompt_text, **kwargs):
            entry, = json.loads(prompt_text)['teachings']
            assert entry['at_ms'] is None
            assert entry['number'] == (-1 if explicit else 0)
            return proposal(teaching=entry['number'], reported_claim=note, source='statement',
                            before=0, after=9, visual=None)
        def close(self):
            pass
    tutor = Tutor(TeachingInbox(), Reviewer, Event(), 'Player reports '+note, Curriculum(),
                  preplay=options.teachings, inspect_brief=True)
    tutor.tick(episode, 0)
    tutor.finish(episode)
    assert tutor.events[0]['status'] == 'post_play', tutor.events
    assert len(tutor.curriculum.rules) == 1
    assert not tutor.curriculum.rules[0].verified
    assert tutor.curriculum.rules[0].evidence[0].feedback == 'unclear'


def test_mission_brief_cannot_credit_an_unreported_statement():
    book = Curriculum()
    result = proposal(teaching=0, reported_claim='invented', source='statement')
    changes = book.apply(result, footage(), set(range(10)), {0}, {'f'}, 'clip', brief='Finish task')
    assert not book.rules and changes[0]['reason'] == 'unattributed_brief'


def test_unrelated_cue_change_preserves_pending_refill():
    first = ColorOnsets([bar()], 1.)
    read(first, 100)
    read(first, 0)
    changed = ColorOnsets([bar(control='d', depletion=None), bar()], 1.)
    changed.carry_bars(first)
    read(changed, 68)
    assert changed.readings[1].state == 'refilling'
    assert changed.readings[0].state == 'above'


def test_no_replayed_tap_or_cancelled_trial_after_stale_capture():
    writer, events, tick = scheduler_fixture()
    writer.short = ShortHorizon(frozenset(), writer.scope.controls, lambda *args: None)
    writer.short.publish(4, None, allow_experiment=True)
    writer.pending = 4, Drive(view='pan', keys=['w'], chunk=dict(
        steps=[dict(control='a', at_ms=100, duration_ms=80)]))
    epoch = writer.control_epoch
    tick(1., generation=4)
    writer.clock = lambda: 1.6
    writer.tick(None, 1, Tuning(), lambda: False)
    assert writer.drive and not writer.down and not epoch.is_set()
    writer.clock = lambda: 1.62
    tick(1.62, generation=4)
    assert ('a', True) not in events and writer.down == {'w'}
    assert writer.short.generation == writer.generation == 4
    assert writer.last_interrupt == 'input_unavailable' and writer.control_epoch is epoch
