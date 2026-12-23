"""Offline regression tests for whole-round debrief error classification, redaction, and stages."""
from __future__ import annotations

import json
from unittest.mock import patch

from pydantic import ValidationError
from pydantic_core import PydanticCustomError
import pytest

from src.computer_use.fast_actor.learning.review import Assessment
from src.computer_use.fast_actor.learning.review_error_classify import (
    MAX_DIAGNOSTIC_ISSUES,
    assessment_schema,
    sanitize_schema_loc,
)
from src.computer_use.fast_actor.learning.review_grounding_classify import MAX_ERROR_SUMMARY_CHARS
from src.providers.curl_types import CurlResponse, CurlTransportTimeout
from tests.debrief_receipt_test_helpers import (
    CANARY,
    PRIOR_PROGRESS_PLACE,
    SECRET_KEY,
    TOOL,
    chat_tool_response,
    make_debrief,
    run_with_transport,
    sse_error_event,
    sse_tool_response,
)


@pytest.mark.parametrize('api_style', ['chat_completions', 'responses'])
def test_single_repeated_vs_mixed_retry_paths_stay_distinct_bounded_and_local_only(tmp_path, api_style):
    encode = chat_tool_response if api_style == 'chat_completions' else sse_tool_response
    long_reply = make_debrief(evidence=CANARY + ('x' * (321 - len(CANARY))))
    extra_reply = {**make_debrief(), SECRET_KEY + ('z' * 10000): 0}
    bad_frame_reply = make_debrief(evidence_frame=9999)

    c_s, brief_s, detail_s, saves_s, n_s, rest_s = run_with_transport(
        tmp_path / 'single', lambda _i, _kw, _c: encode(TOOL, long_reply), api_style=api_style,
    )
    mixed_seq = [encode(CANARY, make_debrief()), encode(TOOL, extra_reply), encode(TOOL, bad_frame_reply), encode(TOOL, long_reply)]
    c_m, brief_m, detail_m, saves_m, n_m, rest_m = run_with_transport(
        tmp_path / 'mixed', lambda i, _kw, _c: mixed_seq[i], api_style=api_style,
    )

    assert n_s == 4 and n_m == 4 and c_s.stop == 'review_failed' and c_m.stop == 'review_failed'
    assert saves_s == [174] and saves_m == [174] and rest_s.number == 174 and rest_m.number == 174
    assert PRIOR_PROGRESS_PLACE in rest_s.places and PRIOR_PROGRESS_PLACE in rest_m.places

    row_s, row_m = detail_s['learning']['rounds'][-1], detail_m['learning']['rounds'][-1]
    brow_s, brow_m = brief_s['learning']['rounds'][-1], brief_m['learning']['rounds'][-1]
    assert row_s['review_state']['status'] == 'failed' and row_s['review_state']['committed'] is False
    assert row_m['review_state']['status'] == 'failed' and row_m['review_state']['committed'] is False
    assert row_s['error'] != row_m['error']
    assert len(row_s['error']) <= MAX_ERROR_SUMMARY_CHARS and len(row_m['error']) <= MAX_ERROR_SUMMARY_CHARS
    assert '321/320' in row_s['error'] and 'evidence' in row_s['error']
    assert 'tool_response -> schema_validation -> grounding_validation -> schema_validation' in row_m['error']

    assert 'attempt_errors' in json.dumps(detail_s) and 'attempt_errors' not in json.dumps(brief_s)
    assert 'attempt_errors' in json.dumps(detail_m) and 'attempt_errors' not in json.dumps(brief_m)
    assert 'review_diagnostics' not in brow_s and 'review_diagnostics' not in brow_m
    assert 'draft_included' not in json.dumps(detail_s) and 'draft_omitted' not in json.dumps(detail_m)
    for blob in (detail_s, brief_s, detail_m, brief_m):
        dumped = json.dumps(blob)
        assert CANARY not in dumped and SECRET_KEY not in dumped

    mixed_errors = row_m['review_diagnostics']['calls'][0]['attempt_errors']
    assert [e['stage'] for e in mixed_errors] == ['tool_response', 'schema_validation', 'grounding_validation', 'schema_validation']
    assert mixed_errors[0]['reason'] == 'wrong_or_missing_tool_call'
    assert mixed_errors[1]['issues'] == [{'path': '<unknown>', 'type': 'extra_forbidden'}]
    assert mixed_errors[2]['issues'] == [{'path': 'evidence_frame', 'type': 'undisplayed_frame'}]
    assert mixed_errors[3]['issues'] == [{'path': 'evidence', 'type': 'string_too_long', 'actual_length': 321, 'max_length': 320}]


