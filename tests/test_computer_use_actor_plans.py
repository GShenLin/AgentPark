"""The real actor, guards, scheduler and observation service with deterministic desktop and model I/O."""
from __future__ import annotations

import base64
from contextlib import contextmanager
from types import SimpleNamespace
import threading
from time import perf_counter, sleep

import cv2
from PIL import Image
import numpy as np
import pytest

from src.computer_use import player_controls, runtime
from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor import FastActorConfig, FastActorDecision, FastDesktopActor, SteeringQueue
from src.computer_use.fast_actor import reflex
from src.computer_use.fast_actor.gameplay import Gameplay
from src.computer_use.human_guard import HumanInterruptToken, Win32LowLevelInputMonitor
from src.computer_use.realtime.capture import Frame, Latest
from src.computer_use.realtime.navigation import MotionDecision
from src.computer_use.service import ComputerUseService


# Keep the privacy sentinel distinct from elapsed times and legitimate camera counts.
WINDOW = dict(id=1234, pid=168726415, app='private.exe', process_started='now',
              title='Private editor title', is_foreground=True)
AREA = dict(x=32, y=20, width=128, height=96)
ANCHOR = dict(x=36, y=24, width=20, height=20)
LOCAL = dict(x=4, y=4, width=20, height=20)
GOAL = 'Cross the clear path'
SCOPE = dict(window=WINDOW, area=AREA, anchor=ANCHOR, controls=['w', 'a', 'move_relative'], continuous=False)
HOLD = dict(action='hold_key', key='w', duration_ms=350)
EXTEND = dict(anchor=LOCAL, controls=['w'], max_ms=700, review_at_ms=30)


class Source:
    """Deterministic live frames include a bright red area that must never be shared."""
    def __init__(self, window, observation):
        self.frames = Latest()
        self.done = threading.Event()
        self.board = cv2.imdecode(np.frombuffer(observation.reference_image, np.uint8), cv2.IMREAD_COLOR)
        self.count = 0

    @contextmanager
    def run(self, token):
        def emit():
            while not self.done.wait(.008):
                self.count += 1
                t = perf_counter()
                self.frames.put(Frame(self.count, t, t, cv2.cvtColor(self.board, cv2.COLOR_BGR2BGRA)))
        worker = threading.Thread(target=emit)
        worker.start()
        try:
            yield
        finally:
            self.done.set()
            worker.join()

    def stats(self):
        return dict(captured=self.count)


class Game:
    verified_root = (1, 2)

    def __init__(self):
        self.events = []
        self.area = None
        self.writers = set()
        self.focused = True
        self.pixels = np.zeros((140, 192, 3), np.uint8)
        self.pixels[:] = (255, 0, 0)
        self.pixels[20:116, 32:160] = (30, 30, 30)
        self.pixels[24:44, 36:56] = 180
        self.pixels[29:41, 39:45] = 0
        self.pixels[60:80, 62:82] = self.pixels[24:44, 36:56]

    def capture(self, *args):
        return Image.fromarray(self.pixels)

    def list_windows(self):
        return [dict(WINDOW)]

    def resolve(self, window):
        return dict(WINDOW, is_foreground=self.focused)

    def rectangle(self, window):
        return (0, 0, 192, 140)

    def observe(self, *args):
        return {}

    def reflex_device(self, *args):
        return self

    def limit_pointer(self, area):
        self.area = area

    def verify_reflex(self, *args):
        return self.focused

    def reflex_edge(self, key, down):
        self.events.append((key, down))
        self.writers.add(threading.get_ident())

    def check(self):
        if not self.focused:
            raise ComputerUseError('focus lost')


@pytest.fixture
def game(monkeypatch):
    backend = Game()
    service = ComputerUseService(backend)
    monkeypatch.setattr(runtime, '_service', service)
    monkeypatch.setattr(reflex, 'WgcStream', Source)
    monkeypatch.setattr(player_controls, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(player_controls, '_NativeTarget', lambda *_: object())
    monkeypatch.setattr(player_controls.PlayerControls, '_check_focus', lambda *_: None)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'start', lambda _: True)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'stop', lambda _: None)
    return service, backend


def select(service, owner='owner', **patch):
    state = service.call('get_window_state', owner, dict(window=WINDOW, image_profile='crisp'))
    return Gameplay(**{**SCOPE, 'observation_id': state['observation_id'], **patch})


def run_actor(service, client, budget=4, **kwargs):
    config = FastActorConfig(enable_hud=False, max_steps=budget, settle_ms=0)
    return FastDesktopActor(service, client, config=config).run(owner='owner', goal=GOAL, **kwargs)


def check_private(images, text):
    assert not any(word in text for word in ('private.exe', 'Private editor', 'process_started', str(WINDOW['pid'])))
    assert 1 <= len(images) <= 2
    for label, mime, data in images:
        assert 'Private' not in label and mime == 'image/jpeg'
        img = cv2.imdecode(np.frombuffer(base64.b64decode(data), np.uint8), cv2.IMREAD_COLOR)
        assert img.shape == (96, 128, 3)
        assert not np.any(img[:, :, 2].astype(int) > img[:, :, 0]+20)


