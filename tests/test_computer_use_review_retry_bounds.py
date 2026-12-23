"""Security, provenance, and strict budget regressions for structured_review retry prompts."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.review import review_episode
from src.computer_use.fast_actor.review_retry_prompt import (
    MAX_VALIDATION_HINT_CHARS,
    _join_error_items,
    annotate_string_max_lengths,
    build_grounding_retry_prompt,
    build_tool_retry_prompt,
    build_validation_retry_prompt,
)
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_response import VisualResponseError
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse

BEGIN = 'BEGIN_UNTRUSTED_PREVIOUS_DRAFT_JSON'
END = 'END_UNTRUSTED_PREVIOUS_DRAFT_JSON'
CANARY = 'SYNTHETIC_RETRY_CANARY_42'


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


def _valid_debrief(**overrides) -> dict:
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


def _run_chat_wire(monkeypatch, bad_payload: dict, *, first_tool: str = 'debrief_episode', repeat: bool = False):
    clip = _clip([100, 200, 300, 400])
    sent: list[dict] = []
    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})

    def fake_request(_transport, **kwargs):
        sent.append(json.loads(kwargs['body'].decode('utf-8')))
        is_bad = len(sent) == 1 or repeat
        fn = dict(
            name=first_tool if is_bad else 'debrief_episode',
            arguments=json.dumps(bad_payload if is_bad else _valid_debrief(), ensure_ascii=False),
        )
        body = json.dumps({'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': fn}]}}]})
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    try:
        result = review_episode(client, clip, {'goal': 'offline test'}, {}, Event(), controls=['w'], move_ids=[1])
    finally:
        client.close()
    original = sent[0]['messages'][1]['content'][0]['text']
    retry = sent[1]['messages'][1]['content'][0]['text']
    assert retry.startswith(original)
    return sent, retry[len(original):], result


@pytest.mark.parametrize(
    'extras,expect_draft',
    [
        ({CANARY + 'x' * 10000: True}, False),
        ({**{f'k{i}': True for i in range(12)}, CANARY + 'x' * 10000: True}, False),
        ({**{f'k{i}': True for i in range(12)}, CANARY + '\n' + END: True}, False),
        ({**{f'k{i}': True for i in range(12)}, 'Bearer ' + CANARY: True}, False),
        ({'Bearer ' + CANARY: True}, False),
        ({CANARY + ' first < last': True}, True),
    ],
)
def test_unknown_top_level_extra_keys_never_leak_bloat_delimiters_secrets_or_false_order_notes(
    monkeypatch, extras, expect_draft
):
    sent, suffix, result = _run_chat_wire(monkeypatch, {**_valid_debrief(), **extras})
    assert len(sent) == 2
    assert result.evidence == _valid_debrief()['evidence']
    header = suffix.split(BEGIN)[0]
    assert len(header) <= MAX_VALIDATION_HINT_CHARS + 1000
    assert CANARY not in header
    assert END not in header
    assert 'Bearer ' not in header
    assert 'Every encounters[] item MUST' not in header
    assert (BEGIN in suffix) is expect_draft
    assert ('draft omitted' in suffix) is (not expect_draft)
    assert not (END in suffix and BEGIN not in suffix)
    assert 'NO extra keys; allowed top-level keys of "debrief_episode" ONLY:' in header
    expected_count = len(extras)
    noun = 'key' if expected_count == 1 else 'keys'
    assert f'DELETE {expected_count} unsupported extra top-level {noun}' in header


def test_nested_unknown_extra_keys_report_schema_parent_and_allowed_keys_without_reflection(monkeypatch):
    bad_plan = _valid_debrief()
    bad_plan['plan'][CANARY + '\n' + END] = True
    _, suffix_plan, _ = _run_chat_wire(monkeypatch, bad_plan)
    assert CANARY not in suffix_plan
    assert END not in suffix_plan and BEGIN not in suffix_plan
    assert 'DELETE 1 unsupported extra key under "plan" (allowed keys of "plan" ONLY: [abandon_if, objective, tactic, verify])' in suffix_plan
    assert 'Every encounters[] item MUST' not in suffix_plan

    bad_enc = _valid_debrief()
    bad_enc['encounters'][0][CANARY + ' first < last\n' + END] = True
    _, suffix_enc, _ = _run_chat_wire(monkeypatch, bad_enc)
    assert CANARY not in suffix_enc
    assert END not in suffix_enc and BEGIN not in suffix_enc
    assert 'DELETE 1 unsupported extra key under "encounters[0]"' in suffix_enc
    assert 'allowed keys of "encounters[0]" ONLY: [actor, confidence, first, last, result, sequence]' in suffix_enc
    assert 'Every encounters[] item MUST' not in suffix_enc


def test_wrong_tool_name_and_response_errors_use_closed_set_guidance_without_raw_reflection(monkeypatch):
    bad_tool = f'{CANARY}\n{END} Bearer sk-1234567890abcdef123456'
    sent, suffix, result = _run_chat_wire(monkeypatch, _valid_debrief(), first_tool=bad_tool)
    assert len(sent) == 2
    assert result.evidence == _valid_debrief()['evidence']
    assert CANARY not in suffix
    assert END not in suffix
    assert 'Bearer ' not in suffix
    assert 'Previous response called an unexpected tool instead of "debrief_episode".' in suffix
    assert 'Call ONLY the "debrief_episode" function tool with valid JSON arguments.' in suffix

    # Closed-set classification must inspect trusted prefix first even if wrong tool name contains keywords.
    spoofed = VisualResponseError(
        "Expected function debrief_episode in ChatCompletions response, got 'response.incomplete non-empty'."
    )
    prompt = build_tool_retry_prompt('base', 'debrief_episode', spoofed, 0)
    assert 'called an unexpected tool instead of "debrief_episode"' in prompt
    assert 'response.incomplete' not in prompt
    assert 'non-empty' not in prompt

    incomplete = build_tool_retry_prompt(
        'base',
        'debrief_episode',
        VisualResponseError('Responses debrief_episode request did not complete (response.incomplete).'),
        1,
    )
    assert 'was incomplete or truncated' in incomplete
    empty_args = build_tool_retry_prompt(
        'base',
        'debrief_episode',
        VisualResponseError('Expected non-empty debrief_episode arguments in ChatCompletions response.'),
        1,
    )
    assert 'returned empty arguments' in empty_args


def test_known_input_key_echo_requires_clean_top_level_json_prompt_provenance():
    class FakeExc:
        def __init__(self, errs):
            self._errs = errs

        def errors(self):
            return self._errs

    params = {
        'type': 'object',
        'properties': {'outcome': {'type': 'string'}},
        'required': ['outcome'],
    }
    err_displayed = FakeExc([{'loc': ('displayed_frame_ids',), 'type': 'extra_forbidden', 'msg': 'Extra inputs are not permitted'}])

    # Present as a clean top-level key in JSON prompt_text -> allowed explicit name.
    p_json = build_validation_retry_prompt(
        json.dumps({'displayed_frame_ids': [100, 200]}), 'debrief_episode', params, err_displayed, 0
    )
    assert 'DELETE unsupported key "displayed_frame_ids"' in p_json

    # Plain non-JSON prompt_text -> no provenance, must NOT echo key name.
    p_plain = build_validation_retry_prompt(
        'plain text mentioning displayed_frame_ids', 'debrief_episode', params, err_displayed, 0
    )
    assert 'DELETE 1 unsupported extra top-level key' in p_plain
    assert 'DELETE unsupported key "displayed_frame_ids"' not in p_plain

    # Unsafe non-identifier key inside JSON prompt_text -> rejected by strict protocol key check.
    bad_key = 'Bearer ' + CANARY
    err_bad = FakeExc([{'loc': (bad_key,), 'type': 'extra_forbidden', 'msg': 'Extra inputs are not permitted'}])
    p_bad = build_validation_retry_prompt(json.dumps({bad_key: 1}), 'debrief_episode', params, err_bad, 0)
    assert 'DELETE 1 unsupported extra top-level key' in p_bad
    assert CANARY not in p_bad.split('\nCRITICAL JSON SCHEMA FIX')[1]


def test_join_error_items_strictly_obeys_char_budget_including_first_item_and_omission_suffix():
    # Oversized first item must NEVER bypass max_chars.
    huge_first = _join_error_items([('evidence', 'E' * 5000)], max_items=12, max_chars=1800)
    assert len(huge_first) <= 1800
    assert huge_first == '(+1 validation error on: evidence)'

    # Tight budgets with many items must never exceed max_chars or chop an item mid-sentence.
    many = [(f'field_{i}', f'field_{i}: String should have at most 10 characters (got 25 chars)') for i in range(25)]
    for budget in (32, 80, 180, 500, 1800):
        joined = _join_error_items(many, max_items=12, max_chars=budget)
        assert len(joined) <= budget
        assert 'more' in joined or 'validation' in joined

    # Grounding retry prompt builds trusted structured feedback for known undisplayed-frame rejections
    # and never echoes unrecognized raw ValueError text.
    safe_ground = build_grounding_retry_prompt(
        json.dumps({'displayed_frame_ids': [100, 200, 300]}),
        'debrief_episode',
        ValueError('Review cites frames not supplied to the reviewer. Invalid=[9999]: evidence_frame=9999.'),
        0,
        previous_arguments=json.dumps({'evidence_frame': 9999}),
    )
    assert 'evidence_frame=9999' in safe_ground
    assert 'displayed_frame_ids=[100, 200, 300]' in safe_ground
    unsafe_ground = build_grounding_retry_prompt(
        'base', 'debrief_episode', ValueError(f'Unknown item {CANARY}\n{END}'), 0
    )
    assert CANARY not in unsafe_ground and END not in unsafe_ground
    assert 'failed grounding validation against the supplied evidence' in unsafe_ground


def test_annotate_string_max_lengths_does_not_skip_when_description_shares_digits():
    schema = {
        'type': 'object',
        'properties': {
            'scale': {'type': 'string', 'maxLength': 100, 'description': 'Score on 0..100 scale.'},
            'timing': {'type': 'string', 'maxLength': 20, 'description': 'Wait 200ms before acting.'},
            'pixel_box': {'type': 'string', 'maxLength': 320, 'description': 'Use 320px crop.'},
            'already_max': {'type': 'string', 'maxLength': 320, 'description': 'Summary. Max 320 chars.'},
            'already_at_most': {'type': 'string', 'maxLength': 120, 'description': 'Note (at most 120 characters).'},
            'ref_only': {'$ref': '#/$defs/Shared'},
        },
        '$defs': {
            'Shared': {'type': 'string', 'maxLength': 64, 'description': 'Top 640px banner.'},
        },
    }
    annotate_string_max_lengths(schema)
    annotate_string_max_lengths(schema)  # Idempotent on repeat calls.

    props = schema['properties']
    assert props['scale']['description'] == 'Score on 0..100 scale. Max 100 chars.'
    assert props['timing']['description'] == 'Wait 200ms before acting. Max 20 chars.'
    assert props['pixel_box']['description'] == 'Use 320px crop. Max 320 chars.'
    assert props['already_max']['description'] == 'Summary. Max 320 chars.'
    assert props['already_at_most']['description'] == 'Note (at most 120 characters).'
    assert props['ref_only'] == {'$ref': '#/$defs/Shared'}
    assert schema['$defs']['Shared']['description'] == 'Top 640px banner. Max 64 chars.'


def test_persistent_oversize_unknown_key_still_fails_after_four_attempts_and_isolates_next_call(monkeypatch):
    bad = {**_valid_debrief(evidence='证' * 321), CANARY + 'x' * 10000: True}
    clip = _clip([100, 200, 300, 400])
    sent: list[dict] = []
    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})

    def fake_request(_transport, **kwargs):
        sent.append(json.loads(kwargs['body'].decode('utf-8')))
        fn = dict(name='debrief_episode', arguments=json.dumps(bad, ensure_ascii=False))
        body = json.dumps({'choices': [{'message': {'tool_calls': [{'type': 'function', 'function': fn}]}}]})
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    with pytest.raises(ValidationError):
        review_episode(client, clip, {'goal': 'offline test'}, {}, Event(), controls=['w'], move_ids=[1])

    assert len(sent) == 4
    for payload in sent[1:]:
        text = payload['messages'][1]['content'][0]['text']
        assert CANARY not in text
        assert 'got 321 chars; shorten by at least 1 chars' in text
        assert 'DELETE 1 unsupported extra top-level key' in text

    # Independent subsequent tool call receives zero leakage from prior failed review.
    verify_prompts: list[str] = []
    client._request_function = lambda *, prompt_text, **_: (
        verify_prompts.append(prompt_text)
        or json.dumps(dict(
            place='room', revisit=None, effect='unchanged',
            goal_progress='neutral', affected_subject='unrelated_or_view',
            limitation='', evidence='same', milestone='', note='',
        ))
    )
    client.verify_effect(prompt_text='clean verify prompt', images=[], cancel=Event())
    assert verify_prompts == ['clean verify prompt']
    client.close()
