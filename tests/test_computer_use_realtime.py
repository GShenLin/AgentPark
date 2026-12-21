"""Cross-platform reflex path. No system input, credentials or capture in CI."""
from contextlib import contextmanager
from types import SimpleNamespace
from time import perf_counter, sleep
import json
import threading

import cv2
import numpy as np
from PIL import Image
import pytest

from src.computer_use import runtime, player_controls
from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor.review import TemporalReviewResult
from src.computer_use.human_guard import Win32LowLevelInputMonitor
from src.computer_use.realtime import session, supervisor
from src.computer_use.realtime.capture import Frame, Latest, WgcStream
from src.computer_use.realtime.policy import Policy, Tuning, Match, Tracker
from src.computer_use.realtime.scheduler import Scheduler
from src.computer_use.realtime.vision import Detector
from src.computer_use.service import ComputerUseService
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import tool_task_scope
from src.tool.tool_result_processing import process_tool_result_outcome


WINDOW = dict(app='test', process_started='now', pid=11, id=17, title='board', is_foreground=True)
TARGET = dict(x=2, y=2, width=18, height=18)
REGION = dict(x=28, y=2, width=100, height=80)
POLICY = dict(target=TARGET, anchor=TARGET, search=REGION, zone=REGION, control='space', max_actions=2)
CONTROL = dict(player_available=True, held=dict(player=[], agent=[]), events=[])
MATCH = Match(.99, 48, 30, 1., .98)


def board():
    pixels = np.zeros((96, 144, 4), np.uint8)
    pixels[2:20, 2:20, :3] = 255
    pixels[4:16, 6:12, :3] = 0
    pixels[21:39, 39:57] = pixels[2:20, 2:20]
    return pixels


def test_reference_and_mapping():
    pixels = board()
    reference = SimpleNamespace(image_width=144, image_height=96, rect=(-100, 0, 188, 192),
                                reference_image=cv2.imencode('.png', pixels)[1].tobytes())
    detector = Detector(reference, Policy(**POLICY))
    match, crop = detector.detect(np.repeat(np.repeat(pixels, 2, axis=0), 2, axis=1))
    assert (match.x, match.y) == (48,30) and match.score > .99 and match.anchor_score > .99
    assert crop.shape == (80, 100, 4)
    pixels[:, :23] = 0
    assert detector.detect(cv2.resize(pixels, (288,192)))[0].anchor_score < .8
    with pytest.raises(ComputerUseError, match='contrast'):
        Detector(reference, Policy(**{**POLICY, 'target':dict(TARGET, x=100)}))


@pytest.mark.parametrize('patch', [dict(control='enter'), dict(max_actions=True), dict(scales=[0]),
                                   dict(scales=[float('nan')]), dict(zone=dict(REGION,x=32)),
                                   dict(tuning=dict(hold_ms=200,cooldown_ms=160)),
                                   dict(tuning=dict(unknown=True)), dict(max_actions=0),
                                   dict(tuning=dict(repeat=1)),dict(anchor=dict(TARGET,y=93))])
def test_reject_bad_envelopes(patch):
    with pytest.raises(ValueError):
        Policy(**{**POLICY,**patch}).validate_image(144,96)


def test_latest_no_backlog():
    slot = Latest()
    for n in range(5000):
        slot.put(n)
    assert slot.take(0)==4999 and slot.replaced==4999 and slot.take(0) is None


def test_late_callback_drops_before_copy_and_recovers_without_replaying_old_frames():
    stream = WgcStream(WINDOW, SimpleNamespace(rect=(0, 0, 144, 96)))
    def emit(ticks, now, pixels=None):
        stream._publish(SimpleNamespace(width=144, height=96, timespan=ticks, frame_buffer=pixels), now)

    emit(10_000_000, 1.01, board())
    assert stream.frames.take(0).seq == 1
    emit(10_100_000, 1.13)  # 120 ms old. No buffer access, no session cancellation.
    emit(10_100_000, 1.14)
    emit(10_050_000, 1.15)
    assert stream.frames.take(0) is None
    assert stream.stats()['stale_frames'] == 1
    assert stream.stats()['max_capture_delay_ms'] == 120
    emit(11_500_000, 1.16, board())
    fresh = stream.frames.take(0)
    assert (fresh.seq, fresh.captured, fresh.arrived) == (2, 1.15, 1.16)
    assert stream.stats()['max_surface_gap_ms'] == 140
    assert stream.stats()['max_delivery_gap_ms'] == 150
    assert stream.stats()['delivery_gaps'] == 1
    for stamp in [0, -1, 15_000_000]:
        with pytest.raises(ComputerUseError, match='timestamp'):
            emit(stamp, 1.2)
    with pytest.raises(ComputerUseError, match='surface'):
        stream._publish(SimpleNamespace(width=140, height=96), 1.3)


