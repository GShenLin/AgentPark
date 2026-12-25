import threading

import pytest
from PIL import Image

from src.computer_use.action_inputs import ActionInputs
from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.desktop_runner import _collect_images as _collect_turn_images
from src.computer_use.human_guard import HumanInterruptToken, HumanOverrideDetector, Win32LowLevelInputMonitor
from src.computer_use.service import ComputerUseService
from src.computer_use.timeline import Sample, select_samples
from src.computer_use.timed_input import compile_timeline, play
from src.computer_use import windows_input
from src.computer_use import player_controls, human_guard
from src.runtime_cancellation import CancellationRequested
from src.tool.tool_result_processing import process_tool_result_outcome


WINDOW = dict(id=15, pid=29, app='app', process_started='now', is_foreground=True)


def hold(key='w', duration=250, at=0):
    return dict(action='hold_key', key=key, duration_ms=duration, at_ms=at)


class Device:
    def __init__(self):
        self.log = []
        self.valid = True

    def check(self):
        if not self.valid:
            raise ComputerUseError('focus lost')

    def key(self, key, down):
        self.log.append((key, down))

    def relative(self, dx, dy):
        self.log.append((dx, dy))


class Scene:
    def __init__(self):
        self.device = Device()
        self.captured_held = False
        self.fail = False

    def resolve(self, window):
        assert window == WINDOW
        return window.copy()

    def rectangle(self, window):
        return (0, 0, 100, 100)

    def capture(self, window, cancel, mode):
        assert mode == 'window'
        if self.fail:
            raise ComputerUseError('capture failure')
        if self.device.log and ('w', False) not in self.device.log:
            self.captured_held = True
        return Image.new('RGB', (100, 100))

    def observe(self, *_):
        return {}

    def timed_device(self, window, observation, keys):
        return self.device


def observe(service):
    state = service.call('get_window_state', 'agent', dict(window=WINDOW, settle_ms=0))
    return dict(window=WINDOW, observation_id=state['observation_id'])


@pytest.mark.parametrize('step', [hold('w', 300, 50), hold('a', 300, -1), hold('shift+w'),
                                   hold('esc'), hold('a', 30), hold('a', True), hold('a', 60, -1),
                                   dict(action='press_key', key='x'), dict(action='move_relative', dx=0, dy=0),
                                   dict(action='move_relative', dx=-2401, dy=0), dict(hold('a'), extra=2)])
def test_reject_entire_batch_before_input(step):
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    with pytest.raises(ComputerUseError):
        service.call('act_sequence', 'agent', dict(args, steps=[hold(), step]))
    assert not scene.device.log and args['observation_id'] in service.observations


def test_timed_sequence_with_fresh_receipt_and_non_replayable_history():
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    steps = [hold(), hold('space', 80, 60), dict(action='move_relative', dx=9, dy=-8, at_ms=100)]
    result = service.call('act_sequence', 'agent', dict(args, steps=steps))
    assert scene.device.log == [('w', True), ('space', True), (9, -8), ('space', False), ('w', False)]
    assert scene.captured_held and result['completed_steps'] == 3
    assert [e['planned_ms'] for e in result['input_events']] == [0, 60, 100, 140, 250]
    assert 2 <= len(result['screenshots']) <= 4
    assert set(service.observations) == {result['observation_id']}
    assert all(s['historical'] and 'observation_id' not in s for s in result['screenshots'][1:])
    outcome = process_tool_result_outcome(result)
    assert 'Not valid for input' in outcome.images[1]['label'] and 'agent' in outcome.images[1]['label']
    assert 'Historical' in _collect_turn_images(result, None)[1][0]
    with pytest.raises(ComputerUseError, match='consumed'):
        service.call('act_sequence', 'agent', dict(args, steps=steps))


def test_service_plays_more_than_eight_actions_across_five_seconds():
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    steps = [hold(duration=5600)] + [hold('space', 80, i*600) for i in range(10)]
    result = service.call('act_sequence', 'agent', dict(args, steps=steps, include_history=False))
    assert result['total_steps'] == result['completed_steps'] == 11
    assert scene.device.log == [('w', True)] + [('space', True), ('space', False)] * 10 + [('w', False)]
    assert result['input_events'][-1]['planned_ms'] == 5600


def test_capture_failure_cancels_hold_before_next_input():
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    scene.fail = True
    with pytest.raises(ComputerUseError, match='capture failure'):
        service.call('act_sequence', 'agent', dict(args, steps=[hold('w', 2000), hold('a', 300, 1000)]))
    assert scene.device.log == [('w', True), ('w', False)] and not service.observations


