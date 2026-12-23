"""Offline regressions for local preflight source attribution, bounded curl codes, and SSE/WS status provenance."""
from __future__ import annotations

from contextlib import ExitStack
import io
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch

from pydantic import BaseModel, ValidationError, field_validator
from pydantic_core import PydanticCustomError
import pytest

from src import config_loader
from src.computer_use.fast_actor import vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.navigation import Navigator, PlanSnapshot
from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.computer_use.fast_actor.learning.tactics_diagnostics import (
    classify_choose_failure,
    sanitize_error_type,
)
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewTrace
from src.computer_use.fast_actor.vision_response import VisualRequestError, can_review_new_frame, transport_label
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse
from src.providers.openai_transport_errors import OpenAIHttpError

CANARY = 'OFFLINE_SECRET_SRC_PROV'
CUSTOM_ERR_TYPE = 'untrusted_local_canary'
SCHEMA_CODE = 'invalid_function_parameters'
CREDS = NS(base_url='https://offline.invalid/v1', headers={'Authorization': 'Bearer ' + CANARY})
WS_CFG = dict(apiStyle='responses', responsesWebSocket=True)
CONTEXT = dict(goal=CANARY, labels={1: ['combat', 'f', 'hold', CANARY, 'observed', None]}, moves=[], advice=None)


class _LocalBadConfigModel(BaseModel):
    value: str

    @field_validator('value')
    @classmethod
    def _reject(cls, value: str) -> str:
        raise PydanticCustomError(CUSTOM_ERR_TYPE, CANARY)


def _make_local_validation_error() -> ValidationError:
    try:
        _LocalBadConfigModel(value=CANARY)
    except ValidationError as exc:
        return exc
    raise AssertionError('Expected ValidationError')


