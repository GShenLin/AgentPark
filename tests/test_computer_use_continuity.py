"""Timed gameplay, pre-dispatch replanning and visual handoff without physical inputs."""
from types import SimpleNamespace
import sys
import threading

from jsonschema import Draft202012Validator
from PIL import Image
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.action_inputs import ActionInputs
from src.computer_use.fast_actor import FastActorConfig, FastActorDecision, FastDesktopActor
from src.computer_use.fast_actor.vision_client import _desktop_step_tool_schema
from src.computer_use.realtime.policy import Match, Policy, Tracker
from src.computer_use.realtime.scheduler import Scheduler
from src.computer_use.service import ComputerUseService
from src.computer_use.step_schema import batch_schema
from src.computer_use.timed_input import compile_timeline, play
from src.computer_use import windows_timed_input as native
from src.runtime_cancellation import CancellationRequested


AREA = dict(x=10, y=10, width=60, height=60)
WINDOW = dict(id=1, app='test', title='Demo', pid=17, process_started='now', is_foreground=True)
WALK = dict(action='hold_key', key='w', duration_ms=260)
PRESS = dict(action='hold_mouse', mouse_button='left', area=AREA, at_ms=60, duration_ms=100)
CLICK = dict(action='click', x=14, y=20)
PLAN = dict(target=AREA, search=AREA, zone=AREA, anchor=AREA, control='mouse_left', max_actions=2,
            approach=dict(key='w', max_ms=250))


def test_step_schema_is_disjoint_and_shared():
    actor = _desktop_step_tool_schema()['parameters']['properties']['steps']
    for schema in (actor, batch_schema(allow_elements=True)):
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        assert validator.is_valid([WALK, PRESS, dict(action='move_relative', at_ms=140, dx=-4, dy=0)])
        assert validator.is_valid([CLICK, dict(action='wait', ms=10)])
        assert validator.is_valid([CLICK] * 9)
        assert validator.is_valid([dict(WALK, duration_ms=12000), dict(PRESS, at_ms=8000, duration_ms=900)])
        assert validator.is_valid([dict(action='move', x=2, y=3, duration_ms=7000)])
        for steps in ([], [WALK, CLICK], [dict(CLICK, duration_ms=200)],
                      [dict(action='press_key', key='w', at_ms=0)], [dict(PRESS, x=1)],
                      [dict(PRESS, duration_ms=49)], [dict(WALK, dx=None)]):
            assert not validator.is_valid(steps)


class Device:
    def __init__(self):
        self.log = []

    def check(self):
        pass

    def key(self, name, down):
        self.log.append((name, down))

    def mouse(self, name, down, area):
        assert area.contains(12, 13)
        self.key(name, down)

    def verify_reflex(self, *args):
        return True

    reflex_edge = key


def actor_run(device, decisions):
    prompts, states = [], []
    def decide(*, prompt_text, images, cancel):
        prompts.append(prompt_text)
        return decisions.pop(0)
    backend = SimpleNamespace(list_windows=lambda:[WINDOW], resolve=lambda w:w, rectangle=lambda w:(0,0,100,100),
                              capture=lambda *_:Image.new('RGB',(100,100)), observe=lambda *_:{},
                              timed_device=lambda *_:device)
    actor = FastDesktopActor(ComputerUseService(backend), SimpleNamespace(decide=decide),
                             config=FastActorConfig(enable_hud=False, enable_human_guard=False))
    result = actor.run(owner='test', goal='demo', on_frame_event=states.append)
    return result, prompts, states


def batch(*steps):
    return FastActorDecision(kind='act_sequence', steps=list(steps), summary='test')


def test_actor_corrects_invalid_plan_then_moves_and_pulses_without_wait():
    device = Device()
    result, prompts, states = actor_run(device, [batch(dict(CLICK, duration_ms=200)), batch(WALK, PRESS),
                                                FastActorDecision(kind='done', summary='verified')])
    assert result.status == 'completed' and result.steps_executed == 2
    assert states[0]['observation_id'] != states[1]['observation_id']
    assert 'NO input dispatched' in prompts[1] and result.turn_timings[0].outcome == 'rejected'
    assert device.log == [('w', True), ('mouse_left', True), ('mouse_left', False), ('w', False)]
    assert states[-1]['controls']['held']['agent'] == [] and states[-1]['settle_mode'] == 'none'
    assert [e['planned_ms'] for e in states[-1]['input_events']] == [0,60,160,260]