class Device:
    verified_root = (42, 17)

    def __init__(self):
        self.edges = []
        self.available = True
        self.focus = True

    def check(self):
        if not self.focus:
            raise ComputerUseError('focus lost')

    def verify_reflex(self, key, area, player_hold):
        self.check()
        return self.available

    def reflex_edge(self, key, down):
        self.edges.append((key,down))


def test_compositor_freshness_includes_time_spent_verifying_and_holding():
    policy = Policy(**POLICY)
    tracker = Tracker(policy)
    device = Device()
    clock = [1.08]
    scheduler = Scheduler(policy, device, SimpleNamespace(dispatched=lambda *a: None), 1., clock=lambda: clock[0])
    def signal(seq, captured, arrived):
        return tracker.observe(seq, arrived, 0, MATCH, CONTROL, policy.tuning, captured=captured)
    def verify(*args):
        clock[0] += .015
        return True
    device.verify_reflex = verify
    signal(1, 1., 1.06)
    current = signal(2, 1.01, 1.075)
    scheduler.tick(current, 0, policy.tuning, lambda: False)
    assert not device.edges and scheduler.stale == 1
    assert signal(3, 1.10, 1.11).streak == 1  # close callbacks but distant compositor frames
    current = signal(4, 1.12, 1.16)
    clock[0] = 1.165
    scheduler.tick(current, 0, policy.tuning, lambda: False)
    assert scheduler.stats()['compositor_to_dispatch_ms']['p50'] == 60
    assert scheduler.stats()['dispatch_age_ms']['p50'] == 20
    clock[0] = 1.21
    scheduler.tick(current, 0, policy.tuning, lambda: False)
    assert device.edges == [('space', True), ('space', False)]


def test_scheduler_freshness_revisions_conflicts_cap_and_release():
    policy = Policy(**POLICY)
    tracker = Tracker(policy)
    device = Device()
    clock = [0.]
    pulses = Scheduler(policy, device, SimpleNamespace(dispatched=lambda *args: None), 0., clock=lambda:clock[0])
    def tick(seq, stamp, revision=0, delay=0, cancel=False):
        clock[0] = stamp+delay
        signal = tracker.observe(seq, stamp, revision, MATCH, CONTROL, policy.tuning, captured=stamp)
        pulses.tick(signal, revision, policy.tuning, lambda:cancel)
    tick(1,0)
    tick(2,.01,delay=.12)
    assert not device.edges and pulses.stale == 1
    tick(3,.14)
    tick(4,.15,cancel=True)
    device.available = False
    tick(5,.16)
    assert pulses.conflicts == 1 and not device.edges
    device.available = True
    tick(6,.18)
    tick(7,.20,1)
    assert device.edges == [('space',True), ('space',False)]
    tick(8,.24,1)
    assert pulses.pulse is None
    tick(9,.80,1)
    tick(10,.82,1)
    assert pulses.pulse is not None
    clock[0] += .09
    pulses.tick(tracker.last,1,policy.tuning,lambda:False)
    assert pulses.pulse is None
    tick(11,1.6,2)
    tick(12,1.7,2)
    assert len(device.edges)==4


def test_tracker_miss_anchor_motion_and_hold():
    tracker=Tracker(Policy(**POLICY))
    tuning=Tuning(player_hold='w')
    controls = dict(CONTROL,held=dict(player=['w'],agent=[]))
    for seq,(m,c,expected) in enumerate([(MATCH,CONTROL,0), (MATCH,controls,1), (MATCH,controls,2),
                                         (Match(1.,90,40,1.,1.),controls,1),
                                         (Match(1.,90,40,1.,.1),controls,0),
                                         (Match(1.,4,40,1.,1.),controls,0)]):
        assert tracker.observe(seq, seq*.016, 0, m, c, tuning, captured=seq*.016).streak==expected