def _run_source_case(
    kind: str,
    *,
    event_body: dict | None = None,
    config_body: str | None = None,
    config_error: Exception | None = None,
    transport_error: Exception | None = None,
    malformed: bool = False,
) -> tuple[dict, dict]:
    counts = dict(sent=0, creds=0, connect=0, close=0, load=0)
    cfg = dict(WS_CFG, apiStyle='chat_completions' if kind == 'chat' else 'responses', responsesWebSocket=kind == 'ws')
    client = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=kind == 'ws'),
        provider_config=None if config_body is not None else cfg,
    )
    epoch = Event()

    def resolve(_raw):
        counts['creds'] += 1
        return CREDS

    def fail_config():
        counts['load'] += 1
        raise config_error

    def read_config(path, *_args, **_kwargs):
        assert path == 'synthetic.json'
        counts['load'] += 1
        return io.StringIO(config_body)

    def data() -> str:
        return '{' + CANARY if malformed else json.dumps(event_body)

    class Connection:
        def send(self, _raw: str) -> None:
            counts['sent'] += 1

        def recv(self, timeout: float) -> str:
            return data()

        def close(self) -> None:
            counts['close'] += 1

    def open_ws(**_kwargs):
        counts['connect'] += 1
        return Connection()

    def request(_self, **_kwargs):
        if transport_error is not None:
            raise transport_error
        counts['sent'] += 1
        return CurlResponse(('data: ' if kind == 'sse' else '') + data(), 200)

    with ExitStack() as stack:
        stack.enter_context(patch.object(vc, 'resolve_provider_request_credentials', resolve))
        stack.enter_context(patch.object(vw, 'open_responses_websocket', open_ws))
        stack.enter_context(patch.object(CurlHttpTransport, 'request', request))
        if config_body is not None:
            stack.enter_context(patch.object(vc.ConfigLoader, '_resolve_provider_config_path', return_value='synthetic.json'))
            stack.enter_context(patch.object(config_loader, 'open', read_config, create=True))
            stack.enter_context(patch.object(
                config_loader, 'resolve_provider_credential_references',
                side_effect=AssertionError('unexpected credential resolution'),
            ))
        if config_error is not None:
            stack.enter_context(patch.object(client, '_load_provider_config', fail_config))
        actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
        event = dict(frame=2, policy=7, status='running')
        actor._choose(NS(frame=2, policy=7, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
        assert not actor.completed
    return event, counts


def test_local_config_errors_stay_in_preflight_without_retry_or_leak() -> None:
    for kwargs in (
        dict(config_body='{' + CANARY),
        dict(config_body='[]'),
        dict(config_error=_make_local_validation_error()),
    ):
        event, counts = _run_source_case('sse', **kwargs)
        encoded = json.dumps(event)
        assert counts == dict(sent=0, creds=0, connect=0, close=0, load=1)
        assert event['status'] == 'failed'
        assert event['failure'] == {
            'stage': 'request_preflight', 'error_type': 'ProviderConfigError', 'reason': 'provider_config_error',
        }
        assert event['review']['attempts'] == 1 and event['review']['retries'] == 0
        attempt = event['review']['attempt_errors'][-1]
        assert {k: v for k, v in attempt.items() if k != 'attempt'} == event['failure']
        assert CANARY not in encoded and CUSTOM_ERR_TYPE not in encoded


@pytest.mark.parametrize('kind', ('chat', 'sse', 'ws'))
def test_wire_malformed_json_stays_malformed_stream_payload(kind: str) -> None:
    event, counts = _run_source_case(kind, malformed=True)
    assert counts['sent'] == 1
    assert event['status'] == 'failed'
    assert event['failure']['stage'] == 'request'
    assert event['failure']['reason'] == 'malformed_stream_payload'
    assert CANARY not in json.dumps(event)


def test_sanitize_error_type_closed_allowlist_and_request_phase_validation_consistency() -> None:
    assert sanitize_error_type('string_too_long') == 'string_too_long'
    assert sanitize_error_type('extra_forbidden') == 'extra_forbidden'
    assert sanitize_error_type(CUSTOM_ERR_TYPE) == 'validation_error'
    assert sanitize_error_type('custom_untrusted_code') == 'validation_error'

    trace = StructuredReviewTrace(name='choose_timing_trial', max_attempts=4, last_stage='request')
    failure = classify_choose_failure(
        stage='request', exc=_make_local_validation_error(), result=None, bindings={}, trace=trace,
    )
    assert failure == {'stage': 'request', 'error_type': 'ValidationError', 'reason': 'request_error'}


def test_curl_exit_code_is_bounded_and_preserves_valid_codes() -> None:
    regular, _ = _run_source_case('sse', transport_error=CurlNetworkError(CANARY, unsent=False, curl_exit_code=28))
    assert regular['error'] == 'CurlNetworkError curl=28'
    assert regular['failure']['curl_exit_code'] == 28

    for bad_code in (10 ** 800, 10 ** 5500, -1, 1000, True):
        evt, _ = _run_source_case('sse', transport_error=CurlNetworkError(CANARY, unsent=False, curl_exit_code=bad_code))
        assert evt['status'] == 'failed'
        assert evt['error'] == 'CurlNetworkError'
        assert 'curl_exit_code' not in evt['failure']
        assert CANARY not in json.dumps(evt)
        attempt = evt['review']['attempt_errors'][-1]
        assert {k: v for k, v in attempt.items() if k != 'attempt'} == evt['failure']


def test_ws_inferred_status_preserves_recovery_but_omits_http_status_in_diagnostics() -> None:
    for code, expected_recovery_status, expected_reason in (
        ('rate_limit_exceeded', 429, 'rate_limited'),
        ('server_is_overloaded', 503, 'provider_overloaded'),
    ):
        session = vw.ResponsesWebSocketSession()

        class Conn:
            def send(self, _raw: str) -> None:
                pass

            def recv(self, timeout: float) -> str:
                return json.dumps(dict(type='error', error=dict(code=code, message=CANARY)))

            def close(self) -> None:
                pass

        with patch.object(vw, 'open_responses_websocket', return_value=Conn()):
            with pytest.raises(OpenAIHttpError) as exc_info:
                session.request_function(
                    http_url='https://offline.invalid/v1/responses', headers={}, payload={},
                    function_name='choose_timing_trial', timeout_sec=5.0, cancel=None,
                )
        assert exc_info.value.status_code == expected_recovery_status

        evt, _ = _run_source_case('ws', event_body=dict(type='error', error=dict(code=code, message=CANARY)))
        assert evt['failure']['reason'] == expected_reason
        assert 'http_status' not in evt['failure']
        assert evt['error'] == 'OpenAIHttpError'


@pytest.mark.parametrize('kind', ('sse', 'ws'))
@pytest.mark.parametrize(
    ('body', 'expected_status', 'expected_schema'),
    (
        (dict(type='error', error=dict(code='other', status_code=503, message=SCHEMA_CODE)), 503, False),
        (dict(type='error', status_code=429, error=dict(code='rate_limit_exceeded')), 429, False),
        (dict(type='error', code=SCHEMA_CODE, message=CANARY), None, True),
        (dict(type='response.failed', response=dict(error=dict(code=SCHEMA_CODE))), None, True),
        (dict(type='error', error=dict(code=SCHEMA_CODE, status_code=400)), 400, True),
        (dict(type='error', error=dict(type=SCHEMA_CODE, message=CANARY)), None, False),
        (dict(type='error', error=dict(code='other', status_code=0, message='HTTP 503')), None, False),
    ),
)
def test_sse_and_ws_event_code_and_status_provenance(
    kind: str, body: dict, expected_status: int | None, expected_schema: bool,
) -> None:
    evt, _ = _run_source_case(kind, event_body=body)
    assert evt['failure'].get('http_status') == expected_status
    assert (evt['failure']['reason'] == 'invalid_tool_schema') is expected_schema
    assert CANARY not in json.dumps(evt)


def test_explicit_visual_request_error_fields_beat_message_templates() -> None:
    evt_status, _ = _run_source_case('sse', transport_error=VisualRequestError(
        'Responses choose_timing_trial request failed (HTTP 418): ' + CANARY,
        reason_code='provider_http_error', http_status=0,
    ))
    assert evt_status['failure'] == {
        'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error',
    }
    assert evt_status['error'] == 'VisualRequestError'

    evt_schema, _ = _run_source_case('sse', transport_error=VisualRequestError(
        'Responses choose_timing_trial rejected tool schema (invalid_function_parameters).',
        reason_code='provider_http_error', http_status=0,
    ))
    assert evt_schema['failure'] == {
        'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error',
    }

    # Legacy pure-message error without explicit structured fields still parses anchored HTTP status.
    evt_legacy, _ = _run_source_case('sse', transport_error=VisualRequestError(
        'Responses choose_timing_trial request failed (HTTP 502): upstream gateway',
    ))
    assert evt_legacy['failure'] == {
        'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error', 'http_status': 502,
    }


def test_shared_transport_label_and_navigator_bound_curl_exit_codes() -> None:
    normal_err = CurlNetworkError(CANARY, unsent=False, curl_exit_code=28)
    assert transport_label(normal_err) == 'CurlNetworkError curl=28'
    assert can_review_new_frame(normal_err) is True

    for huge in (10 ** 800, 10 ** 5500):
        huge_err = CurlNetworkError(CANARY, unsent=False, curl_exit_code=huge)
        assert transport_label(huge_err) == 'CurlNetworkError'
        assert can_review_new_frame(huge_err) is False

        client = vc.OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=False), provider_config=dict(WS_CFG, responsesWebSocket=False),
        )
        epoch = Event()
        strategy = NS(prerequisites=[], incidents=[], plan=None, journeys=[], lessons=[], answers={}, atlas=None)
        nav = Navigator(lambda: client, epoch, CANARY, strategy)
        event = dict(state='pending')
        nav.active = event
        with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
                patch.object(CurlHttpTransport, 'request', side_effect=huge_err):
            nav._plan(event, monotonic(), PlanSnapshot('{}', (), None, None))
        assert event['state'] == 'failed' and nav.active is None
        assert event['error'] == 'CurlNetworkError' and CANARY not in json.dumps(event)