def test_single_instant_turn_does_not_wait_for_a_second_post_action_capture():
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    captures = []
    def capture(*_):
        captures.append(scene.device.log.copy())
        return Image.new('RGB', (100,100))
    scene.capture = capture
    result = service.call('act_sequence','agent',dict(args,steps=[dict(action='move_relative',dx=6,dy=-2)]))
    assert captures == [[(6, -2)]]
    assert result['action_sampling']['reason'] == 'instantaneous'
    assert len(result['screenshots']) == 1 and result['observation_available']
    assert result['input_events'][0]['control'] == 'move_relative'


def test_delayed_turn_catches_up_once_and_does_not_cross_key_boundaries():
    clock = [0.]
    device = Device()
    def advance(t):
        # Resume on the third camera tick. The second and third points are both late.
        clock[0] = max(.059, clock[0]+t)
    edges = compile_timeline([dict(action='move_relative', dx=60, dy=-12, duration_ms=100),
                              hold('space', 50, 30)])
    with ActionInputs(WINDOW, None).recording() as inputs:
        play(edges, device, None, 0., inputs.dispatched, clock=lambda: clock[0], sleep=advance)
        events = inputs.receipt()['input_events']
    assert device.log == [(15,-3), ('space', True), (20,-4), (5,-1), (5,-1),
                          ('space',False), (5,-1), (5,-1), (5,-1)]
    turns = [e for e in events if e['control'] == 'move_relative']
    assert sum(e.get('segments', 1) for e in turns) == 7
    assert sum(e.get('coalesced', 0) for e in turns) == 5
    assert (turns[1]['planned_ms'], turns[1]['planned_end_ms']) == (33, 75)
    assert (turns[1]['dx'], turns[1]['dy']) == (30, -6)


@pytest.mark.parametrize('reason', ['cancel', 'lost', 'stale', 'release_failed'])
def test_cancel_guard_and_release_failure_cleanup(reason):
    device = Device()
    cancel = threading.Event()
    now = 0.

    def advance(seconds):
        nonlocal now
        now += seconds
        if reason == 'cancel':
            cancel.set()
        elif reason == 'stale':
            now += .3
        else:
            device.valid = False

    def key(name, down):
        device.log.append((name, down))
        if reason == 'release_failed' and name == 'a' and not down:
            raise ComputerUseError('blocked release')

    device.key = key
    edges = compile_timeline([hold('w', 800), hold('a', 800), hold('space', 80, 100)])
    with pytest.raises(CancellationRequested if reason == 'cancel' else ComputerUseError) as caught:
        play(edges, device, cancel, 0, lambda *_: None, clock=lambda: now, sleep=advance)
    assert device.log == [('w', True), ('a', True), ('a', False), ('w', False)]
    if reason == 'release_failed':
        assert 'blocked release' in str(caught.value)


def test_signed_relative_input_not_absolute(monkeypatch):
    sent = []
    monkeypatch.setattr(windows_input, 'send', sent.append)
    windows_input.move_relative(-13, 7)
    motion = sent[0].value.mi
    assert (motion.dx, motion.dy, motion.dwFlags) == (-13, 7, 1)
    assert motion.dwExtraInfo == windows_input.AGENTPARK_INPUT_SIGNATURE


def test_input_edge_beats_high_frame_delta_and_agent_is_not_player():
    received = []
    detector = HumanOverrideDetector(HumanInterruptToken())
    monitor = Win32LowLevelInputMonitor(detector, player_edge=lambda *event: received.append(event))
    monitor._player_input(1, True, True, (5, 6))
    monitor._player_input(1, True, False, (5, 6))
    assert len(received) == 1 and not detector.token.is_triggered
    frames = [Sample(i, i*100, 'utc', 2, 2, 90 if i == 2 else 0, 1, 1, b'jpg',
                     controls={'events': [{'control': 'mouse_left'}] if i == 3 else []}) for i in range(1, 6)]
    assert [s.seq for s in select_samples(frames, 3, True)] == [1, 3, 5]


@pytest.fixture
def shared_monitor(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(player_controls, 'os', SimpleNamespace(name='nt'))
    native = SimpleNamespace(focused=lambda: True, contains=lambda p: True)
    monkeypatch.setattr(player_controls, '_NativeTarget', lambda *_: native)
    monkeypatch.setattr(player_controls.PlayerControls, '_check_focus', lambda *_: None)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'start', lambda _: True)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'stop', lambda _: None)
    with human_guard.HumanInputGuard().session() as (token, _, monitor):
        yield monitor
        assert not token.is_triggered and monitor.player_edge is None


