"""Regression tests for live multi-image framing, frame numbers, and input observation intervals."""
from __future__ import annotations

import base64
import json
from types import SimpleNamespace as NS

import cv2
import numpy as np

from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.gameplay import GameplayView
from src.computer_use.fast_actor.live_observation import ObservationHistory
from src.computer_use.fast_actor.vision_response import visual_content
from src.providers.curl_types import CurlResponse
from tests.test_computer_use_actor_plans import game, select


def _jpeg_b64(width: int = 1280, height: int = 720, color: tuple[int, int, int] = (20, 40, 60)) -> str:
    pixels = np.full((height, width, 3), color, dtype=np.uint8)
    ok, encoded = cv2.imencode('.jpg', pixels, [cv2.IMWRITE_JPEG_QUALITY, 75])
    assert ok
    return base64.b64encode(encoded).decode('ascii')


def _fake_view(width: int = 1280, height: int = 720):
    def live_image(frame):
        label = f'Gameplay viewport {width}x{height} px, local origin (0,0)'
        return label, 'image/jpeg', _jpeg_b64(width, height, color=(frame.seq % 255, 60, 120))

    return NS(live_image=live_image)


def _state(**overrides):
    base = dict(view='pan', held=[], dispatched=[], relative_counts=(0, 0))
    base.update(overrides)
    return base


def test_opening_frame_labels_current_viewport_and_does_not_fabricate_start_frame():
    history = ObservationHistory(_fake_view(1280, 720))
    f1 = NS(seq=8474, captured=10.0)
    st1 = _state(dispatched=[], relative_counts=(0, 0))
    obs1 = history.observe(f1, st1, None, [])
    assert len(obs1.images) == 1
    assert obs1.motion is None
    assert obs1.images[0][0] == 'Current frame 8474 (current): Gameplay viewport 1280x720 px, local origin (0,0)'
    desc1 = history.describe(f1, st1, [])
    assert 'Current frame 8474,' in desc1
    assert 'Past actual inputs [from_frame->to_frame,controls,dx,dy]: []' in desc1
    assert 'none recorded before Current frame 8474' in desc1

    # Opening frame that already has inputs (no prior frame observed) uses before-><seq>, not a guessed frame ID.
    history_with_input = ObservationHistory(_fake_view(800, 600))
    f0 = NS(seq=12, captured=1.0)
    st0 = _state(dispatched=['w'], relative_counts=(0, 0))
    history_with_input.observe(f0, st0, None, [])
    assert history_with_input.attempts[-1]['from_frame'] is None
    assert history_with_input.attempts[-1]['frame'] == 12
    desc0 = history_with_input.describe(f0, st0, [])
    assert "('before->12', ['w'], 0, 0)" in desc0
    assert 'already executed during each observation interval before Current frame 12' in desc0
    assert 'not a pending plan for Current frame 12' in desc0
    assert 'Verify on Current frame 12 whether any prior target is still visible' in desc0