class _ReactiveStatusError(VisualRequestError):
    def __init__(self, mode: str) -> None:
        super().__init__(CANARY, reason_code='provider_http_error', http_status=429)
        self._mode = mode
        self.reads = 0

    def __getattribute__(self, name: str):
        if name == 'http_status':
            self.reads += 1
            if self._mode == 'broken' or (self._mode == 'once' and self.reads > 1):
                raise LookupError(CANARY)
            if self._mode == 'changing' and self.reads > 1:
                return 500 + self.reads
        return super().__getattribute__(name)


@pytest.mark.parametrize('mode', ('regular', 'broken', 'once', 'changing'))
def test_reactive_http_status_is_read_once_and_preserves_primary_error(mode: str) -> None:
    err = _ReactiveStatusError(mode)
    evt, _ = _run_source_case('sse', transport_error=err)
    encoded = json.dumps(evt)
    assert evt['status'] == 'failed' and evt['review']['outcome'] == 'failed'
    assert err.reads == 1 and CANARY not in encoded
    attempts = evt['review']['attempt_errors']
    assert len(attempts) == 1
    assert {k: v for k, v in attempts[0].items() if k != 'attempt'} == evt['failure']
    assert evt['failure']['error_type'] == 'VisualRequestError'
    if mode == 'broken':
        assert 'http_status' not in evt['failure'] and evt['error'] == 'VisualRequestError'
        assert evt['failure']['metadata_error'] == {'field': 'http_status', 'error_type': 'LookupError'}
    else:
        assert evt['failure']['http_status'] == 429 and evt['error'] == 'VisualRequestError HTTP 429'


