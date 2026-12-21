"""End-to-end async game control with generated frames, simulated device and stub vision."""
from contextlib import contextmanager
import json
from threading import get_ident
from time import perf_counter, sleep
from types import SimpleNamespace

import numpy as np
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor import FastActorConfig, reflex, vision_client
from src.computer_use.fast_actor.live import Decision, live_tool
from src.computer_use.human_guard import HumanInterruptToken
from src.computer_use.realtime.drive import Drive
from src.desktop_annotations.host import AnnotationHost
from src.providers.curl_types import CurlTransportError
from tests.test_computer_use_actor_plans import AREA, Source, check_private, game, run_actor, select


def live(service, controls=None, **kw):
    scope = select(service, continuous=None, controls=controls or ['move_relative','w','a','mouse_left'], **kw)
    assert scope.live
    return scope


def wait_for(predicate):
    end = perf_counter()+1.
    while not predicate():
        assert perf_counter() < end
        sleep(.003)


def test_live_actor_can_dispatch_after_an_arbitrarily_long_review(game, monkeypatch):
    from types import SimpleNamespace
    from src.computer_use.fast_actor import turn_control
    from src.computer_use.fast_actor.live import Decision
    from src.computer_use.realtime.drive import Drive
    service, device = game
    clock = perf_counter
    def decide(**kwargs):
        if not device.events:
            monkeypatch.setattr(turn_control, 'perf_counter', lambda: clock() + 86400)
            assert not kwargs['cancel'].is_set()
            return Decision(kind='drive', summary='after a day', drive=Drive(view='pan', keys=['w'], keys_ms=75))
        return Decision(kind='done', summary='verified')
    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    assert result.status == 'completed' and result.elapsed_ms >= 86400000
    assert device.events == [('w', True), ('w', False)]


def test_async_camera_and_movement_share_writer_while_vision_waits(game, monkeypatch):
    service, device = game
    changes, reviews, threads = [], [], set()
    def turn(x, y):
        threads.add(get_ident())
        changes.append((perf_counter(), x))
    device.relative = turn

    def respond(client, **kw):
        check_private(kw['images'], kw['prompt_text'])
        assert kw['tool']['name'] == 'live_game'
        assert get_ident() != owner
        reviews.append(kw['prompt_text'])
        if len(reviews) == 1:
            return json.dumps(dict(kind='drive', summary='look', drive=dict(view='search', keys=['w'])))
        if len(reviews) == 2:
            sleep(2.)  # Reproduce the multi-second model gap seen between ordinary batches.
            assert len(changes) > 100
            assert changes[-1][0]-changes[0][0] > 1.90
            assert all(delta > 0 for _,delta in changes)
            assert device.events == [('w', True)]
            return json.dumps(dict(kind='drive', summary='reverse', drive=dict(view='pan', yaw=-250, keys=['a','w'])))
        wait_for(lambda: sum(x < 0 for _,x in changes) > 5)
        assert device.events == [('w', True), ('a', True)]
        return json.dumps(dict(kind='done', summary='confirmed'))
    owner = get_ident()
    monkeypatch.setattr(vision_client.OpenAIResponsesFastVisionClient, '_request_function', respond)
    client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig())
    result = run_actor(service, client, gameplay=live(service))
    assert result.status == 'completed', result
    assert threads == device.writers == {owner}
    assert device.events[-2:] == [('a', False), ('w', False)]
    stats = result.turn_timings[0].reflex
    assert stats['policies'] == 2 and stats['evaluated'] >= 6
    assert stats['turns'] == stats['turns_with_other_input'] == len(changes)
    assert stats['turn_fraction'] == 1 and stats['max_idle_ms'] == 0
    assert result.llm_turns == len(reviews) == 3
    times = [t for t,x in changes if x > 0]
    gaps = np.diff(times)*1000
    print('Live metrics', stats, 'positive turn interval ms (median, p95, max)', np.percentile(gaps,[50,95,100]))


