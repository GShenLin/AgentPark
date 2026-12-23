"""Offline regression tests for debrief receipt cleanup, metadata hardening, and WS event attribution."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from src.computer_use.fast_actor.vision_response import VisualPreflightError, VisualRequestError
from src.providers.curl_types import CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAIHttpError
from src.runtime_cancellation import CancellationRequested
from tests.debrief_receipt_test_helpers import (
    CurlHttpTransport,
    CurlResponse,
    FastActorConfig,
    OpenAIResponsesFastVisionClient,
    PRIOR_PROGRESS_PLACE,
    TOOL,
    build_campaign,
    chat_tool_response,
    handoff,
    make_debrief,
)

_FA = 'src.computer_use.fast_actor.'
_MARK = 'SYNTHETIC_HARDEN_MARKER_9417'
_CRED = SimpleNamespace(base_url='https://example.invalid/v1', headers={})


class _AliasStr(str):
    def __new__(cls, alias: str):
        obj = super().__new__(cls, _MARK)
        obj._alias = alias
        return obj

    def __eq__(self, other: object) -> bool:
        return self._alias == other

    def __hash__(self) -> int:
        return hash(self._alias)


class _BadHashStr(str):
    def __hash__(self) -> int:
        raise LookupError(_MARK)


class _BadStripStr(str):
    def strip(self, *args, **kwargs):
        raise LookupError(_MARK)


class _BadStrValueError(ValueError):
    def __str__(self) -> str:
        raise LookupError(_MARK)


class _BadErrorsValidationError(ValidationError):
    def errors(self, *args, **kwargs):
        raise LookupError(_MARK)


def _has_diag_or_meta_error(obj: object) -> bool:
    if isinstance(obj, dict):
        return any(
            bool(v) and (
                k in ('metadata_errors', 'diagnostic_errors', 'client_close_error')
                or _has_diag_or_meta_error(v)
            )
            for k, v in obj.items()
        )
    return isinstance(obj, list) and any(_has_diag_or_meta_error(v) for v in obj)


def _assert_clean_handoff(campaign, res, tmp_path: Path) -> None:
    brief = handoff(
        dict(status=res.status, actor_status=res.status, summary='synthetic',
             learning=campaign.payload(), trace=[], assistance={}),
        tmp_path,
    )
    raw = Path(brief['detail_file']).read_text(encoding='utf-8')
    brief_json = json.dumps(brief)
    assert _MARK not in raw and _MARK not in brief_json and 'attempt_errors' not in brief_json


def _new_client(*, use_websocket: bool = False):
    provider_cfg = {'responsesWebSocket': True} if use_websocket else {'type': 'deepseek'}
    return OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=use_websocket), provider_config=provider_cfg)


@pytest.mark.parametrize('action', ['request', 'cancel', 'publishcancel', 'publishexpire', 'save', 'commit'])
@pytest.mark.parametrize('mode', ['getter', 'reader'])
def test_consume_close_error_faults_preserve_primary_and_post_commit(tmp_path, action, mode):
    def save_hook(_rev, snap, _saves):
        if action == 'save' and snap.number == 175:
            raise OSError(_MARK)

    campaign, actor, res, saves, _ = build_campaign(save_hook=save_hook)
    counts = dict(closed=0, read=0)

    class _FaultyCloseClient(OpenAIResponsesFastVisionClient):
        def close(self):
            counts['closed'] += 1
            super().close()

        @property
        def consume_close_error(self):
            if mode == 'getter':
                counts['read'] += 1
                raise LookupError(_MARK)
            return self._reader

        def _reader(self):
            counts['read'] += 1
            raise LookupError(_MARK)

    client = _FaultyCloseClient(FastActorConfig(use_websocket=False), provider_config={'type': 'deepseek'})
    orig_publish = campaign._publish_review

    def _wrapped_publish(row, state, report):
        if action == 'publishcancel':
            campaign.cancel.set()
        elif action == 'publishexpire':
            campaign.review_cancel.deadline = 0
        return orig_publish(row, state, report)

    campaign._publish_review = _wrapped_publish

    def _fake_request(*_a, **_kw):
        if action == 'request':
            return CurlResponse(body=json.dumps({'error': {'message': _MARK}}), status_code=429)
        if action == 'cancel':
            campaign.cancel.set()
            raise CancellationRequested(_MARK)
        return chat_tool_response(TOOL, make_debrief(evidence=_MARK if action != 'commit' else 'Clean evidence.'))

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
    ):
        campaign.complete(actor, res, {}, lambda: client)

    _, restored = campaign.memory.acquire_strategy(campaign.scene, campaign.options)
    row = campaign.rounds[-1]
    state, diag = row['review_state'], row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)

    assert counts == {'closed': 1, 'read': 1}
    assert 'uncommitted_review' not in row and PRIOR_PROGRESS_PLACE in restored.places
    if action == 'commit':
        assert campaign.stop == 'review_failed' and saves == [174, 175] and restored.number == 175
        assert state['committed'] is True and state['close_failed'] is True
        assert diag['outcome'] == 'close_failed' and diag['final_failure']['stage'] == 'client_close'
    elif action in ('cancel', 'publishcancel', 'publishexpire'):
        assert campaign.stop == ('review_expired' if action == 'publishexpire' else 'review_cancelled')
        assert saves == [174] and restored.number == 174 and state['committed'] is False
        assert 'error' not in row and diag['client_close_error']['reason'] == 'close_error_read_failed'
    else:
        assert campaign.stop == 'review_failed' and saves == [174] and restored.number == 174
        assert diag['client_close_error']['reason'] == 'close_error_read_failed'
        if action == 'request':
            assert diag['final_failure']['http_status'] == 429 and '429' in row['error']
        else:
            assert diag['final_failure']['stage'] == 'save_strategy' and diag['final_failure']['error_type'] == 'OSError'


@pytest.mark.parametrize('mode', ['attr', 'changing'])
def test_attr_error_getter_visible_and_changing_http_status_read_once(tmp_path, mode):
    campaign, actor, res, saves, _ = build_campaign()
    reads = [0]

    class _TrickyRequestError(VisualRequestError):
        @property
        def http_status(self):
            reads[0] += 1
            if mode == 'attr':
                raise AttributeError(_MARK)
            return 429 if reads[0] == 1 else 503

        @http_status.setter
        def http_status(self, value):
            self._status = value

    def _fake_request(*_a, **_kw):
        raise _TrickyRequestError(_MARK, reason_code='provider_http_error', http_status=429)

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
    ):
        campaign.complete(actor, res, {}, _new_client)

    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert saves == [174] and campaign.stop == 'review_failed'
    if mode == 'attr':
        assert _has_diag_or_meta_error(diag)
    else:
        assert reads[0] == 1 and diag['final_failure']['http_status'] == 429
        assert diag['calls'][0]['attempt_errors'][0]['http_status'] == 429 and '429' in row['error']


@pytest.mark.parametrize('case', ['reason_alias', 'reason_hash', 'preflight_alias', 'timeout_alias', 'provider_strip'])
def test_str_subclasses_cannot_spoof_enums_or_crash_classification(tmp_path, case):
    campaign, actor, res, saves, _ = build_campaign()

    def _fake_request(*_a, **_kw):
        if case == 'reason_alias':
            raise VisualRequestError(_MARK, reason_code=_AliasStr('provider_http_error'), http_status=429)
        if case == 'reason_hash':
            raise VisualRequestError(_MARK, reason_code=_BadHashStr(_MARK), http_status=429)
        if case == 'timeout_alias':
            exc = CurlTransportTimeout(_MARK, phase='first_byte')
            exc.phase = _AliasStr('first_byte')
            raise exc
        exc = OpenAIHttpError(429, _MARK)
        exc.provider_code = _BadStripStr(_MARK)
        raise exc

    cred_err = VisualPreflightError(_MARK, reason_code=_AliasStr('credential_error')) if case == 'preflight_alias' else None
    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', side_effect=cred_err, return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', _fake_request),
    ):
        campaign.complete(actor, res, {}, _new_client)

    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    final = diag['final_failure']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert saves == [174] and _has_diag_or_meta_error(diag)
    if case in ('reason_alias', 'reason_hash', 'provider_strip'):
        assert final['http_status'] == 429 and '429' in row['error']
    if case == 'timeout_alias':
        assert final['error_type'] == 'CurlTransportTimeout' and 'timeout_phase' not in final
    if case == 'preflight_alias':
        assert final['reason'] == 'request_preflight_error'


@pytest.mark.parametrize('kind', ['bad_str', 'bad_errors'])
def test_broken_publish_admission_exceptions_do_not_interrupt_cleanup(tmp_path, kind):
    campaign, actor, res, saves, _ = build_campaign()
    exc = (
        _BadStrValueError(_MARK) if kind == 'bad_str'
        else _BadErrorsValidationError.from_exception_data('Debrief', [dict(type='missing', loc=('evidence',), input=_MARK)])
    )
    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch.object(CurlHttpTransport, 'request', return_value=chat_tool_response(TOOL, make_debrief(evidence=_MARK))),
        patch(_FA + 'learning.campaign.verify_debrief_memory_admission', side_effect=exc),
    ):
        campaign.complete(actor, res, {}, _new_client)

    row = campaign.rounds[-1]
    state, diag = row['review_state'], row['review_diagnostics']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert saves == [174] and 'uncommitted_review' not in row
    assert state['generated'] is True and state['stage'] == 'publish_admission'
    assert diag['final_failure']['stage'] == 'publish_admission' and _has_diag_or_meta_error(diag)


@pytest.mark.parametrize('target,mutation', [
    ('classify_proven_grounding_issues', {'false_alarms': [200]}),
    ('classify_debrief_check_rejection', {'evidence_frame': 9999}),
])
def test_grounding_observer_faults_preserve_four_retries_and_report_diagnostic_error(tmp_path, target, mutation):
    campaign, actor, res, saves, _ = build_campaign()
    calls = [0]

    def _fake_request(*_a, **_kw):
        calls[0] += 1
        body = make_debrief(evidence=_MARK)
        body.update(mutation)
        return chat_tool_response(TOOL, body)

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
    attempt_errors = diag['calls'][0]['attempt_errors']
    assert saves == [174] and calls[0] == 4 and len(attempt_errors) == 4
    assert all(e['stage'] == 'grounding_validation' for e in attempt_errors)
    assert diag['final_failure']['stage'] == 'grounding_validation'
    assert diag['final_failure']['error_type'] == 'ValueError' and _has_diag_or_meta_error(diag)


@pytest.mark.parametrize('payload,expected_status,expected_reason', [
    ({'type': 'error', 'error': {'code': 'rate_limit_exceeded', 'message': _MARK}}, None, 'stream_error'),
    ({'type': 'error', 'error': {'code': 'server_is_overloaded', 'message': _MARK}}, None, 'stream_error'),
    ({'type': 'error', 'error': {'status': '429', 'message': _MARK}}, None, 'stream_error'),
    ({'type': 'error', 'error': {'code': 404, 'message': _MARK}}, None, 'stream_error'),
    ({'type': 'error', 'error': {'status': '500', 'http_status': 429, 'message': _MARK}}, 429, 'provider_http_error'),
    ({'type': 'error', 'error': {'code': 'invalid_function_parameters', 'message': _MARK}}, None, 'invalid_tool_schema'),
    ({'type': 'error', 'error': {'status_code': 400, 'type': 'invalid_function_parameters', 'message': _MARK}}, 400, 'provider_http_error'),
    ({'type': 'error', 'error': {'status_code': 400, 'code': 'invalid_function_parameters', 'message': _MARK}}, 400, 'invalid_tool_schema'),
])
def test_ws_event_classification_uses_explicit_fields_only(tmp_path, payload, expected_status, expected_reason):
    campaign, actor, res, saves, _ = build_campaign()
    body = json.dumps(payload)

    class _FakeWS:
        def send(self, _data):
            pass

        def recv(self, **_kw):
            return body

        def close(self):
            pass

    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch(_FA + 'vision_ws.open_responses_websocket', return_value=_FakeWS()),
    ):
        campaign.complete(actor, res, {}, lambda: _new_client(use_websocket=True))

    row = campaign.rounds[-1]
    diag = row['review_diagnostics']
    final, attempt = diag['final_failure'], diag['calls'][0]['attempt_errors'][0]
    _assert_clean_handoff(campaign, res, tmp_path)
    assert saves == [174] and final['reason'] == expected_reason and attempt['reason'] == expected_reason
    if expected_status is None:
        assert 'http_status' not in final and 'http_status' not in attempt and 'HTTP ' not in row['error']
    else:
        assert final['http_status'] == expected_status and attempt['http_status'] == expected_status
        assert str(expected_status) in row['error']


def test_ws_handshake_401_keeps_genuine_http_status(tmp_path):
    campaign, actor, res, saves, _ = build_campaign()
    with (
        patch(_FA + 'vision_client.resolve_provider_request_credentials', return_value=_CRED),
        patch(_FA + 'learning.campaign.report_tool_progress'),
        patch(_FA + 'vision_ws.open_responses_websocket', side_effect=OpenAIHttpError(401, _MARK)),
    ):
        campaign.complete(actor, res, {}, lambda: _new_client(use_websocket=True))

    row = campaign.rounds[-1]
    final = row['review_diagnostics']['final_failure']
    _assert_clean_handoff(campaign, res, tmp_path)
    assert saves == [174] and final['reason'] == 'provider_http_error' and final['http_status'] == 401
    assert '401' in row['error']
