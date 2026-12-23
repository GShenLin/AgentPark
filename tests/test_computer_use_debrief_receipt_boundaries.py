"""Offline regression tests for exception-safe cleanup, SSE/WS/preflight attribution,
same-pass invocation binding, and proven check_review_evidence rejection fields.
"""
from __future__ import annotations

from dataclasses import replace
import json
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.archive import Archive
from src.computer_use.fast_actor.learning.receipt import handoff
from src.computer_use.fast_actor.learning.review import Assessment
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_response import VisualRequestError
from src.computer_use.realtime.move_clock import Forecast
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse, CurlTransportError
from src.providers.openai_transport_errors import OpenAITransportError
from tests.debrief_receipt_test_helpers import (
    CANARY,
    PRIOR_PROGRESS_PLACE,
    TOOL,
    build_campaign,
    chat_tool_response,
    make_debrief,
    make_loss_clip,
    run_with_transport,
    sse_tool_response,
)

SPOOF_MSG = f'invalid_function_parameters {CANARY} (HTTP 403)'


class _BadSaveMeta(OSError):
    @property
    def curl_exit_code(self):
        raise LookupError(CANARY)


class _BadRequestMeta(VisualRequestError):
    @property
    def http_status(self):
        raise LookupError(CANARY)

    @http_status.setter
    def http_status(self, _value):
        pass


def test_broken_exception_getters_and_oversized_codes_never_break_cleanup_or_replace_primary(tmp_path):
    # 1) Throwing getter & giant integer on save_strategy OSError clear uncommitted body and keep save_strategy.
    for mode in ('getter', 'giant_int', 'curl28_attr'):
        def _save(_rev, strat, _saves, _mode=mode):
            if strat.number == 175:
                if _mode == 'getter':
                    raise _BadSaveMeta(CANARY)
                err = OSError(CANARY)
                err.curl_exit_code = 10**5500 if _mode == 'giant_int' else 28
                raise err

        c, brief, detail, saves, _, rest = run_with_transport(
            tmp_path / mode,
            lambda _i, _kw, _c: chat_tool_response(TOOL, make_debrief(evidence=CANARY)),
            save_hook=_save,
        )
        row = detail['learning']['rounds'][-1]
        term = row['review_diagnostics']['final_failure']
        assert c.stop == 'review_failed' and saves == [174] and rest.number == 174
        assert PRIOR_PROGRESS_PLACE in rest.places
        assert row['review_state']['status'] == 'failed' and row['review_state']['generated'] is True
        assert term['stage'] == 'save_strategy' and 'curl_exit_code' not in term
        assert 'uncommitted_review' not in row and CANARY not in json.dumps(detail) + json.dumps(brief)

    # 2) Corrupted Archive journal ValidationError stays stage='save_strategy', not schema_validation.
    archive = Archive(tmp_path / 'journal' / 'profile.json', 'a' * 64)
    c_j, actor_j, res_j, saves_j, _ = build_campaign()

    def _journal_save(snap):
        if snap.number == 175:
            archive.path.write_text('{' + CANARY, encoding='utf8')
        archive.save(snap)
        saves_j.append(snap.number)

    c_j.archive = NS(path=archive.path, save=_journal_save)
    client_j = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    with patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
               return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch.object(CurlHttpTransport, 'request', lambda _t, **kw: chat_tool_response(TOOL, make_debrief(evidence=CANARY))), \
            patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
        c_j.complete(actor_j, res_j, {}, lambda: client_j)
    row_j = c_j.rounds[-1]
    assert c_j.stop == 'review_failed' and saves_j == [174] and 'uncommitted_review' not in row_j
    assert row_j['review_diagnostics']['final_failure']['stage'] == 'save_strategy'
    assert CANARY not in json.dumps(row_j)

    # 3) Broken VisualRequestError.http_status getter preserves primary VisualRequestError & surfaces metadata_errors.
    c_v, brief_v, detail_v, saves_v, _, _ = run_with_transport(
        tmp_path / 'visual_getter', lambda _i, _kw, _c: (_ for _ in ()).throw(_BadRequestMeta(CANARY)),
    )
    term_v = detail_v['learning']['rounds'][-1]['review_diagnostics']['final_failure']
    assert c_v.stop == 'review_failed' and saves_v == [174]
    assert term_v['error_type'] == 'VisualRequestError' and term_v['stage'] == 'request'
    assert any(
        m.get('attr') == 'http_status' and m.get('error_type') in ('LookupError', 'UnknownError')
        for m in term_v.get('metadata_errors', [])
    )
    assert CANARY not in json.dumps(detail_v) + json.dumps(brief_v)

    # 4) Out-of-range curl exit code rejected while genuine curl=28 is preserved.
    c_big, _, detail_big, _, _, _ = run_with_transport(
        tmp_path / 'curl_big',
        lambda _i, _kw, _c: (_ for _ in ()).throw(CurlNetworkError(CANARY, unsent=False, curl_exit_code=10**800)),
    )
    term_big = detail_big['learning']['rounds'][-1]['review_diagnostics']['final_failure']
    assert 'curl_exit_code' not in term_big and {'attr': 'curl_exit_code', 'reason': 'out_of_range'} in term_big.get('metadata_errors', [])

    c_28, _, detail_28, _, _, _ = run_with_transport(
        tmp_path / 'curl_28',
        lambda _i, _kw, _c: (_ for _ in ()).throw(CurlTransportError(CANARY, curl_exit_code=28)),
    )
    term_28 = detail_28['learning']['rounds'][-1]['review_diagnostics']['final_failure']
    assert term_28['curl_exit_code'] == 28 and term_28['reason'] == 'transport_timeout'