def test_local_loss_pauses_button_searches_and_reacquires_before_next_review(game, monkeypatch):
    service, device = game
    location, turns = [62], []
    patch = np.random.default_rng(5).integers(0,255,(20,20,4),dtype=np.uint8)
    patch[:,:,3] = 255
    class Moving(Source):
        @contextmanager
        def run(self, token):
            put = self.frames.put
            def render(frame):
                frame.pixels[60:80,62:82,:3] = 30
                x = location[0]
                if x is not None:
                    frame.pixels[60:80,x:x+20] = patch
                put(frame)
            self.frames.put = render
            with super().run(token):
                yield
    monkeypatch.setattr(reflex, 'WgcStream', Moving)
    device.relative = lambda dx,dy: turns.append(dx)
    def verify(key, area, hold):
        assert area.model_dump() == AREA
        return True
    device.verify_reflex = verify
    calls = []
    def decide(**kw):
        calls.append(1)
        if len(calls) == 1:
            return Decision(kind='drive',summary='follow',drive=Drive(view='track',keys=['w'],
                target=dict(x=30,y=40,width=20,height=20),button='mouse_left',hold_ms=180,interval_ms=240))
        wait_for(lambda: ('mouse_left',True) in device.events and len(turns)>2)
        location[0] = None
        wait_for(lambda: ('mouse_left',False) in device.events)
        sleep(.08)
        assert turns[-1] < 0 and device.events.count(('mouse_left',True)) == 1
        location[0] = 105
        wait_for(lambda: turns[-1] > 0 and device.events.count(('mouse_left',True)) == 2)
        assert ('w',False) not in device.events
        return Decision(kind='done',summary='verified')
    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(service))
    stats = result.turn_timings[0].reflex
    assert result.status == 'completed', (result, device.events, turns)
    assert stats['tracking_losses'] == stats['reacquired'] == 1
    assert stats['pulses'] == 2 and not stats['held']
    print('Tracking metrics', stats)


@pytest.mark.parametrize('end', ['stop','transport','out-of-scope','timeout'])
def test_live_termination_releases_and_does_not_replay(game, end):
    service, device = game
    token = HumanInterruptToken()
    device.relative = lambda dx,dy: None
    attempts = []
    def decide(**kw):
        attempts.append(1)
        if len(attempts) == 1:
            return Decision(kind='drive',summary='start',drive=Drive(view='search',keys=['w']))
        if end == 'stop':
            token.trigger('double_escape')
        elif end == 'transport':
            if len(attempts) == 3:
                assert device.events[-1] == ('w',False)
            raise CurlTransportError('private',curl_exit_code=35)
        elif end == 'timeout':
            wait_for(kw['cancel'].is_set)
        return Decision(kind='drive',summary='invalid',drive=Drive(view='search',keys=['d']))
    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=live(
        service, max_ms=120 if end == 'timeout' else None), interrupt_token=token)
    assert device.events == [('w',True), ('w',False)]
    assert result.status == dict(stop='interrupted_by_user',transport='error',
                                 timeout='blocked', **{'out-of-scope':'blocked'})[end], result
    if end == 'transport':
        assert 'curl=35' in result.summary and len(attempts)==3
        assert 'private' not in str(result.to_tool_payload())


def test_live_schema_and_constraints(game):
    service, _ = game
    scope = live(service, ['move_relative'])
    schema = live_tool(scope.controls)
    assert 'mouse_left' not in str(schema) and '$ref' not in str(schema)
    Drive(view='search',keys=[]).authorize(scope)
    with pytest.raises(ComputerUseError):
        Drive(view='pan',keys=['a']).authorize(scope)
    with pytest.raises(ValueError):
        Drive(view='search',keys=[],button='mouse_left')
    with pytest.raises(ValueError):
        Drive(view='pan',keys=['w','s'])
    with pytest.raises(ComputerUseError):
        Drive(view='track',keys=[],target=dict(x=118,y=0,width=20,height=20)).authorize(scope)