def test_cached_request_failure_never_bleeds_into_later_stage() -> None:
    req_err = VisualRequestError('upstream', reason_code='provider_http_error', http_status=429)
    trace = StructuredReviewTrace(name='choose_timing_trial', max_attempts=4)
    trace.record_error(1, 'request', req_err, lambda a, s, e: {
        'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error', 'http_status': 429,
    })
    close_failure = classify_choose_failure(
        stage='client_close', exc=RuntimeError('close'), result=None, bindings={}, trace=trace,
    )
    assert close_failure == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}
    trace.last_stage = 'retry_prompt'
    retry_failure = classify_choose_failure(
        stage='request', exc=RuntimeError('prompt'), result=None, bindings={}, trace=trace,
    )
    assert retry_failure == {'stage': 'retry_prompt', 'error_type': 'RuntimeError', 'reason': 'retry_prompt_build_error'}


@pytest.mark.parametrize('event_type', ('error', 'response.failed'))
@pytest.mark.parametrize('kind', ('sse', 'ws'))
@pytest.mark.parametrize(
    ('code', 'status', 'expected_reason'),
    (
        ('rate_limit_exceeded', None, 'rate_limited'),
        ('server_is_overloaded', None, 'provider_overloaded'),
        ('invalid_function_parameters', 503, 'provider_http_error'),
        ('invalid_function_parameters', 400, 'invalid_tool_schema'),
        ('invalid_function_parameters', None, 'invalid_tool_schema'),
    ),
)
def test_unified_event_reason_and_conflict_policy_across_sse_and_ws(
    event_type: str, kind: str, code: str, status: int | None, expected_reason: str,
) -> None:
    err_obj: dict = {'code': code}
    if status is not None:
        err_obj['status_code'] = status
    body = {'type': 'error', 'error': err_obj} if event_type == 'error' else {
        'type': 'response.failed', 'response': {'status': 'failed', 'error': err_obj},
    }
    evt, _ = _run_source_case(kind, event_body=body)
    assert evt['failure']['reason'] == expected_reason
    assert evt['failure'].get('http_status') == status
    assert CANARY not in json.dumps(evt)