class Source:
    def __init__(self,*args):
        self.frames = Latest()
        self.done = threading.Event()

    @contextmanager
    def run(self,token):
        def emit():
            seq = 0
            while not self.done.wait(.01):
                seq += 1
                now = perf_counter()
                self.frames.put(Frame(seq,now,now,board()))
        worker = threading.Thread(target=emit)
        worker.start()
        try:
            self.token = token
            yield
        finally:
            self.done.set()
            worker.join()

    def stats(self):
        return {}


@pytest.fixture
def app(tmp_path, monkeypatch):
    device = Device()
    backend = SimpleNamespace(resolve=lambda w:dict(w), rectangle=lambda w:(0,0,144,96),
                              observe=lambda *_: {}, capture=lambda *_:Image.fromarray(board()[:,:,:3]),
                              reflex_device=lambda *_:device)
    service = ComputerUseService(backend)
    monkeypatch.setattr(runtime, '_service', service)
    monkeypatch.setattr(session, 'DesktopOverlayHud', lambda:SimpleNamespace(start=lambda *a,**k:True, close=lambda:None))
    monkeypatch.setattr(session,'WgcStream',Source)
    monkeypatch.setattr(player_controls, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(player_controls,'_NativeTarget',lambda *_:object())
    monkeypatch.setattr(player_controls.PlayerControls, '_check_focus', lambda *_:None)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'start', lambda _:True)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'stop', lambda _:None)
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(tmp_path))
    tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    owner = runtime.owner_for_agent(agent)
    obs = service.call('get_window_state',owner,dict(window=WINDOW))
    def start(**options):
        args = dict(window=WINDOW,observation_id=obs['observation_id'],duration_sec=5,policy=POLICY)
        return tools.execute_tool_result('start_realtime_session',{**args,**options})
    with tool_task_scope(agent):
        yield tools, start, service, owner, device
    assert service.realtime_for(owner) is None


def wait_until(condition):
    deadline = perf_counter()+2
    while not condition():
        assert perf_counter()<deadline
        sleep(.005)


def test_live_tools_paused_review_steering_and_stop(app):
    tools, start, service, owner, device = app
    run = start(policy=dict(POLICY,tuning=dict(paused=True)))
    assert run.status=='running', run.model_output()
    ident = dict(task_id=run.result['task_id'])
    assert service.realtime_for('other') is None
    with pytest.raises(ComputerUseError),service.controlling():
        pytest.fail('second actor')
    with pytest.raises(ComputerUseError):
        service.call('click',owner,{})
    assert not start().ok
    assert not device.edges
    read = json.loads(tools.execute_tool('read_realtime_session',dict(**ident,limit=2)))
    assert 'Not valid for input' in process_tool_result_outcome(read).images[0]['label']
    patch = dict(**ident,expected_revision=0,changes=dict(paused=False))
    assert tools.execute_tool_result('update_realtime_policy',patch).ok
    assert not tools.execute_tool_result('update_realtime_policy',patch).ok
    wait_until(lambda:device.edges)
    assert tools.execute_tool_result('steer_desktop_task',dict(**ident,instruction='pause')).ok
    wait_until(lambda:len(device.edges)==2)
    assert service.realtime_for(owner).tuning.paused
    tools.execute_tool_result('stop_tool_task',ident)
    final=json.loads(tools.execute_tool('wait_tool_task',dict(**ident,wait_seconds=2)))
    assert final['status']=='stopped' and not final['held']
    assert final['cleanup_status']=='complete'
    assert not start().ok  # consumed observation


@pytest.mark.parametrize('reason',['double_escape','hud_stop_button','lost','guard_failed','skill_deactivated'])
def test_stop_mid_hold_and_release(app,reason):
    tools,start,service,owner,device=app
    run=start(policy=dict(POLICY,tuning=dict(hold_ms=450)))
    task=service.realtime_for(owner)
    wait_until(lambda:device.edges)
    if reason=='lost':
        device.focus=False
    else:
        task.token.trigger(reason)
    result=json.loads(tools.execute_tool('wait_tool_task',dict(task_id=run.result['task_id'],wait_seconds=2)))
    assert device.edges==[('space',True),('space',False)]
    assert not result['held'] and not result['remaining_workers']
    assert result['status']==({'lost':'error','guard_failed':'error','skill_deactivated':'stopped'}
                              .get(reason,'interrupted_by_user'))


