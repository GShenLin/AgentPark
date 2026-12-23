"""Offline tests for undelivered proposal isolation and Strategy.learn concurrent_plans filtering."""
from __future__ import annotations

from copy import deepcopy
import json
from threading import Event
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.contracts import LearningOptions, PublicGuide
from src.computer_use.fast_actor.learning.guide_catalog import GuideCatalog
from src.computer_use.fast_actor.learning.mission_evidence import MissionEvidence
from src.computer_use.fast_actor.learning.navigation import Navigator
from src.computer_use.fast_actor.learning.recording_types import Clip, Sample
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.resource_signal import Loss
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse, CurlTransportError
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_mission_planning import wait_for_reply


def _synthetic_clip(count: int = 24) -> Clip:
    loss_frames = {6, 12, 18}
    samples = tuple(
        Sample(
            i, i * 100, 1, b'\xff\xd8\xff\xd9',
            0.7 if i in loss_frames else 1.0,
            Loss(frame=i, at_ms=i * 100, confirmed_ms=i * 100 + 20, before=1.0, after=0.7) if i in loss_frames else None,
            Motion(), 1,
        )
        for i in range(1, count + 1)
    )
    return Clip(samples, (), (), ())


def _course(tag: str, *, status: str = 'on_course') -> dict:
    return dict(status=status, objective=f'goal {tag}', verify=f'check {tag}', evidence=f'view {tag}')


@pytest.mark.parametrize('status', ['on_course', 'uncertain'])
@pytest.mark.parametrize('mode', ['success', 'revoke', 'cancel'])
@pytest.mark.parametrize('echo_field', ['no_echo', 'objective', 'reason'])
def test_rejected_or_cancelled_research_callback_never_retains_undelivered_free_text_in_receipt(
    monkeypatch, status, mode, echo_field,
):
    topic = 'TOPIC-CANARY north archive departure'
    catalog = GuideCatalog(PublicGuide(title='Atlas', lookups=1), [topic])
    facts = MissionEvidence(None).snapshot()
    replies, queries = [], []
    cancelled_exc = CancellationRequested('CANCEL-RAW-CANARY')

    def research(query):
        if mode == 'cancel':
            raise cancelled_exc
        catalog.reserve(query, {})
        queries.append(query)

    def fake_request(self, **kwargs):
        assert kwargs['url'] == 'https://example.invalid/v1/chat/completions'
        body = json.loads(kwargs['body'])
        tool = body['tools'][0]['function']
        assert tool['name'] == 'plan_course' and 'strict' not in tool
        if not replies:
            reply = dict(status='on_course', objective='prior', verify='doorway', evidence='north', public_question=None)
        else:
            reply = dict(
                status=status, objective='check bridge', verify='sign', evidence='stone', public_question=0,
                check=dict(outcome='untested', view=None, reason='awaiting evidence'),
            )
            if echo_field == 'reason':
                reply['check']['reason'] = topic
            elif echo_field == 'objective':
                reply['objective'] = topic
        assert Draft202012Validator(tool['parameters']).is_valid(reply)
        replies.append(reply)
        fn = dict(name='plan_course', arguments=json.dumps(reply, ensure_ascii=False))
        return CurlResponse(
            body=json.dumps(dict(choices=[dict(message=dict(tool_calls=[dict(type='function', function=fn)]))])),
            status_code=200,
        )

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={}),
    )
    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    make_client = lambda: OpenAIResponsesFastVisionClient(
        FastActorConfig(model='deepseek-flash', provider_id='deepseek', use_websocket=False),
        provider_config={'type': 'deepseek', 'model': 'deepseek-flash'},
    )
    nav = Navigator(make_client, Event(), 'goal', Strategy(),
                    research=research, refresh_questions=lambda: catalog.choices({}))
    try:
        nav.consult(1, [], [], facts=facts)
        wait_for_reply(nav)
        assert nav.consult(2, [], [], facts=facts)['state'] == 'delivered'

        nav.consult(4, [], [], facts=facts)
        wait_for_reply(nav)
        assert len(replies) == 2
        if mode == 'revoke':
            catalog.reserve(topic, {})
        if mode == 'revoke':
            with pytest.raises(ValueError, match='authorized budget'):
                nav.consult(5, [], [], facts=facts)
        elif mode == 'cancel':
            with pytest.raises(CancellationRequested) as exc_info:
                nav.consult(5, [], [], facts=facts)
            assert exc_info.value is cancelled_exc
        else:
            delivered = nav.consult(5, [], [], facts=facts)
            assert delivered and delivered['research_started'] is True and queries == [topic]
            if echo_field == 'objective':
                assert delivered['course']['objective'] == topic
            elif echo_field == 'reason':
                assert delivered['previous_probe']['reason'] == topic
    finally:
        log = nav.close()

    last = log[-1]
    if mode != 'success':
        assert last['state'] == ('failed' if mode == 'revoke' else 'cancelled')
        assert not queries and not last.get('research_started') and not nav.probes.recent
        assert nav.probes.current and nav.probes.current['source'] == 1
        assert nav.stage and nav.stage['source'] == 1
        assert nav.context['last_estimate']['objective'] == 'prior'
        assert nav.questions == {0: topic}
        assert 'course' not in last and 'previous_probe' not in last and 'public_question' not in last
        assert topic not in json.dumps(last, ensure_ascii=False)
        assert 'authorized budget' not in json.dumps(log, ensure_ascii=False)
        assert 'CANCEL-RAW-CANARY' not in json.dumps(log, ensure_ascii=False)