def test_hud_retries_read_without_resending_command(tmp_path, monkeypatch):
    host = AnnotationHost.__new__(AnnotationHost)
    host.process = SimpleNamespace(poll=lambda: None)
    host.mailbox = tmp_path
    calls = []
    def read(*a,**kw):
        calls.append(1)
        if len(calls)==1:
            raise PermissionError('busy')
        return '{"id":"expected","ok":true}'
    monkeypatch.setattr(type(tmp_path),'read_text',read)
    assert host._receive('expected',1)['ok'] and len(calls)==2


def test_background_tool_routes_game_to_live_session_and_applies_steering(desktop_defaults, game, tmp_path, monkeypatch):
    from src.computer_use import runtime
    from src.computer_use.fast_actor import loop
    from src.tool.base_tool import BaseTool
    from src.tool.tool_tasks import tool_task_scope

    service, device = game
    monkeypatch.setattr(loop, 'DesktopOverlayHud', lambda: SimpleNamespace(
        start=lambda *a, **kw: True, update_status=lambda *a, **kw: None, hide=lambda: None, close=lambda: None))
    device.relative = lambda dx,dy: None
    reviews = []
    def respond(client, **kw):
        assert kw['tool']['name'] == 'live_game'
        reviews.append(kw['prompt_text'])
        if len(reviews) == 1:
            return json.dumps(dict(kind='drive', summary='look', drive=dict(view='search', keys=['w'])))
        if len(reviews) == 2:
            wait_for(kw['cancel'].is_set)
            return json.dumps(dict(kind='drive', summary='stale', drive=dict(view='pan', keys=['a'])))
        assert 'changed goal' in reviews[-1]
        return json.dumps(dict(kind='done', summary='verified'))
    monkeypatch.setattr(vision_client.OpenAIResponsesFastVisionClient, '_request_function', respond)
    agent = SimpleNamespace(config={}, _agentpark_node_directory=str(tmp_path))
    agent.tools = tools = BaseTool(agent)
    tools.addTool('computer_use_tools')
    with tool_task_scope(agent):
        scope = select(service, runtime.owner_for_agent(agent), continuous=None)
        task = tools.execute_tool_result('start_desktop_task', dict(
            goal='test', gameplay=scope.model_dump(exclude_none=True)))
        assert task.status == 'running', task.result
        task_id = task.result['task_id']
        wait_for(lambda: len(reviews)==2)
        tools.execute_tool_result('steer_desktop_task', dict(task_id=task_id, instruction='changed goal'))
        data = tools.execute_tool_result('wait_tool_task', dict(task_id=task_id, wait_seconds=5))
        response = json.loads(data.model_output())
        assert response.get('actor_status') == 'completed', response.get('summary')
        assert response['turn_timings'][0]['outcome'] == 'invalidated'
        assert response['turn_timings'][1]['reflex']['mode'] == 'continuous'
        assert device.events == [('w',True), ('w',False)]


def test_vision_client_retries_unsent_curl_35_without_dropping_live_controls(monkeypatch):
    from src.providers.curl_types import CurlResponse, curl_exit_error

    client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig())
    monkeypatch.setattr(client, '_load_provider_config', lambda: {'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    sleeps = []
    monkeypatch.setattr(vision_client, 'sleep_with_cancel', lambda delay, cancel: sleeps.append(delay))

    attempts = []
    sse_body = 'data: ' + json.dumps({
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{
                'type': 'function_call',
                'name': 'live_game',
                'status': 'completed',
                'arguments': json.dumps(dict(kind='done', summary='recovered')),
            }],
        },
    }) + '\n\n'

    def fake_request(**kwargs):
        attempts.append(kwargs)
        if len(attempts) <= 2:
            raise curl_exit_error(35, 'TLS handshake failed', request_bytes=0, redirects=0, connect_seconds=0.04)
        return CurlResponse(body=sse_body, status_code=200)

    monkeypatch.setattr(client._transport, 'request', fake_request)
    decision = client.decide_live(
        prompt_text='test',
        images=[('view', 'image/jpeg', 'AAAA')],
        controls=['w', 'move_relative'],
        cancel=None,
    )
    assert decision.kind == 'done' and decision.summary == 'recovered'
    assert len(attempts) == 3 and sleeps == [0.15, 0.35]


