"""Offline boundary regressions: transport contracts, closed sets, close double-faults, continuation, and receipts."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor import vision_client, vision_ws
from src.computer_use.fast_actor.learning import incident_diagnostics, incident_review
from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner, IncidentReview
from src.computer_use.fast_actor.learning.receipt import handoff
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_response import (
    VisualRequestError,
    VisualResponseError,
    VisualStreamError,
)
from src.providers.curl_types import CurlNetworkError, CurlResponse
from src.providers.openai_transport_errors import OpenAITransportError
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_incident_diagnostics import (
    SECRET,
    make_offline_client,
    run_incident_worker,
    valid_incident_payload,
)
from tests.test_computer_use_incident_learning import BAR, SIZE, sample


def _persist_and_assert_receipt(event: dict, tmp_path: Path) -> tuple[dict, dict]:
    strategy = Strategy()
    strategy.remember_incidents([event])
    if event['status'] == 'failed':
        assert not strategy.incidents
    payload = {
        'status': 'stopped', 'summary': 'Round stopped.', 'steps_executed': 1,
        'llm_turns': 1, 'elapsed_ms': 100, 'trace': [],
        'assistance': {'requests': 0, 'completed': 0, 'delivered': 0, 'discarded': 0},
        'learning': {
            'loaded': {'application': 'demo_app'},
            'rounds': [{'round': 1, 'status': 'stopped', 'summary': 'Round stopped.', 'incidents': [event]}],
        },
    }
    out = handoff(payload, tmp_path)
    stored = json.loads(Path(out['detail_file']).read_text(encoding='utf-8'))
    assert stored['learning']['rounds'][0]['incidents'] == [event]
    return out, stored


@pytest.mark.parametrize(
    ('api_style', 'case', 'expected_calls', 'expected_error', 'expected_failure'),
    [
        ('chat', 'wrong_tool_name', 4, 'VisualResponseError',
         {'stage': 'review_request', 'kind': 'response_error', 'error_type': 'VisualResponseError'}),
        ('chat', 'http_502', 1, 'VisualRequestError http=502',
         {'stage': 'review_request', 'kind': 'request_error', 'error_type': 'VisualRequestError', 'http_status': 502}),
        ('responses', 'http_502', 1, 'VisualRequestError http=502',
         {'stage': 'review_request', 'kind': 'request_error', 'error_type': 'VisualRequestError', 'http_status': 502}),
        ('responses', 'http_502_surrogate', 1, 'VisualRequestError http=502',
         {'stage': 'review_request', 'kind': 'request_error', 'error_type': 'VisualRequestError', 'http_status': 502}),
        ('responses', 'clean_stream', 1, 'VisualStreamError',
         {'stage': 'review_request', 'kind': 'stream_error', 'error_type': 'VisualStreamError'}),
        ('responses', 'curl_http_503', 1, 'CurlHttpError http=503',
         {'stage': 'review_request', 'kind': 'transport_error', 'error_type': 'CurlHttpError', 'http_status': 503}),
    ],
)
def test_real_http_client_errors_use_structured_codes_and_persist_utf8_receipt(
    monkeypatch, tmp_path: Path, api_style, case, expected_calls, expected_error, expected_failure
):
    class MemoryTransport:
        calls = 0
        last_frame: int | None = None

        def request(self, *, body, **kwargs):
            self.calls += 1
            wire = json.loads(body)
            if case == 'curl_http_503':
                CurlResponse(SECRET, 503).raise_for_status()
            if case in ('http_502', 'http_502_surrogate'):
                detail = SECRET + ('\ud800' if case == 'http_502_surrogate' else ' upstream ' * 40)
                return CurlResponse(json.dumps({'error': {'message': detail}}), 502)
            if case == 'clean_stream':
                return CurlResponse('data: [DONE]\n', 200)
            if self.last_frame is None:
                self.last_frame = json.loads(wire['messages'][1]['content'][0]['text'])['displayed_frame_ids'][-1]
            tool_call = dict(function=dict(
                name=SECRET + 'x' * 8192, arguments=json.dumps(valid_incident_payload(self.last_frame)),
            ))
            return CurlResponse(json.dumps(dict(choices=[dict(message=dict(tool_calls=[tool_call]))])), 200)

    transport = MemoryTransport()
    cfg = SimpleNamespace(provider_id='unit', model='unit', use_websocket=False, reasoning_effort=None)
    client = vision_client.OpenAIResponsesFastVisionClient(cfg, provider_config={'apiStyle': api_style})
    client._transport = transport
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://offline.invalid', headers={}),
    )

    worker, episode, bank, event = run_incident_worker(lambda: client)
    assert transport.calls == expected_calls and worker.ready is None and not bank.rules and episode.learned_through == -1
    assert event['status'] == 'failed' and event['error'] == expected_error and event['failure'] == expected_failure
    assert len(event['error']) < 64 and SECRET not in json.dumps(event)
    out, stored = _persist_and_assert_receipt(event, tmp_path)
    assert SECRET not in json.dumps(stored) and SECRET not in json.dumps(out)


def test_real_websocket_429_and_untrusted_metadata_or_dynamic_names(monkeypatch, tmp_path: Path):
    # Real WebSocket OpenAIHttpError(429) must record structured status_code=429 and request_error.
    class FakeWS:
        sent = closed = 0
        def send(self, _text): self.sent += 1
        def recv(self, *, timeout):
            return json.dumps({'type': 'error', 'status_code': 429, 'error': {'code': 'rate_limit', 'message': SECRET}})
        def close(self): self.closed += 1

    conn = FakeWS()
    cfg = SimpleNamespace(provider_id='unit', model='unit', use_websocket=True, reasoning_effort=None)
    ws_client = vision_client.OpenAIResponsesFastVisionClient(
        cfg, provider_config={'apiStyle': 'responses', 'responsesWebSocket': True},
    )
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://offline.invalid', headers={}),
    )
    monkeypatch.setattr(vision_ws, 'open_responses_websocket', lambda **kw: conn)
    _w, _ep, _b, ws_event = run_incident_worker(lambda: ws_client)
    assert conn.sent == 1 and conn.closed == 1 and SECRET not in json.dumps(ws_event)
    assert ws_event['status'] == 'failed' and ws_event['error'] == 'OpenAIHttpError http=429'
    assert ws_event['failure'] == {
        'stage': 'review_request', 'kind': 'request_error', 'error_type': 'OpenAIHttpError', 'http_status': 429,
    }
    _persist_and_assert_receipt(ws_event, tmp_path)

    # Dynamic class name, hostile curl_exit_code on non-transport, broken getter, and out-of-range curl code.
    class BrokenMeta(RuntimeError):
        @property
        def curl_exit_code(self):
            raise LookupError(SECRET)

    uncaught: list[str] = []
    monkeypatch.setattr(threading, 'excepthook', lambda arg: uncaught.append(arg.exc_type.__name__))
    bad_cases = [
        (lambda: type('DynamicLeakTag77', (RuntimeError,), {})(SECRET), 'UnknownError', 'unexpected_error', None),
        (lambda: BrokenMeta(SECRET), 'UnknownError', 'unexpected_error', None),
        (lambda: _with_attr(RuntimeError(SECRET), 'curl_exit_code', 28), 'RuntimeError', 'unexpected_error', None),
        (lambda: _with_attr(RuntimeError(SECRET), 'curl_exit_code', 10**5500), 'RuntimeError', 'unexpected_error', None),
        (lambda: CurlNetworkError(SECRET, unsent=False, curl_exit_code=10**800), 'CurlNetworkError', 'transport_error', None),
    ]
    for factory, exp_err, exp_kind, exp_curl in bad_cases:
        c, _ = make_offline_client(lambda _a, _f, _p, fn=factory: (_ for _ in ()).throw(fn()))
        w, _ep2, _b2, ev = run_incident_worker(lambda c=c: c)
        assert not uncaught and w.active is None and ev['status'] == 'failed'
        assert ev['error'] == exp_err and ev['failure']['kind'] == exp_kind
        assert ev['failure'].get('curl_exit_code') is exp_curl and len(ev['error']) < 64
        assert 'DynamicLeakTag77' not in json.dumps(ev) and SECRET not in json.dumps(ev)


def _with_attr(exc: Exception, name: str, value):
    setattr(exc, name, value)
    return exc


@pytest.mark.parametrize(
    ('exc_factory', 'expected_calls', 'expected_error', 'expected_failure'),
    [
        (lambda: VisualRequestError(SECRET, http_status=429, reason_code='provider_http_error'),
         1, 'VisualRequestError http=429',
         {'stage': 'review_request', 'kind': 'request_error', 'error_type': 'VisualRequestError', 'http_status': 429}),
        (lambda: VisualRequestError(f'Responses review_incident request failed (HTTP 502): {SECRET}', http_status=429),
         1, 'VisualRequestError http=429',
         {'stage': 'review_request', 'kind': 'request_error', 'error_type': 'VisualRequestError', 'http_status': 429}),
        # Text-only HTTP 502 without structured http_status must NOT be trusted.
        (lambda: VisualRequestError(f'Responses review_incident request failed (HTTP 502): {SECRET}'),
         1, 'VisualRequestError',
         {'stage': 'review_request', 'kind': 'request_error', 'error_type': 'VisualRequestError'}),
        (lambda: VisualResponseError(f'Expected review_incident, got {SECRET}.'),
         4, 'VisualResponseError',
         {'stage': 'review_request', 'kind': 'response_error', 'error_type': 'VisualResponseError'}),
        (lambda: VisualStreamError(f'stream dropped: {SECRET}'),
         1, 'VisualStreamError',
         {'stage': 'review_request', 'kind': 'stream_error', 'error_type': 'VisualStreamError'}),
        (lambda: CurlNetworkError(f'timeout {SECRET}', unsent=False, curl_exit_code=28),
         1, 'CurlNetworkError curl=28',
         {'stage': 'review_request', 'kind': 'transport_error', 'error_type': 'CurlNetworkError', 'curl_exit_code': 28}),
        (lambda: OpenAITransportError(f'socket closed {SECRET}'),
         1, 'OpenAITransportError',
         {'stage': 'review_request', 'kind': 'transport_error', 'error_type': 'OpenAITransportError'}),
    ],
)
def test_visual_and_transport_error_contracts_positive_and_negative_controls(
    tmp_path: Path, exc_factory, expected_calls, expected_error, expected_failure
):
    client, calls = make_offline_client(lambda _a, _f, _p: (_ for _ in ()).throw(exc_factory()))
    worker, _ep, _bank, event = run_incident_worker(lambda: client)
    assert client.closed and len(calls) == expected_calls and worker.ready is None
    assert event['status'] == 'failed' and event['error'] == expected_error and event['failure'] == expected_failure
    assert SECRET not in json.dumps(event)
    out, stored = _persist_and_assert_receipt(event, tmp_path)
    assert SECRET not in json.dumps(stored) and SECRET not in json.dumps(out)


def test_close_double_failures_preserve_primary_failure_or_cancel_and_report_valid_close(tmp_path: Path):
    def make_closing_client(mode):
        client, calls = make_offline_client(lambda _a, frames, _p: (
            (_ for _ in ()).throw(CancellationRequested()) if mode == 'cancel_close'
            else json.dumps({k: v for k, v in valid_incident_payload(frames[-1]).items() if k != 'verify'}) if mode == 'schema_close'
            else json.dumps(valid_incident_payload(frames[-1]))
        ))
        def bad_close():
            client.closed = True
            raise RuntimeError(SECRET)
        client.close = bad_close
        return client, calls

    sc, sc_calls = make_closing_client('schema_close')
    w1, _e1, _b1, ev1 = run_incident_worker(lambda: sc)
    assert len(sc_calls) == 4 and w1.ready is None and SECRET not in json.dumps(ev1)
    assert ev1['status'] == 'failed' and ev1['error'] == 'ValidationError'
    assert ev1['failure']['stage'] == 'schema_validation' and ev1['failure']['close_error'] == 'RuntimeError'
    _persist_and_assert_receipt(ev1, tmp_path)

    cc, cc_calls = make_closing_client('cancel_close')
    w2, _e2, _b2, ev2 = run_incident_worker(lambda: cc)
    assert len(cc_calls) == 1 and w2.ready is None and SECRET not in json.dumps(ev2)
    assert ev2['status'] == 'cancelled' and ev2['close_error'] == 'RuntimeError' and 'error' not in ev2

    vc, vc_calls = make_closing_client('valid_close')
    w3, _e3, _b3, ev3 = run_incident_worker(lambda: vc)
    assert len(vc_calls) == 1 and w3.ready is None and SECRET not in json.dumps(ev3)
    assert ev3['status'] == 'failed' and ev3['error'] == 'RuntimeError'
    assert ev3['failure'] == {'stage': 'client_close', 'kind': 'unexpected_error', 'error_type': 'RuntimeError'}


def test_cold_cache_schema_and_diagnostic_failures_continue_next_clip(monkeypatch, tmp_path: Path):
    incident_review._incident_review_schema.cache_clear()
    ep = Episode(SIZE, BAR, (), frozenset(), ['w', 'space'])
    sample(ep)
    sample(ep, 600)
    cond, bank = threading.Condition(), DetectorBank()
    uncaught: list[str] = []
    monkeypatch.setattr(threading, 'excepthook', lambda arg: uncaught.append(arg.exc_type.__name__))

    client, calls = make_offline_client(lambda _a, frames, _p: json.dumps(valid_incident_payload(frames[-1])))
    worker = IncidentLearner(lambda: client, threading.Event(), 'offline')
    with monkeypatch.context() as mp:
        mp.setattr(IncidentReview, 'model_json_schema', classmethod(lambda cls: (_ for _ in ()).throw(RuntimeError(SECRET))))
        worker.consult(ep, cond, bank, 0, {})
        worker._thread.join(5)
        assert worker.active is None and not uncaught and worker.events[0]['status'] == 'failed'

    worker.consult(ep, cond, bank, 1, {})
    worker._thread.join(5)
    events = worker.close()
    assert [e['status'] for e in events] == ['failed', 'undelivered'] and len(calls) == 1
    assert events[0]['error'] == 'RuntimeError' and SECRET not in json.dumps(events[0])
    _persist_and_assert_receipt(events[0], tmp_path)

    # Even if safe_exception_name itself raises, fallback stays uncaught-free and records the classifier fault.
    monkeypatch.setattr(incident_diagnostics, 'safe_exception_name', lambda _e: (_ for _ in ()).throw(LookupError(SECRET)))
    c2, _ = make_offline_client(lambda _a, _f, _p: (_ for _ in ()).throw(RuntimeError(SECRET)))
    w2, _ep2, _b2, ev2 = run_incident_worker(lambda: c2)
    assert not uncaught and w2.active is None and ev2['status'] == 'failed' and ev2['error'] == 'RuntimeError'
    assert ev2['failure']['diagnostic_error'] == 'LookupError' and SECRET not in json.dumps(ev2)


@pytest.mark.parametrize(
    ('sse_item', 'expected_code', 'expected_kind', 'expected_calls'),
    [
        ({'type': 'error', 'status_code': 429, 'error': {'message': f'{SECRET} HTTP 502'}}, 429, 'stream_error', 1),
        ({'type': 'response.failed', 'response': {'http_status': 502, 'error': {'message': SECRET}}}, 502, 'stream_error', 1),
        ({'type': 'response.failed', 'response': {'error': {'http_status_code': 503, 'message': SECRET}}}, 503, 'stream_error', 1),
        ({'type': 'response.failed', 'error': {'message': f'{SECRET} HTTP 429'}}, None, 'stream_error', 1),
        ({'type': 'response.failed', 'http_status': True, 'error': {'message': SECRET}}, None, 'stream_error', 1),
        ({'type': 'response.failed', 'status_code': 600, 'error': {'message': SECRET}}, None, 'stream_error', 1),
        ({'type': 'error', 'status_code': 400, 'error': {'message': SECRET, 'code': 'invalid_function_parameters'}}, 400, 'request_error', 1),
        ({'type': 'response.incomplete', 'error': {'message': SECRET}}, None, 'response_error', 4),
    ],
)
def test_responses_sse_stream_status_codes_preserved_and_invalid_rejected(
    monkeypatch, tmp_path: Path, sse_item, expected_code, expected_kind, expected_calls
):
    class SSETransport:
        calls = 0
        def request(self, **_kw):
            self.calls += 1
            return CurlResponse('data: ' + json.dumps(sse_item) + '\n\ndata: [DONE]\n\n', 200)

    transport = SSETransport()
    cfg = SimpleNamespace(provider_id='unit', model='unit', use_websocket=False, reasoning_effort=None)
    client = vision_client.OpenAIResponsesFastVisionClient(cfg, provider_config={'apiStyle': 'responses'})
    client._transport = transport
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _cfg: SimpleNamespace(base_url='https://offline.invalid', headers={}),
    )
    worker, ep, bank, event = run_incident_worker(lambda: client)
    assert transport.calls == expected_calls and worker.active is None and not worker.ready
    assert not bank.rules and ep.learned_through == -1 and SECRET not in json.dumps(event)
    assert event['status'] == 'failed' and event['failure']['kind'] == expected_kind
    assert event['failure'].get('http_status') == expected_code
    expected_prefix = {'stream_error': 'VisualStreamError', 'request_error': 'VisualRequestError', 'response_error': 'VisualResponseError'}[expected_kind]
    assert event['error'] == (f'{expected_prefix} http={expected_code}' if expected_code is not None else expected_prefix)
    _persist_and_assert_receipt(event, tmp_path)


def test_single_read_transport_getters_and_zero_grace_close_clears_active(tmp_path: Path):
    for proto, mode in (('http', 'changed'), ('curl', 'changed'), ('http', 'attr'), ('curl', 'attr'), ('http', 'once'), ('curl', 'once')):
        reads: list[str] = []
        target_attr = 'curl_exit_code' if proto == 'curl' else 'http_status'

        class ProbeMixin:
            def __getattribute__(self, key):
                if key == target_attr:
                    reads.append(key)
                    if mode == 'attr':
                        raise AttributeError(SECRET)
                    if mode == 'once' and len(reads) == 1:
                        raise LookupError(SECRET)
                    return (28 if len(reads) == 1 else 56) if proto == 'curl' else (429 if len(reads) == 1 else 503)
                return super().__getattribute__(key)

        class ReqSub(ProbeMixin, VisualRequestError): pass
        class CurlSub(ProbeMixin, CurlNetworkError): pass

        exc = CurlSub(SECRET, unsent=False) if proto == 'curl' else ReqSub(SECRET)
        c, calls = make_offline_client(lambda _a, _f, _p, e=exc: (_ for _ in ()).throw(e))
        w, _ep, _b, ev = run_incident_worker(lambda c=c: c)
        assert len(calls) == 1 and len(reads) == 1 and w.active is None and SECRET not in json.dumps(ev)
        if mode == 'changed':
            if proto == 'curl':
                assert ev['failure']['curl_exit_code'] == 28 and ev['error'] == 'CurlNetworkError curl=28'
            else:
                assert ev['failure']['http_status'] == 429 and ev['error'] == 'VisualRequestError http=429'
        else:
            assert ev['failure'].get('http_status') is None and ev['failure'].get('curl_exit_code') is None
            assert ev['failure']['diagnostic_error'] == ('AttributeError' if mode == 'attr' else 'LookupError')
        _persist_and_assert_receipt(ev, tmp_path)

    # Zero-grace close while in-flight keeps returned receipt cancelled & immutable and clears active after exit.
    entered, release = threading.Event(), threading.Event()
    ep = Episode(SIZE, BAR, (), frozenset(), ['w', 'space'])
    sample(ep)
    class BlockingClient:
        structured_review = vision_client.OpenAIResponsesFastVisionClient.structured_review
        closed = False
        def _request_function(self, *, cancel, **_kw):
            entered.set()
            assert release.wait(5)
            assert cancel.is_set()
            raise CancellationRequested()
        def close(self): self.closed = True

    bc = BlockingClient()
    worker, bank = IncidentLearner(lambda: bc, threading.Event(), 'offline'), DetectorBank()
    worker.consult(ep, threading.Condition(), bank, 4, {})
    assert entered.wait(5)
    receipt = worker.close()
    snapshot = json.dumps(receipt, sort_keys=True)
    release.set()
    worker._thread.join(5)
    assert not worker._thread.is_alive() and bc.closed and worker.active is None and worker.ready is None
    assert receipt[0]['status'] == 'cancelled' and json.dumps(receipt, sort_keys=True) == snapshot


@pytest.mark.parametrize('substage', ['fingerprint', 'motor_advance', 'detector_advance'])
def test_learning_stage_failures_and_retry_recovery_or_cancel(monkeypatch, tmp_path: Path, substage):
    client, calls = make_offline_client(lambda _a, frames, _p: json.dumps(valid_incident_payload(frames[-1])))
    if substage == 'fingerprint':
        monkeypatch.setattr(incident_review, 'fingerprint', lambda _c: (_ for _ in ()).throw(RuntimeError(SECRET)))
    elif substage == 'motor_advance':
        from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
        monkeypatch.setattr(MotorMemory, 'advance', lambda self, *a, **k: IncidentReview.model_validate_json('{}'))
    else:
        monkeypatch.setattr(DetectorBank, 'advance', lambda self, *a, **k: (_ for _ in ()).throw(RuntimeError(SECRET)))

    worker, episode, bank, event = run_incident_worker(lambda: client)
    assert client.closed and len(calls) == 1 and worker.ready is None and not bank.rules and episode.learned_through == -1
    assert event['status'] == 'failed' and not {'lesson', 'motor', 'changes', 'source'} & set(event)
    exp_err = 'ValidationError' if substage == 'motor_advance' else 'RuntimeError'
    assert event['error'] == exp_err and SECRET not in json.dumps(event)
    assert event['failure'] == {'stage': 'learning', 'substage': substage, 'kind': 'learning_error', 'error_type': exp_err}
    _persist_and_assert_receipt(event, tmp_path)

    if substage == 'detector_advance':
        monkeypatch.undo()
        rec_client, rec_calls = make_offline_client(lambda a, frames, _p: json.dumps(
            {k: v for k, v in valid_incident_payload(frames[-1]).items() if not (a == 0 and k == 'verify')}
        ))
        rw, rep, _rb, rev = run_incident_worker(lambda: rec_client)
        assert len(rec_calls) == 2 and rev['status'] == 'undelivered' and 'lesson' in rev and 'failure' not in rev
        strat = Strategy()
        rw.collect_after_play(rep, strat)
        assert rev['status'] == 'post_play' and len(strat.incidents) == 1