def test_multi_image_order_identities_frame_numbers_and_viewport_preservation():
    history = ObservationHistory(_fake_view(1280, 720))
    f1 = NS(seq=8474, captured=10.0)
    history.observe(f1, _state(dispatched=['w'], relative_counts=(0, 0)), None, [])

    sweep_shots = [
        (90, NS(seq=8500, captured=10.45)),
        (185, NS(seq=8530, captured=10.85)),
    ]
    motion_shot = NS(seq=8545, captured=11.00)
    f2 = NS(seq=8566, captured=11.20)
    st2 = _state(view='pan', held=[], dispatched=['move_relative', 'w'], relative_counts=(275, 0))
    obs2 = history.observe(f2, st2, motion_shot, sweep_shots)

    assert len(obs2.images) == 5
    labels = [img[0] for img in obs2.images]
    assert labels == [
        'Previous frame 8474 (-1.2s, historical)',
        'Sweep sample frame 8500 (-0.75s, historical, cumulative dx=90 counts during pan)',
        'Sweep sample frame 8530 (-0.35s, historical, cumulative dx=185 counts during pan)',
        'Motion sample frame 8545 (-0.20s, historical)',
        'Current frame 8566 (current): Gameplay viewport 1280x720 px, local origin (0,0)',
    ]
    assert obs2.motion == obs2.images[3]
    assert obs2.motion[0].startswith('Motion sample')

    # Current image keeps full original dimensions (1280x720).
    cur_pixels = cv2.imdecode(np.frombuffer(base64.b64decode(obs2.images[-1][2]), np.uint8), cv2.IMREAD_COLOR)
    assert cur_pixels.shape == (720, 1280, 3)

    # Attempts record exact observation intervals without losing prior fields.
    assert [(a['from_frame'], a['frame'], a['controls'], a['relative_counts']) for a in history.attempts] == [
        (None, 8474, ['w'], (0, 0)),
        (8474, 8566, ['move_relative', 'w'], (275, 0)),
    ]
    desc2 = history.describe(f2, st2, [320])
    assert 'Current frame 8566,' in desc2
    assert "('8474->8566', ['move_relative', 'w'], 275, 0)" in desc2
    assert 'already executed during each observation interval before Current frame 8566' in desc2
    assert 'not a pending plan for Current frame 8566' in desc2
    assert 'Verify on Current frame 8566 whether any prior target is still visible' in desc2


def test_temporal_inclusion_gates_and_stuck_and_player_intervals_preserved():
    history = ObservationHistory(_fake_view(640, 360))
    f1 = NS(seq=4500, captured=10.0)
    player_actions = dict(
        frame_ms=500,
        through_ms=500,
        incomplete=False,
        actions=[dict(control='a', at_ms=100, duration_ms=120, continued=False, held=False)],
    )
    history.observe(f1, _state(dispatched=[], player_actions=player_actions), None, [])

    # Pure turn without stuck/watch/motion still omits previous frame (count=1), but tracks exact interval.
    f2 = NS(seq=4550, captured=10.8)
    st2 = _state(view='pan', held=[], dispatched=['move_relative'], relative_counts=(120, 0))
    obs2 = history.observe(f2, st2, None, [])
    assert len(obs2.images) == 1
    assert obs2.images[0][0] == 'Current frame 4550 (current): Gameplay viewport 640x360 px, local origin (0,0)'
    desc2 = history.describe(f2, st2, [])
    assert "('4500->4550', ['move_relative'], 120, 0)" in desc2
    assert 'Previous player inputs [from_frame->to_frame,[control,ms,held]]: [["before->4500",[["a",120,false]]]]' in desc2

    # Gap too small (<0.15s) omits previous frame; gap too large (>8.0s) also omits previous frame.
    f3 = NS(seq=4555, captured=10.9)
    obs3 = history.observe(f3, _state(stuck=True, dispatched=['w'], relative_counts=(0, 0)), None, [])
    assert len(obs3.images) == 1
    assert obs3.images[0][0].startswith('Current frame 4555 (current):')

    f4 = NS(seq=4657, captured=11.7)
    st4 = _state(view='pan', held=['w'], stuck=True, dispatched=['w'], relative_counts=(0, 0))
    obs4 = history.observe(f4, st4, None, [])
    assert [img[0] for img in obs4.images] == [
        'Previous frame 4555 (-0.8s, historical)',
        'Current frame 4657 (current): Gameplay viewport 640x360 px, local origin (0,0)',
    ]
    desc4 = history.describe(f4, st4, [])
    assert "('4555->4657', ['w'], 0, 0)" in desc4
    assert '"stuck":true' in desc4

    f5 = NS(seq=4999, captured=20.5)
    obs5 = history.observe(f5, _state(stuck=True, dispatched=['w'], relative_counts=(0, 0)), None, [])
    assert len(obs5.images) == 1
    assert obs5.images[0][0].startswith('Current frame 4999 (current):')