def test_external_window_anchor_multiscale_tracking_and_pan_button(game, monkeypatch):
    import cv2
    from src.computer_use.fast_actor.gameplay import GameplayView
    from src.computer_use.realtime.drive_vision import DriveDetector

    service, device = game
    # Paint a fixed distinctive toolbar anchor above AREA (y=2..18, outside AREA y=20..116).
    device.pixels[2:18, 4:24] = 220
    device.pixels[5:14, 8:16] = 20
    ext_anchor = dict(x=4, y=2, width=20, height=16)

    tex = np.random.default_rng(9).integers(40, 200, (20, 20, 1), dtype=np.uint8)
    patch = np.concatenate([tex, tex, tex, np.full((20, 20, 1), 255, dtype=np.uint8)], axis=2)
    scaled = cv2.resize(patch, (24, 24), interpolation=cv2.INTER_LINEAR)
    device.pixels[60:80, 62:82] = patch[:, :, :3]

    scope = live(service, anchor=ext_anchor)
    ref = service.observations[scope.observation_id]
    view = GameplayView(scope, ref)
    assert 'foreground focus' in view.prompt('goal', [], [], 1, 4)
    check_private([view.image(ref)], view.prompt('goal', [], [], 1, 4))

    detector = DriveDetector(ref, scope)
    frame_pixels = cv2.cvtColor(device.pixels, cv2.COLOR_BGR2BGRA)
    patches = detector.prepare(SimpleNamespace(pixels=frame_pixels), Drive(
        view='track', keys=['w'], target=dict(x=30, y=40, width=20, height=20)))
    assert patches.scale_levels == 3
    detector.publish(1, patches)

    # Simulate approaching the 3D subject: target scales up 1.2x and shifts right.
    approached = frame_pixels.copy()
    approached[60:80, 62:82, :3] = 30
    approached[58:82, 100:124] = scaled
    match, _ = detector.detect(approached)
    assert match.offset is not None and match.offset > 0.2

    # Close-range melee allows button pulses in view='pan' while still forbidding them in view='search'.
    pan_attack = Drive(view='pan', keys=['w'], yaw=0, button='mouse_left', hold_ms=100, interval_ms=200)
    pan_attack.authorize(scope)
    device.relative = lambda dx, dy: None
    calls = []

    def decide(**kw):
        calls.append(1)
        if len(calls) == 1:
            return Decision(kind='drive', summary='melee', drive=pan_attack)
        wait_for(lambda: device.events.count(('mouse_left', True)) >= 2)
        return Decision(kind='done', summary='hit')

    result = run_actor(service, SimpleNamespace(decide_live=decide), gameplay=scope)
    assert result.status == 'completed', result
    assert result.turn_timings[0].reflex['pulses'] >= 2
    assert ('mouse_left', False) in device.events and ('w', False) in device.events


def test_hud_command_retries_transient_permission_error(tmp_path, monkeypatch):
    import threading

    host = AnnotationHost.__new__(AnnotationHost)
    host._lock = threading.Lock()
    host.process = SimpleNamespace(poll=lambda: None)
    host.mailbox = tmp_path
    replaces = []
    real_replace = type(tmp_path).replace

    def flaky_replace(self, target):
        replaces.append(target.name)
        if len(replaces) == 1:
            raise PermissionError('busy')
        return real_replace(self, target)

    monkeypatch.setattr(type(tmp_path), 'replace', flaky_replace)
    monkeypatch.setattr(host, '_receive', lambda identity, timeout: {'id': identity, 'ok': True, 'hud_visible': True})
    reply = host.command({'action': 'hud', 'visible': True})
    assert reply['ok'] is True and len(replaces) == 2


def test_foreground_lost_reports_specific_reference_error(game):
    service, backend = game
    scope = live(service)
    backend.focused = False
    with pytest.raises(ComputerUseError, match='no longer in the foreground'):
        service.actor_reference('owner', scope.model_dump(), None)