def test_async_model_veto_without_authorizing_actions(app,monkeypatch):
    tools,start,service,owner,device=app
    def review(**kwargs):
        assert kwargs['images'] and 'STOP' in kwargs['prompt_text']
        sleep(.1)
        return TemporalReviewResult(summary='stop',finding=True,frame_ids=[1])
    monkeypatch.setattr(supervisor,'OpenAIResponsesFastVisionClient',lambda *_:SimpleNamespace(review=review))
    run=start(stop_if='menu')
    task=service.realtime_for(owner)
    wait_until(lambda:task.tuning.paused)
    assert task.pause_reason=='review_finding' and task.feedback.total>1
    assert task.reviews[0]['seq'] and task.calls==1
    tools.execute_tool_result('stop_tool_task',dict(task_id=run.result['task_id']))


def test_calibrated_cue_requires_new_authority_and_finishes_after_release(app):
    tools, start, service, owner, device = app
    policy = dict(POLICY, target=dict(TARGET, x=39, y=21), max_actions=1)
    paused = start(policy=dict(policy, tuning=dict(paused=True)), remember_cue=True)
    assert paused.status == 'running', paused.model_output()
    ident = dict(task_id=paused.result['task_id'])
    cue = json.loads(tools.execute_tool('read_realtime_session', ident))['cue_id']
    assert len(cue) == 32 and not device.edges
    tools.execute_tool_result('stop_tool_task', ident)
    tools.execute_tool_result('wait_tool_task', dict(**ident, wait_seconds=2))
    assert not start(policy=policy, cue_id=cue).ok  # old input authority was consumed
    fresh = board()
    fresh[21:39,39:57] = 0
    service.backend.capture = lambda *_: Image.fromarray(fresh[:,:,:3])
    obs = service.call('get_window_state',owner,dict(window=WINDOW))
    # The cue is absent at planning time. Source supplies it again in live frames.
    fired = start(policy=policy, observation_id=obs['observation_id'], cue_id=cue, finish_on_cap=True)
    if fired.status == 'running':
        fired = tools.execute_tool_result('wait_tool_task', dict(task_id=fired.result['task_id'], wait_seconds=2))
    result = json.loads(fired.model_output())
    assert result['status'] == 'success', result.get('error')
    assert result['interrupt_reason'] == 'plan_complete'
    assert not result['held'] and result['cleanup_status'] == 'complete'
    assert device.edges == [('space', True), ('space', False)]
    runtime.close_agent_desktop_tasks(tools.agent)
    new = service.call('get_window_state',owner,dict(window=WINDOW))
    with pytest.raises(ComputerUseError, match='mismatched cue'):
        service.cues.require(cue, service.observations[new['observation_id']], Policy(**policy))


@pytest.mark.parametrize('options', [dict(cue_id='fake'), dict(cue_id='0'*32, remember_cue=True),
                                    dict(remember_cue=1), dict(finish_on_cap='false'),
                                    dict(remember_cue=True)])
def test_bad_cue_request_cannot_send_input(app, options):
    _, start, _, _, device = app
    assert not start(**options).ok
    assert not device.edges


def test_shared_shift_and_other_button_do_not_prevent_cooperation(monkeypatch):
    import sys
    from src.computer_use.windows_timed_input import WindowsTimedInput
    from src.computer_use import windows_timed_input as timed
    held = {0x10, ord('W'), 2}
    api = SimpleNamespace(GetAsyncKeyState=lambda vk: 0x8000 if vk in held else 0)
    gui = SimpleNamespace(GetCursorPos=lambda: (40, 40), WindowFromPoint=lambda _: 17)
    monkeypatch.setitem(sys.modules, 'win32api', api)
    monkeypatch.setitem(sys.modules, 'win32gui', gui)
    monkeypatch.setattr(WindowsTimedInput, 'check', lambda self: None)
    monkeypatch.setattr(timed.uia, 'verify_focus', lambda _: None)
    focus = dict(foreground_id=17, in_menu_mode=False, menu_owner_id=0)
    obs = SimpleNamespace(native_focus=focus, rect=(0,0,144,96), image_width=144, image_height=96)
    device = WindowsTimedInput(None, WINDOW, obs, {'space'})
    area = Policy(**POLICY).search
    assert device.verify_reflex('space', area, 'w')
    assert device.verify_reflex('mouse_left', area, 'mouse_right')
    assert not device.verify_reflex('mouse_right', area, 'none')
    assert not device.verify_reflex('w', area, 'none')
    held.remove(ord('W'))
    assert not device.verify_reflex('space', area, 'w')
    held.add(0x11)
    assert not device.verify_reflex('space', area, 'none')
