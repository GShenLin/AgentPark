"""Offline tests for Navigator close cleanup, cancellation-during-close, and single-read curl classification."""
from __future__ import annotations

import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client as vc
from src.computer_use.fast_actor import vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning import navigation as navlib
from src.computer_use.fast_actor.learning.navigation import Navigator, PlanSnapshot
from src.computer_use.fast_actor.learning.route_probes import extract_probe_evidence
from src.computer_use.fast_actor.vision_response import (
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
    can_review_new_frame,
    classify_transport_failure,
    transport_label,
)
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError

_CANARY = 'SECRET-CANARY-DO-NOT-ECHO'
_CFG = {'type': 'openai', 'responsesWebSocket': True, 'authMode': 'api_key'}
_CREDS = NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'})
_COURSE = dict(status='on_course', objective='advance', verify='doorway', evidence='corridor')


def _empty_strategy():
    return NS(
        prerequisites=[], incidents=[], plan=None, journeys=[], lessons=[], answers={},
        atlas=NS(images=lambda: []),
    )


@pytest.mark.parametrize('case', ['question', 'check', 'valid_question', 'valid_check', 'cancel_close'])
@pytest.mark.parametrize('fail_close', [False, True])
@pytest.mark.parametrize('repair', [False, True])
@pytest.mark.parametrize('ambient', [False, True])
def test_navigator_plan_separates_primary_outcome_from_ws_close_and_guards_cancel_during_close(
    case, fail_close, repair, ambient,
):
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=_CFG)
    epoch, handled = Event(), []
    data = dict(_COURSE)
    catalog = evidence = None
    if case in ('question', 'valid_question'):
        data['public_question'] = 2 if case == 'question' else 1
        catalog = {1: 'Topic'}
    if case in ('check', 'valid_check'):
        evidence = extract_probe_evidence(dict(
            open_probe=dict(source=1, delivered=2, question='Test?'),
            probe_results=[],
        ))
        data['check'] = dict(outcome='inconclusive', view=3 if case == 'check' else None, reason='Unknown')
    snap = PlanSnapshot('{}', (), evidence, catalog)
    counts = dict(sent=0, closed=0)

    class Socket:
        def send(self, payload):
            counts['sent'] += 1
            assert json.loads(payload)['tools'][0]['name'] == 'plan_course'

        def recv(self, timeout):
            obj = {} if repair and counts['sent'] == 1 else data
            fn = dict(type='function_call', name='plan_course', arguments=json.dumps(obj))
            return json.dumps(dict(type='response.completed', response=dict(status='completed', output=[fn])))

        def close(self):
            counts['closed'] += 1
            if case == 'cancel_close':
                epoch.set()
            if fail_close:
                raise RuntimeError(_CANARY)

    nav = Navigator(lambda: client, epoch, _CANARY, _empty_strategy(), research=handled.append)
    initial = dict(source=3, state='pending')
    nav.active = initial
    nav.events.append(initial)
    nav.next_review = 6

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=_CREDS), \
         patch.object(vw, 'open_responses_websocket', return_value=Socket()), \
         patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')), \
         patch.object(navlib, 'Thread') as workers:
        if ambient:
            try:
                raise LookupError('unrelated ambient error')
            except LookupError:
                nav._plan(initial, monotonic(), snap)
        else:
            nav._plan(initial, monotonic(), snap)

        assert _CANARY not in json.dumps(initial)
        assert nav.active is None
        assert counts == dict(sent=1 + int(repair), closed=1)
        assert client.last_structured_review.outcome == ('repaired' if repair else 'succeeded')

        if case in ('question', 'check'):
            assert initial['state'] == 'failed' and initial['retryable'] is True
            assert nav.error is None and nav.ready is None
            if case == 'question':
                assert initial['error'] == 'Planner selected an unknown public research index.'
            else:
                assert 'unknown or pre-delivery' in initial['error']
            if fail_close:
                assert initial['cleanup_error'] == dict(
                    stage='client_close', reason='client_close_failed', error_type='RuntimeError',
                )
            else:
                assert 'cleanup_error' not in initial
            nav.consult(6, [], [])
            assert workers.return_value.start.call_count == 1
            assert not handled
        elif case == 'cancel_close':
            assert initial['state'] == 'cancelled'
            assert nav.ready is None and nav.error is None
            if fail_close:
                assert initial['cleanup_error'] == dict(
                    stage='client_close', reason='client_close_failed', error_type='RuntimeError',
                )
            else:
                assert 'cleanup_error' not in initial
        else:
            if fail_close:
                assert nav.ready is None
                assert initial['state'] == 'failed' and initial['retryable'] is False
                assert initial['error'] == 'RuntimeError'
                assert initial['cleanup_error'] == dict(
                    stage='client_close', reason='client_close_failed', error_type='RuntimeError',
                )
            else:
                assert nav.ready is not None and initial['state'] == 'ready'
                assert 'cleanup_error' not in initial