def test_real_gameplay_view_preserves_viewport_coordinates_and_dimensions(game):
    service, backend = game
    scope = select(service, continuous=None, controls=['move_relative', 'w'])
    ref = service.observations[scope.observation_id]
    view = GameplayView(scope, ref)
    bgra = cv2.cvtColor(backend.pixels, cv2.COLOR_BGR2BGRA)

    history = ObservationHistory(view)
    obs1 = history.observe(NS(seq=101, captured=1.0, pixels=bgra), _state(), None, [])
    obs2 = history.observe(NS(seq=120, captured=1.6, pixels=bgra), _state(stuck=True, dispatched=['w']), None, [])

    assert obs1.images[0][0] == 'Current frame 101 (current): Gameplay viewport 128x96 px, local origin (0,0)'
    assert [img[0] for img in obs2.images] == [
        'Previous frame 101 (-0.6s, historical)',
        'Current frame 120 (current): Gameplay viewport 128x96 px, local origin (0,0)',
    ]
    decoded = cv2.imdecode(np.frombuffer(base64.b64decode(obs2.images[-1][2]), np.uint8), cv2.IMREAD_COLOR)
    assert decoded.shape == (96, 128, 3)


def test_production_responses_and_chat_payloads_expose_all_image_labels_and_intervals(monkeypatch):
    history = ObservationHistory(_fake_view(1280, 720))
    f1 = NS(seq=8474, captured=10.0)
    history.observe(f1, _state(dispatched=['w'], relative_counts=(0, 0)), None, [])
    f2 = NS(seq=8566, captured=11.2)
    motion = NS(seq=8520, captured=10.9)
    sweep = [(140, NS(seq=8500, captured=10.6))]
    st2 = _state(view='pan', held=[], dispatched=['move_relative', 'w'], relative_counts=(275, 0))
    obs2 = history.observe(f2, st2, motion, sweep)
    prompt = history.describe(f2, st2, [250])

    # 1) OpenAI Responses API production payload via OpenAIResponsesFastVisionClient.decide_live
    sent_responses = []
    sse_body = 'data: ' + json.dumps({
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{
                'type': 'function_call',
                'name': 'live_game',
                'status': 'completed',
                'arguments': json.dumps(dict(kind='drive', summary='recheck current view', drive=dict(view='pan', keys=[]))),
            }],
        },
    }) + '\n\n'

    client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(client, '_load_provider_config', lambda: {'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    def capture_responses(**kwargs):
        sent_responses.append(json.loads(kwargs['body'].decode('utf-8')))
        return CurlResponse(body=sse_body, status_code=200)

    monkeypatch.setattr(client._transport, 'request', capture_responses)
    decision = client.decide_live(
        prompt_text=prompt,
        images=obs2.images,
        controls=['move_relative', 'w'],
        cancel=None,
    )
    assert decision.kind == 'drive'
    content = sent_responses[0]['input'][0]['content']
    assert content[0] == {'type': 'input_text', 'text': prompt}
    expected_labels = [img[0] for img in obs2.images]
    text_labels = [content[i]['text'] for i in range(1, len(content), 2)]
    image_items = [content[i] for i in range(2, len(content), 2)]
    assert text_labels == expected_labels
    assert len(image_items) == 4
    # Historical images are scaled down to low detail; current frame preserves exact full resolution.
    for item in image_items[:-1]:
        assert item['detail'] == 'low'
    assert 'detail' not in image_items[-1]
    assert image_items[-1]['image_url'].endswith(obs2.images[-1][2])

    # 2) verify_effect still downscales Motion sample previews via label prefix contract.
    verify_items = visual_content(
        'verify',
        [('BEFORE #1', 'image/jpeg', obs2.images[0][2]), obs2.motion, ('AFTER #2', 'image/jpeg', obs2.images[-1][2])],
        'verify_effect',
    )
    assert verify_items[3]['text'] == obs2.motion[0]
    assert verify_items[4]['detail'] == 'low'
    assert 'detail' not in verify_items[6]

    # 3) Chat Completions API production payload via OpenAIResponsesFastVisionClient.decide_live
    sent_chat = []
    chat_body = json.dumps({
        'choices': [{
            'message': {
                'tool_calls': [{
                    'type': 'function',
                    'function': {
                        'name': 'live_game',
                        'arguments': json.dumps(dict(kind='drive', summary='check current', drive=dict(view='pan', keys=[]))),
                    },
                }],
            },
        }],
    })
    chat_client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(chat_client, '_load_provider_config', lambda: {'provider': 'openai_chat', 'apiStyle': 'chat_completions', 'apiKey': 'test'})

    def capture_chat(**kwargs):
        sent_chat.append(json.loads(kwargs['body'].decode('utf-8')))
        return CurlResponse(body=chat_body, status_code=200)

    monkeypatch.setattr(chat_client._transport, 'request', capture_chat)
    chat_decision = chat_client.decide_live(
        prompt_text=prompt,
        images=obs2.images,
        controls=['move_relative', 'w'],
        cancel=None,
    )
    assert chat_decision.kind == 'drive'
    chat_content = sent_chat[0]['messages'][1]['content']
    assert chat_content[0] == {'type': 'text', 'text': prompt}
    chat_labels = [chat_content[i]['text'] for i in range(1, len(chat_content), 2)]
    assert chat_labels == expected_labels
    assert [chat_content[i]['type'] for i in range(2, len(chat_content), 2)] == ['image_url'] * 4


def test_live_session_end_to_end_production_request_exposes_labels_and_intervals(game, monkeypatch):
    from tests.test_computer_use_actor_plans import run_actor
    from tests.test_computer_use_live import live

    service, device = game
    device.relative = lambda dx, dy: None
    captured_payloads = []

    client = vision_client.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False))
    monkeypatch.setattr(client, '_load_provider_config', lambda: {'provider': 'openai', 'apiKey': 'test'})
    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    def fake_request(**kwargs):
        payload = json.loads(kwargs['body'].decode('utf-8'))
        captured_payloads.append(payload)
        if len(captured_payloads) == 1:
            args = dict(
                kind='drive',
                summary='pan and sample',
                drive=dict(view='pan', keys=['w'], keys_ms=220, observe_motion=True,
                           chunk=dict(steps=[dict(control='a', at_ms=40, duration_ms=60)])),
            )
        else:
            args = dict(kind='done', summary='checked current frame')
        sse_body = 'data: ' + json.dumps({
            'type': 'response.completed',
            'response': {
                'status': 'completed',
                'output': [{
                    'type': 'function_call',
                    'name': 'live_game',
                    'status': 'completed',
                    'arguments': json.dumps(args),
                }],
            },
        }) + '\n\n'
        return CurlResponse(body=sse_body, status_code=200)

    monkeypatch.setattr(client._transport, 'request', fake_request)
    result = run_actor(service, client, gameplay=live(service, ['move_relative', 'w', 'a']))
    assert result.status == 'completed', result
    assert len(captured_payloads) == 2

    # First production request: single current frame with viewport dimensions/coordinates, empty past inputs.
    c1 = captured_payloads[0]['input'][0]['content']
    assert 'Past actual inputs [from_frame->to_frame,controls,dx,dy]: []' in c1[0]['text']
    assert c1[1]['type'] == 'input_text'
    assert c1[1]['text'].startswith('Current frame ')
    assert '(current): Gameplay viewport 128x96 px, local origin (0,0)' in c1[1]['text']
    assert 'detail' not in c1[2]

    # Second production request: multi-image with previous frame, motion sample, current frame, and past interval.
    c2 = captured_payloads[1]['input'][0]['content']
    labels2 = [c2[i]['text'] for i in range(1, len(c2), 2)]
    assert len(labels2) >= 2
    assert any(label.startswith('Motion sample frame ') and 'historical' in label for label in labels2[:-1])
    assert labels2[-1].startswith('Current frame ')
    assert '(current): Gameplay viewport 128x96 px, local origin (0,0)' in labels2[-1]
    assert 'detail' not in c2[-1]
    assert all(c2[i]['detail'] == 'low' for i in range(2, len(c2) - 1, 2))
    assert '->' in c2[0]['text']
    assert 'already executed during each observation interval before Current frame ' in c2[0]['text']
    assert 'not a pending plan for Current frame ' in c2[0]['text']
    assert 'Verify on Current frame ' in c2[0]['text']

