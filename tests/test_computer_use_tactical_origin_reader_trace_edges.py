"""Offline regressions for WS handshake single-read, provenance flags, __getattr__ cleanup contract, and canonical trace strings."""
from __future__ import annotations

import gc
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch
import weakref

import pytest

from src.computer_use.fast_actor import vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.computer_use.fast_actor.structured_review import StructuredReviewExpired
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewTrace
from src.computer_use.fast_actor.vision_response import (
    VisualPreflightError, VisualRequestError, VisualResponseError, VisualStreamError,
)
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse, CurlTransportTimeout
from src.providers.openai_transport_errors import OpenAIHttpError

CANARY = 'SECRET_EDGE_BEAAE80F'
CREDS = NS(base_url='https://offline.invalid/v1', headers={'Authorization': 'Bearer ' + CANARY})
WS_CFG = dict(apiStyle='responses', responsesWebSocket=True)
HTTP_CFG = dict(apiStyle='responses', responsesWebSocket=False)
CHOICE = dict(
    recall=[], interaction=None, used_note=False, reason='observed',
    experiment=dict(
        binding=1, companion=None, earliest_ms=180, latest_ms=80, hold_ms=100,
        interrupt=True, fallback_binding=None, fallback_companion=None, fallback_hold_ms=None,
    ),
)
CONTEXT = dict(goal=CANARY, labels={1: ['combat', 'f', 'hold', CANARY, 'observed', None]}, moves=[], advice=None)
WS_OK = json.dumps(dict(
    type='response.completed',
    response=dict(status='completed', output=[dict(type='function_call', name='choose_timing_trial', arguments=json.dumps(CHOICE))]),
))
WS_BAD_ARGS = json.dumps(dict(
    type='response.completed',
    response=dict(status='completed', output=[dict(type='function_call', name='choose_timing_trial', arguments=json.dumps({**CHOICE, 'reason': ''}))]),
))
WS_INCOMPLETE = json.dumps(dict(type='response.incomplete'))
SSE_OK = 'data: ' + WS_OK + '\n\ndata: [DONE]\n\n'


def _run_tactical(client_factory, *, epoch: Event | None = None, started: float | None = None, frame_obj=None) -> tuple[dict, int]:
    ep = epoch or Event()
    actor = TacticalActor(client_factory, CANARY, NS(fast_note=None), None)
    event = dict(frame=10, policy=2, status='running')
    actor._choose(NS(frame=10, policy=2, jpeg=b'x', tag=frame_obj), ep, monotonic() if started is None else started, CONTEXT, event, ep)
    return event, len(actor.completed)


def _handshake_exc(seq: list[object]) -> tuple[OpenAIHttpError, list[int]]:
    reads = [0]

    class SeqStatusHttpError(OpenAIHttpError):
        def __init__(self) -> None:
            super().__init__(429, CANARY)
            self._ready = True

        def __getattribute__(self, name: str):
            if name == 'status_code' and object.__getattribute__(self, '__dict__').get('_ready'):
                idx = reads[0]
                reads[0] += 1
                val = seq[idx] if idx < len(seq) else seq[-1]
                if isinstance(val, Exception):
                    raise val
                return val
            return super().__getattribute__(name)

    return SeqStatusHttpError(), reads


@pytest.mark.parametrize('second', (404, LookupError('boom'), AttributeError('boom')))
def test_ws_handshake_404_reads_status_once_and_falls_back_to_http(second: object) -> None:
    exc, reads = _handshake_exc([404, second])
    http_sends = [0]

    def fake_request(_self, **_kw):
        http_sends[0] += 1
        return CurlResponse(SSE_OK, 200)

    factory = lambda: vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', side_effect=exc), \
            patch.object(CurlHttpTransport, 'request', fake_request):
        ev, published = _run_tactical(factory)
    assert reads[0] == 1 and http_sends[0] == 1 and ev['status'] == 'ready' and published == 1


@pytest.mark.parametrize('seq,expected_status', (
    ([429, 503], 429), ([503, 429], 503), ([429, AttributeError('boom')], 429), ([503, LookupError('boom')], 503),
))
def test_ws_handshake_non_upgrade_status_uses_single_first_read(seq: list[object], expected_status: int) -> None:
    exc, reads = _handshake_exc(seq)
    http_sends = [0]
    factory = lambda: vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', side_effect=exc), \
            patch.object(CurlHttpTransport, 'request', lambda _s, **_k: (http_sends.__setitem__(0, http_sends[0] + 1), CurlResponse(SSE_OK, 200))[1]):
        ev, published = _run_tactical(factory)
    assert reads[0] == 1 and http_sends[0] == 0 and published == 0
    assert ev['status'] == 'failed' and ev['error'] == f'OpenAIHttpError HTTP {expected_status}'
    assert ev['failure']['http_status'] == expected_status
    assert ev['review']['attempt_errors'][0]['http_status'] == expected_status
    assert CANARY not in json.dumps(ev)