@pytest.mark.parametrize('events,expected_tags', [
    ([], []),
    ([
        dict(source=1, state='failed', course=_course('f1')),
        dict(source=2, state='undelivered', course=_course('u2')),
        dict(source=3, state='stale', course=_course('s3')),
        dict(source=4, state='superseded', course=_course('sup4')),
        dict(source=5, state='cancelled', course=_course('c5')),
        dict(source=6, state='ready', course=_course('r6')),
    ], []),
    ([
        dict(source=1, state='probe_delivered', decision=2, course=_course('p1', status='uncertain')),
        dict(source=4, state='superseded', course=_course('sup4')),
        dict(source=7, state='failed', error='research_authorization_failed: ValueError'),
    ], ['p1']),
    ([
        dict(source=1, state='delivered', decision=2, course=_course('d1')),
        dict(source=4, state='probe_delivered', decision=5, course=_course('p4', status='uncertain')),
        dict(source=7, state='undelivered', course=_course('u7')),
        dict(source=10, state='delivered', decision=11, course=_course('d10')),
        dict(source=13, state='failed', course=_course('f13')),
        dict(source=16, state='stale', course=_course('s16')),
    ], ['p4', 'd10']),
    ([
        dict(source=22, state='delivered', decision=23, course=_course('d22')),
        dict(source=25, state='superseded', course=_course('sup25')),
        dict(source=27, state='probe_delivered', decision=28, course=_course('p27', status='uncertain')),
    ], ['d22', 'p27']),
    ([
        dict(source=43, state='delivered', decision=45, course=_course('d43')),
        dict(source=46, state='delivered', decision=47, course=_course('d46')),
        dict(source=49, state='undelivered', course=_course('u49')),
    ], ['d43', 'd46']),
])
def test_strategy_learn_filters_concurrent_plans_to_last_two_delivered_and_preserves_on_shrunk_retry(
    monkeypatch, events, expected_tags,
):
    original = deepcopy(events)
    captured_payloads: list[dict] = []
    stop_exc = CancellationRequested('stop after shrunk retry interception')

    def fake_request(self, **kwargs):
        doc = json.loads(kwargs['body'])
        assert doc['tools'][0]['function']['name'] == 'debrief_episode'
        payload = json.loads(doc['messages'][1]['content'][0]['text'])
        captured_payloads.append(payload)
        if len(captured_payloads) == 1:
            raise CurlTransportError('simulated timeout triggering shrunk 10-frame retry', curl_exit_code=28)
        raise stop_exc

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={}),
    )
    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    client = OpenAIResponsesFastVisionClient(
        FastActorConfig(model='deepseek-flash', provider_id='deepseek', use_websocket=False),
        provider_config={'type': 'deepseek', 'model': 'deepseek-flash'},
    )
    clip = _synthetic_clip(24)
    try:
        with pytest.raises(CancellationRequested) as exc_info:
            Strategy().learn(
                episode=SimpleNamespace(clip=lambda *, cancel=None: clip, resource=None),
                result=SimpleNamespace(status='blocked', turn_timings=[]),
                assistance={'planning': events},
                options=LearningOptions(),
                goal='offline review',
                client=client,
                cancel=Event(),
            )
        assert exc_info.value is stop_exc
    finally:
        client.close()

    assert events == original
    assert len(captured_payloads) == 2
    assert len(captured_payloads[0]['displayed_frame_ids']) > len(captured_payloads[1]['displayed_frame_ids'])
    assert len(captured_payloads[1]['displayed_frame_ids']) <= 10
    expected_objectives = [f'goal {t}' for t in expected_tags]
    for payload in captured_payloads:
        assert [c['objective'] for c in payload['concurrent_plans']] == expected_objectives