def test_cropped_model_review_runs_during_hold_and_is_coalesced(game):
    service, backend = game
    scope = select(service)
    calls = []
    caller = threading.get_ident()

    def decide_gameplay(**kw):
        calls.append('decision')
        check_private(kw['images'], kw['prompt_text'])
        if len(calls) == 1:
            return FastActorDecision(kind='act_sequence', steps=[HOLD], continuation=EXTEND, summary='walk')
        assert 'plan_complete' in kw['prompt_text']
        return FastActorDecision(kind='done', summary='arrived')

    def plan_motion(**kw):
        check_private(kw['images'], kw['prompt_text'])
        assert threading.get_ident() != caller
        assert backend.events == [('w', True)]
        assert 'Remaining after boundary: 350 ms.' in kw['prompt_text']
        assert kw['controls'] == ['w']
        calls.append('steer')
        return MotionDecision(kind='append', steps=[HOLD], summary='continue')

    client = SimpleNamespace(decide_gameplay=decide_gameplay, plan_motion=plan_motion)
    observed = []
    result = run_actor(service, client, budget=3, gameplay=scope, on_frame_event=observed.append)
    assert calls == ['decision', 'steer', 'decision'] and result.llm_turns == 3
    assert backend.writers == {caller} and backend.area.model_dump() == AREA
    assert backend.events == [('w', True), ('w', False)]
    assert result.status == 'completed' and result.steps_executed == 2
    metrics = result.turn_timings[0].reflex
    assert metrics['carried'] == ['w'] and metrics['headroom_ms'] > 0
    assert metrics['decision_frame'] >= 3 and metrics['motion_calls'] == 1
    assert len(observed) == 2 and result.final_observation == observed[-1]
    for exposed in [*observed, result.to_tool_payload()]:
        assert exposed['observation_id'] is None and exposed['window'] == {'id': WINDOW['id']}
        shot, = exposed['screenshots']
        assert shot['historical']
        check_private([('', shot['mime_type'], shot['base64_image'])], str(shot['window']))
    assert result.final_observation['controls']['held']['agent'] == []


def test_inline_reflex_uses_live_detector_and_requires_fresh_confirmation(game):
    service, backend = game
    calls = []
    def decide(**kw):
        calls.append(kw['prompt_text'])
        if len(calls) == 1:
            return FastActorDecision(kind='reflex', summary='pulse on cue', reflex=dict(
                anchor=ANCHOR, target=ANCHOR, search=AREA, zone=AREA, control='f', timeout_ms=900))
        return FastActorDecision(kind='done', summary='confirmed')

    observed = []
    result = run_actor(service, SimpleNamespace(decide=decide), on_frame_event=observed.append)
    assert backend.events == [('f', True), ('f', False)]
    assert result.status == 'completed' and result.steps_executed == 1
    assert len(observed) == 2 and observed[0]['observation_id'] != observed[1]['observation_id']
    assert 'Local plan' in calls[1] and result.turn_timings[0].reflex['actions'] == 1


def test_no_cue_returns_an_honest_empty_receipt(game):
    service, backend = game
    def decide(**kw):
        return FastActorDecision(kind='reflex', summary='no target', reflex=dict(
            anchor=ANCHOR, target=ANCHOR, search=dict(x=92, y=21, width=55, height=72),
            zone=dict(x=96, y=32, width=36, height=48), control='f', timeout_ms=220))
    result = run_actor(service, SimpleNamespace(decide=decide), budget=1)
    assert result.status == 'max_steps' and not backend.events and result.steps_executed == 0
    assert not result.final_observation['input_dispatched']
    assert result.final_observation['stop_reason'] == 'duration'


@pytest.mark.parametrize('reason', ['timeout', 'steering', 'user', 'bad_plan'])
def test_interrupted_review_cannot_latch_or_replay(game, reason):
    service, backend = game
    token = HumanInterruptToken()
    steering = SteeringQueue()
    calls = []
    def decide(**kw):
        calls.append(kw['prompt_text'])
        if len(calls) == 1:
            return FastActorDecision(kind='act_sequence', steps=[HOLD], continuation=EXTEND, summary='walk')
        return FastActorDecision(kind='blocked', summary='recheck')
    def plan_motion(**kw):
        if reason == 'timeout':
            deadline = perf_counter()+1.
            while not kw['cancel'].is_set() and perf_counter() < deadline:
                sleep(.002)
            assert kw['cancel'].is_set()
        elif reason == 'steering':
            steering.push('hold position')
        elif reason == 'user':
            token.trigger('double_escape')
        return MotionDecision(kind='append', summary='cannot extend', steps=[dict(HOLD, key='a')])
    client = SimpleNamespace(decide_gameplay=decide, plan_motion=plan_motion)
    def play():
        return run_actor(service, client, budget=3, gameplay=select(service),
                         interrupt_token=token, steering_queue=steering)
    if reason == 'bad_plan':
        with pytest.raises(ComputerUseError, match='outside the authorized set'):
            play()
    else:
        result = play()
        assert result.status == ('interrupted_by_user' if reason == 'user' else 'blocked')
        if reason == 'steering':
            assert 'hold position' in calls[1]
        if reason == 'timeout':
            assert result.turn_timings[0].reflex['continuation'] == 'late'
    assert backend.events == [('w', True), ('w', False)]
