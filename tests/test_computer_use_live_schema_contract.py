"""Offline contract regression tests for live_game schema assembly, wire dispatch, and prompt alignment."""
from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor import FastActorConfig, vision_client
from src.computer_use.fast_actor.learning.attempt import Attempt
from src.computer_use.fast_actor.learning.bindings import ControlMemory
from src.computer_use.fast_actor.learning.contracts import LearningOptions
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.live import Decision, _TOP_LEVEL_SIBLING_ORDER, live_tool
from src.computer_use.fast_actor.live_prompt import LIVE_ACTOR_INSTRUCTIONS, runtime_prompt
from src.computer_use.realtime.action_space import ActionChunk, ChunkAction
from src.computer_use.realtime.color_cues import ColorProbe, Presence
from src.computer_use.realtime.drive import Drive
from src.computer_use.realtime.move_clock import GuardPlan, Move, Prefix
from src.computer_use.realtime.policy import Box, inline_schema
from src.computer_use.realtime.resource_signal import Resource
from src.providers.curl_types import CurlResponse


@pytest.mark.parametrize(
    'kwargs',
    [
        dict(controls=['w', 'a', 's', 'd', 'move_relative', 'mouse_left'], learning=False),
        dict(controls=['w', 'a', 's', 'd', 'move_relative', 'mouse_left'], learning=True, in_combat=False, meter=False),
        dict(controls=['w', 'a', 's', 'd', 'move_relative', 'mouse_left'], learning=True, in_combat=False, meter=True),
        dict(
            controls=['w', 'a', 's', 'd', 'move_relative', 'mouse_left', 'space'],
            records=2, saved_cues=True, learning=True, trials=(1,), lesson=3,
            advice=True, meter=True, reusable_intercept=True, signals=(1, 2), counter_ids=(5,), in_combat=True,
        ),
        dict(controls=['w', 'a', 's', 'd'], learning=True, meter=True, in_combat=True),
        dict(controls=['mouse_left'], learning=True, meter=False, in_combat=False),
        dict(
            controls=['move_relative'],
            records=2, saved_cues=True, learning=True, trials=(1,), lesson=3,
            advice=True, meter=True, reusable_intercept=True, signals=(1,), counter_ids=(5,), in_combat=True,
        ),
        dict(controls=['move_relative'], learning=False),
    ],
)
def test_live_tool_drive_description_is_preserved_and_matches_present_fields(kwargs):
    tool = live_tool(**kwargs)
    props = tool['parameters']['properties']
    drive = props['drive']
    drive_props = drive['properties']
    desc = drive.get('description')

    assert isinstance(desc, str) and desc
    assert 'TOP LEVEL' in desc and 'inside drive' in desc

    for field in _TOP_LEVEL_SIBLING_ORDER:
        if field in props:
            assert field in desc, f'Active top-level sibling {field!r} missing from drive.description'
            field_desc = props[field].get('description')
            assert isinstance(field_desc, str) and 'Top-level' in field_desc
        else:
            assert field not in desc, f'Unavailable field {field!r} leaked into drive.description'

    assert ('chunk' in desc) == ('chunk' in drive_props)
    assert ('cues' in desc) == ('cues' in drive_props)
    assert ('camera' in desc) == ('yaw' in drive_props or 'aim_x' in drive_props)
    assert '$ref' not in json.dumps(tool)


def test_live_tool_prunes_unavailable_controls_and_preserves_valid_features():
    no_cam = live_tool(['w', 'a', 's', 'd'], learning=True, meter=True, in_combat=True)
    no_cam_drive = no_cam['parameters']['properties']['drive']['properties']
    for field in ('aim_x', 'turn_deg', 'yaw', 'pitch', 'pitch_enabled', 'pan_ms', 'turns', 'target', 'stillness_yaw'):
        assert field not in no_cam_drive
    assert no_cam_drive['view']['enum'] == ['pan']
    assert 'stillness_yaw' not in no_cam_drive['stillness_resume']['description']
    assert 'stationary pan' not in no_cam_drive['observe_motion']['description']

    cam_only = live_tool(
        ['move_relative'],
        records=2, saved_cues=True, learning=True, trials=(1,), lesson=2,
        meter=True, reusable_intercept=True, signals=(1,), counter_ids=(9,), in_combat=True,
    )
    cam_top = cam_only['parameters']['properties']
    cam_drive = cam_top['drive']['properties']
    for absent in (
        'defer_guard', 'defer_prompt', 'guard', 'on_loss', 'intercept', 'reuse_intercept',
        'arm_now', 'adopt_counters', 'move_counters', 'if_obstructed', 'trial', 'recall',
        'reserve_cues', 'reuse_cues', 'keep_trigger', 'reuse_icons', 'independent_chunk',
    ):
        assert absent not in cam_top
    for absent in ('chunk', 'cues', 'travel', 'on_stillness', 'keys_ms', 'on_gauge', 'on_no_depletion', 'button'):
        assert absent not in cam_drive
    for present in ('view', 'keys', 'aim_x', 'turn_deg', 'yaw', 'turns', 'target'):
        assert present in cam_drive

    nav = live_tool(
        ['w', 'a', 's', 'd', 'move_relative', 'space'],
        records=1, learning=True, meter=True, signals=(1,), in_combat=False,
    )
    nav_top = nav['parameters']['properties']
    assert 'move_counters' not in nav_top
    assert 'on_no_depletion' not in nav_top['drive']['properties']
    for kept in ('defer_guard', 'guard', 'on_loss', 'intercept', 'arm_now', 'recall', 'reserve_cues', 'keep_trigger'):
        assert kept in nav_top


