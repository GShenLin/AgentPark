from dataclasses import replace
from types import SimpleNamespace

import pytest
import numpy as np

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.fast_actor.live_memory import LiveMemory, Recall, Scene
from src.computer_use.fast_actor.live_observation import entry_context
from src.computer_use.realtime.drive_contracts import Drive
from src.computer_use.realtime.color_cues import ColorCue, ColorOnsets
from src.computer_use.realtime.policy import Box


AREA = Box(x=0, y=0, width=56, height=92)
SCOPE = SimpleNamespace(area=AREA, controls=['a', 'w'], anchor=None, status_region=None)
VIEW = SimpleNamespace(scope=SCOPE, window=dict(id=1, pid=72, process_started=13., app='example'))


def policy(length=1000):
    return Drive(view='pan', keys=['w'], keys_ms=length, on_gauge=dict(
        region=AREA, action=dict(steps=[dict(control='a')])),
        cues=[dict(region=AREA, hue=135, rise=.3, control='w')])


def test_entry_context_preserves_changes_and_order_with_independent_local_references():
    previous = policy()
    same, different = previous.cues[0], ColorCue(region=AREA, hue=140, rise=.3, control='a')
    armed = previous.model_copy(deep=True)
    prompt = entry_context([previous], armed, [different, same])
    assert prompt.count('"rise":0.3') == 2
    assert 'slot[0].on_gauge.action' in prompt
    assert prompt.index('"reserved_cues"') < prompt.index('"hue":140') < prompt.index('slot[0].cues[0]')
    armed = Recall(slot=0, phase='approach', action=dict(steps=[dict(control='w')])).resolve((previous,))
    assert 'slot[0].on_gauge.action' not in entry_context([previous], armed)
    prompt = entry_context([], armed, available_cues=[same])
    assert 'same_as' not in prompt and '"available_cues"' in prompt and '"hue":135' in prompt
    assert entry_context([], None) == ''


def test_scope_is_owned_and_isolated_and_records_are_immutable_snapshots():
    bank = LiveMemory()
    scene = Scene.from_view('one', VIEW)
    for i in [100, 200, 300, 400, 400]:
        bank.record(scene, policy(i))
    records = bank.read(scene)
    assert [x.keys_ms for x in records] == [400, 300, 200]
    records[0].keys.append('escape')
    assert bank.read(scene)[0].keys == ['w']
    for other in (replace(scene, owner='two'), replace(scene, window=(1, 72, 14., 'example')),
                  replace(scene, viewport=(AREA, AREA, None)), replace(scene, controls=frozenset(['a']))):
        assert not bank.read(other)
    with pytest.raises(ValueError):
        bank.record(scene, Drive(view='pan', keys=[]))


def test_saved_reactions_require_explicit_reuse_and_remain_bound_to_the_scene():
    memory = LiveMemory()
    scene = Scene.from_view('one', VIEW)
    plan = SimpleNamespace(reserve_changed=True, reserved_cues=policy().cues, learned_icons=[], metrics={})
    memory.remember(scene, plan)
    memory.bind(scene, plan)
    normal = Decision(kind='drive', summary='move', drive=Drive(view='pan', keys=['w']))
    assert not normal.resolve((), plan.available_cues, []).cues
    selection = Decision(kind='drive', summary='arm', drive=normal.drive, reuse_cues=True, reserve_cues=True)
    drive = selection.resolve((), plan.available_cues, [])
    assert drive.cues == policy().cues and drive.keys == ['w']
    assert 'reuse_cues' in live_tool(['w'], saved_cues=True)['parameters']['properties']
    assert 'reuse_cues' not in live_tool(['w'])['parameters']['properties']
    with pytest.raises(ValueError):
        Decision(kind='drive', summary='ambiguous', drive=policy(), reuse_cues=True)
    for other in (replace(scene, controls=frozenset(['a'])), replace(scene, owner='new'),
                  replace(scene, viewport=(AREA, AREA, None)), replace(scene, window=(2,))):
        with pytest.raises(ComputerUseError):
            selection.resolve((), memory.saved_cues(other), [])
    with pytest.raises(ComputerUseError):
        drive.authorize(SimpleNamespace(area=AREA, controls=['a']))
    plan.reserved_cues = []
    memory.remember(scene, plan)
    assert memory.saved_cues(scene) == []


