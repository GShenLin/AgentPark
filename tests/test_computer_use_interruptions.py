"""Exercise visual interruptions during an outstanding review, with no real input or network."""
from contextlib import contextmanager
import json
from threading import Event
from time import perf_counter
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use import runtime
from src.computer_use.fast_actor import loop, reflex, vision_client
from src.computer_use.fast_actor.live import Decision
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.drive_vision import StatusMonitor
from src.desktop_annotations.host import AnnotationHost
from src.runtime_cancellation import CancellationRequested
from src.tool.base_tool import BaseTool
from src.tool.tool_tasks import tool_task_scope
from tests.test_computer_use_actor_plans import ANCHOR, AREA, Source, check_private, game, run_actor, select
from tests.test_computer_use_live import live, wait_for

STATUS = dict(x=90, y=92, width=40, height=16)


def test_flicker_is_not_a_persistent_change():
    monitor = StatusMonitor()
    pixels = np.full((16, 40, 4), 100, np.uint8)
    assert [monitor.observe(img) for img in (pixels, pixels*2, pixels, pixels+2)] == [0]*4
    pixels[:, :10] = 0
    assert [monitor.observe(pixels) for _ in range(4)] == [0, 1, 1, 1]


@pytest.mark.parametrize('reason', ['status_changed', 'scene_gap', 'tracking_lost', 'permanent'])
def test_replan_after_visual_interrupt(game, monkeypatch, reason):
    service, device = game
    triggered = Event()
    marks = {}
    calls = []
    turns = []
    device.relative = lambda dx, dy: turns.append(dx)

    class Interrupted(Source):
        @contextmanager
        def run(self, token):
            put = self.frames.put
            def render(frame):
                if triggered.is_set():
                    marks.setdefault('first', perf_counter())
                    if reason == 'status_changed':
                        frame.pixels[92:108, 90:130, :3] = 200
                    elif reason == 'tracking_lost':
                        frame.pixels[60:80, 62:82, :3] = 30
                    elif reason == 'permanent' or perf_counter()-marks['first'] < .06:
                        frame.pixels[24:44, 36:56, :3] = 30
                put(frame)
            self.frames.put = render
            with super().run(token):
                yield

    monkeypatch.setattr(reflex, 'WgcStream', Interrupted)
    def decide(**kwargs):
        check_private(kwargs['images'], kwargs['prompt_text'])
        calls.append(kwargs['prompt_text'])
        if len(calls) == 1:
            track = reason == 'tracking_lost'
            target = dict(x=30, y=40, width=20, height=20) if track else None
            return Decision(kind='drive', summary='follow', drive=Drive(view='track' if track else 'pan',
                            target=target, keys=['w'], button='mouse_left', hold_ms=320, interval_ms=400))
        if len(calls) == 2:
            wait_for(lambda: ('mouse_left', True) in device.events)
            triggered.set()
            wait_for(kwargs['cancel'].is_set)
            marks['released'] = perf_counter()
            assert ('w', False) in device.events and ('mouse_left', False) in device.events
            if reason == 'status_changed':
                # A non-cooperative provider returning stale success must not end the task.
                return Decision(kind='done', summary='obsolete')
            raise CancellationRequested()
        if len(calls) == 3:
            marks['review'] = perf_counter()
            assert reason in calls[-1] and 'obsolete' not in calls[-1]
            if reason == 'tracking_lost':
                count = len(turns)
                wait_for(lambda: len(turns) > count + 3)
                assert device.events.count(('mouse_left', True)) == 1
            return Decision(kind='drive', summary='new state', drive=Drive(view='pan', keys=['a']))
        return Decision(kind='done', summary='verified')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service, status_region=STATUS))
    stats = result.turn_timings[0].reflex
    assert stats['interrupts'] == stats['discarded_reviews'] == 1, result
    assert result.to_tool_payload()['live']['interrupts'] == 1
    assert not stats['held'] and device.events.count(('w', True)) == 1
    if reason == 'permanent':
        assert result.status == 'blocked' and len(calls) == 2 and stats['reason'] == 'scene_lost'
    else:
        assert result.status == 'completed' and result.summary == 'verified', result
        assert device.events[-2:] == [('a', True), ('a', False)]
        print(reason, 'release/review ms', [round((marks[k]-marks['first'])*1000) for k in ('released','review')])


def test_live_tool_uses_owned_observation_and_cropped_review(game, monkeypatch, tmp_path):
    service, backend = game
    monkeypatch.setattr(loop, 'DesktopOverlayHud', lambda: SimpleNamespace(
        start=lambda *a, **kw: True, update_status=lambda *a, **kw: None, hide=lambda: None, close=lambda: None))
    reviews = []
    def respond(client, **kw):
        check_private(kw['images'], kw['prompt_text'])
        reviews.append(kw['tool']['name'])
        return json.dumps(dict(kind='done', summary='verified'))
    monkeypatch.setattr(vision_client.OpenAIResponsesFastVisionClient, '_request_function', respond)
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(tmp_path))
    agent.tools = tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    with tool_task_scope(agent):
        scope = select(service, runtime.owner_for_agent(agent))
        task = tools.execute_tool_result('start_live_game', dict(goal='test', observation_id=scope.observation_id,
            area=AREA, anchor=ANCHOR, controls=['move_relative'], status_region=STATUS))
        assert task.status == 'running', task.result
        data = tools.execute_tool_result('wait_tool_task', dict(task_id=task.result['task_id'], wait_seconds=5))
        response = json.loads(data.model_output())
        assert response['actor_status'] == 'completed', response
        assert reviews == ['live_game'] and not backend.events


def test_hud_can_reply_while_previous_ack_is_still_open(tmp_path):
    host = AnnotationHost.__new__(AnnotationHost)
    host.mailbox = tmp_path
    host.process = SimpleNamespace(poll=lambda: None)
    previous = tmp_path / 'response-ready.json'
    previous.write_text('{"ok":true,"id":"ready"}', encoding='utf-8')
    with previous.open('rb'):
        (tmp_path/'response-next.json').write_text('{"ok":true,"id":"next"}', encoding='utf-8')
        assert host._receive('next', .5)['ok']
        (tmp_path/'response-fatal.json').write_text('{"ok":false,"id":"fatal","error":"gone"}', encoding='utf-8')
        with pytest.raises(RuntimeError, match='gone'):
            host._receive('next', .5)
