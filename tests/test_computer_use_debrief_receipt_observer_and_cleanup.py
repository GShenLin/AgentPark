"""Offline regression tests for observer isolation, cleanup __bool__/ordering, and WS/SSE parity."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.structured_review_trace import StructuredReviewTrace
from src.providers.openai_transport_errors import OpenAITransportError
from src.runtime_cancellation import CancellationRequested
from tests.debrief_receipt_test_helpers import (
    CurlHttpTransport, CurlResponse, FastActorConfig, OpenAIResponsesFastVisionClient,
    PRIOR_PROGRESS_PLACE, TOOL, build_campaign, chat_tool_response, handoff, make_debrief,
)

_FA = 'src.computer_use.fast_actor.'
_MARK = 'SYNTHETIC_OBS_CLEANUP_95EE'
_CRED = SimpleNamespace(base_url='https://example.invalid/v1', headers={})


def _new_client(*, responses_ws: bool | None = None):
    if responses_ws is None:
        return OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    return OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=responses_ws), provider_config={'responsesWebSocket': responses_ws},
    )


def _assert_clean_handoff(campaign, res, tmp_path: Path) -> None:
    brief = handoff(
        dict(status=res.status, actor_status=res.status, summary='synthetic',
             learning=campaign.payload(), trace=[], assistance={}),
        tmp_path,
    )
    raw = Path(brief['detail_file']).read_text(encoding='utf-8')
    brief_json = json.dumps(brief)
    assert _MARK not in raw and _MARK not in brief_json and 'attempt_errors' not in brief_json


@pytest.mark.parametrize('kind', ['alarm', 'frame', 'repair', 'mixed'])
def test_bound_issue_dicts_fault_never_aborts_retries_or_loses_exact_path(tmp_path, kind):
    campaign, actor, res, saves, _ = build_campaign()
    counts = dict(requests=0, faults=0)

    def _faulty_bound(*_a, **_kw):
        counts['faults'] += 1
        raise LookupError(_MARK)

    def _fake_request(*_a, **_kw):
        counts['requests'] += 1
        idx = counts['requests']
        if kind == 'mixed' and idx > 1:
            return CurlResponse(body=json.dumps({'error': {'message': _MARK}}), status_code=429)
        data = make_debrief()
        if kind in ('alarm', 'mixed') or (kind == 'repair' and idx == 1):
            data.update(false_alarms=[200], evidence=_MARK)
        elif kind == 'frame':
            data.update(evidence_frame=9999, evidence=_MARK)
        return chat_tool_response(TOOL, data)

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
        patch(_FA + 'learning.review_grounding_classify.bound_issue_dicts', side_effect=_faulty_bound),
    ):
        campaign.complete(actor, res, {}, _new_client)

    _, restored = campaign.memory.acquire_strategy(campaign.scene, campaign.options)
    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert PRIOR_PROGRESS_PLACE in restored.places and 'uncommitted_review' not in row and diag.get('diagnostic_errors')
    if kind == 'repair':
        assert counts == {'requests': 2, 'faults': 1} and campaign.stop == 'round_budget'
        assert saves == [174, 175] and restored.number == 175
    elif kind == 'mixed':
        assert counts == {'requests': 2, 'faults': 1} and campaign.stop == 'review_failed'
        assert saves == [174] and diag['final_failure']['http_status'] == 429
    else:
        expected_path = 'evidence_frame' if kind == 'frame' else 'false_alarms[0]'
        assert counts == {'requests': 4, 'faults': 4} and campaign.stop == 'review_failed' and saves == [174]
        assert diag['final_failure']['stage'] == 'grounding_validation'
        assert diag['final_failure']['issues'][0]['path'] == expected_path


@pytest.mark.parametrize('kind,target', [
    ('alarm', 'classify_proven_grounding_issues'),
    ('frame', 'classify_debrief_check_rejection'),
])
def test_classifier_fault_preserves_exact_rejection_path(tmp_path, kind, target):
    campaign, actor, res, saves, _ = build_campaign()
    requests = [0]

    def _fake_request(*_a, **_kw):
        requests[0] += 1
        data = make_debrief(evidence=_MARK)
        data.update({'false_alarms': [200]} if kind == 'alarm' else {'evidence_frame': 9999})
        return chat_tool_response(TOOL, data)

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
        patch(_FA + 'learning.review_diagnostics.' + target, side_effect=LookupError(_MARK)),
    ):
        campaign.complete(actor, res, {}, _new_client)

    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)
    expected_path = 'false_alarms[0]' if kind == 'alarm' else 'evidence_frame'
    assert requests[0] == 4 and saves == [174] and diag.get('diagnostic_errors')
    assert diag['final_failure']['issues'][0]['path'] == expected_path


@pytest.mark.parametrize('kind', ['success', 'corrected', 'cancel', 'request', 'invalid'])
def test_trace_to_receipt_failure_never_rewrites_primary_outcome(tmp_path, kind):
    campaign, actor, res, saves, _ = build_campaign()
    requests = [0]

    def _fake_request(*_a, **_kw):
        requests[0] += 1
        if kind == 'request':
            return CurlResponse(body=json.dumps({'error': {'message': _MARK}}), status_code=429)
        if kind == 'cancel':
            campaign.cancel.set()
            raise CancellationRequested(_MARK)
        data = make_debrief()
        if kind == 'invalid' or (kind == 'corrected' and requests[0] == 1):
            data.pop('evidence')
        return chat_tool_response(TOOL, data)

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
        patch.object(StructuredReviewTrace, 'to_receipt', side_effect=LookupError(_MARK)),
    ):
        campaign.complete(actor, res, {}, _new_client)

    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert diag.get('diagnostic_errors')
    if kind in ('success', 'corrected'):
        assert campaign.stop == 'round_budget' and saves == [174, 175] and 'review' in row
    elif kind == 'cancel':
        assert campaign.stop == 'review_cancelled' and saves == [174]
    elif kind == 'request':
        assert campaign.stop == 'review_failed' and diag['final_failure']['http_status'] == 429
    else:
        assert campaign.stop == 'review_failed' and diag['final_failure']['error_type'] == 'ValidationError'


@pytest.mark.parametrize('mode', ['raises', 'huge', 'large', 'non_sequence_errors'])
def test_validation_error_count_not_read_and_non_sequence_errors_isolated(tmp_path, mode):
    campaign, actor, res, saves, _ = build_campaign()
    count_reads = [0]

    class _AdversarialValidationError(ValidationError):
        def error_count(self):
            count_reads[0] += 1
            if mode == 'raises':
                raise LookupError(_MARK)
            return 10**5500 if mode == 'huge' else 10**800

        def errors(self, *args, **kwargs):
            return 'not-a-sequence' if mode == 'non_sequence_errors' else super().errors(*args, **kwargs)

    err = _AdversarialValidationError.from_exception_data(
        'Debrief', [dict(type='missing', loc=('evidence',), input=_MARK)],
    )
    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', return_value=chat_tool_response(TOOL, make_debrief(evidence=_MARK))),
        patch(_FA + 'learning.campaign.verify_debrief_memory_admission', side_effect=err),
    ):
        campaign.complete(actor, res, {}, _new_client)

    row = campaign.rounds[-1]
    final = row['review_diagnostics']['final_failure']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert count_reads[0] == 0 and saves == [174] and 'uncommitted_review' not in row
    assert final['stage'] == 'publish_admission' and final['error_type'] == 'ValidationError'
    assert final.get('diagnostic_errors') if mode == 'non_sequence_errors' else final['error_count'] == 1


@pytest.mark.parametrize('action', ['request', 'save', 'cancel', 'expire', 'commit'])
@pytest.mark.parametrize('mode', ['direct', 'stored'])
@pytest.mark.parametrize('bool_behavior', ['false', 'raises'])
def test_cleanup_never_invokes_exception_bool(tmp_path, action, mode, bool_behavior):
    def save_hook(_rev, snap, _saves):
        if snap.number == 175 and action == 'save':
            raise OSError(_MARK)

    campaign, actor, res, saves, _ = build_campaign(save_hook=save_hook)
    counts = dict(close=0, read=0, truth=0)

    class _WeirdCloseError(OpenAITransportError):
        def __bool__(self):
            counts['truth'] += 1
            if bool_behavior == 'raises':
                raise LookupError(_MARK)
            return False

    trouble = _WeirdCloseError(_MARK)

    class _OneShotClient(OpenAIResponsesFastVisionClient):
        pending = None

        def close(self):
            counts['close'] += 1
            super().close()
            if mode == 'direct':
                raise trouble
            self.pending = trouble

        def consume_close_error(self):
            counts['read'] += 1
            exc, self.pending = self.pending, None
            return exc

    client = _OneShotClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    orig_publish = campaign._publish_review

    def _publish_hook(*args):
        if action == 'expire':
            campaign.review_cancel.deadline = 0
        return orig_publish(*args)

    campaign._publish_review = _publish_hook

    def _fake_request(*_a, **_kw):
        if action == 'request':
            return CurlResponse(body=json.dumps({'error': {'message': _MARK}}), status_code=429)
        if action == 'cancel':
            campaign.cancel.set()
            raise CancellationRequested(_MARK)
        return chat_tool_response(TOOL, make_debrief() if action == 'commit' else make_debrief(evidence=_MARK))

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
    ):
        campaign.complete(actor, res, {}, lambda: client)

    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert counts['truth'] == 0 and counts['close'] == 1 and client.pending is None
    if mode == 'stored':
        assert counts['read'] == 1
    if action == 'commit':
        assert campaign.stop == 'review_failed' and saves == [174, 175]
        assert diag['outcome'] == 'close_failed' and diag['final_failure']['stage'] == 'client_close'
        assert diag['final_failure']['error_type'] == 'OpenAITransportError'
    else:
        assert diag['client_close_error']['error_type'] == 'OpenAITransportError'
        expected_stop = {'cancel': 'review_cancelled', 'expire': 'review_expired'}.get(action, 'review_failed')
        assert campaign.stop == expected_stop and saves == [174]


@pytest.mark.parametrize('action,when,expected_stop', [
    ('interrupted', 'close', 'review_interrupted'),
    ('interrupted', 'reader', 'review_interrupted'),
    ('interrupted', 'guard', 'review_interrupted'),
    ('factory', 'guard', 'review_interrupted'),
    ('expire', 'close', 'review_expired'),
    ('expire', 'reader', 'review_expired'),
    ('expire', 'guard', 'review_expired'),
])
def test_interruption_reason_captured_before_late_cleanup_or_guard_events(tmp_path, action, when, expected_stop):
    campaign, actor, res, saves, _ = build_campaign()
    counts = dict(close=0, read=0, late=0)

    def _trigger_late(point: str):
        if when != point:
            return
        counts['late'] += 1
        if action == 'expire':
            campaign.cancel.set()
        else:
            campaign.review_cancel.deadline = 0

    @contextmanager
    def _guard(*_a, **_kw):
        try:
            yield
        finally:
            _trigger_late('guard')

    actor.human_guard.session = _guard

    class _Client(OpenAIResponsesFastVisionClient):
        def close(self):
            counts['close'] += 1
            super().close()
            _trigger_late('close')

        def consume_close_error(self):
            counts['read'] += 1
            _trigger_late('reader')
            if when == 'reader':
                raise LookupError(_MARK)
            return None

    client = _Client(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    orig_publish = campaign._publish_review

    def _publish_hook(*args):
        if action == 'expire':
            campaign.review_cancel.deadline = 0
        return orig_publish(*args)

    campaign._publish_review = _publish_hook

    def _factory():
        if action == 'factory':
            raise CancellationRequested(_MARK)
        return client

    def _fake_request(*_a, **_kw):
        if action == 'interrupted':
            raise CancellationRequested(_MARK)
        return chat_tool_response(TOOL, make_debrief(evidence=_MARK))

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
    ):
        campaign.complete(actor, res, {}, _factory)

    row = campaign.rounds[-1]
    _assert_clean_handoff(campaign, res, tmp_path)
    assert campaign.stop == expected_stop and row['review_state']['interruption'] == expected_stop
    assert counts['late'] == 1 and counts['close'] == (0 if action == 'factory' else 1) and saves == [174]
    if action == 'expire':
        assert campaign.cancel.is_set() is True


@pytest.mark.parametrize('status,expected_reason', [
    (None, 'invalid_tool_schema'),
    (400, 'invalid_tool_schema'),
    (401, 'provider_http_error'),
    (429, 'provider_http_error'),
    (503, 'provider_http_error'),
])
def test_ws_and_sse_agree_when_schema_code_conflicts_with_http_status(tmp_path, status, expected_reason):
    err = {'code': 'invalid_function_parameters', 'message': _MARK}
    if status is not None:
        err['status_code'] = status
    body = json.dumps({'type': 'error', 'error': err})

    reasons = {}
    for route in ('sse', 'ws'):
        campaign, actor, res, saves, _ = build_campaign()
        is_ws = route == 'ws'

        class _FakeWS:
            def send(self, _data): pass
            def recv(self, **_kw): return body
            def close(self): pass

        with (
            patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
            patch(_FA + 'learning.campaign.report_tool_progress'),
            patch(_FA + 'vision_ws.open_responses_websocket', return_value=_FakeWS()),
            patch.object(CurlHttpTransport, 'request', return_value=CurlResponse(body=f'data: {body}\n\n', status_code=200)),
        ):
            campaign.complete(actor, res, {}, lambda is_ws=is_ws: _new_client(responses_ws=is_ws))

        final = campaign.rounds[-1]['review_diagnostics']['final_failure']
        _assert_clean_handoff(campaign, res, tmp_path / route)
        assert saves == [174] and final['reason'] == expected_reason
        assert ('http_status' not in final) if status is None else (final['http_status'] == status)
        reasons[route] = final['reason']
    assert reasons['ws'] == reasons['sse'] == expected_reason