def test_sse_websocket_preflight_and_close_attribution_stay_transport_consistent(tmp_path):
    # 1) SSE HTTP 200 event with status_code=429 vs opaque SSE event without status_code.
    sse_429_ev = {'type': 'response.failed', 'error': {'code': 'service_error', 'message': SPOOF_MSG, 'status_code': 429}}
    c_s429, brief_s429, detail_s429, _, _, _ = run_with_transport(
        tmp_path / 'sse_429',
        lambda _i, _kw, _c: CurlResponse(status_code=200, body=f"data: {json.dumps(sse_429_ev)}\n\n"),
        api_style='responses',
    )
    term_s429 = detail_s429['learning']['rounds'][-1]['review_diagnostics']['final_failure']
    assert c_s429.stop == 'review_failed' and term_s429['reason'] == 'provider_http_error' and term_s429['http_status'] == 429
    assert '429' in detail_s429['learning']['rounds'][-1]['error'] and '403' not in detail_s429['learning']['rounds'][-1]['error']
    assert CANARY not in json.dumps(detail_s429) + json.dumps(brief_s429)

    sse_op_ev = {'type': 'response.failed', 'error': {'code': 'service_error', 'message': SPOOF_MSG}}
    _, _, detail_op, _, _, _ = run_with_transport(
        tmp_path / 'sse_opaque',
        lambda _i, _kw, _c: CurlResponse(status_code=200, body=f"data: {json.dumps(sse_op_ev)}\n\n"),
        api_style='responses',
    )
    term_op = detail_op['learning']['rounds'][-1]['review_diagnostics']['final_failure']
    assert term_op['reason'] == 'stream_error' and 'http_status' not in term_op

    # 2) WebSocket 429, 400 invalid_function_parameters, 429+close, and commit+close.
    for ws_case in ('ws_429', 'ws_schema', 'ws_429_close', 'ws_commit_close'):
        c, actor, res, saves, _ = build_campaign()
        client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config={'responsesWebSocket': True})
        ws_ev = {
            'type': 'error',
            'error': {
                'code': 'invalid_function_parameters' if ws_case == 'ws_schema' else 'service_error',
                'message': SPOOF_MSG,
                'status_code': 400 if ws_case == 'ws_schema' else 429,
            },
        }

        class _Sock:
            def send(self, _d):
                pass

            def recv(self, **kw):
                if ws_case == 'ws_commit_close':
                    return sse_tool_response(TOOL, make_debrief()).body.split('data: ', 1)[1].strip()
                return json.dumps(ws_ev)

            def close(self):
                if ws_case.endswith('_close'):
                    raise OpenAITransportError(CANARY)

        with patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                   return_value=NS(base_url='https://example.invalid/v1', headers={})), \
                patch('src.computer_use.fast_actor.vision_ws.open_responses_websocket', return_value=_Sock()), \
                patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
            c.complete(actor, res, {}, lambda: client)
        brief = handoff(dict(status=res.status, actor_status=res.status, summary='offline', learning=c.payload(), trace=[], assistance={}), tmp_path / ws_case)
        detail = json.loads(open(brief['detail_file'], encoding='utf8').read())
        row = detail['learning']['rounds'][-1]
        diag = row['review_diagnostics']
        term = diag['final_failure']
        assert CANARY not in json.dumps(detail) + json.dumps(brief)
        if ws_case == 'ws_commit_close':
            assert saves == [174, 175] and row['review_state']['committed'] is True and row['review_state']['close_failed'] is True
            assert term['stage'] == 'client_close' and diag['outcome'] == 'close_failed'
        else:
            exp_reason = 'invalid_tool_schema' if ws_case == 'ws_schema' else 'provider_http_error'
            exp_status = 400 if ws_case == 'ws_schema' else 429
            assert saves == [174] and term['reason'] == exp_reason and term['http_status'] == exp_status
            if ws_case == 'ws_429_close':
                assert diag['client_close_error']['reason'] == 'client_close_failed'

    # 3) Preflight credential failure before send records credential_error with 1 attempt and 0 sends.
    c_cr, actor_cr, res_cr, saves_cr, _ = build_campaign()
    client_cr = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    with patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials', side_effect=ValueError(CANARY)), \
            patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
        c_cr.complete(actor_cr, res_cr, {}, lambda: client_cr)
    diag_cr = c_cr.rounds[-1]['review_diagnostics']
    assert c_cr.stop == 'review_failed' and saves_cr == [174]
    assert diag_cr['final_failure']['reason'] == 'credential_error'
    assert diag_cr['calls'][0]['attempt_errors'][0]['reason'] == 'credential_error'
    assert CANARY not in json.dumps(c_cr.rounds[-1])