@pytest.mark.parametrize('close_mode', ['deferred_error', 'getter_attr_error', 'call_lookup_error'])
@pytest.mark.parametrize('primary_valid', [True, False])
def test_navigator_handles_optional_consume_close_error_once_without_publishing_or_losing_retryability(
    close_mode, primary_valid,
):
    counts = dict(closed=0, consumed=0)
    catalog = {1: 'Topic'}
    snap = PlanSnapshot('{}', (), None, catalog)

    class DeferredCloseClient:
        def structured_review(self, name, schema, *a, **kw):
            return schema(public_question=1 if primary_valid else 9, **_COURSE)

        def close(self):
            counts['closed'] += 1

        if close_mode == 'getter_attr_error':
            @property
            def consume_close_error(self):
                counts['consumed'] += 1
                raise AttributeError(_CANARY)
        else:
            def consume_close_error(self):
                counts['consumed'] += 1
                if close_mode == 'deferred_error':
                    return RuntimeError(_CANARY)
                raise LookupError(_CANARY)

    nav = Navigator(DeferredCloseClient, Event(), 'goal', _empty_strategy(), research=lambda q: None)
    ev = dict(source=1, state='pending')
    nav.active = ev
    nav.events.append(ev)
    nav._plan(ev, monotonic(), snap)

    assert counts == dict(closed=1, consumed=1)
    assert nav.active is None and nav.ready is None
    assert _CANARY not in json.dumps(ev)
    expected_reason = 'client_close_failed' if close_mode == 'deferred_error' else 'close_error_read_failed'
    expected_type = {'deferred_error': 'RuntimeError', 'getter_attr_error': 'AttributeError',
                     'call_lookup_error': 'LookupError'}[close_mode]
    assert ev['cleanup_error'] == dict(stage='client_close', reason=expected_reason, error_type=expected_type)
    if primary_valid:
        assert ev['state'] == 'failed' and ev['retryable'] is False and nav.error is not None
    else:
        assert ev['state'] == 'failed' and ev['retryable'] is True and nav.error is None
        assert ev['error'] == 'Planner selected an unknown public research index.'


class _VaryingCurl(CurlNetworkError):
    def __init__(self, first, other):
        super().__init__(_CANARY, unsent=False, curl_exit_code=first)
        self.other = other
        self.reads = 0

    def __getattribute__(self, name):
        if name == 'curl_exit_code':
            self.reads += 1
            if self.reads > 1:
                if self.other == 'fault':
                    raise LookupError(_CANARY)
                return self.other
        return super().__getattribute__(name)


@pytest.mark.parametrize('first,other,expected_retryable', [
    (28, 28, True),
    (28, 3, True),
    (3, 28, False),
    (28, 'fault', True),
])
def test_navigator_reads_curl_exit_code_once_for_label_and_retryability(first, other, expected_retryable):
    err = _VaryingCurl(first, other)

    class FailingClient:
        def structured_review(self, *a, **kw):
            raise err

        def close(self):
            pass

    nav = Navigator(FailingClient, Event(), 'goal', _empty_strategy())
    ev = dict(source=1, state='pending')
    nav.active = ev
    nav.events.append(ev)
    nav._plan(ev, monotonic(), PlanSnapshot('{}', (), None, None))

    assert err.reads == 1
    assert ev['state'] == 'failed'
    assert ev['error'] == f'_VaryingCurl curl={first}'
    assert ev['retryable'] is expected_retryable
    assert _CANARY not in json.dumps(ev)


