from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.cue_memory import EntryExample, entry_choices, remember_cues
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.live import Decision, live_tool, LiveDecisionError
from src.computer_use.realtime.color_cues import ColorCue
from src.computer_use.realtime.directions import STANDARD
from src.computer_use.realtime.drive import Drive


BOX = dict(x=0, y=0, width=40, height=20)


def cue():
    return ColorCue(region=BOX, hue=126, rise=.2, control='z', during_gauge=True,
                    follow_up=[dict(control='x', at_ms=150)])


def test_campaign_restores_candidates_without_authorizing_or_changing_original_gate(tmp_path):
    strategy = Strategy()
    events = [dict(policy=1, cue_index=0, frame=12, hue=126, pattern=cue().pattern, triggered=True, presses={'z':1})]
    events.append(dict(events[0], frame=13, presses={}))
    events.append(dict(events[0], frame=16, yielded={'x':1}))
    events.append(dict(events[0], frame=30, policy=2))
    remember_cues(strategy.cue_examples, {1:[cue()], 2:[cue()]}, events, (100, 80), 'example')
    archive = Archive(tmp_path/'bindings', 'sample')
    archive.save(strategy)
    loaded = Strategy()
    archive.restore(loaded)
    signal, = loaded.cue_examples
    assert signal.frames == [12, 30] and signal.cue.during_gauge
    assert not signal.available((100, 80), ['z'])
    assert not signal.available((200, 80), ['z', 'x'])
    assert signal.available((100, 80), ['x','z'])
    scope = NS(area=NS(width=100, height=80), controls=['x', 'z'])
    attempt = NS(signals={1:signal}, directions=STANDARD, current=NS(receipt=NS(source=None)))
    decision = Decision(kind='drive', summary='use now', drive=Drive(view='pan', keys=[]), arm_now=[1])
    drive, _ = Attempt.resolve(attempt, decision, decision.drive, scope, None, None)
    assert not drive.cues[0].during_gauge and signal.cue.during_gauge
    assert drive.cues[0].response() == cue().response()
    attempt.signals = {}
    with pytest.raises(LiveDecisionError):
        Attempt.resolve(attempt, decision, decision.drive, scope, None, None)


def test_signal_choices_are_scoped_to_learning_and_no_duplicate_arming():
    assert 'arm_now' not in live_tool(['x'])['parameters']['properties']
    props = live_tool(['x'], learning=True, signals=(2,4))['parameters']['properties']
    assert props['arm_now']['items']['enum'] == [2,4]
    with pytest.raises(ValueError):
        Decision(kind='drive', summary='duplicate', drive=Drive(view='pan', keys=[]), arm_now=[1,1])


def test_entry_choices_only_restore_scoped_drives():
    drive = Drive(view='pan', keys=[], on_gauge=dict(region=BOX, action=dict(steps=[dict(control='z')])))
    example = EntryExample(width=100, height=80, source='test', drive=drive)
    scope = NS(area=NS(width=100, height=80), controls=['x'])
    assert not entry_choices([example], scope, ())
    scope.controls.append('z')
    assert entry_choices([example, example], scope, ()) == (drive,)
    scope.area.width = 101
    assert not entry_choices([example], scope, ())
