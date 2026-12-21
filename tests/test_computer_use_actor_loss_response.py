"""No native devices. Only the actor can arm the local, confirmed-loss response."""
from types import SimpleNamespace as NS

import pytest
from pydantic import ValidationError

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.anticipation import Prediction
from src.computer_use.realtime.chunk_runner import ChunkRunner
from src.computer_use.realtime.short_horizon import ShortHorizon, Trial


def test_active_hold_and_delayed_followup_block_but_recovery_can_share_a_short_response():
    from src.computer_use.realtime.color_cues import ColorCue
    cue = ColorCue(region=dict(x=0, y=0, width=24, height=24), hue=140, rise=.3, control='d',
                   hold_ms=100, recovery_ms=600, follow_up=[dict(control='j', at_ms=200, duration_ms=100)])
    runner = ChunkRunner()
    runner.set_policy(ActionChunk(steps=[dict(control='w', duration_ms=2000)]), [cue], 0.)
    old = dict(frame=12, control='d', state='active')
    assert runner.trigger_reflex(cue.response(), 'cue', 1., cooldown_ms=0, cue=cue, event=old)
    for now in (1.02, 1.14, 1.25):
        attempt = {}
        runner.observed_response(response(), 'confirmed_loss', now, attempt)
        assert attempt['state'] == 'busy' and attempt['blocked_by_frame'] == 12
    late = dict(frame=13, control='z', state='active')
    runner.observed_response(response(), 'confirmed_loss', 1.4, late)
    assert late['during_recovery_ms'] == 500 and late['recovery_of_frame'] == 12
    assert runner.active_controls(1.4) == ({'z'}, True)
    assert runner.active_controls(1.54) == (set(), True)
    assert old['state'] == late['state'] == 'finished'
    assert runner.active_controls(1.905) == ({'w'}, False)
    assert not runner.suppressing_base and runner.chunks_completed == 2


def test_short_response_during_quiet_time_uses_existing_drive_writer_and_keeps_base_released():
    from tests.test_computer_use_live_cadence import REGION, scheduler_fixture
    from src.computer_use.realtime.drive_contracts import Drive
    writer, edges, tick = scheduler_fixture()
    writer.short = ShortHorizon(frozenset(), ['a'], lambda *a: None)
    cue = dict(region=REGION, hue=140, rise=.3, control='d', hold_ms=80, recovery_ms=500)
    writer.pending = 1, Drive(view='pan', keys=['w'], button='mouse_left', cues=[cue])
    tick(1.)
    tick(1.05, cue=0)
    tick(1.14)
    assert not writer.down
    writer.short.publish(1, None, on_loss=response('a'))
    writer.short.confirm_loss(1210, 1, 1.21, writer.control_epoch)
    tick(1.22)
    assert writer.down == {'a'} and writer.short.history[-1]['presses'] == {'a': 1}
    tick(1.36)
    assert not writer.down
    tick(1.64)
    assert writer.down == {'w', 'mouse_left'}
    assert edges.count(('d', True)) == 1 and edges.count(('a', True)) == 1
    writer.release()


def response(control='z'):
    return ActionChunk(steps=[dict(control=control, duration_ms=129)])


@pytest.mark.parametrize('first', ['visual_trial', 'confirmed_loss'])
def test_simultaneous_signals_keep_the_first_actor_branch(first):
    short = ShortHorizon(frozenset({7}), ['z', 'j'], None)
    chunks, epoch = ChunkRunner(), object()
    signal = NS(seq=24, match=NS(generation=3))
    short.publish(3, Trial(rule=7, response=response('j')), on_loss=response())
    prediction = Prediction(7, 24, 1000, .95, None)
    if first == 'visual_trial':
        short.offer(prediction, 3, 1., epoch)
    short.confirm_loss(24, 3, 1., epoch)
    short.offer(prediction, 3, 1., epoch)
    short.select(signal, epoch, chunks, 1.01, .18)
    assert chunks.reflex.reason == first
    assert chunks.reflex.chunk == response('j' if first == 'visual_trial' else 'z')


def test_schema_requires_a_resource_and_independent_authorization():
    for options in ({}, {'learning': True}, {'meter': True}):
        assert 'on_loss' not in live_tool(['z'], **options)['parameters']['properties']
    wire = live_tool(['z'], learning=True, meter=True)['parameters']['properties']['on_loss']
    assert wire['anyOf'][0]['properties']['steps']['items']['properties']['control']['enum'] == ['z']
    with pytest.raises(ValidationError):
        Decision(kind='maintain', summary='invalid', on_loss=response())
    short = ShortHorizon(frozenset(), ['z'], None)
    with pytest.raises(ComputerUseError):
        short.publish(1, None, on_loss=response('j'))
    with pytest.raises(ComputerUseError):
        short.publish(1, None, on_loss=response().model_copy(update={'repeat': True}))


def test_first_drop_selects_one_actor_response_on_the_same_epoch_only():
    short = ShortHorizon(frozenset(), ['z'], None)
    chunks = ChunkRunner()
    epoch = object()
    signal = NS(seq=20, match=NS(generation=3))
    short.confirm_loss(20, 3, .99, epoch)
    assert not short.pending
    short.publish(3, None, on_loss=response())
    short.confirm_loss(20, 2, .99, epoch)
    assert not short.pending
    short.confirm_loss(20, 3, .99, epoch)
    short.select(signal, epoch, chunks, 1., .18)
    assert chunks.reflex.chunk == response() and chunks.reflex.reason == 'confirmed_loss'
    assert short.history[-1]['age_ms'] == 10
    short.confirm_loss(21, 3, 1., epoch)
    assert not short.pending


@pytest.mark.parametrize('why', ['stale', 'generation', 'epoch', 'busy', 'replaced'])
def test_no_late_or_competing_press(why):
    short = ShortHorizon(frozenset(), ['z'], None)
    chunks, epoch = ChunkRunner(), object()
    signal = NS(seq=24, match=NS(generation=3))
    short.publish(3, None, on_loss=response())
    short.confirm_loss(23, 3, 3., epoch)
    if why == 'replaced':
        short.publish(4, None)
    if why == 'epoch':
        epoch = object()
    if why == 'generation':
        signal.match.generation = 4
    if why == 'busy':
        assert chunks.trigger_reflex(response(), 'previous', 3., cooldown_ms=0)
    short.select(signal, epoch, chunks, 3.2 if why == 'stale' else 3.01, .18)
    assert not short.pending
    assert not chunks.reflex or chunks.reflex.reason == 'previous'
    if why != 'replaced':
        assert short.history[-1]['state'] == ('busy' if why == 'busy' else 'stale')