@pytest.mark.parametrize('spoofed_tool', [
    CANARY,
    f'response.incomplete{CANARY}',
    f'non-empty{CANARY}',
    f'missing choices{CANARY}',
])
def test_spoofed_wrong_tool_names_never_alter_reason_or_leak(tmp_path, spoofed_tool):
    c, brief, detail, saves, calls, restored = run_with_transport(
        tmp_path, lambda _i, _kw, _c: chat_tool_response(spoofed_tool, make_debrief()),
    )
    assert calls == 4 and c.stop == 'review_failed' and saves == [174] and restored.number == 174
    row = detail['learning']['rounds'][-1]
    diag = row['review_diagnostics']
    assert diag['final_failure']['reason'] == 'wrong_or_missing_tool_call'
    assert all(e['reason'] == 'wrong_or_missing_tool_call' for e in diag['calls'][0]['attempt_errors'])
    assert CANARY not in json.dumps(detail) and CANARY not in json.dumps(brief)


@pytest.mark.parametrize('api_style', ['chat_completions', 'responses'])
def test_http_429_with_spoofed_schema_text_keeps_http_status_distinct_from_real_schema_rejection(tmp_path, api_style):
    spoof_body = json.dumps({'error': {'message': f'invalid_function_parameters {CANARY} (HTTP 403)'}})
    c_429, brief_429, detail_429, saves_429, n_429, rest_429 = run_with_transport(
        tmp_path / 'http429',
        lambda _i, _kw, _c: CurlResponse(status_code=429, body=spoof_body),
        api_style=api_style,
    )
    assert n_429 == 1 and c_429.stop == 'review_failed' and saves_429 == [174] and rest_429.number == 174
    term = detail_429['learning']['rounds'][-1]['review_diagnostics']['final_failure']
    assert term['reason'] == 'provider_http_error' and term['http_status'] == 429
    assert 'HTTP 429' in detail_429['learning']['rounds'][-1]['error']
    assert CANARY not in json.dumps(detail_429) and CANARY not in json.dumps(brief_429)

    if api_style == 'responses':
        c_sch, brief_sch, detail_sch, saves_sch, n_sch, rest_sch = run_with_transport(
            tmp_path / 'schema_reject',
            lambda _i, _kw, _c: sse_error_event('invalid_function_parameters', f'schema reject {CANARY}'),
            api_style='responses',
        )
        assert n_sch == 1 and c_sch.stop == 'review_failed' and saves_sch == [174] and rest_sch.number == 174
        term_sch = detail_sch['learning']['rounds'][-1]['review_diagnostics']['final_failure']
        assert term_sch['reason'] == 'invalid_tool_schema' and 'http_status' not in term_sch
        assert CANARY not in json.dumps(detail_sch) and CANARY not in json.dumps(brief_sch)


