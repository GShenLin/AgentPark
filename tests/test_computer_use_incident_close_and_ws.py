"""Offline regressions for atomic close/cancel, WS retained close errors & explicit codes, and fallback preservation."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor import vision_client, vision_ws
from src.computer_use.fast_actor.learning import incident_diagnostics
from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_review import IncidentLearner
from src.computer_use.fast_actor.learning.receipt import handoff
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_response import VisualRequestError, VisualStreamError
from src.providers.curl_types import CurlNetworkError
from src.providers.openai_transport_errors import OpenAIHttpError
from src.runtime_cancellation import raise_if_cancel_requested
from tests.test_computer_use_incident_diagnostics import SECRET, valid_incident_payload
from tests.test_computer_use_incident_learning import BAR, SIZE, sample


def _seed_clip():
    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(ep)
    return ep.incidents.ready[0]


def _verify_receipt(event: dict, tmp_path: Path) -> None:
    payload = {
        'status': 'stopped', 'summary': 'offline', 'trace': [], 'assistance': {},
        'learning': {
            'loaded': {'application': 'offline'},
            'rounds': [{'round': 1, 'status': 'stopped', 'summary': 'offline', 'incidents': [event]}],
        },
    }
    res = handoff(payload, tmp_path)
    stored = json.loads(Path(res['detail_file']).read_text(encoding='utf-8'))
    assert stored['learning']['rounds'][0]['incidents'] == [event]
    assert SECRET not in json.dumps([res, stored])


@pytest.mark.parametrize(
    ('order', 'expected'),
    [
        ('worker_between', 'cancelled'),
        ('grace_elapsed', 'cancelled'),
        ('late_error', 'cancelled'),
        ('caller_first', 'cancelled'),
        ('ready_first', 'undelivered'),
        ('failure_first', 'failed'),
    ],
)
def test_close_is_atomic_across_scheduling_orders(tmp_path: Path, order: str, expected: str):
    clip = _seed_clip()
    entered, release = threading.Event(), threading.Event()

    class Client:
        structured_review = vision_client.OpenAIResponsesFastVisionClient.structured_review
        calls = closes = 0

        def _request_function(self, *, cancel, prompt_text, **_kw):
            self.calls += 1
            entered.set()
            assert release.wait(8)
            if order == 'ready_first':
                frame = json.loads(prompt_text)['displayed_frame_ids'][-1]
                return json.dumps(valid_incident_payload(frame))
            if order in ('failure_first', 'late_error'):
                raise RuntimeError(SECRET)
            raise_if_cancel_requested(cancel)
            raise AssertionError('expected stop')

        def close(self):
            self.closes += 1

    client = Client()
    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    bank = DetectorBank()
    worker = IncidentLearner(lambda: client, threading.Event(), 'offline')
    worker.consult(ep, threading.Condition(), bank, 3, {})
    assert entered.wait(8)

    saw_locked: list[bool] = []

    def observe(frame, ev, _arg):
        if ev == 'return' and frame.f_code is threading.Event.set.__code__ and frame.f_locals.get('self') is worker.stop:
            locked = worker.lock.locked()
            saw_locked.append(locked)
            release.set()
            if not locked:
                worker._thread.join(5)

    if order in ('ready_first', 'failure_first'):
        release.set()
        worker._thread.join(8)

    prev = sys.getprofile()
    try:
        if order in ('worker_between', 'grace_elapsed', 'late_error'):
            sys.setprofile(observe)
        receipt = worker.close(grace_sec=0.01 if order == 'grace_elapsed' else 0.0)
    finally:
        sys.setprofile(prev)

    snap = json.dumps(receipt, sort_keys=True)
    release.set()
    worker._thread.join(8)
    assert not worker._thread.is_alive() and client.calls == client.closes == 1
    assert worker.active is None and json.dumps(worker.close(), sort_keys=True) == snap
    if order in ('worker_between', 'grace_elapsed', 'late_error'):
        assert saw_locked == [True]
    event, = receipt
    assert event['status'] == expected and (worker.ready is not None) == (order == 'ready_first')
    if order != 'ready_first':
        strategy = Strategy()
        worker.collect_after_play(ep, strategy)
        assert not strategy.incidents and ep.learned_through == -1 and not bank.rules
    _verify_receipt(event, tmp_path)


def test_external_lock_contention_never_leaves_processing_or_active():
    clip = _seed_clip()
    for _ in range(10):
        began, release, closed, calling = (threading.Event() for _ in range(4))

        class Client:
            structured_review = vision_client.OpenAIResponsesFastVisionClient.structured_review
            def _request_function(self, **_kw):
                began.set()
                assert release.wait(8)
                raise RuntimeError('offline')
            def close(self):
                closed.set()

        ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
        ep.incidents.ready.append(clip)
        bank = DetectorBank()
        worker = IncidentLearner(Client, threading.Event(), 'offline')
        worker.consult(ep, threading.Condition(), bank, 1, {})
        assert began.wait(8)
        receipts: list[dict] = []

        def caller():
            calling.set()
            receipts.extend(worker.close())

        with worker.lock:
            release.set()
            assert closed.wait(8)
            t = threading.Thread(target=caller)
            t.start()
            assert calling.wait(8)
            assert not worker.stop.wait(0.03)
        t.join(8)
        worker._thread.join(8)
        event, = receipts
        assert worker.active is None and event['status'] in ('cancelled', 'failed')
        assert worker.close()[0]['status'] == event['status'] and not worker.ready


@pytest.mark.parametrize(
    ('case', 'ws_payload', 'bad_close', 'expected_status', 'expected_error', 'expected_http', 'expected_close'),
    [
        ('explicit', {'status_code': 429, 'error': {'message': SECRET}}, True, 'failed', 'OpenAIHttpError http=429', 429, 'RuntimeError'),
        ('nested', {'response': {'error': {'http_status_code': 503, 'message': SECRET}}}, False, 'failed', 'OpenAIHttpError http=503', 503, None),
        ('http_alt', {'error': {'http_status': 502, 'message': SECRET}}, True, 'failed', 'OpenAIHttpError http=502', 502, 'RuntimeError'),
        ('inferred_limit', {'error': {'code': 'rate_limit_exceeded', 'message': SECRET}}, True, 'failed', 'OpenAIHttpError', None, 'RuntimeError'),
        ('inferred_overload', {'error': {'code': 'server_is_overloaded', 'message': SECRET}}, False, 'failed', 'OpenAIHttpError', None, None),
        ('string_code', {'status_code': '429', 'error': {'message': SECRET}}, True, 'failed', 'OpenAIHttpError', None, 'RuntimeError'),
        ('bool_code', {'status_code': True, 'error': {'message': SECRET}}, False, 'failed', 'OpenAIHttpError', None, None),
        ('range_code', {'status_code': 600, 'error': {'message': SECRET}}, False, 'failed', 'OpenAIHttpError', None, None),
        ('handshake', None, False, 'failed', 'OpenAIHttpError http=401', 401, None),
        ('schema', None, True, 'failed', 'ValidationError', None, 'RuntimeError'),
        ('send', None, True, 'failed', 'OpenAITransportError', None, 'RuntimeError'),
        ('cancel', None, True, 'cancelled', None, None, 'RuntimeError'),
        ('valid', None, True, 'failed', 'RuntimeError', None, None),
        ('repair', None, True, 'failed', 'RuntimeError', None, None),
        ('repair', None, False, 'undelivered', None, None, None),
    ],
)
def test_websocket_retained_close_errors_and_explicit_http_status_contract(
    monkeypatch, tmp_path: Path, case, ws_payload, bad_close, expected_status, expected_error, expected_http, expected_close
):
    clip = _seed_clip()
    source = threading.Event()

    class FakeConn:
        sends = closes = 0
        frame: int = 0

        def send(self, text):
            req = json.loads(text)
            self.sends += 1
            if self.sends == 1:
                self.frame = json.loads(req['input'][0]['content'][0]['text'])['displayed_frame_ids'][-1]
            if case == 'cancel':
                source.set()
            if case == 'send':
                raise OSError(SECRET)

        def recv(self, timeout):
            if ws_payload is not None:
                return json.dumps({'type': 'error', **ws_payload})
            obj = valid_incident_payload(self.frame)
            if case == 'schema' or (case == 'repair' and self.sends == 1):
                del obj['verify']
            return json.dumps(dict(type='response.completed', response=dict(
                status='completed', output=[dict(type='function_call', name='review_incident', arguments=json.dumps(obj))],
            )))

        def close(self):
            self.closes += 1
            if bad_close:
                raise RuntimeError(SECRET)

    conn = FakeConn()
    cfg = SimpleNamespace(provider_id='offline', model='offline', use_websocket=True, reasoning_effort=None)
    client = vision_client.OpenAIResponsesFastVisionClient(
        cfg, provider_config={'apiStyle': 'responses', 'responsesWebSocket': True},
    )
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _c: SimpleNamespace(base_url='https://offline.invalid/v1', headers={}),
    )
    monkeypatch.setattr(
        vision_ws, 'open_responses_websocket',
        lambda **kw: (_ for _ in ()).throw(OpenAIHttpError(401, SECRET)) if case == 'handshake' else conn,
    )

    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    bank = DetectorBank()
    worker = IncidentLearner(lambda: client, source, 'offline')
    worker.consult(ep, threading.Condition(), bank, 4, {})
    worker._thread.join(8)
    assert not worker._thread.is_alive()
    event, = worker.close()

    assert client.consume_close_error() is None and conn.closes == int(case != 'handshake')
    assert worker.active is None and event['status'] == expected_status and event.get('error') == expected_error
    failure = event.get('failure', {})
    assert failure.get('http_status') == expected_http
    assert event.get('close_error', failure.get('close_error')) == expected_close
    if bad_close and case in ('valid', 'repair'):
        assert failure['stage'] == 'client_close' and worker.ready is None
    _verify_receipt(event, tmp_path)


@pytest.mark.parametrize('source', ['request', 'stream', 'curl', 'ordinary', 'opaque'])
def test_post_resolution_classifier_fault_preserves_confirmed_error_type_and_codes(monkeypatch, tmp_path: Path, source: str):
    clip = _seed_clip()
    reads: list[str] = []

    class ObservedRequest(VisualRequestError):
        def __getattribute__(self, key):
            if key == 'http_status':
                reads.append(key)
                return 429 if len(reads) == 1 else 503
            return super().__getattribute__(key)

    class OpaqueError(RuntimeError):
        pass

    exc, exp_type, code_key, exp_code = {
        'request': (ObservedRequest(SECRET), 'VisualRequestError', 'http_status', 429),
        'stream': (VisualStreamError(SECRET, http_status=502), 'VisualStreamError', 'http_status', 502),
        'curl': (CurlNetworkError(SECRET, unsent=False, curl_exit_code=28), 'CurlNetworkError', 'curl_exit_code', 28),
        'ordinary': (RuntimeError(SECRET), 'RuntimeError', None, None),
        'opaque': (OpaqueError(SECRET), 'UnknownError', None, None),
    }[source]

    class Client:
        structured_review = vision_client.OpenAIResponsesFastVisionClient.structured_review
        def _request_function(self, **_kw): raise exc
        def close(self):
            if source == 'request':
                raise TypeError(SECRET)

    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    worker = IncidentLearner(Client, threading.Event(), 'offline')
    monkeypatch.setattr(
        incident_diagnostics, '_classify_non_schema_kind',
        lambda _e: (_ for _ in ()).throw(LookupError(SECRET)),
    )
    worker.consult(ep, threading.Condition(), DetectorBank(), 3, {})
    worker._thread.join(8)
    event, = worker.close()

    info = event['failure']
    assert worker.active is None and event['status'] == 'failed' and len(reads) == int(source == 'request')
    assert info['stage'] == 'review_request' and info['kind'] == 'diagnostic_error'
    assert info['error_type'] == exp_type and info['diagnostic_error'] == 'LookupError'
    assert info.get('close_error') == ('TypeError' if source == 'request' else None)
    if code_key is not None:
        assert info.get(code_key) == exp_code
    _verify_receipt(event, tmp_path)