def test_shared_timed_receipt_and_frame_labels(shared_monitor):
    scene = Scene()
    service = ComputerUseService(scene)
    original = scene.device.key

    def dispatch(name, down):
        shared_monitor._player_input(0x57, down, False)
        shared_monitor._player_input(0x20, down, True)  # Ignore injected echo.
        if down:
            for _ in range(50):
                shared_monitor._player_input(player_controls.POINTER_MOTION, True, False, (10, 12))
            for pressed in [True, False]:
                shared_monitor._player_input(1, pressed, False, (10, 12))
        original(name, down)

    scene.device.key = dispatch
    result = service.call('act_sequence', 'agent', dict(observe(service), steps=[hold('space')]),
                          monitor=shared_monitor)
    events = result['input_events']
    assert [e['at_ms'] for e in events] == sorted(e['at_ms'] for e in events)
    assert [e['control'] for e in events if e['source'] == 'player'] == [
        'w', 'mouse_move', 'mouse_left', 'mouse_left', 'w']
    assert [e['down'] for e in events if e['source'] == 'agent'] == [True, False]
    assert scene.device.log == [('space', True), ('space', False)]
    assert not result['input_events_truncated']
    assert result['controls']['held'] == {'player': [], 'agent': []}
    assert any(s['controls']['held'] == {'player': ['w'], 'agent': ['space']}
               for s in result['screenshots'][1:])
    assert any('player' in image['label'] and 'agent' in image['label']
               for image in process_tool_result_outcome(result).images[1:])


@pytest.mark.parametrize('batch', [True, False])
def test_plain_input_metadata_no_text_or_echo(shared_monitor, batch):
    scene = Scene()
    service = ComputerUseService(scene)

    def dispatch(*args):
        shared_monitor._player_input(0x57, True, True)
        shared_monitor._player_input(1, True, False, (10, 12))

    scene.act = dispatch
    args = observe(service)
    if batch:
        result = service.call('act_sequence', 'agent', dict(args, steps=[dict(action='wait', ms=20),
                              dict(action='type_text', text='private')]), monitor=shared_monitor)
    else:
        result = service.call('type_text', 'agent', dict(args, text='private'), monitor=shared_monitor)
    assert 'private' not in str(result)
    assert {(e['source'], e['control']) for e in result['input_events']} == {
        ('agent', 'type_text'), ('player', 'mouse_left')}


def test_failure_unbinds_monitor(shared_monitor):
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    scene.fail = True
    with pytest.raises(ComputerUseError, match='capture failure'):
        service.call('act_sequence', 'agent', dict(args, steps=[hold()]), monitor=shared_monitor)
    assert shared_monitor.player_edge is None
    assert scene.device.log == [('w', True), ('w', False)]


def test_deepseek_pan_uses_walk_duration_without_waiting_for_images():
    scene = Scene()
    service = ComputerUseService(scene)
    scene.observe = lambda *_: {'pointer_screen': (33, 48)}
    state = service.call('get_window_state', 'agent', dict(window=WINDOW, settle_ms=0))
    assert state['pointer_image'] == dict(x=33, y=48, width=100, height=100)
    turn = dict(action='move_relative', dx=320, dy=0)
    for steps in ([hold(duration=2000), turn], [turn, hold(duration=2000)]):
        edges = compile_timeline(steps)
        motion = [e for e in edges if e.key is None]
        assert len(motion) == 250 and sum(e.dx for e in motion) == 320
        assert all(0 < e.dx <= 2 and e.at_ms == i*8 for i,e in enumerate(motion, 1))
    edges = compile_timeline([dict(turn, dx=-440), dict(turn, dx=-440, at_ms=220)])
    assert sum(e.dx for e in edges) == -880 and all(e.dx < 0 for e in edges)
    assert edges[-1].at_ms == 440


def test_capture_does_not_gate_button_or_camera_dispatch():
    scene = Scene()
    service = ComputerUseService(scene)
    args = observe(service)
    released = threading.Event()
    def capture(*_):
        assert released.wait(1), 'sampling blocked the input timeline'
        return Image.new('RGB', (100,100))
    def button(key, down, area):
        scene.device.log.append((key, down))
        if not down:
            released.set()
    scene.device.mouse = button
    scene.capture = capture
    steps = [hold(duration=320), dict(action='move_relative', dx=160, dy=0),
             dict(action='hold_mouse', mouse_button='left', duration_ms=120, at_ms=80,
                  area=dict(x=5, y=5, width=90, height=90))]
    service.call('act_sequence', 'agent', dict(args, steps=steps, include_history=True))
    log = scene.device.log
    start, end = log.index(('mouse_left', True)), log.index(('mouse_left', False))
    assert log[0] == ('w', True) and ('w', False) in log[end+1:]
    assert any(isinstance(x, int) for x,y in log[start+1:end])
    assert sum(x for x,y in log if isinstance(x,int)) == 160