@pytest.mark.parametrize('first_err,err_name', ((AttributeError('missing'), 'AttributeError'), (LookupError('bad'), 'LookupError')))
def test_ws_handshake_first_read_fault_preserves_http_error_without_fallback(first_err: Exception, err_name: str) -> None:
    exc, reads = _handshake_exc([first_err, 404])
    http_sends = [0]
    factory = lambda: vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', side_effect=exc), \
            patch.object(CurlHttpTransport, 'request', lambda _s, **_k: (http_sends.__setitem__(0, http_sends[0] + 1), CurlResponse(SSE_OK, 200))[1]):
        ev, published = _run_tactical(factory)
    assert reads[0] == 1 and http_sends[0] == 0 and published == 0
    assert ev['status'] == 'failed' and ev['error'] == 'OpenAIHttpError'
    assert ev['failure'] == {
        'stage': 'request', 'error_type': 'OpenAIHttpError', 'reason': 'request_error',
        'metadata_error': {'field': 'http_status', 'error_type': err_name},
    }
    assert ev['review']['attempt_errors'][0]['error_type'] == 'OpenAIHttpError'


@pytest.mark.parametrize('cls', (VisualRequestError, VisualStreamError))
def test_visual_error_ignores_failing_shadow_flags_and_preserves_rate_limited(cls: type[VisualRequestError]) -> None:
    shadow_reads = [0]

    class ShadowFault(cls):
        def __getattribute__(self, name: str):
            if name == '_has_structured_fields':
                shadow_reads[0] += 1
                raise LookupError(CANARY)
            return super().__getattribute__(name)

    exc = ShadowFault('Responses choose_timing_trial failed (HTTP 502): ' + CANARY, provider_code='rate_limit_exceeded')
    factory = lambda: vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=dict(HTTP_CFG))
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(CurlHttpTransport, 'request', side_effect=exc):
        ev, published = _run_tactical(factory)
    assert shadow_reads[0] == 0 and published == 0
    assert ev['failure'] == {'stage': 'request', 'error_type': cls.__name__, 'reason': 'rate_limited'}
    assert 'http_status' not in ev['failure'] and CANARY not in json.dumps(ev)


def test_visual_error_reason_priority_and_legacy_positive_control() -> None:
    flag_reads = [0]

    class FlagFault(VisualRequestError):
        def __getattribute__(self, name: str):
            if name in ('_reason_code_provided', '_http_status_provided'):
                flag_reads[0] += 1
                raise AttributeError(CANARY)
            return super().__getattribute__(name)

    class ReasonFault(VisualRequestError):
        def __getattribute__(self, name: str):
            if name == 'reason_code' and object.__getattribute__(self, '__dict__').get('_ready'):
                raise AttributeError(CANARY)
            return super().__getattribute__(name)

    exc1 = FlagFault('Responses choose_timing_trial failed (HTTP 502).', reason_code='provider_http_error', provider_code='invalid_function_parameters')
    exc2 = FlagFault('Responses choose_timing_trial failed (HTTP 502).', http_status=0)
    exc3 = ReasonFault('Responses choose_timing_trial rejected tool schema (invalid_function_parameters).', provider_code='invalid_function_parameters')
    exc3._ready = True
    exc4 = VisualRequestError('Responses choose_timing_trial failed (HTTP 502).')

    factory = lambda: vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=dict(HTTP_CFG))
    for exc, expected_reason, expected_status in (
        (exc1, 'provider_http_error', None), (exc2, 'request_error', None),
        (exc3, 'request_error', None), (exc4, 'provider_http_error', 502),
    ):
        with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
                patch.object(CurlHttpTransport, 'request', side_effect=exc):
            ev, _ = _run_tactical(factory)
        assert ev['failure']['reason'] == expected_reason
        assert ev['failure'].get('http_status') == expected_status
        assert CANARY not in json.dumps(ev)
    assert flag_reads[0] == 0