def test_same_pass_shrink_invocation_binding_and_unobserved_value_error(tmp_path):
    for mode in ('shrink_unseen_ok', 'shrink_unseen_fail', 'unseen_value'):
        c, actor, res, saves, _ = build_campaign()
        client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
        real_review = client.structured_review
        invocations, sent = [], []

        def _review(*args, **kw):
            invocations.append(args[0])
            if mode == 'unseen_value':
                raise ValueError(CANARY)
            if len(invocations) == 2:
                if mode == 'shrink_unseen_ok':
                    return Assessment.model_validate(make_debrief())
                raise RuntimeError(CANARY)
            return real_review(*args, **kw)

        def _req(_t, **kw):
            sent.append(1)
            if len(sent) == 1:
                return chat_tool_response(TOOL, make_debrief(evidence='a' * 321))
            raise CurlTransportError(CANARY, curl_exit_code=28)

        client.structured_review = _review
        with patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                   return_value=NS(base_url='https://example.invalid/v1', headers={})), \
                patch.object(CurlHttpTransport, 'request', _req), \
                patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
            c.complete(actor, res, {}, lambda: client)
        row = c.rounds[-1]
        st, diag = row['review_state'], row['review_diagnostics']
        assert CANARY not in json.dumps(row)
        if mode == 'unseen_value':
            assert not diag.get('calls') and 'attempts' not in st
            assert diag['final_failure']['stage'] != 'grounding_validation' and not diag['final_failure'].get('issues')
        else:
            assert len(invocations) == 2 and diag['calls'][0]['attempts'] == 2
            assert 'attempts' not in st and 'retries' not in st and '2 attempts' not in (row.get('error') or '')
            if mode == 'shrink_unseen_ok':
                assert saves == [174, 175] and st['committed'] is True
            else:
                assert saves == [174] and diag['final_failure']['reason'] != 'provider_unavailable'


@pytest.mark.parametrize(('case', 'expected_commit', 'expected_path', 'expected_reason'), [
    ('ambiguous', False, 'false_alarms[0]', 'non_candidate_false_alarm'),
    ('reverse', False, 'false_alarms[0]', 'non_candidate_false_alarm'),
    ('ambiguous_plus_design', False, 'false_alarms[0]', 'non_candidate_false_alarm'),
    ('only_design', False, 'designs[0].contact', 'non_loss_design_contact'),
    ('unique', True, None, None),
    ('duplicate', True, None, None),
])
def test_proven_grounding_rejection_reports_exact_first_rejected_field(
    tmp_path, case, expected_commit, expected_path, expected_reason,
):
    c, actor, res, saves, clip = build_campaign()
    f1 = Forecast(1, 200, 2000, 2200, .9, 1., True, source='a:1')
    f2 = Forecast(2, 200, 2000, 2300, .9, 1., True, source='b:2')
    forecasts = {'reverse': (f2, f1), 'unique': (f1,), 'duplicate': (f1, f1), 'only_design': ()}.get(case, (f1, f2))
    loss_clip = replace(make_loss_clip(clip), forecasts=forecasts)
    actor.attempt.episode.clip = lambda cancel=None: loss_clip
    body = make_debrief()
    if case != 'only_design':
        body['false_alarms'] = [200]
    if case in ('ambiguous_plus_design', 'only_design'):
        body['designs'] = [dict(
            subject='arc', method='pose', example=100, contact=300,
            object_box=dict(left=10, top=10, right=50, bottom=50), search=None, hue=None, prediction='hit',
        )]
    client = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    with patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
               return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch.object(CurlHttpTransport, 'request', lambda _t, **kw: chat_tool_response(TOOL, body)), \
            patch('src.computer_use.fast_actor.learning.campaign.report_tool_progress'):
        c.complete(actor, res, {}, lambda: client)
    row = c.rounds[-1]
    diag = row['review_diagnostics']
    if expected_commit:
        assert saves == [174, 175] and row['review_state']['committed'] is True
    else:
        assert saves == [174] and c.stop == 'review_failed'
        term = diag['final_failure']
        attempts = diag['calls'][0]['attempt_errors']
        assert len(attempts) == 4
        assert all(a['reason'] == expected_reason and a['issues'][0]['path'] == expected_path for a in [*attempts, term])