def test_actor_selects_phase_and_replacement_is_checked_again():
    saved = policy()
    request = Decision(kind='recall', summary='adapt', recall=dict(slot=0, phase='approach',
        action=dict(steps=[dict(control='mouse_left')])))
    active = request.recall.resolve((saved,))
    assert active.keys == ['w'] and active.on_gauge.action.controls_used() == {'mouse_left'}
    assert saved.on_gauge.action.controls_used() == {'a'}
    with pytest.raises(ComputerUseError):
        active.authorize(SCOPE)
    direct = Recall(slot=0, phase='active', keep_cues=False).resolve((saved,))
    direct.authorize(SCOPE)
    assert direct.keys == [] and direct.chunk == saved.on_gauge.action and direct.cues == []
    with pytest.raises(ComputerUseError):
        request.recall.resolve(())
    with pytest.raises(ValueError):
        Decision(kind='maintain', summary='none', recall=dict(slot=0, phase='active'))
    with pytest.raises(ValueError):
        Recall(slot=0, phase='active', prelude=[dict(control='a')])
    approach = Recall(slot=0, phase='approach', prelude=[dict(control='mouse_right')]).resolve((saved,))
    assert approach.on_gauge.action == saved.on_gauge.action
    with pytest.raises(ComputerUseError):
        approach.authorize(SCOPE)
    assert Recall(slot=0, phase='approach', prelude=[]).resolve((approach,)).chunk is None
    changed = Recall(slot=0, phase='approach', omit_cues=[0]).resolve((saved,))
    assert not changed.cues and len(saved.cues) == 1
    with pytest.raises(ComputerUseError):
        Recall(slot=0, phase='approach', omit_cues=[2]).resolve((saved,))


def test_no_implicit_recall_or_control_permission():
    plain = live_tool(['w'])['parameters']['properties']
    assert 'recall' not in plain and 'recall' not in plain['kind']['enum']
    choice = live_tool(['w'], 2)['parameters']['properties']['recall']['properties']
    assert choice['slot']['maximum'] == 1
    step = choice['action']['anyOf'][0]['properties']['steps']['items']
    assert step['properties']['control']['enum'] == ['w']


@pytest.mark.parametrize('edge', ['rise', 'fall'])
def test_progressive_color_change_fires_once_within_window(edge):
    cue = ColorCue(region=AREA, hue=230, tolerance=180, window_ms=150, control='a', **{edge: .35})
    sensor = ColorOnsets([cue], 1.)
    def observe(t, active_width):
        frame = np.zeros((92, 56, 3), np.uint8)
        frame[:, :active_width if edge == 'rise' else 56-active_width] = (0, 255, 0)
        return sensor.observe(frame, t)
    assert observe(0., 0) is None
    assert observe(.05, 12) is None
    assert observe(.1, 23) == 0
    assert observe(.14, 32) is None
    assert observe(.31, 40) is None
    assert observe(.48, 0) is None
    assert observe(.6, 28) == 0
    d = Recall(slot=0, phase='approach', add_cues=[cue]).resolve((policy(),))
    assert d.cues[0] == cue and len(d.cues) == 2


@pytest.mark.parametrize('pattern', ['horizontal', 'vertical'])
def test_delayed_response_to_narrow_bright_streak_ignores_solid_fill_and_edges(pattern):
    cue = ColorCue(region=AREA, hue=120, rise=.4, pattern=pattern, control='w', delay_ms=190)
    sensor = ColorOnsets([cue], 1.)
    frame = np.zeros((92, 56, 3), np.uint8)
    plane = frame if pattern == 'horizontal' else frame.transpose(1, 0, 2)
    assert sensor.observe(frame) is None
    plane[:] = (0, 255, 0)
    assert sensor.observe(frame) is None
    plane[:24] = 0
    assert sensor.observe(frame) is None
    plane[26:] = 0
    assert sensor.observe(frame) == 0
    assert sensor.observe(frame) is None
    reply = cue.response()
    assert reply.preempt_movement and not reply.steps[0].pressed(189)
    assert reply.steps[0].pressed(191)


def test_bar_crossing_requires_visible_baseline_stable_loss_and_rearming():
    cue = ColorCue(region=AREA, hue=0, tolerance=180, min_saturation=0, max_saturation=90,
                   control='w', pattern='left_bar', below=.6, confirmations=3)
    sensor = ColorOnsets([cue], 1.)
    def readings(widths):
        events = []
        for n, width in enumerate(widths):
            frame = np.zeros((92, 56, 3), np.uint8)
            frame[32:34, :width] = 190
            frame[20, 6:] = 245
            frame[50, :] = (0, 0, 255)
            if sensor.observe(frame) is not None:
                events.append(n)
        return events
    assert readings([15]*5 + [56]*5 + [0]*3 + [15]*5) == []
    assert readings([56]*5 + [15]*2 + [56] + [15]*7) == [10]
    assert readings([56]*2 + [15]*6) == []
    assert readings([56]*3 + [17]*3) == [5]
    with pytest.raises(ValueError):
        ColorCue(region=AREA, hue=60, control='a', below=.5)


def test_fade_to_neutral_dark_pixels_ignores_bright_or_saturated_transients():
    cue = ColorCue(region=AREA, hue=0, tolerance=180, min_saturation=0, max_saturation=64,
                   min_value=5, max_value=119, rise=.4, window_ms=180, control='a')
    sensor = ColorOnsets([cue], 1.)
    frame = np.zeros((92, 56, 3), np.uint8)
    assert sensor.observe(frame, 0.) is None
    frame[:] = 240
    assert sensor.observe(frame, .04) is None
    frame[:] = (12, 16, 80)
    assert sensor.observe(frame, .08) is None
    frame[:] = 55
    assert sensor.observe(frame, .12) == 0
    with pytest.raises(ValueError):
        ColorCue(region=AREA, hue=0, rise=.1, min_value=130, max_value=90, control='a')