def test_unsafe_area_is_rejected_before_even_movement_and_retry_is_bounded():
    device = Device()
    bad = batch(WALK, dict(PRESS, area=dict(AREA, x=90)))
    result, prompts, _ = actor_run(device, [bad, bad])
    assert not device.log and len(prompts) == 2 and result.status == 'error'


@pytest.mark.parametrize('invalid', [dict(PRESS, at_ms=-1), dict(PRESS, area=None),
                                     dict(PRESS, duration_ms=True), dict(PRESS, mouse_button='other'),
                                     dict(PRESS, area=dict(AREA, y=50)), dict(PRESS, at_ms=90)])
def test_bad_mouse_hold_cannot_start_batch(invalid):
    with pytest.raises(ComputerUseError):
        compile_timeline([WALK, PRESS, invalid], image_size=(100,100))


def test_long_batch_runs_through_last_mouse_release_without_extra_decisions():
    device = Device()
    steps = [dict(WALK, duration_ms=6400), dict(action='move_relative', dx=320, dy=0),
             *(dict(PRESS, at_ms=i*500, duration_ms=100) for i in range(11)),
             dict(PRESS, at_ms=5500, duration_ms=800)]
    edges = compile_timeline(steps, image_size=(100, 100))
    now = [0.]
    def advance(duration):
        now[0] += duration
    turns = []
    device.relative = lambda dx,dy: turns.append(dx)
    play(edges, device, None, 0., lambda *_: None, clock=lambda: now[0], sleep=advance)
    assert now[0] == pytest.approx(6.4)
    assert sum(turns) == 320
    assert device.log == [('w', True)] + [('mouse_left', True), ('mouse_left', False)] * 12 + [('w', False)]


def test_cancel_concurrent_keyboard_mouse_releases_both():
    device = Device()
    cancel = threading.Event()
    def record(edge, *_):
        if edge.area:
            cancel.set()
    with pytest.raises(CancellationRequested):
        play(compile_timeline([WALK, dict(PRESS, at_ms=0)], image_size=(100,100)),
             device, cancel, 0, record, clock=lambda:0)
    assert device.log == [('w', True), ('mouse_left', True), ('mouse_left', False), ('w', False)]


def test_pointer_is_checked_on_every_press_but_not_release(monkeypatch):
    gui = SimpleNamespace(GetCursorPos=lambda:(40,40), WindowFromPoint=lambda _:1)
    monkeypatch.setitem(sys.modules, 'win32gui', gui)
    monkeypatch.setitem(sys.modules, 'win32api', SimpleNamespace(GetAsyncKeyState=lambda _:0))
    monkeypatch.setattr(native.WindowsTimedInput, 'check', lambda _:None)
    monkeypatch.setattr(native.uia, 'verify_focus', lambda _:None)
    monkeypatch.setattr(native.uia, '_get_runtime', lambda:SimpleNamespace(call=lambda _:[1]))
    log = []
    monkeypatch.setattr(native.inputs, 'mouse_event', log.append)
    focus = dict(foreground_id=1, in_menu_mode=False, menu_owner_id=0)
    obs = SimpleNamespace(native_focus=focus, focus=[1], rect=(0,0,200,200), image_width=100, image_height=100)
    device = native.WindowsTimedInput(None, WINDOW, obs, {'mouse_left'})
    area = Policy(**PLAN).search
    device.mouse('mouse_left', True, area)
    gui.GetCursorPos = lambda:(180,180)
    device.mouse('mouse_left', False, area)
    with pytest.raises(ComputerUseError, match='pointer'):
        device.mouse('mouse_left', True, area)
    assert log == [2,4]


