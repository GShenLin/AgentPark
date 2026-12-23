"""Wire-serialization and non-strict rejection tests for constrained route-probe planning."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence
from src.computer_use.fast_actor.learning.navigation import Navigator
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from tests.test_computer_use_mission_planning import wait_for_reply
from tests.test_computer_use_route_probes import (
    _assert_strict_provider_schema,
    _course_doc,
    event,
)


def _sse_completed(name: str, payload: dict) -> str:
    ev = {
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{
                'type': 'function_call',
                'name': name,
                'arguments': json.dumps(payload, ensure_ascii=False),
                'status': 'completed',
            }],
        },
    }
    return f"event: response.completed\r\ndata: {json.dumps(ev, ensure_ascii=False)}\r\n\r\n"


@pytest.mark.parametrize('api_style', ['responses', 'chat_completions'])
def test_real_vision_client_wire_serialization_preserves_route_probe_and_research_constraints(monkeypatch, api_style):
    sent_bodies: list[dict] = []
    replies: list[dict] = []

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    def fake_request(self, **kwargs):
        sent_bodies.append(json.loads(kwargs['body'].decode('utf-8')))
        reply = replies.pop(0)
        if api_style == 'chat_completions':
            body = json.dumps({
                'choices': [{
                    'message': {
                        'tool_calls': [{
                            'type': 'function',
                            'function': {'name': 'plan_course', 'arguments': json.dumps(reply, ensure_ascii=False)},
                        }],
                    },
                }],
            })
        else:
            body = _sse_completed('plan_course', reply)
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    provider_cfg = {'apiStyle': 'chat_completions'} if api_style == 'chat_completions' else {}

    def make_client():
        return OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=provider_cfg)

    def wire_params(body: dict) -> dict:
        if api_style == 'chat_completions':
            assert body['tools'][0]['function']['name'] == 'plan_course'
            return body['tools'][0]['function']['parameters']
        assert body['tools'][0]['strict'] is True
        assert body['tools'][0]['name'] == 'plan_course'
        return body['tools'][0]['parameters']

    facts = MissionEvidence(None)
    for pre in (1, 10, 11):
        facts.record(event(pre, evidence=f'pre-delivery view {pre}'), None)
    replies.extend([
        dict(status='on_course', evidence='at crossroads', objective='check east passage', verify='see archway',
             public_question=None),
        dict(status='uncertain', evidence='still approaching', objective='check east passage', verify='see archway',
             public_question=None, check=dict(outcome='untested', view=None, reason='no post-delivery attempt yet')),
        dict(status='uncertain', evidence='foggy view', objective='check east passage', verify='see archway',
             public_question=None, check=dict(outcome='inconclusive', view=15, reason='view 15 was uncertain')),
        dict(status='reorient', evidence='bars confirmed', objective='inspect west stairs', verify='upper balcony',
             public_question=0, check=dict(outcome='contradicted', view=19, reason='fixed bars on view 19')),
        dict(status='on_course', evidence='stairs open', objective='climb to balcony', verify='courtyard above',
             check=dict(outcome='supported', view=21, reason='reached stairs on view 21')),
    ])
    researched = []
    nav = Navigator(make_client, Event(), 'reach summit', Strategy(), questions=['east passage'], research=researched.append)
    try:
        nav.consult(10, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(11, [], [], facts=facts.snapshot())['state'] == 'delivered'

        # Stage 1 (R185 pattern): empty probe_results at source 13 while actual_outcomes has 1, 10, 11.
        nav.consult(13, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        params_empty = wire_params(sent_bodies[-1])
        _assert_strict_provider_schema(params_empty)
        v_empty = Draft202012Validator(params_empty)
        for bad in (
            dict(outcome='supported', view=11, reason='pre-delivery'),
            dict(outcome='contradicted', view=None, reason='no view'),
            dict(outcome='untested', view=11, reason='cited pre'),
        ):
            assert not v_empty.is_valid(_course_doc(bad, public_question=None, include_research=True))
        for ok in (
            dict(outcome='untested', view=None, reason='no attempt'),
            dict(outcome='inconclusive', view=None, reason='no result'),
        ):
            assert v_empty.is_valid(_course_doc(ok, public_question=None, include_research=True))
        assert 'Max 110 chars.' in params_empty['$defs']['Assessment']['properties']['reason']['description']
        assert nav.consult(14, [], [], facts=facts.snapshot())['state'] == 'probe_delivered'
        assert nav.stage is None and nav.probes.current['delivered'] == 14

        # Stage 2: only uncertain (15) and blank-evidence (16) post-delivery results -> decisive forbidden.
        facts.record(event(15, effect='uncertain', evidence='occluded view'), None)
        facts.record(event(16, effect='obstructed', evidence='   '), None)
        nav.consult(16, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        params_non_decisive = wire_params(sent_bodies[-1])
        _assert_strict_provider_schema(params_non_decisive)
        v_non_decisive = Draft202012Validator(params_non_decisive)
        for bad in (
            dict(outcome='supported', view=15, reason='uncertain'),
            dict(outcome='contradicted', view=16, reason='blank'),
            dict(outcome='untested', view=15, reason='cited'),
        ):
            assert not v_non_decisive.is_valid(_course_doc(bad, public_question=None, include_research=True))
        for ok in (
            dict(outcome='inconclusive', view=15, reason='uncertain'),
            dict(outcome='inconclusive', view=16, reason='blank'),
            dict(outcome='inconclusive', view=None, reason='none'),
            dict(outcome='untested', view=None, reason='none'),
        ):
            assert v_non_decisive.is_valid(_course_doc(ok, public_question=None, include_research=True))
        for branch in params_non_decisive['$defs']['Assessment']['anyOf']:
            assert 'Max 110 chars.' in branch['properties']['reason']['description']
        assert nav.consult(17, [], [], facts=facts.snapshot())['state'] == 'probe_delivered'
        assert nav.probes.current['delivered'] == 17

        # Stage 3 (research mode): mixed uncertain (18) + decisive (19) -> decisive only on 19, research on 0.
        facts.record(event(18, effect='uncertain', evidence='blurred'), None)
        facts.record(event(19, effect='obstructed', evidence='fixed iron bars'), None)
        nav.consult(19, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        params_decisive = wire_params(sent_bodies[-1])
        _assert_strict_provider_schema(params_decisive)
        v_decisive = Draft202012Validator(params_decisive)
        assert v_decisive.is_valid(_course_doc(
            dict(outcome='contradicted', view=19, reason='bars'), public_question=0, include_research=True,
        ))
        assert v_decisive.is_valid(_course_doc(
            dict(outcome='inconclusive', view=18, reason='blurred'), public_question=0, include_research=True,
        ))
        for bad, pq in (
            (dict(outcome='contradicted', view=18, reason='uncertain'), 0),
            (dict(outcome='supported', view=11, reason='pre-delivery'), 0),
            (dict(outcome='untested', view=19, reason='untested citing'), 0),
            (dict(outcome='contradicted', view=19, reason='bars'), 7),
        ):
            assert not v_decisive.is_valid(_course_doc(bad, public_question=pq, include_research=True))
        delivered_research = nav.consult(20, [], [], facts=facts.snapshot())
        assert delivered_research['state'] == 'delivered' and delivered_research['research_started'] is True
        assert delivered_research['previous_probe']['view'] == 19 and researched == ['east passage']

        # Stage 4 (normal mode after research cleared): CheckedCourse constrains view to 21 without public_question.
        facts.record(event(21, effect='crossed', evidence='reached west stairs'), None)
        nav.consult(22, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        params_normal = wire_params(sent_bodies[-1])
        _assert_strict_provider_schema(params_normal)
        assert 'public_question' not in params_normal['properties']
        v_normal = Draft202012Validator(params_normal)
        assert v_normal.is_valid(_course_doc(dict(outcome='supported', view=21, reason='reached stairs')))
        assert not v_normal.is_valid(_course_doc(dict(outcome='supported', view=19, reason='pre-delivery')))
        assert nav.consult(23, [], [], facts=facts.snapshot())['state'] == 'delivered'
        assert len(sent_bodies) == 5  # Exactly 1 wire call per plan; zero extra online retries.
    finally:
        nav.close()


@pytest.mark.parametrize('bad_check,expected_error', [
    (dict(outcome='supported', view=2, reason='pre-delivery'), 'unknown or pre-delivery'),
    (dict(outcome='supported', view=3, reason='uncertain view'), 'decisive route check'),
    (dict(outcome='contradicted', view=None, reason='missing view'), 'decisive route check'),
    (dict(outcome='untested', view=4, reason='cited result'), 'untested route cannot cite'),
])
def test_non_strict_provider_invalid_check_is_strictly_rejected_without_rewriting_or_extra_calls(
    monkeypatch, bad_check, expected_error,
):
    sent_bodies: list[dict] = []
    replies = [
        dict(status='uncertain', evidence='at gate', objective='can we pass?', verify='courtyard'),
        dict(status='reorient', evidence='bars', objective='try flank', verify='stairs', check=bad_check),
    ]

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    def fake_request(self, **kwargs):
        sent_bodies.append(json.loads(kwargs['body'].decode('utf-8')))
        reply = replies.pop(0)
        body = json.dumps({
            'choices': [{
                'message': {
                    'tool_calls': [{
                        'type': 'function',
                        'function': {'name': 'plan_course', 'arguments': json.dumps(reply, ensure_ascii=False)},
                    }],
                },
            }],
        })
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    make_client = lambda: OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=False), provider_config={'apiStyle': 'chat_completions'},
    )
    facts = MissionEvidence(None)
    facts.record(event(2), None)
    nav = Navigator(make_client, Event(), 'goal', Strategy())
    try:
        nav.consult(1, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(2, [], [], facts=facts.snapshot())['state'] == 'probe_delivered'
        facts.record(event(3, effect='uncertain', evidence='blurred'), None)
        facts.record(event(4, effect='obstructed', evidence='locked bars'), None)
        nav.consult(4, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(5, [], [], facts=facts.snapshot()) is None
        # Only 2 wire calls total (1 initial plan + 1 rejected check); never retried/rewritten.
        assert len(sent_bodies) == 2
        assert nav.probes.current and nav.probes.current['source'] == 1
        failed = nav.events[1]
        assert failed['state'] == 'failed' and failed['retryable'] is True
        assert expected_error in failed['error']
        assert 'course' not in failed
    finally:
        nav.close()


@pytest.mark.parametrize('research_mode', [False, True])
def test_deepseek_chat_completions_non_strict_path_keeps_compat_contract_and_explicit_ids(
    monkeypatch, research_mode,
):
    sent_requests: list[tuple[str, dict]] = []
    replies: list[dict] = []

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )

    def fake_request(self, **kwargs):
        sent_requests.append((kwargs['url'], json.loads(kwargs['body'].decode('utf-8'))))
        reply = replies.pop(0)
        body = json.dumps({
            'choices': [{
                'message': {
                    'tool_calls': [{
                        'type': 'function',
                        'function': {'name': 'plan_course', 'arguments': json.dumps(reply, ensure_ascii=False)},
                    }],
                },
            }],
        })
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    make_client = lambda: OpenAIResponsesFastVisionClient(
        FastActorConfig(model='deepseek-flash', use_websocket=False),
        provider_config={'type': 'deepseek'},
    )

    facts = MissionEvidence(None)
    facts.record(event(10, evidence='pre-delivery courtyard'), None)
    facts.record(event(11, evidence='at delivery doorway'), None)
    base_extra = dict(public_question=None) if research_mode else {}
    replies.extend([
        dict(status='uncertain', evidence='closed arch', objective='check arch', verify='past bars', **base_extra),
        # Non-strict violation: cites pre-delivery view 11 (and unknown public_question=9 in research mode).
        dict(
            status='reorient', evidence='old view', objective='try side', verify='stairs',
            check=dict(outcome='supported', view=11, reason='pre-delivery'),
            **(dict(public_question=9) if research_mode else {}),
        ),
        # Valid follow-up on next fresh planning turn citing view 14 (and valid question 0 in research mode).
        dict(
            status='reorient', evidence='bars confirmed', objective='try west lane', verify='terrace',
            check=dict(outcome='contradicted', view=14, reason='bars on view 14'),
            **(dict(public_question=0) if research_mode else {}),
        ),
    ])
    researched = []
    nav = Navigator(
        make_client, Event(), 'reach summit', Strategy(),
        questions=['arch bypass'] if research_mode else (),
        research=researched.append if research_mode else None,
    )
    try:
        nav.consult(10, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(11, [], [], facts=facts.snapshot())['state'] == 'probe_delivered'

        facts.record(event(12, effect='uncertain', evidence='fog'), None)
        facts.record(event(14, effect='obstructed', evidence='locked iron bars'), None)

        # Turn 13: rejected in 1 call (never switches endpoint/Beta, no strict key, no in-request retry).
        nav.consult(13, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        assert nav.consult(14, [], [], facts=facts.snapshot()) is None
        assert len(sent_requests) == 2
        url, body = sent_requests[-1]
        assert url.endswith('/chat/completions') and '/beta' not in url
        assert 'strict' not in body['tools'][0] and 'strict' not in body['tools'][0]['function']
        params = body['tools'][0]['function']['parameters']
        _assert_strict_provider_schema(params)
        branches = params['$defs']['Assessment']['anyOf']
        assert '[14]' in branches[0]['properties']['view']['description']
        assert '[12, 14]' in branches[1]['properties']['view']['description']
        if research_mode:
            assert '[0]' in params['properties']['public_question']['description']
            assert nav.events[1]['error'] == 'Planner selected an unknown public research index.'
        else:
            assert 'public_question' not in params['properties']
            assert 'unknown or pre-delivery' in nav.events[1]['error']
        assert nav.events[1]['state'] == 'failed' and nav.events[1]['retryable'] is True
        assert nav.probes.current and nav.probes.current['source'] == 10 and researched == []

        # Turn 16: recovers cleanly on fresh cycle with valid check & optional research.
        nav.consult(16, [], [], facts=facts.snapshot())
        wait_for_reply(nav)
        delivered = nav.consult(17, [], [], facts=facts.snapshot())
        assert delivered and delivered['state'] == 'delivered'
        assert delivered['previous_probe']['view'] == 14
        assert len(sent_requests) == 3
        assert researched == (['arch bypass'] if research_mode else [])
        assert not any(o['credited'] for o in facts.snapshot().outcomes)
    finally:
        nav.close()
