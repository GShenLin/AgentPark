"""Hardening regressions for allowlisted diagnostics, accurate omission counts, and UTF-8 draft safety."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace

from pydantic import ValidationError, model_validator
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.goal_contracts import EvidenceSource, GoalEvidenceBundle
from src.computer_use.fast_actor.learning.goal_verification import verify_goal_completion
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.review import Assessment, review_episode
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.policy import Contract
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse

BEGIN = 'BEGIN_UNTRUSTED_PREVIOUS_DRAFT_JSON'
END = 'END_UNTRUSTED_PREVIOUS_DRAFT_JSON'
MARK = 'SYNTHETIC_HARDEN_6BDB26F5'


def _clip(frame_ids: list[int]) -> Clip:
    samples = tuple(
        Sample(
            frame=fid,
            ms=fid * 10,
            segment=1,
            jpeg=b'\xff\xd8\xff\xd9',
            level=1.0,
            loss=None,
            motion=Motion((0.0, 0.0, 1.0), ()),
            policy=1,
        )
        for fid in frame_ids
    )
    return Clip(samples, (), (), ())


def _debrief(**overrides) -> dict:
    base = dict(
        outcome='uncertain',
        evidence_frame=400,
        terminal_evidence=dict(
            state='ongoing_or_cutoff',
            source='displayed_frame',
            frame=400,
            visible_fact='combat still active on final frame',
        ),
        evidence='observed enemy windup and stepped back cleanly',
        hypothesis='earlier parry avoids damage',
        uncertainty='next combo timing unclear',
        encounters=[dict(actor='boss', first=100, last=200, sequence='slash', result='contact', confidence='clear')],
        change='press guard 40ms earlier',
        plan=dict(objective='hold distance', tactic='guard first swing', verify='no drop', abandon_if='two drops'),
        designs=[],
        public_question=None,
        resume=True,
        renewal=dict(basis='new_tactic', replaces=174, difference='earlier guard timing'),
        false_alarms=[],
        strikes=[],
        counter_proposals=[],
    )
    base.update(overrides)
    return base


def _wire_response(api_style: str, tool_name: str, args_json: str) -> CurlResponse:
    if api_style == 'chat_completions':
        body = json.dumps({
            'choices': [{
                'message': {
                    'tool_calls': [{'type': 'function', 'function': {'name': tool_name, 'arguments': args_json}}],
                },
            }],
        })
        return CurlResponse(body=body, status_code=200)
    event = {
        'type': 'response.completed',
        'response': {
            'status': 'completed',
            'output': [{
                'type': 'function_call',
                'name': tool_name,
                'status': 'completed',
                'arguments': args_json,
            }],
        },
    }
    return CurlResponse(body=f'data: {json.dumps(event)}\n\ndata: [DONE]\n\n', status_code=200)


def _extract_user_text(api_style: str, body: dict) -> str:
    if api_style == 'chat_completions':
        return body['messages'][1]['content'][0]['text']
    return body['input'][0]['content'][0]['text']


def _make_client(monkeypatch, api_style: str) -> OpenAIResponsesFastVisionClient:
    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    cfg = {'type': 'deepseek'} if api_style == 'chat_completions' else {}
    return OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)


def test_unrecognized_pydantic_and_grounding_exceptions_never_echo_raw_text(monkeypatch):
    class CustomSchema(Contract):
        label: str

        @model_validator(mode='after')
        def check_label(self):
            if self.label != 'ok':
                raise ValueError(f'Unknown label {self.label}')
            return self

    class PlainLabel(Contract):
        label: str

    for mode in ('schema', 'grounding'):
        sent: list[dict] = []
        client = _make_client(monkeypatch, 'chat_completions')

        def fake_request(_transport, **kwargs):
            body = json.loads(kwargs['body'].decode('utf-8'))
            sent.append(body)
            payload = {'label': MARK + 'x' * 9000} if len(sent) == 1 else {'label': 'ok'}
            return _wire_response('chat_completions', 'demo_tool', json.dumps(payload))

        monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
        try:
            res = client.structured_review(
                'demo_tool',
                CustomSchema if mode == 'schema' else PlainLabel,
                'inst',
                'desc',
                prompt_text='{}',
                images=[],
                cancel=Event(),
                validate=(lambda r: (_ for _ in ()).throw(ValueError('Unknown item ' + r.label)) if r.label != 'ok' else None)
                if mode == 'grounding' else None,
            )
            assert res.label == 'ok'
        finally:
            client.close()

        assert len(sent) == 2
        retry_text = _extract_user_text('chat_completions', sent[1])
        header = retry_text.partition(BEGIN)[0]
        assert MARK not in header
        assert END not in header
        assert 'draft omitted' in retry_text


@pytest.mark.parametrize('api_style', ['chat_completions', 'responses'])
@pytest.mark.parametrize('case', ['short_unknown', 'long_unknown', 'historical_only'])
def test_goal_verification_retry_never_echoes_unknown_sources_and_keeps_final_observation_guidance(
    monkeypatch, api_style, case
):
    good = dict(
        verdict='not_met',
        visible_facts=['Target marker is absent.'],
        goal_alignment='Original goal not satisfied.',
        missing_or_contradicting='Target marker not shown.',
        cited_sources=['final_observation'],
    )
    bad = dict(good)
    if case == 'short_unknown':
        bad['cited_sources'] = [MARK]
    elif case == 'long_unknown':
        bad['cited_sources'] = [MARK + 'x' * 9000]
    else:
        bad.update(verdict='satisfied', missing_or_contradicting='', cited_sources=['episode_frame:47'])

    evidence = GoalEvidenceBundle(
        sources=(
            EvidenceSource(
                source_id='episode_frame:47', kind='episode_frame', role='historical_context', is_final=False,
                capture_stage='episode_sample', frame_seq=47, session_ms=2900, timebase='session_ms', image_size=(64, 64),
            ),
            EvidenceSource(
                source_id='final_observation', kind='final_observation', role='final_post_release', is_final=True,
                capture_stage='post_release_refresh', frame_seq=54, session_ms=3400, timebase='session_ms', image_size=(64, 64),
            ),
        ),
        images=(
            ('Historical frame 47', 'image/jpeg', 'YQ=='),
            ('Final post-release frame', 'image/jpeg', 'YQ=='),
        ),
    )

    sent: list[dict] = []
    client = _make_client(monkeypatch, api_style)

    def fake_request(_transport, **kwargs):
        body = json.loads(kwargs['body'].decode('utf-8'))
        sent.append(body)
        payload = bad if len(sent) == 1 else good
        return _wire_response(api_style, 'verify_goal_completion', json.dumps(payload))

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    try:
        record = verify_goal_completion(
            client=client, goal='Reach shrine', evidence=evidence, actor_claim='done', cancel=Event()
        )
    finally:
        client.close()

    assert record.status == 'rejected' and not record.verified
    assert len(sent) == 2
    orig = _extract_user_text(api_style, sent[0])
    retry = _extract_user_text(api_style, sent[1])
    assert retry.startswith(orig)
    suffix = retry[len(orig):]
    header = suffix.partition(BEGIN)[0]
    assert MARK not in header
    assert 'cited_sources' in header
    assert 'final_observation' in header
    assert 'historical context frames alone cannot certify completion' in header
    if case == 'long_unknown':
        assert 'draft omitted' in suffix and BEGIN not in suffix
    else:
        assert BEGIN in suffix


def test_undisplayed_1600_false_alarms_reports_field_path_counts_and_displayed_ids_without_mid_list_chop(monkeypatch):
    bad = _debrief(false_alarms=list(range(1000, 2600)))
    sent: list[dict] = []
    client = _make_client(monkeypatch, 'chat_completions')

    def fake_request(_transport, **kwargs):
        sent.append(json.loads(kwargs['body'].decode('utf-8')))
        payload = bad if len(sent) == 1 else _debrief()
        return _wire_response('chat_completions', 'debrief_episode', json.dumps(payload))

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    try:
        review_episode(client, _clip([100, 200, 300, 400]), {'goal': 'test'}, {}, Event(), controls=['w'], move_ids=[1])
    finally:
        client.close()

    orig = _extract_user_text('chat_completions', sent[0])
    retry = _extract_user_text('chat_completions', sent[1])
    header = retry[len(orig):].partition(BEGIN)[0]
    assert '1600 invalid citations' in header
    assert 'false_alarms[0]=1000' in header
    assert '+1594 more in false_alarms' in header
    assert 'displayed_frame_ids=[100, 200, 300, 400]' in header
    assert '... Fix ONLY' not in header


def test_aggregated_extra_keys_report_exact_raw_omitted_error_count_and_non_order_encounter_errors_stay_quiet(monkeypatch):
    # 1) 12 false_alarms type errors + 25 extra keys = 37 raw errors -> omitted count MUST be 25 (not 1).
    bad_37 = _debrief(false_alarms=['x'] * 12)
    bad_37.update({f'{MARK}_{i}': i for i in range(25)})
    with pytest.raises(ValidationError) as exc_info:
        Assessment.model_validate_json(json.dumps(bad_37))
    assert exc_info.value.error_count() == 37

    sent: list[dict] = []
    client = _make_client(monkeypatch, 'chat_completions')

    def fake_request(_transport, **kwargs):
        sent.append(json.loads(kwargs['body'].decode('utf-8')))
        payload = bad_37 if len(sent) == 1 else _debrief()
        return _wire_response('chat_completions', 'debrief_episode', json.dumps(payload))

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    try:
        review_episode(client, _clip([100, 200, 300, 400]), {'goal': 'test'}, {}, Event(), controls=['w'], move_ids=[1])
    finally:
        client.close()

    retry = _extract_user_text('chat_completions', sent[1])
    header = retry.partition(BEGIN)[0]
    assert MARK not in header
    assert '(+25 more validation errors on: extra top-level keys)' in header

    # 2) Type error ('unavailable') and negative (-1) on encounters[0].first must NOT trigger encounter order note;
    #    actual reversed pair (first=300, last=200) MUST trigger it.
    for first_val, expect_order_note in (('unavailable', False), (-1, False), (300, True)):
        bad_enc = _debrief()
        bad_enc['encounters'][0]['first'] = first_val
        sent_enc: list[dict] = []
        client_enc = _make_client(monkeypatch, 'chat_completions')

        def fake_enc(_transport, **kwargs):
            sent_enc.append(json.loads(kwargs['body'].decode('utf-8')))
            payload = bad_enc if len(sent_enc) == 1 else _debrief()
            return _wire_response('chat_completions', 'debrief_episode', json.dumps(payload))

        monkeypatch.setattr(CurlHttpTransport, 'request', fake_enc)
        try:
            review_episode(client_enc, _clip([100, 200, 300, 400]), {'goal': 'test'}, {}, Event(), controls=['w'], move_ids=[1])
        finally:
            client_enc.close()
        enc_header = _extract_user_text('chat_completions', sent_enc[1]).partition(BEGIN)[0]
        assert ('Every encounters[] item MUST' in enc_header) is expect_order_note


@pytest.mark.parametrize('api_style', ['chat_completions', 'responses'])
def test_lone_surrogate_draft_is_omitted_cleanly_across_all_four_wire_attempts_while_valid_unicode_stays(
    monkeypatch, api_style
):
    # 1) Persistent lone surrogate must reach transport all 4 times and raise ValidationError (never UnicodeEncodeError).
    sent_rep: list[dict] = []
    client_rep = _make_client(monkeypatch, api_style)

    def fake_rep(_transport, **kwargs):
        sent_rep.append(json.loads(kwargs['body'].decode('utf-8')))
        return _wire_response(api_style, 'debrief_episode', r'{"evidence":"\ud800"}')

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_rep)
    try:
        with pytest.raises(ValidationError):
            review_episode(client_rep, _clip([100, 200, 300, 400]), {'goal': 'test'}, {}, Event(), controls=['w'], move_ids=[1])
        assert len(sent_rep) == 4
        assert client_rep.last_structured_review.attempts == 4
        assert all(e['error_type'] == 'ValidationError' for e in client_rep.last_structured_review.attempt_errors)
        for body in sent_rep[1:]:
            text = _extract_user_text(api_style, body)
            assert 'could not be encoded as valid UTF-8 JSON' in text
            assert BEGIN not in text
    finally:
        client_rep.close()

    # 2) Valid Chinese + emoji overlong draft (321 chars) is preserved intact and repairs on attempt 2.
    good_unicode = _debrief(evidence='测' * 320 + '\U0001f600')
    sent_uni: list[dict] = []
    client_uni = _make_client(monkeypatch, api_style)

    def fake_uni(_transport, **kwargs):
        sent_uni.append(json.loads(kwargs['body'].decode('utf-8')))
        payload = good_unicode if len(sent_uni) == 1 else _debrief()
        return _wire_response(api_style, 'debrief_episode', json.dumps(payload, ensure_ascii=False))

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_uni)
    try:
        res = review_episode(client_uni, _clip([100, 200, 300, 400]), {'goal': 'test'}, {}, Event(), controls=['w'], move_ids=[1])
        assert res.evidence == _debrief()['evidence']
        assert len(sent_uni) == 2
        retry_uni = _extract_user_text(api_style, sent_uni[1])
        assert BEGIN in retry_uni and '\U0001f600' in retry_uni
        assert 'got 321 chars; shorten by at least 1 chars' in retry_uni
    finally:
        client_uni.close()

    # 3) Deeply nested JSON (1200 levels) never crashes with RecursionError and recovers cleanly.
    deep_raw = '{"evidence":' + '[' * 1200 + '0' + ']' * 1200 + '}'
    sent_deep: list[dict] = []
    client_deep = _make_client(monkeypatch, api_style)

    def fake_deep(_transport, **kwargs):
        sent_deep.append(json.loads(kwargs['body'].decode('utf-8')))
        args = deep_raw if len(sent_deep) == 1 else json.dumps(_debrief())
        return _wire_response(api_style, 'debrief_episode', args)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_deep)
    try:
        res = review_episode(client_deep, _clip([100, 200, 300, 400]), {'goal': 'test'}, {}, Event(), controls=['w'], move_ids=[1])
        assert res.evidence == _debrief()['evidence']
        assert len(sent_deep) == 2
    finally:
        client_deep.close()
