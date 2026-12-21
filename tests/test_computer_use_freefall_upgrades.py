"""Tests for Freefall-inspired upgrades: streaming steps, background UIA, guide mode, WebSocket reuse, and six clocks."""
from __future__ import annotations

import json
from types import SimpleNamespace

from PIL import Image
import pytest

from src.computer_use.contracts import ComputerUseError
from src.computer_use.fast_actor import FastActorConfig, FastActorDecision, FastDesktopActor, vision_client
from src.computer_use.fast_actor.contracts import FastActorTurnTiming
from src.computer_use.fast_actor.stream_steps import IncrementalStepParser
from src.computer_use.fast_actor.telemetry import summarize_timings
from src.computer_use.fast_actor.vision_ws import ResponsesWebSocketSession
from src.computer_use.human_guard import Win32LowLevelInputMonitor
from src.computer_use.service import ComputerUseService
from src.providers.curl_types import CurlResponse
from src.providers.openai_transport_errors import OpenAIHttpError
from tests.test_computer_use_actor_plans import game  # noqa: F401


WINDOW = {
    'id': 42,
    'app': 'process:C:\\Demo\\app.exe',
    'pid': 420,
    'process_started': 'now',
    'title': 'Demo Background App',
    'is_foreground': False,
}


class StubDesktopBackend:
    def __init__(self, *, foreground: bool = True) -> None:
        self.window = dict(WINDOW, is_foreground=foreground)
        self.rect = (0, 0, 640, 480)
        self.actions: list[tuple[str, dict]] = []
        self.activated = 0
        self.capture_count = 0

    def list_windows(self):
        return [dict(self.window)]

    def resolve(self, window):
        return dict(self.window)

    def rectangle(self, window):
        return self.rect

    def observe(self, window, include_text, max_elements, cancel):
        elements = [
            {'index': 0, 'runtime_id': [1, 10], 'control_type': 'Edit', 'name': 'Search', 'rect': [10, 10, 200, 40],
             'enabled': True, 'visible': True, 'password': False},
            {'index': 1, 'runtime_id': [1, 11], 'control_type': 'Button', 'name': 'Run', 'rect': [210, 10, 280, 40],
             'enabled': True, 'visible': True, 'password': False},
        ] if include_text else []
        tree = '0 Edit Search\n1 Button Run' if include_text else None
        return {
            'elements': elements,
            'focus': [1, 10],
            'accessibility': {'tree': tree, 'elements': elements} if include_text else None,
        }

    def capture(self, window, cancel, mode):
        self.capture_count += 1
        val = (self.capture_count * 40) % 250
        return Image.new('RGB', (640, 480), (val, val, val))

    def activate(self, window):
        self.activated += 1
        self.window['is_foreground'] = True

    def act(self, method, window, observation, args, cancel):
        self.actions.append((method, dict(args)))
        return None


def _patch_hooks(monkeypatch):
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'start', lambda _: True)
    monkeypatch.setattr(Win32LowLevelInputMonitor, 'stop', lambda _: None)


def test_incremental_step_parser_handles_chunked_deltas_and_safety_guards():
    payload = json.dumps({
        'kind': 'act_sequence',
        'summary': 'Click and type "hello"',
        'steps': [
            {'action': 'click', 'x': 120, 'y': 80},
            {'action': 'type_text', 'text': 'hello "world" \\ ok'},
        ],
    })
    parser = IncrementalStepParser()
    emitted = []
    for idx in range(0, len(payload), 3):
        emitted.extend(parser.feed(payload[idx : idx + 3]))
    assert emitted == [
        {'action': 'click', 'x': 120, 'y': 80},
        {'action': 'type_text', 'text': 'hello "world" \\ ok'},
    ]

    # Steps before kind are buffered until kind == act_sequence is confirmed.
    reversed_payload = '{"steps":[{"action":"click","x":1,"y":2}],"kind":"act_sequence","summary":"ok"}'
    p2 = IncrementalStepParser()
    assert p2.feed('{"steps":[{"action":"click","x":1,"y":2}]') == []
    assert p2.feed(',"kind":"act_sequence","summary":"ok"}') == [{'action': 'click', 'x': 1, 'y': 2}]

    # Timed steps and non-act_sequence decisions must never emit streamed steps.
    p_timed = IncrementalStepParser()
    assert p_timed.feed('{"kind":"act_sequence","summary":"walk","steps":[{"action":"hold_key","key":"w","duration_ms":300}]}') == []
    assert p_timed.disabled is True

    p_done = IncrementalStepParser()
    assert p_done.feed('{"kind":"done","summary":"finished"}') == []
    assert p_done.disabled is True