def test_outer_non_json_envelope_and_native_timeout_phase_and_setup_retry_prompt_stages(tmp_path):
    # 1) HTTP 200 non-JSON outer envelope stays at stage='request' with JSONDecodeError (never grounding_rejected).
    c_j, brief_j, detail_j, saves_j, n_j, rest_j = run_with_transport(
        tmp_path / 'bad_json', lambda _i, _kw, _c: CurlResponse(status_code=200, body='!' + CANARY),
    )
    assert n_j == 1 and c_j.stop == 'review_failed' and saves_j == [174] and rest_j.number == 174
    diag_j = detail_j['learning']['rounds'][-1]['review_diagnostics']
    assert diag_j['final_failure'] == {
        'stage': 'request', 'kind': 'response_error', 'error_type': 'JSONDecodeError', 'reason': 'invalid_response_json',
    }
    assert diag_j['calls'][0]['attempts'] == n_j and diag_j['calls'][0]['retries'] == 0
    assert all(e['stage'] == 'request' and e['error_type'] == 'JSONDecodeError' for e in diag_j['calls'][0]['attempt_errors'])
    assert CANARY not in json.dumps(detail_j) and CANARY not in json.dumps(brief_j)

    # 2) Native CurlTransportTimeout(phase='first_byte') preserves transport_timeout + timeout_phase across 18f->10f.
    def raise_timeout(_i, _kw, _c):
        raise CurlTransportTimeout(CANARY, phase='first_byte')

    c_t, brief_t, detail_t, saves_t, n_t, rest_t = run_with_transport(tmp_path / 'timeout', raise_timeout)
    assert n_t == 2 and c_t.stop == 'review_failed' and saves_t == [174] and rest_t.number == 174
    diag_t = detail_t['learning']['rounds'][-1]['review_diagnostics']
    assert diag_t['final_failure']['reason'] == 'transport_timeout'
    assert diag_t['final_failure']['timeout_phase'] == 'first_byte'
    assert [call['max_frames'] for call in diag_t['calls']] == [18, 10]
    assert 'phase=first_byte' in detail_t['learning']['rounds'][-1]['error']
    assert CANARY not in json.dumps(detail_t) and CANARY not in json.dumps(brief_t)

    # 3) Setup failure reports stage='setup', 0 requests, 0 retries, never provider_unavailable.
    c_set, brief_set, detail_set, saves_set, n_set, _ = run_with_transport(
        tmp_path / 'setup',
        lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief()),
        extra_patches=(patch('src.computer_use.fast_actor.vision_client.annotate_string_max_lengths', side_effect=RuntimeError(CANARY)),),
    )
    assert n_set == 0 and c_set.stop == 'review_failed' and saves_set == [174]
    diag_set = detail_set['learning']['rounds'][-1]['review_diagnostics']
    assert diag_set['final_failure']['stage'] == 'setup' and diag_set['calls'][0]['retries'] == 0
    assert diag_set['final_failure']['reason'] == 'review_setup_failed'
    assert CANARY not in json.dumps(detail_set) and CANARY not in json.dumps(brief_set)

    # 4) Retry-prompt failure reports stage='retry_prompt', 1 request, 0 retries, and preserves attempt 1 rejection.
    c_fb, brief_fb, detail_fb, saves_fb, n_fb, _ = run_with_transport(
        tmp_path / 'feedback',
        lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief(evidence='a' * 321)),
        extra_patches=(patch('src.computer_use.fast_actor.vision_client.build_validation_retry_prompt', side_effect=RuntimeError(CANARY)),),
    )
    assert n_fb == 1 and c_fb.stop == 'review_failed' and saves_fb == [174]
    diag_fb = detail_fb['learning']['rounds'][-1]['review_diagnostics']
    assert diag_fb['final_failure']['stage'] == 'retry_prompt' and diag_fb['calls'][0]['retries'] == 0
    assert diag_fb['calls'][0]['attempt_errors'][0]['stage'] == 'schema_validation'
    assert CANARY not in json.dumps(detail_fb) and CANARY not in json.dumps(brief_fb)