def test_reflex_button_retains_bounds_for_each_held_check_and_releases_after_obstruction(monkeypatch):
    gui = SimpleNamespace(GetCursorPos=lambda: (40,40), WindowFromPoint=lambda _: 1,
                          GetForegroundWindow=lambda: 1, IsWindowEnabled=lambda _: True,
                          IsWindowVisible=lambda _: True, IsIconic=lambda _: False)
    held = set()
    monkeypatch.setitem(sys.modules, 'win32gui', gui)
    monkeypatch.setitem(sys.modules, 'win32process', SimpleNamespace(GetWindowThreadProcessId=lambda _: (6, 17)))
    monkeypatch.setitem(sys.modules, 'win32api',
                        SimpleNamespace(GetAsyncKeyState=lambda key: 0x8000 if key in held else 0))
    monkeypatch.setattr(native.uia, 'verify_focus', lambda _: None)
    monkeypatch.setattr(native.native, 'verify_keyboard', lambda *_: None)
    monkeypatch.setattr(native.uia, '_get_runtime', lambda: SimpleNamespace(call=lambda _: [1]))
    events = []
    monkeypatch.setattr(native.inputs, 'mouse_event', events.append)
    monkeypatch.setattr(native.inputs, 'key_event', lambda **kw: events.append(kw['vk']))
    focus = dict(foreground_id=1, in_menu_mode=False, menu_owner_id=0)
    obs = SimpleNamespace(native_focus=focus, focus=[1], rect=(0,0,200,200), image_width=100, image_height=100)
    backend = SimpleNamespace(_desktop_available=lambda: None, rectangle=lambda _: obs.rect)
    device = native.WindowsTimedInput(backend, dict(WINDOW, thread_id=6), obs, set(), reflex=True)
    area = Policy(**PLAN).search
    assert device.verify_reflex('mouse_left', area, 'none')
    device.reflex_edge('mouse_left', True)
    device.check()
    gui.GetCursorPos = lambda: (180,180)
    with pytest.raises(ComputerUseError, match='pointer'):
        device.check()
    device.reflex_edge('mouse_left', False)
    device.check()
    device.key('w', True)
    held.add(0x11)
    with pytest.raises(ComputerUseError, match='modifier'):
        device.key('f', True)
    device.key('w', False)
    assert events == [2,4,87,87]


@pytest.mark.parametrize('key,modifier,side,scan', [('shift', 0x10, 0xA0, 42), ('ctrl', 0x11, 0xA2, 29)])
def test_reflex_modifier_dispatches_physical_side_but_checks_both(monkeypatch, key, modifier, side, scan):
    held, sent = set(), []
    api = SimpleNamespace(GetAsyncKeyState=lambda vk: 0x8000 if vk in held else 0,
                          MapVirtualKey=lambda vk, mode: {(side, 0): scan}[vk, mode])
    monkeypatch.setitem(sys.modules, 'win32api', api)
    monkeypatch.setattr(native.WindowsTimedInput, 'check', lambda _: None)
    monkeypatch.setattr(native.uia, 'verify_focus', lambda _: None)
    monkeypatch.setattr(native.uia, '_get_runtime', lambda: SimpleNamespace(call=lambda _: [1]))
    monkeypatch.setattr(native.inputs, 'key_event', lambda **event: sent.append(event))
    focus = dict(foreground_id=1, in_menu_mode=False, menu_owner_id=0)
    obs = SimpleNamespace(native_focus=focus, focus=[1])
    device = native.WindowsTimedInput(None, WINDOW, obs, {key}, reflex=True)
    held.add(modifier)
    with pytest.raises(ComputerUseError, match='held'):
        device.key(key, True)
    held.clear()
    device.key(key, True)
    device.key(key, False)
    assert sent == [dict(scan=scan, flags=8), dict(scan=scan, flags=10)]
    api.MapVirtualKey = lambda *_: 0
    with pytest.raises(ComputerUseError, match='scan code'):
        device.key(key, True)
    assert len(sent) == 2


def simulation():
    device, policy, clock = Device(), Policy(**PLAN), [0.]
    tracker = Tracker(policy)
    scheduler = Scheduler(policy, device, SimpleNamespace(dispatched=lambda *_:None), 0., clock=lambda:clock[0])
    def tick(ms, score=0., anchor=.99, revision=0, stale=False):
        now = ms/1000
        clock[0] = now + (.09 if stale else 0)
        signal = tracker.observe(ms, now, revision, Match(score,30,30,1.,anchor),
                                 dict(player_available=True), policy.tuning, captured=now)
        scheduler.tick(signal, revision, policy.tuning, lambda:False)
    return device.log, scheduler, tick


