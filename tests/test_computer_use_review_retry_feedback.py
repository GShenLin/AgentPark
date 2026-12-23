"""Regression tests for structured_review retry feedback on missing, nested, extra, and grounding errors."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.recording import Clip, Sample
from src.computer_use.fast_actor.learning.review import INSTRUCTIONS, review_episode
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.realtime.trajectory import Motion
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse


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


def _base_debrief(*, evidence_frame: int, terminal_frame: int = 300, resume: bool = False, change: str = '') -> dict:
    return dict(
        outcome='checkpoint',
        evidence_frame=evidence_frame,
        terminal_evidence=dict(
            state='checkpoint_or_progress',
            source='displayed_frame',
            frame=terminal_frame,
            visible_fact='completion screen clearly shown on final frame',
        ),
        evidence='reached completion screen and stopped inputs',
        hypothesis='round completed cleanly',
        uncertainty='none',
        encounters=[],
        change=change,
        plan=dict(objective='finish run', tactic='stop', verify='completion screen', abandon_if='none'),
        designs=[],
        public_question=None,
        resume=resume,
        renewal=dict(basis='stop', replaces=158, difference='task reached completion screen'),
        false_alarms=[],
        strikes=[],
        counter_proposals=[],
    )


def test_missing_top_level_change_retry_feedback_states_owner_type_semantics_without_irrelevant_hints():
    clip = _clip([100, 200, 300])
    missing_change = _base_debrief(evidence_frame=300, resume=False)
    missing_change.pop('change')
    prompts: list[str] = []

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def recover_on_second(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        assert 'change=""' in instructions
        if len(prompts) == 1:
            return json.dumps(missing_change)
        return json.dumps(_base_debrief(evidence_frame=300, resume=False, change=''))

    client._request_function = recover_on_second
    res = review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    assert len(prompts) == 2
    assert res.change == '' and res.resume is False
    retry_prompt = prompts[1]
    assert 'ADD missing required top-level field "change"' in retry_prompt
    assert 'type=string' in retry_prompt
    assert 'Specific change for next trial, empty if none.' in retry_prompt
    assert 'Keep all other valid "debrief_episode" output fields and valid list entries intact' in retry_prompt
    assert 'do NOT copy keys from the input evidence JSON above' in retry_prompt
    assert 'Required top-level keys of "debrief_episode":' in retry_prompt
    assert 'Every encounters[] item MUST have first < last' not in retry_prompt
    assert 'NO extra keys' not in retry_prompt


def test_missing_change_never_fills_fake_value_or_exceeds_four_attempts():
    clip = _clip([100, 200, 300])
    missing_change = _base_debrief(evidence_frame=300, resume=False)
    missing_change.pop('change')
    calls = 0

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def always_missing(*, instructions, tool, prompt_text, images, cancel):
        nonlocal calls
        calls += 1
        return json.dumps(missing_change)

    client._request_function = always_missing
    with pytest.raises(ValidationError, match='change'):
        review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])
    assert calls == 4


def test_nested_missing_fields_including_anyof_items_report_exact_parent_type_and_description():
    clip = _clip([100, 200, 300])
    broken = _base_debrief(evidence_frame=300, resume=False)
    broken['plan'].pop('verify')
    broken['renewal'].pop('replaces')
    broken['encounters'] = [dict(first=100, last=200, sequence='swing', result='contact', confidence='clear')]
    prompts: list[str] = []

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def reply(*, instructions, tool, prompt_text, images, cancel):
        prompts.append(prompt_text)
        if len(prompts) == 1:
            return json.dumps(broken)
        return json.dumps(_base_debrief(evidence_frame=300, resume=False))

    client._request_function = reply
    review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    retry_prompt = prompts[1]
    assert 'ADD missing required field "verify" under "plan" (type=string; Max 240 chars.)' in retry_prompt
    assert 'ADD missing required field "replaces" under "renewal" (type=integer | null; ID of the immediate previous lesson. Null for the first trial.)' in retry_prompt
    assert 'ADD missing required field "actor" under "encounters[0]" (type=string; Max 64 chars.)' in retry_prompt
    assert 'Every encounters[] item MUST have first < last' not in retry_prompt


def test_extra_key_and_non_frame_value_error_avoid_irrelevant_encounter_hints():
    clip = _clip([100, 200, 300])
    with_extra = _base_debrief(evidence_frame=300, resume=False)
    with_extra['displayed_frame_ids'] = [100, 200, 300]
    prompts_extra: list[str] = []

    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)

    def reply_extra(*, instructions, tool, prompt_text, images, cancel):
        prompts_extra.append(prompt_text)
        if len(prompts_extra) == 1:
            return json.dumps(with_extra)
        return json.dumps(_base_debrief(evidence_frame=300, resume=False))

    client._request_function = reply_extra
    review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])
    assert 'DELETE unsupported key "displayed_frame_ids"' in prompts_extra[1]
    assert 'NO extra keys; allowed top-level keys of "debrief_episode" ONLY:' in prompts_extra[1]
    assert 'Every encounters[] item MUST have first < last' not in prompts_extra[1]

    # resume=True with empty change triggers ValueError (not a frame-grounding error).
    prompts_val: list[str] = []

    def reply_empty_change(*, instructions, tool, prompt_text, images, cancel):
        prompts_val.append(prompt_text)
        if len(prompts_val) <= 2:
            return json.dumps(_base_debrief(evidence_frame=300, resume=True, change='   '))
        return json.dumps(_base_debrief(evidence_frame=300, resume=True, change='delay guard by 80ms'))

    client._request_function = reply_empty_change
    res = review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])
    assert res.change == 'delay guard by 80ms'
    assert len(prompts_val) == 3
    assert 'A new attempt requires a concrete experiment.' in prompts_val[2]
    assert 'keeping all other valid fields, required keys, and valid list entries intact' in prompts_val[2]
    assert 'set "encounters": []' not in prompts_val[2]
    assert 'change=""' in INSTRUCTIONS


def test_chat_completions_deepseek_path_carries_required_change_and_targeted_retry(monkeypatch):
    clip = _clip([100, 200, 300])
    missing_change = _base_debrief(evidence_frame=300, resume=False)
    missing_change.pop('change')
    fixed_reply = _base_debrief(evidence_frame=300, resume=False, change='')
    sent_payloads: list[dict] = []

    monkeypatch.setattr(
        'src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
        lambda _: SimpleNamespace(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'}),
    )
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})

    def fake_request(self, **kwargs):
        sent_payloads.append(json.loads(kwargs['body'].decode('utf-8')))
        reply = missing_change if len(sent_payloads) == 1 else fixed_reply
        body = json.dumps({
            'choices': [{
                'message': {
                    'tool_calls': [{
                        'type': 'function',
                        'function': {'name': 'debrief_episode', 'arguments': json.dumps(reply)},
                    }],
                },
            }],
        })
        return CurlResponse(body=body, status_code=200)

    monkeypatch.setattr(CurlHttpTransport, 'request', fake_request)
    result = review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    assert len(sent_payloads) == 2
    assert result.change == '' and result.resume is False
    params = sent_payloads[0]['tools'][0]['function']['parameters']
    assert 'change' in params['required']
    assert params['properties']['change']['type'] == 'string'
    assert 'empty if none' in params['properties']['change']['description']
    retry_user_text = sent_payloads[1]['messages'][1]['content'][0]['text']
    assert (
        'ADD missing required top-level field "change" '
        '(type=string; Specific change for next trial, empty if none. Max 280 chars.)'
    ) in retry_user_text
    assert 'Every encounters[] item MUST have first < last' not in retry_user_text


def test_single_evidence_frame_or_item_error_never_suggests_wiping_valid_lists_across_all_retries():
    clip = _clip([100, 200, 300])
    # 1) Only evidence_frame is wrong while encounters/designs/strikes are valid.
    bad_evidence_frame = _base_debrief(evidence_frame=9999, resume=False)
    bad_evidence_frame['encounters'] = [
        dict(actor='boss', first=100, last=200, sequence='slash', result='contact', confidence='clear')
    ]
    bad_evidence_frame['designs'] = [
        dict(subject='blade', method='pose', example=100, contact=300,
             object_box=dict(left=10, top=10, right=100, bottom=100), search=None, hue=None, prediction='hit')
    ]
    bad_evidence_frame['strikes'] = [
        dict(move=None, name='slash', windup=100, box=dict(left=10, top=10, right=100, bottom=100),
             contact=200, outcome='hit', evidence='hit', clear=True)
    ]
    prompts_ef: list[str] = []
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    client._request_function = lambda *, prompt_text, **_: (prompts_ef.append(prompt_text) or json.dumps(bad_evidence_frame))

    with pytest.raises(ValueError, match='evidence_frame=9999'):
        review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    assert len(prompts_ef) == 4
    for retry_prompt in prompts_ef[1:]:
        assert 'evidence_frame=9999' in retry_prompt
        assert 'set "encounters": []' not in retry_prompt
        assert 'set "designs": []' not in retry_prompt
        assert 'set "strikes": []' not in retry_prompt
        assert 'keeping all other valid fields, required keys, and valid list entries intact' in retry_prompt

    # 2) Only encounters[1] has an ordering error while encounters[0] and designs[0] are valid.
    bad_second_encounter = _base_debrief(evidence_frame=300, resume=False)
    bad_second_encounter['encounters'] = [
        dict(actor='boss', first=100, last=200, sequence='first hit', result='contact', confidence='clear'),
        dict(actor='boss', first=200, last=200, sequence='bad duplicate', result='contact', confidence='clear'),
    ]
    bad_second_encounter['designs'] = bad_evidence_frame['designs']
    prompts_enc: list[str] = []
    client._request_function = lambda *, prompt_text, **_: (prompts_enc.append(prompt_text) or json.dumps(bad_second_encounter))

    with pytest.raises(ValidationError, match='first=200, last=200'):
        review_episode(client, clip, {'goal': 'defeat boss'}, {}, Event(), controls=['mouse_right'], move_ids=[90])

    assert len(prompts_enc) == 4
    for retry_prompt in prompts_enc[1:]:
        assert 'encounters[1]' in retry_prompt
        assert 'Every encounters[] item MUST have first < last' in retry_prompt
        assert 'set "encounters": []' not in retry_prompt
        assert 'set "designs": []' not in retry_prompt
        assert 'set "strikes": []' not in retry_prompt
        assert 'keeping valid entries' in retry_prompt


def test_retry_prompt_never_guesses_mismatched_anyof_branch_types_or_treats_properties_as_required():
    from src.computer_use.fast_actor.review_retry_prompt import build_validation_retry_prompt

    class FakeExc:
        def __init__(self, errs):
            self._errs = errs

        def errors(self):
            return self._errs

    # 1) Mismatched anyOf branches with differing types for the same key must NOT guess branch 0's type/description.
    hetero_types = {
        'type': 'object',
        'properties': {
            'item': {
                'anyOf': [
                    {'type': 'object', 'properties': {'value': {'type': 'integer', 'description': 'int branch'}}},
                    {'type': 'object', 'properties': {'value': {'type': 'string', 'description': 'str branch'}}},
                ],
            },
        },
        'required': ['item'],
    }
    prompt_a = build_validation_retry_prompt(
        'base', 'demo', hetero_types, FakeExc([{'loc': ('item', 'value'), 'type': 'missing', 'msg': 'Field required'}]), 0
    )
    assert 'ADD missing required field "value" under "item"' in prompt_a
    assert 'type=integer' not in prompt_a
    assert 'int branch' not in prompt_a

    # 2) Mismatched anyOf branches where only one branch defines the field must NOT guess branch 0's type.
    disjoint_branches = {
        'type': 'object',
        'properties': {
            'item': {
                'anyOf': [
                    {'type': 'object', 'properties': {'alpha': {'type': 'integer', 'description': 'only A'}}},
                    {'type': 'object', 'properties': {'beta': {'type': 'string'}}},
                ],
            },
        },
        'required': ['item'],
    }
    prompt_b = build_validation_retry_prompt(
        'base', 'demo', disjoint_branches, FakeExc([{'loc': ('item', 'alpha'), 'type': 'missing', 'msg': 'Field required'}]), 0
    )
    assert 'ADD missing required field "alpha" under "item"' in prompt_b
    assert 'type=integer' not in prompt_b
    assert 'only A' not in prompt_b

    # 3) Schema without `required` (or with optional properties) must NOT list optional `properties` as required.
    no_required_schema = {
        'type': 'object',
        'properties': {
            'a': {'type': 'string'},
            'optional_b': {'type': 'string'},
        },
    }
    prompt_c = build_validation_retry_prompt(
        'base', 'demo', no_required_schema, FakeExc([{'loc': ('a',), 'type': 'missing', 'msg': 'Field required'}]), 0
    )
    assert 'ADD missing required top-level field "a" (type=string)' in prompt_c
    assert 'Required top-level keys' not in prompt_c
    assert 'optional_b' not in prompt_c

    partial_required_schema = {
        'type': 'object',
        'properties': {
            'a': {'type': 'string'},
            'optional_b': {'type': 'string'},
        },
        'required': ['a'],
    }
    prompt_d = build_validation_retry_prompt(
        'base', 'demo', partial_required_schema, FakeExc([{'loc': ('a',), 'type': 'missing', 'msg': 'Field required'}]), 0
    )
    assert 'Required top-level keys of "demo": [a].' in prompt_d
    assert 'optional_b' not in prompt_d