def test_streaming_steps_dispatch_first_action_before_model_stream_completes(monkeypatch):
    _patch_hooks(monkeypatch)
    backend = StubDesktopBackend(foreground=True)
    service = ComputerUseService(backend)
    cfg = FastActorConfig(enable_hud=False, max_steps=3, settle_ms=0, use_websocket=False, stream_steps=True)
    client = vision_client.OpenAIResponsesFastVisionClient(cfg, provider_config={'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    turn_calls = 0
    step1_dispatched_mid_stream = []

    def fake_sse(**kwargs):
        nonlocal turn_calls
        turn_calls += 1
        if turn_calls == 1:
            args_obj = {
                'kind': 'act_sequence',
                'summary': 'click then type',
                'steps': [
                    {'action': 'click', 'x': 40, 'y': 50},
                    {'action': 'type_text', 'text': 'abc'},
                ],
            }
            full_json = json.dumps(args_obj)
            split_at = full_json.index(', {"action": "type_text"')
            yield json.dumps({'type': 'response.function_call_arguments.delta', 'delta': full_json[:split_at]})
            # Step 1 MUST already be dispatched before step 2 even arrives from the network!
            step1_dispatched_mid_stream.append(len(backend.actions))
            yield json.dumps({'type': 'response.function_call_arguments.delta', 'delta': full_json[split_at:]})
            yield json.dumps({
                'type': 'response.completed',
                'response': {
                    'status': 'completed',
                    'output': [{'type': 'function_call', 'name': 'desktop_step', 'status': 'completed', 'arguments': full_json}],
                },
            })
            # Real CurlStreamMixin yields a trailing CurlResponse(status_code=200) at EOF.
            yield CurlResponse(body='', status_code=200)
        else:
            done_json = json.dumps({'kind': 'done', 'summary': 'verified'})
            yield json.dumps({'type': 'response.function_call_arguments.delta', 'delta': done_json})
            yield json.dumps({
                'type': 'response.completed',
                'response': {
                    'status': 'completed',
                    'output': [{'type': 'function_call', 'name': 'desktop_step', 'status': 'completed', 'arguments': done_json}],
                },
            })
            yield CurlResponse(body='', status_code=200)

    monkeypatch.setattr(client._transport, 'stream_sse_data', fake_sse)
    actor = FastDesktopActor(service, client, config=cfg)
    result = actor.run(owner='owner', goal='Click and type abc', window_hint='Demo')
    assert result.status == 'completed', result
    assert step1_dispatched_mid_stream == [1]
    assert [name for name, _ in backend.actions] == ['click', 'type_text']
    payload = result.to_tool_payload()
    assert payload['turn_timings'][0]['clocks']['ttfa_ms'] >= 0
    assert payload['turn_timings'][0]['clocks']['transport_kind'] == 'http'
    assert 'ttfa' in payload['latency_summary'] and 'feedback' in payload['latency_summary']


def test_background_uia_mode_operates_without_activating_or_moving_pointer(monkeypatch):
    _patch_hooks(monkeypatch)
    backend = StubDesktopBackend(foreground=False)
    service = ComputerUseService(backend)
    cfg = FastActorConfig(enable_hud=False, max_steps=3, settle_ms=0, mode='background')
    prompts = []

    def decide(*, prompt_text, images, cancel=None, mode='drive', on_step=None):
        assert mode == 'background'
        assert on_step is None
        prompts.append(prompt_text)
        if len(prompts) == 1:
            return FastActorDecision(
                kind='act_sequence',
                summary='Fill search and invoke run',
                steps=[
                    {'action': 'set_value', 'element_index': 0, 'value': 'Jev'},
                    {'action': 'perform_secondary_action', 'element_index': 1, 'secondary_action': 'invoke'},
                ],
            )
        return FastActorDecision(kind='done', summary='Updated background app')

    actor = FastDesktopActor(service, SimpleNamespace(decide=decide), config=cfg)
    result = actor.run(owner='owner', goal='Search Jev in background', window_hint='Demo')
    assert result.status == 'completed', result
    assert backend.activated == 0
    assert '0 Edit Search' in prompts[0]
    assert backend.actions == [
        ('set_value', {'action': 'set_value', 'element_index': 0, 'value': 'Jev', 'no_activate': True}),
        ('perform_secondary_action', {'element_index': 1, 'action': 'invoke', 'no_activate': True}),
    ]


def test_guide_mode_is_strictly_read_only(monkeypatch):
    _patch_hooks(monkeypatch)
    backend = StubDesktopBackend(foreground=True)
    service = ComputerUseService(backend)
    cfg = FastActorConfig(enable_hud=False, max_steps=2, settle_ms=0, mode='guide')

    calls = []

    def decide(*, prompt_text, images, cancel=None, mode='drive', on_step=None):
        assert mode == 'guide'
        calls.append(1)
        if len(calls) == 1:
            return FastActorDecision(kind='act_sequence', summary='try click', steps=[{'action': 'click', 'x': 10, 'y': 10}])
        return FastActorDecision(kind='done', summary='Click Run at top right.')

    actor = FastDesktopActor(service, SimpleNamespace(decide=decide), config=cfg)
    result = actor.run(owner='owner', goal='Show where Run is', window_hint='Demo')
    assert result.status == 'completed' and 'Click Run' in result.summary
    assert backend.actions == []
    assert result.turn_timings[0].outcome == 'rejected'


def test_persistent_websocket_reuses_single_socket_and_falls_back_on_404(monkeypatch):
    from src.computer_use.fast_actor import vision_ws

    opened = []

    class FakeSocket:
        def __init__(self):
            self.sent = []
            self.closed = False
            self._queue = []

        def send(self, text):
            self.sent.append(json.loads(text))
            args = json.dumps({'kind': 'done', 'summary': f'turn-{len(self.sent)}'})
            self._queue = [
                json.dumps({'type': 'response.function_call_arguments.delta', 'delta': args}),
                json.dumps({
                    'type': 'response.completed',
                    'response': {
                        'status': 'completed',
                        'output': [{'type': 'function_call', 'name': 'live_game', 'status': 'completed', 'arguments': args}],
                    },
                }),
            ]

        def recv(self, timeout=None):
            return self._queue.pop(0)

        def close(self):
            self.closed = True

    def fake_open(**kwargs):
        sock = FakeSocket()
        opened.append((kwargs['url'], sock))
        return sock

    monkeypatch.setattr(vision_ws, 'open_responses_websocket', fake_open)
    cfg = FastActorConfig(use_websocket=True)
    client = vision_client.OpenAIResponsesFastVisionClient(
        cfg, provider_config={'provider': 'openai', 'apiKey': 'test', 'responsesWebSocket': True},
    )
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    d1 = client.decide_live(prompt_text='f1', images=[('v', 'image/jpeg', 'AA')], controls=['w', 'move_relative'], cancel=None)
    d2 = client.decide_live(prompt_text='f2', images=[('v', 'image/jpeg', 'AA')], controls=['w', 'move_relative'], cancel=None)
    assert (d1.summary, d2.summary) == ('turn-1', 'turn-2')
    assert len(opened) == 1 and opened[0][0] == 'wss://example.invalid/v1/responses'
    assert client.last_call_metrics['transport_kind'] == 'websocket'
    client.close()
    assert opened[0][1].closed is True

    # 404 upgrade unsupported marks session unavailable cleanly.
    monkeypatch.setattr(
        vision_ws,
        'open_responses_websocket',
        lambda **kwargs: (_ for _ in ()).throw(OpenAIHttpError(404, 'Not found')),
    )
    ws = ResponsesWebSocketSession()
    with pytest.raises(vision_ws.ResponsesWebSocketUnavailable):
        ws.request_function(
            http_url='https://example.invalid/v1/responses',
            headers={},
            payload={'model': 'x'},
            function_name='live_game',
            timeout_sec=5,
            cancel=None,
        )
    assert ws.unavailable is True


def test_six_clock_summary_computes_percentiles():
    timings = [
        FastActorTurnTiming(
            turn=1, observation_ms=30, decision_ms=400, execute_ms=120, elapsed_ms=550,
            clocks={'observation_ms': 30, 'transport_ms': 80, 'ttfa_ms': 190, 'dispatch_ms': 45, 'feedback_ms': 75, 'transport_kind': 'websocket'},
        ),
        FastActorTurnTiming(
            turn=2, observation_ms=20, decision_ms=600, execute_ms=180, elapsed_ms=800,
            reflex={'review_ms': [300, 500, 900]},
            clocks={'observation_ms': 20, 'transport_ms': 120, 'ttfa_ms': 250, 'dispatch_ms': 60, 'feedback_ms': 120, 'transport_kind': 'websocket'},
        ),
    ]
    summary = summarize_timings(timings)
    assert summary['turns'] == 2
    assert summary['transport']['median_ms'] == 100
    assert summary['ttfa']['median_ms'] == 220
    assert summary['dispatch']['max_ms'] == 60
    assert summary['feedback']['max_ms'] == 120
    assert summary['transport_kinds'] == ['websocket']
    assert summary['live_review'] == {'median_ms': 500, 'p95_ms': 860, 'max_ms': 900}


def test_select_static_anchor_prefers_top_toolbar_outside_area_and_reports_score(game):
    from src.computer_use.fast_actor.gameplay import GameplayView, select_static_anchor
    from src.computer_use.realtime.policy import Box
    from tests.test_computer_use_actor_plans import AREA, WINDOW

    service, device = game
    # Paint high-contrast toolbar strip above AREA (y=0..20)
    device.pixels[2:18, 12:80] = 220
    device.pixels[5:14, 24:56] = 20
    state = service.call('get_window_state', 'owner', dict(window=WINDOW, image_profile='crisp'))
    ref = service.observations[state['observation_id']]
    picked = select_static_anchor(ref, Box(**AREA))
    assert picked.y + picked.height <= AREA['y']

    from src.computer_use.fast_actor.gameplay import Gameplay
    scope = Gameplay(window=WINDOW, observation_id=state['observation_id'], area=AREA,
                     anchor=picked.model_dump(), continuous=False, controls=['w', 'move_relative'])
    view = GameplayView(scope, ref)
    # Corrupt the anchor strip and verify the error includes exact score and threshold diagnostics.
    device.pixels[picked.y : picked.y + picked.height, picked.x : picked.x + picked.width] = 128
    state2 = service.call('get_window_state', 'owner', dict(window=WINDOW, image_profile='crisp'))
    with pytest.raises(ComputerUseError, match=r'score=.*threshold='):
        view.image(service.observations[state2['observation_id']])


def test_overlay_hud_reuses_warm_host_and_recovers_if_process_exits(tmp_path):
    from src.computer_use.human_guard import HumanInterruptToken
    from src.computer_use.overlay_hud import DesktopOverlayHud

    hosts = []

    class FakeHost:
        def __init__(self):
            self.mailbox = tmp_path
            self.alive = True
            self.closed = False
            self.commands = []
            self.process = SimpleNamespace(poll=lambda: None if self.alive else 1)

        def command(self, payload):
            self.commands.append(payload)
            return {'ok': True, 'hud_visible': payload.get('visible', False)}

        def close(self):
            self.closed = True

    def factory():
        h = FakeHost()
        hosts.append(h)
        return h

    hud = DesktopOverlayHud(host_factory=factory)
    t1 = HumanInterruptToken()
    assert hud.start(t1, label='run 1', required=True)
    hud.hide()
    assert len(hosts) == 1 and not hosts[0].closed
    # Second run reuses the exact warm host!
    t2 = HumanInterruptToken()
    assert hud.start(t2, label='run 2', required=True)
    assert len(hosts) == 1
    hud.hide()
    # If process dies, next start cleans up and respawns automatically.
    hosts[0].alive = False
    t3 = HumanInterruptToken()
    assert hud.start(t3, label='run 3', required=True)
    assert len(hosts) == 2 and hosts[0].closed
    hud.close()