def test_adversarial_unknown_keys_custom_pydantic_type_and_burst_redaction(tmp_path):
    nested_extra = make_debrief()
    nested_extra['plan'][SECRET_KEY] = 'x' * 5000
    nested_extra['designs'] = [dict(
        subject='arc', method='pose', example=100, contact=200,
        object_box={'left': 10, 'top': 10, 'right': 50, 'bottom': 50, 'Rectangle': 1, CANARY: 2},
        search=None, hue=None, prediction='hit',
    )]
    burst = make_debrief()
    burst.pop('change')
    for idx in range(15):
        burst[f'{CANARY}_{idx}_' + ('k' * 200)] = SECRET_KEY
    burst['designs'] = [
        dict(subject='arc', method='pose', example=100, contact=200,
             object_box={'left': -1, 'top': 10, 'right': 50, 'bottom': 50},
             search=None, hue=None, prediction='hit')
        for _ in range(10)
    ]

    seq = [
        chat_tool_response(TOOL, f'{{"evidence": "{SECRET_KEY}'),
        chat_tool_response(TOOL, nested_extra),
        chat_tool_response(TOOL, burst),
        chat_tool_response(TOOL, burst),
    ]
    c, brief, detail, saves, calls, _ = run_with_transport(tmp_path / 'burst', lambda i, _kw, _c: seq[i])
    assert calls == 4 and c.stop == 'review_failed' and saves == [174]
    assert CANARY not in json.dumps(detail) and SECRET_KEY not in json.dumps(detail)
    assert CANARY not in json.dumps(brief) and SECRET_KEY not in json.dumps(brief)
    errors = detail['learning']['rounds'][-1]['review_diagnostics']['calls'][0]['attempt_errors']
    assert errors[0]['issues'] == [{'path': '<root>', 'type': 'json_invalid'}]
    assert {'path': 'plan.<unknown>', 'type': 'extra_forbidden'} in errors[1]['issues']
    assert {'path': 'designs[0].object_box.<unknown>', 'type': 'extra_forbidden'} in errors[1]['issues']
    assert errors[2]['truncated'] is True and len(errors[2]['issues']) == MAX_DIAGNOSTIC_ISSUES
    assert sanitize_schema_loc(assessment_schema(), ('designs', 0, 'object_box', 'Rectangle'), error_type='extra_forbidden') == (
        'designs[0].object_box.<unknown>'
    )

    # Custom snake_case PydanticCustomError label must be redacted to 'validation_error' while keeping safe path.
    custom_label = 'unvetted_custom_label_8841'
    custom_err = ValidationError.from_exception_data('Assessment', [
        dict(type=PydanticCustomError(custom_label, 'rejected'), loc=('evidence',), input='unused'),
    ])
    c_cu, brief_cu, detail_cu, saves_cu, _, rest_cu = run_with_transport(
        tmp_path / 'custom_type',
        lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief()),
        extra_patches=(patch.object(Assessment, 'model_validate_json', side_effect=custom_err),),
    )
    assert c_cu.stop == 'review_failed' and saves_cu == [174] and rest_cu.number == 174
    assert custom_label not in json.dumps(detail_cu) and custom_label not in json.dumps(brief_cu)
    assert detail_cu['learning']['rounds'][-1]['review_diagnostics']['final_failure']['issues'] == [
        {'path': 'evidence', 'type': 'validation_error'},
    ]


def test_first_try_vs_repaired_success_distinguish_cleanly(tmp_path):
    c1, _b1, detail1, saves1, n1, rest1 = run_with_transport(
        tmp_path / 'first_try', lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief()),
    )
    assert n1 == 1 and c1.stop == 'round_budget' and saves1 == [174, 175] and rest1.number == 175
    row1 = detail1['learning']['rounds'][-1]
    assert row1['review_state']['status'] == 'committed' and row1['review_state']['committed'] is True
    assert row1['review_state']['attempts'] == 1 and row1['review_state']['retries'] == 0
    assert 'repaired' not in row1['review_state'] and 'error' not in row1
    assert 'attempt_errors' not in json.dumps(detail1)

    seq = [chat_tool_response(TOOL, make_debrief(evidence='x' * 321)), chat_tool_response(TOOL, make_debrief())]
    c2, brief2, detail2, saves2, n2, rest2 = run_with_transport(tmp_path / 'repaired', lambda i, _kw, _c: seq[i])
    assert n2 == 2 and c2.stop == 'round_budget' and saves2 == [174, 175] and rest2.number == 175
    row2, brow2 = detail2['learning']['rounds'][-1], brief2['learning']['rounds'][-1]
    assert row2['review_state']['repaired'] is True and row2['review_state']['attempts'] == 2
    assert row2['review_diagnostics']['outcome'] == 'repaired'
    assert 'attempt_errors' in json.dumps(detail2) and 'attempt_errors' not in json.dumps(brief2)
    assert brow2['review_state']['repaired'] is True and 'error' not in brow2