@pytest.mark.parametrize('mode', ('http_429', 'receive', 'invalid_4x', 'cancel', 'expire', 'valid'))
@pytest.mark.parametrize('fail_close', (False, True))
def test_getattr_forwarding_proxy_matches_declared_client_on_ws_close(mode: str, fail_close: bool) -> None:
    def run_wrapped(use_proxy: bool) -> tuple[dict, int, int, int, object]:
        inner_holder: list[vc.OpenAIResponsesFastVisionClient] = []
        close_err = RuntimeError('ws_close_' + CANARY)
        ep = Event()
        gets, calls = [0], [0]

        def open_ws(**_kw):
            if mode == 'http_429':
                raise OpenAIHttpError(429, CANARY)

            def recv(timeout: float) -> str:
                if mode == 'receive':
                    raise OSError('drop')
                if mode == 'cancel':
                    ep.set()
                    return WS_OK
                if mode == 'expire':
                    return WS_INCOMPLETE
                if mode == 'invalid_4x':
                    return WS_BAD_ARGS
                return WS_OK

            return NS(send=lambda _d: None, recv=recv, close=(lambda: (_ for _ in ()).throw(close_err)) if fail_close else (lambda: None))

        def make_client():
            real = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
            inner_holder.append(real)

            def wrapped_consume():
                calls[0] += 1
                return real.consume_close_error()

            if use_proxy:
                class Proxy:
                    def __getattr__(self, name: str):
                        if name == 'consume_close_error':
                            gets[0] += 1
                            return wrapped_consume
                        return getattr(real, name)
                return Proxy()

            class Declared:
                def structured_review(self, *a, **kw):
                    return real.structured_review(*a, **kw)
                def close(self):
                    return real.close()
                @property
                def consume_close_error(self):
                    gets[0] += 1
                    return wrapped_consume
            return Declared()

        started = monotonic() - 100.0 if mode == 'expire' else monotonic()
        with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
                patch.object(vw, 'open_responses_websocket', open_ws):
            ev, published = _run_tactical(make_client, epoch=ep, started=started)
        return ev, published, gets[0], calls[0], inner_holder[0].consume_close_error()

    ev_d, pub_d, g_d, c_d, left_d = run_wrapped(False)
    ev_p, pub_p, g_p, c_p, left_p = run_wrapped(True)
    assert g_d == g_p and c_d == c_p and g_p <= 1 and c_p <= 1
    assert left_d is None and left_p is None
    if mode in ('receive', 'expire', 'cancel'):
        assert g_p == 1 and c_p == 1
    assert pub_d == pub_p and ev_d['status'] == ev_p['status']
    assert ev_d.get('failure') == ev_p.get('failure') and ev_d.get('cleanup_error') == ev_p.get('cleanup_error')
    assert CANARY not in json.dumps(ev_p)
    if fail_close and mode == 'valid':
        assert ev_p['status'] == 'failed' and pub_p == 0 and ev_p['failure']['stage'] == 'client_close'
    elif fail_close and mode in ('receive', 'invalid_4x', 'cancel', 'expire'):
        assert ev_p['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}


@pytest.mark.parametrize('contract_kind', ('int_17', 'dict_return', 'expired_getter', 'expired_call', 'expired_return'))
@pytest.mark.parametrize('primary', ('valid', 'http_429', 'cancel', 'expire'))
def test_invalid_consume_contract_and_expired_cleanup_are_contained(contract_kind: str, primary: str) -> None:
    ep = Event()
    exp_err = StructuredReviewExpired(CANARY)

    def make_client():
        class FakeClient(vc.OpenAIResponsesFastVisionClient):
            pass

        if contract_kind == 'int_17':
            FakeClient.consume_close_error = 17  # type: ignore[assignment]
        elif contract_kind == 'dict_return':
            FakeClient.consume_close_error = lambda self: {'error': CANARY}  # type: ignore[assignment]
        elif contract_kind == 'expired_getter':
            FakeClient.consume_close_error = property(lambda self: (_ for _ in ()).throw(exp_err))  # type: ignore[assignment]
        elif contract_kind == 'expired_call':
            FakeClient.consume_close_error = lambda self: (_ for _ in ()).throw(exp_err)  # type: ignore[assignment]
        elif contract_kind == 'expired_return':
            FakeClient.consume_close_error = lambda self: exp_err  # type: ignore[assignment]
        return FakeClient(FastActorConfig(use_websocket=False), provider_config=dict(HTTP_CFG))

    def fake_http(_self, **_kw):
        if primary == 'http_429':
            return CurlResponse('{}', 429)
        if primary == 'cancel':
            ep.set()
        if primary == 'expire':
            return CurlResponse('data: {"type":"response.incomplete"}\n\n', 200)
        return CurlResponse(SSE_OK, 200)

    started = monotonic() - 100.0 if primary == 'expire' else monotonic()
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(CurlHttpTransport, 'request', fake_http):
        ev, published = _run_tactical(make_client, epoch=ep, started=started)
    assert published == 0 and CANARY not in json.dumps(ev)
    expected_err = 'TypeError' if contract_kind in ('int_17', 'dict_return') else 'UnknownError'
    if primary == 'valid':
        assert ev['status'] == 'failed' and ev.get('expiry') is None
        assert ev['failure'] == {'stage': 'client_close', 'error_type': expected_err, 'reason': 'client_close_error'}
        assert ev['review']['outcome'] == 'succeeded'
    else:
        assert ev['cleanup_error'] == {'stage': 'client_close', 'error_type': expected_err, 'reason': 'client_close_error'}
        if primary == 'http_429':
            assert ev['status'] == 'failed' and ev['failure']['http_status'] == 429
        elif primary == 'cancel':
            assert ev['status'] == 'cancelled'
        else:
            assert ev['status'] == 'obsolete' and ev['expiry']['reason'] == 'stale_timeout'


@pytest.mark.parametrize('category,kind', [
    (cat, kind) for cat in ('tool', 'request', 'preflight', 'timeout') for kind in ('plain', 'tag', 'twin')
])
def test_str_subclass_reasons_and_phases_never_retain_frames_or_leak_canary(category: str, kind: str) -> None:
    class FramePayload:
        pass

    class Tag(str):
        pass

    class Twin(str):
        def __new__(cls, raw: str, mimic: str):
            obj = super().__new__(cls, raw)
            obj._mimic = mimic
            return obj
        def __eq__(self, other):
            return other == self._mimic or super().__eq__(other)
        def __hash__(self):
            return hash(self._mimic)

    target_val, field_name = {
        'tool': ('incomplete_tool_call', 'reason'), 'request': ('rate_limited', 'reason'),
        'preflight': ('credential_error', 'reason'), 'timeout': ('stream_idle', 'timeout_phase'),
    }[category]
    holder: list[StructuredReviewTrace] = []
    frame_ref: list[weakref.ref] = []
    exc_ref: list[weakref.ref] = []

    def run_isolated() -> str:
        frame_obj = FramePayload()
        frame_ref.append(weakref.ref(frame_obj))
        calls = [0]

        def fake_http(_self, **_kw):
            _ = frame_obj
            calls[0] += 1
            if category == 'tool' and calls[0] == 2:
                return CurlResponse(SSE_OK, 200)
            token: object = target_val if kind == 'plain' else Tag(target_val) if kind == 'tag' else Twin(CANARY, target_val)
            if category == 'tool':
                e: Exception = VisualResponseError('custom ' + CANARY, reason_code=token)  # type: ignore[arg-type]
            elif category == 'request':
                e = VisualRequestError('custom ' + CANARY, reason_code=token)  # type: ignore[arg-type]
            elif category == 'preflight':
                e = VisualPreflightError('custom ' + CANARY, reason_code=token)  # type: ignore[arg-type]
            else:
                e = CurlTransportTimeout('custom ' + CANARY, phase=token)  # type: ignore[arg-type]
            if kind == 'tag':
                token.source = e  # type: ignore[attr-defined]
            exc_ref.append(weakref.ref(e))
            raise e

        orig_trace_cls = StructuredReviewTrace

        def capture_trace(*a, **kw):
            t = orig_trace_cls(*a, **kw)
            holder.append(t)
            return t

        factory = lambda: vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=dict(HTTP_CFG))
        with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
                patch.object(CurlHttpTransport, 'request', fake_http), \
                patch('src.computer_use.fast_actor.structured_review_trace.StructuredReviewTrace', capture_trace):
            ev, _ = _run_tactical(factory, frame_obj=frame_obj)
        return json.dumps(ev)

    ev_json = run_isolated()
    gc.collect()
    assert len(holder) == 1
    receipt = holder[0].to_receipt()
    assert CANARY not in ev_json and CANARY not in json.dumps(receipt)
    assert frame_ref[0]() is None and exc_ref[0]() is None
    entry = receipt['attempt_errors'][0]
    if kind == 'plain':
        assert entry[field_name] == target_val and type(entry[field_name]) is str
    elif field_name == 'timeout_phase':
        assert 'timeout_phase' not in entry
    else:
        assert type(entry[field_name]) is str and entry[field_name] != target_val