def test_decision_validation_remains_strict_for_nested_and_top_level_fields():
    inline_desc = inline_schema(Decision)['properties']['drive'].get('description')
    assert isinstance(inline_desc, str) and 'TOP LEVEL' in inline_desc

    for bad_drive in (
        dict(view='pan', keys=['w'], defer_guard=True),
        dict(view='pan', keys=['w'], on_loss=dict(steps=[dict(control='space')])),
        dict(view='pan', keys=['w'], guard=dict(control='space', earliest_ms=120, latest_ms=40)),
    ):
        with pytest.raises(ValidationError) as exc_info:
            Decision.model_validate(dict(kind='drive', summary='nested error', drive=bad_drive))
        assert exc_info.value.errors()[0]['type'] == 'extra_forbidden'

    valid_defer = Decision.model_validate(
        dict(kind='drive', summary='top level defer', defer_guard=True, drive=dict(view='pan', keys=['w']))
    )
    assert valid_defer.defer_guard is True

    valid_combat = Decision.model_validate(
        dict(
            kind='drive',
            summary='top level combat',
            guard=GuardPlan(control='space', earliest_ms=120, latest_ms=40, hold_ms=120),
            on_loss=ActionChunk(steps=[ChunkAction(control='space', at_ms=0, duration_ms=80)]),
            drive=Drive(view='pan', keys=['w']),
        )
    )
    assert valid_combat.guard is not None and valid_combat.on_loss is not None


def test_decide_live_wire_payload_preserves_drive_placement_on_responses_and_chat_apis(monkeypatch):
    captured_responses: list[dict] = []
    captured_chat: list[dict] = []

    sse_body = 'data: ' + json.dumps({
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{
                'type': 'function_call',
                'name': 'live_game',
                'status': 'completed',
                'arguments': json.dumps(dict(kind='done', summary='ok')),
            }],
        },
    }) + '\n\n'

    chat_body = json.dumps({
        'choices': [{
            'message': {
                'tool_calls': [{
                    'type': 'function',
                    'function': {
                        'name': 'live_game',
                        'arguments': json.dumps(dict(kind='done', summary='ok')),
                    },
                }],
            },
        }],
    })

    monkeypatch.setattr(
        vision_client,
        'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    resp_client = vision_client.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=False),
        provider_config={'provider': 'openai', 'apiKey': 'test'},
    )
    monkeypatch.setattr(
        resp_client._transport,
        'request',
        lambda **kw: (captured_responses.append(json.loads(kw['body'].decode('utf-8'))), CurlResponse(body=sse_body, status_code=200))[1],
    )
    resp_client.decide_live(
        prompt_text='opening frame',
        images=[('view', 'image/jpeg', 'AAAA')],
        controls=['w', 'a', 's', 'd', 'move_relative', 'space'],
        cancel=None,
        learning=True,
        meter=False,
        in_combat=False,
    )
    assert len(captured_responses) == 1
    resp_props = captured_responses[0]['tools'][0]['parameters']['properties']
    resp_drive_desc = resp_props['drive']['description']
    assert 'defer_guard' in resp_drive_desc and 'TOP LEVEL' in resp_drive_desc
    assert 'on_loss' not in resp_drive_desc and 'move_counters' not in resp_drive_desc
    assert 'Top-level' in resp_props['defer_guard']['description']

    chat_client = vision_client.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=False),
        provider_config={'provider': 'openai_chat', 'apiKey': 'test'},
    )
    monkeypatch.setattr(
        chat_client._transport,
        'request',
        lambda **kw: (captured_chat.append(json.loads(kw['body'].decode('utf-8'))), CurlResponse(body=chat_body, status_code=200))[1],
    )
    chat_client.decide_live(
        prompt_text='opening frame',
        images=[('view', 'image/jpeg', 'AAAA')],
        controls=['w', 'a', 's', 'd', 'move_relative', 'space'],
        cancel=None,
        learning=True,
        meter=True,
        in_combat=True,
    )
    assert len(captured_chat) == 1
    chat_props = captured_chat[0]['tools'][0]['function']['parameters']['properties']
    chat_drive_desc = chat_props['drive']['description']
    assert 'defer_guard' in chat_drive_desc and 'on_loss' in chat_drive_desc and 'guard' in chat_drive_desc
    assert 'Top-level' in chat_props['on_loss']['description']

    ws_sent: list[dict] = []

    class _FakeWsConn:
        def send(self, text: str):
            ws_sent.append(json.loads(text))

        def recv(self, timeout=None):
            return json.dumps({
                'type': 'response.completed',
                'response': {
                    'status': 'completed',
                    'output': [{
                        'type': 'function_call',
                        'name': 'live_game',
                        'status': 'completed',
                        'arguments': json.dumps(dict(kind='done', summary='ws ok')),
                    }],
                },
            })

        def close(self):
            pass

    from src.computer_use.fast_actor import vision_ws
    monkeypatch.setattr(vision_ws, 'open_responses_websocket', lambda **kw: _FakeWsConn())
    ws_client = vision_client.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=True),
        provider_config={'provider': 'openai', 'apiKey': 'test', 'responsesWebSocket': True},
    )
    ws_decision = ws_client.decide_live(
        prompt_text='ws frame',
        images=[('view', 'image/jpeg', 'AAAA')],
        controls=['w', 'a', 's', 'd', 'move_relative', 'space'],
        cancel=None,
        learning=True,
        meter=False,
        in_combat=False,
    )
    assert ws_decision.kind == 'done' and len(ws_sent) == 1
    assert ws_sent[0]['type'] == 'response.create'
    ws_drive_desc = ws_sent[0]['tools'][0]['parameters']['properties']['drive']['description']
    assert 'defer_guard' in ws_drive_desc and 'TOP LEVEL' in ws_drive_desc
    assert 'on_loss' not in ws_drive_desc