def test_walk_until_confirmed_then_handoff_in_same_tick_and_never_resume_walk():
    log, scheduler, tick = simulation()
    tick(10); tick(30); tick(50,.97)
    assert log == [('w',True)]
    tick(70,.97)
    assert log == [('w',True),('w',False),('mouse_left',True)]
    assert scheduler.actions[0]['at_ms'] == scheduler.movement_events[-1]['at_ms'] == 70
    tick(100); tick(120)
    assert log[-1] == ('mouse_left',False) and len(log) == 4 and not scheduler.held


def test_already_at_target_does_not_move():
    log, scheduler, tick = simulation()
    tick(10,.98); tick(30,.98)
    scheduler.release()
    assert log == [('mouse_left', True), ('mouse_left', False)]


@pytest.mark.parametrize('fault', ['loss','stale','deadline','revision','stop'])
def test_approach_aborts_without_late_action(fault):
    log, scheduler, tick = simulation()
    tick(10); tick(30)
    if fault == 'stop':
        scheduler.release()
    else:
        tick(300 if fault=='deadline' else 50, .99, None if fault=='loss' else .99,
             revision=int(fault=='revision'), stale=fault=='stale')
    tick(350,.99); tick(370,.99)
    assert log == [('w', True), ('w', False)] and scheduler.approach_aborted and not scheduler.held


@pytest.mark.parametrize('patch', [dict(anchor=None), dict(control='w'), dict(tuning={'player_hold':'w'}),
                                   dict(approach={'key':'w','max_ms':0})])
def test_approach_requires_authorized_envelope(patch):
    with pytest.raises(ValueError):
        Policy(**{**PLAN,**patch})


@pytest.mark.parametrize('dx,dy,duration', [(-93, 37, 400), (1, -2, 750), (0, -500, 5000), (500, 0, 50)])
def test_turn_preserves_signed_totals_without_empty_steps(dx, dy, duration):
    plan = [dict(action='move_relative', dx=dx, dy=dy, duration_ms=duration)]
    for schema in (_desktop_step_tool_schema()['parameters']['properties']['steps'], batch_schema(allow_elements=True)):
        Draft202012Validator(schema).validate(plan)
    edges = compile_timeline(plan)
    assert edges[-1].at_ms == duration
    assert all(e.dx or e.dy for e in edges)
    assert all(b.at_ms > a.at_ms for a, b in zip(edges, edges[1:]))
    assert (sum(e.dx for e in edges), sum(e.dy for e in edges)) == (dx, dy)


@pytest.mark.parametrize('extra', [dict(duration_ms=True), dict(duration_ms=49), dict(at_ms=-1)])
def test_turn_rejects_invalid_timing(extra):
    turn = dict(action='move_relative', dx=60, dy=0, duration_ms=350)
    with pytest.raises(ComputerUseError):
        compile_timeline([WALK, {**turn, **extra}])
    with pytest.raises(ComputerUseError, match='Overlapping'):
        compile_timeline([turn, dict(turn, at_ms=349)])


def test_continuous_walk_turn_and_click_share_one_clock_and_compact_motion_only():
    steps = [WALK, dict(action='move_relative', dx=-60, dy=12, duration_ms=250), PRESS]
    edges = compile_timeline(steps, image_size=(100, 100))
    device = Device()
    motion = []
    device.relative = lambda x, y: motion.append((x, y))
    now = [0.]
    def advance(amount):
        now[0] += amount
    with ActionInputs(WINDOW, None).recording() as inputs:
        play(edges, device, None, 0., inputs.dispatched, clock=lambda:now[0], sleep=advance)
        receipt = inputs.receipt()
    assert device.log == [('w', True), ('mouse_left', True), ('mouse_left', False), ('w', False)]
    events = receipt['input_events']
    assert [e['control'] for e in events] == ['w','move_relative','mouse_left','move_relative',
                                             'mouse_left','move_relative','w']
    turns = events[1::2]
    assert sum(e['segments'] for e in turns) == len(motion) == 31
    assert turns[-1]['end_ms'] == turns[-1]['planned_end_ms'] == 250
    assert sum(e['dx'] for e in turns) == -60 and sum(e['dy'] for e in turns) == 12
    assert not receipt['controls']['held']['agent']
