"""Actor-selected continuation points must preserve time, scope and explicit selection."""
from types import SimpleNamespace

import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import Decision
from src.computer_use.fast_actor.live_memory import Recall
from src.computer_use.realtime.action_space import ActionChunk
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.policy import Box


def make_record(repeat=True):
    return Drive(view='pan', keys=['w'], keys_ms=4200, chunk=dict(steps=[dict(control='r')]),
                 on_gauge=dict(region=dict(x=0, y=20, width=60, height=12), action=dict(
                     steps=[dict(control='a'), dict(control='e', at_ms=110, count=4, every_ms=190)],
                     interval_ms=1200, repeat=repeat, repeat_from_ms=300 if repeat else 0)),
                 cues=[dict(region=dict(x=0, y=0, width=50, height=14), hue=90, rise=.1, control='e')])


def test_loop_resumes_inside_press_train_preserving_cycle_length():
    record = make_record()
    action = record.on_gauge.action
    replay = Decision(kind='recall', summary='continue', recall=dict(slot=0, phase='loop'))
    resolved = replay.resolve((record,), [], [])
    assert resolved.keys == [] and resolved.cues == record.cues and not resolved.on_gauge
    assert resolved.chunk.controls_used() == {'e'} and resolved.chunk.cycle_ms == 900
    assert resolved.chunk.repeat and not resolved.chunk.repeat_from_ms
    assert list(resolved.chunk.steps[0].windows()) == [(0, 90), (190, 280), (380, 470)]
    assert action.steps[1].count == 4 and action.repeat_from_ms == 300
    with pytest.raises(ComputerUseError):
        replay.resolve((make_record(False),), [], [])
    with pytest.raises(ValueError):
        Recall(slot=0, phase='loop', action=action)


def test_arm_uses_only_new_approach_with_revalidated_inputs():
    record = make_record()
    d = Decision(kind='recall', summary='new approach', recall=dict(slot=0, phase='arm'),
                 drive=dict(view='pan', keys=['d'], keys_ms=300))
    out = d.resolve((record,), [], [])
    assert out.keys == ['d'] and out.keys_ms == 300 and out.chunk is None
    assert out.on_gauge == record.on_gauge and out.cues == record.cues
    assert record.keys == ['w'] and record.chunk.steps[0].control == 'r'
    scope = SimpleNamespace(area=Box(x=0,y=0,width=90,height=90), controls=['a','e'])
    with pytest.raises(ComputerUseError):
        out.authorize(scope)
    scope.controls.append('d')
    out.authorize(scope)


def test_arm_rejects_ambiguous_or_missing_policies():
    for invalid in ({}, {'drive':make_record()}, {'reuse_cues':True, 'drive':dict(view='pan', keys=[])}):
        with pytest.raises(ValueError):
            Decision(kind='recall', summary='ambiguous', recall=dict(slot=0, phase='arm'), **invalid)
    with pytest.raises(ValueError):
        Decision(kind='recall', summary='ambiguous', recall=dict(slot=0, phase='active'), drive=make_record())
    with pytest.raises(ValueError):
        Recall(slot=0, phase='arm', prelude=[])
    with pytest.raises(ComputerUseError):
        Recall(slot=0, phase='arm').resolve((make_record(),))
    with pytest.raises(ValueError):
        ActionChunk(steps=[dict(control='a')]).loop_only()


def test_overlapping_opener_finishes_once_and_leaves_a_gap_on_later_cycles():
    from src.computer_use.realtime.chunk_runner import ChunkRunner
    runner = ChunkRunner()
    combo = ActionChunk(steps=[dict(control='w', at_ms=550, duration_ms=1450),
                                dict(control='f', at_ms=1600)], repeat=True, repeat_from_ms=1600)
    runner.set_policy(combo, [], 0.)
    assert runner.active_controls(1.61)[0] == {'w', 'f'}
    assert runner.active_controls(1.95)[0] == {'w'}
    assert runner.active_controls(2.04)[0] == {'f'}
    assert runner.active_controls(2.40)[0] == set()
    assert combo.loop_only().cycle_ms == 430
    assert combo.loop_only().controls_used() == {'f'}


def test_press_train_can_cross_another_controls_loop_start_and_restart():
    from src.computer_use.realtime.chunk_runner import ChunkRunner
    from src.computer_use.realtime.color_cues import ColorCue
    runner = ChunkRunner()
    combo = ActionChunk(steps=[dict(control='a', duration_ms=220, count=2, every_ms=310),
                                dict(control='e', at_ms=100)], repeat=True, repeat_from_ms=100)
    cue = ColorCue(region=dict(x=10, y=20, width=60, height=12), hue=180,
                   rise=.1, control='r', hold_ms=100, restart_loop=True)
    runner.set_policy(combo, [cue], 1.)
    assert runner.active_controls(1.11)[0] == {'a', 'e'}
    assert runner.active_controls(1.58)[0] == {'e'}
    assert runner.active_controls(1.80)[0] == {'a'}
    assert runner.trigger_reflex(cue.response(), 'test', 1.84, cooldown_ms=0, cue=cue)
    assert runner.active_controls(1.85)[0] == {'r'}
    assert runner.active_controls(1.95)[0] == {'e'}
    assert runner.active_controls(2.17)[0] == {'a'}
    assert runner.active_controls(2.42)[0] == {'e'}


def test_extend_entry_preserves_pending_trigger_only_and_never_replays_approach():
    armed = make_record()
    decision = Decision(kind='drive', summary='extend', keep_trigger=True,
                        drive=dict(view='pan', keys=['d'], keys_ms=1400))
    new = decision.resolve((), [], [], armed=armed)
    assert new.on_gauge == armed.on_gauge and new.cues == armed.cues
    assert new.keys == ['d'] and new.keys_ms == 1400 and new.chunk is None
    with pytest.raises(ComputerUseError):
        decision.resolve((armed,), [], [])
    with pytest.raises(ComputerUseError):
        decision.resolve((), [], [], armed=Drive(view='pan', keys=[]))
    for extra in [dict(kind='maintain'), dict(kind='drive', drive=armed),
                  dict(kind='drive', drive=dict(view='pan', keys=[]), reuse_cues=True)]:
        with pytest.raises(ValueError):
            Decision(summary='conflict', keep_trigger=True, **extra)