def test_classify_transport_failure_preserves_public_single_item_contracts_and_bounds():
    ok_28 = CurlNetworkError(_CANARY, unsent=False, curl_exit_code=28)
    assert classify_transport_failure(ok_28) == ('CurlNetworkError curl=28', True)
    assert transport_label(ok_28) == 'CurlNetworkError curl=28' and can_review_new_frame(ok_28) is True

    huge = CurlNetworkError(_CANARY, unsent=False, curl_exit_code=10**20)
    assert classify_transport_failure(huge) == ('CurlNetworkError', False)
    assert transport_label(huge) == 'CurlNetworkError' and can_review_new_frame(huge) is False

    stream_err = VisualStreamError('Responses plan_course stream broke.')
    assert classify_transport_failure(stream_err) == ('Responses plan_course stream broke.', True)

    req_err = VisualRequestError('Responses plan_course failed (HTTP 429).', reason_code='provider_http_error', http_status=429)
    assert classify_transport_failure(req_err) == ('Responses plan_course failed (HTTP 429).', False)

    resp_err = VisualResponseError('Missing tool call.', reason_code='wrong_or_missing_tool_call')
    assert classify_transport_failure(resp_err) == ('Missing tool call.', False)

    base_oai = OpenAITransportError('socket reset')
    assert classify_transport_failure(base_oai) == ('OpenAITransportError', True)

    http_oai = OpenAIHttpError(500, 'server error')
    assert classify_transport_failure(http_oai) == ('OpenAIHttpError', False)


@pytest.mark.parametrize('close_mode', ['direct', 'deferred', 'getter_fault', 'call_fault'])
@pytest.mark.parametrize('primary_kind', ['valid', 'invalid_question', 'cancelled'])
def test_dynamic_cleanup_exception_class_names_never_leak_into_cleanup_error_event_or_nav_error(
    close_mode, primary_kind,
):
    dyn_name = 'PRIVATE_TYPE_' + ('Z' * 900)
    dyn_base = {'direct': RuntimeError, 'deferred': RuntimeError,
                'getter_fault': AttributeError, 'call_fault': LookupError}[close_mode]
    DynError = type(dyn_name, (dyn_base,), {})
    epoch = Event()
    catalog = {1: 'Topic'}
    snap = PlanSnapshot('{}', (), None, catalog)

    class DynamicCloseClient:
        def structured_review(self, name, schema, *a, **kw):
            if primary_kind == 'cancelled':
                epoch.set()
            return schema(public_question=1 if primary_kind != 'invalid_question' else 9, **_COURSE)

        def close(self):
            if close_mode == 'direct':
                raise DynError(_CANARY)

        if close_mode == 'getter_fault':
            @property
            def consume_close_error(self):
                raise DynError(_CANARY)
        elif close_mode in ('deferred', 'call_fault'):
            def consume_close_error(self):
                if close_mode == 'deferred':
                    return DynError(_CANARY)
                raise DynError(_CANARY)

    nav = Navigator(DynamicCloseClient, epoch, 'goal', _empty_strategy(), research=lambda q: None)
    ev = dict(source=1, state='pending')
    nav.active = ev
    nav.events.append(ev)
    nav._plan(ev, monotonic(), snap)

    serialized = json.dumps(ev, ensure_ascii=False)
    assert 'PRIVATE_TYPE_' not in serialized and 'ZZZZ' not in serialized and _CANARY not in serialized
    assert nav.error is None or ('PRIVATE_TYPE_' not in nav.error and _CANARY not in nav.error)
    assert nav.active is None and nav.ready is None
    expected_reason = 'client_close_failed' if close_mode in ('direct', 'deferred') else 'close_error_read_failed'
    assert ev['cleanup_error'] == dict(stage='client_close', reason=expected_reason, error_type='UnknownError')
    if primary_kind == 'valid':
        assert ev['state'] == 'failed' and ev['retryable'] is False
        assert ev['error'] == ('UnknownError' if expected_reason == 'client_close_failed'
                               else 'close_error_read_failed: UnknownError')
        assert nav.error == ev['error']
    elif primary_kind == 'invalid_question':
        assert ev['state'] == 'failed' and ev['retryable'] is True and nav.error is None
        assert ev['error'] == 'Planner selected an unknown public research index.'
    else:
        assert ev['state'] == 'cancelled' and nav.error is None