def test_live_prompts_avoid_unavailable_fields_and_stage_specific_hints():
    assert not re.search(
        r'\b(defer_guard|on_loss|arm_now|move_counters|adopt_counters|stairs?|staircase|ledge)\b',
        LIVE_ACTOR_INSTRUCTIONS,
        re.IGNORECASE,
    )
    assert 'TOP LEVEL' in LIVE_ACTOR_INSTRUCTIONS

    retried = runtime_prompt('base', traversal=False, schema_hint='drive.defer_guard: move to top level', schema_retries=1)
    assert 'CRITICAL SCHEMA FIX' in retried
    assert 'Previous schema error' in retried
    for field in ('guard and on_loss', 'chunk and cues'):
        assert field not in retried


def test_attempt_prompt_matches_available_controls_and_top_level_placement():
    meter = Resource(
        name='HP',
        bar=ColorProbe(region=Box(x=10, y=10, width=100, height=12), hue=0, pattern='left_bar'),
        marker=Presence(region=Box(x=120, y=10, width=16, height=12), hue=0, min_fraction=0.2),
    )
    prefix = Prefix(source='test', width=4, height=4, lead_ms=300, threshold=0.8, features='00' * (4 * 4 * 4))
    move = Move(number=1, name='slash', prefixes=[prefix])

    def build_prompt(controls):
        strategy = Strategy()
        strategy.detectors.motor.moves.append(move)
        attempt = Attempt(LearningOptions(resource=meter), strategy, ControlMemory('app', None))
        scope = SimpleNamespace(area=SimpleNamespace(width=1280, height=720), controls=list(controls))
        attempt.bind(scope)

        class _Cond:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        engine = SimpleNamespace(condition=_Cond(), origin=0.0, scheduler=SimpleNamespace(control_epoch=object()))
        advisor = SimpleNamespace(receipt=lambda: SimpleNamespace(decision=1, source=None))
        frame = SimpleNamespace(seq=1, captured=1.0)
        prompt, args = attempt.prompt(frame, engine, advisor, ('view', 'image/jpeg', ''))
        return prompt, args

    full_prompt, full_args = build_prompt(['w', 'a', 's', 'd', 'move_relative', 'space'])
    assert 'top-level defer_guard=true' in full_prompt
    assert 'top-level on_loss' in full_prompt
    assert 'top-level intercept' in full_prompt
    assert full_args['in_combat'] is False and full_args['meter'] is True

    cam_prompt, cam_args = build_prompt(['move_relative'])
    for absent in ('defer_guard', 'on_loss', 'intercept', 'reuse_intercept', 'arm_now', 'preempt_movement', 'keys_ms'):
        assert absent not in cam_prompt
    assert cam_args['in_combat'] is False and cam_args['meter'] is True
