"""Offline regressions for publish-lock cancellation, WS cancel windows, and optional attribute access boundaries."""
from __future__ import annotations

import json
import linecache
from pathlib import Path
import sys
import threading
from time import monotonic
from types import SimpleNamespace

import pytest

from src.computer_use.fast_actor import vision_client, vision_ws
from src.computer_use.fast_actor.learning import incident_review as ir
from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.receipt import handoff
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_response import VisualRequestError
from src.providers.openai_transport_errors import OpenAIHttpError
from src.runtime_cancellation import CancellationRequested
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
    brief = handoff(payload, tmp_path)
    stored = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert stored['learning']['rounds'][0]['incidents'] == [event]
    assert SECRET not in json.dumps([brief, stored])


class _OfflineBaseClient(vision_client.OpenAIResponsesFastVisionClient):
    calls = closed = 0

    def __init__(self):
        super().__init__(SimpleNamespace(provider_id='offline'), provider_config={})

    def close(self):
        self.closed += 1


@pytest.mark.parametrize(
    ('order', 'expected_status', 'expect_ready', 'expected_collected'),
    [
        ('cancel_waiting', 'cancelled', False, 0),
        ('normal_waiting', 'undelivered', True, 1),
        ('done_first', 'undelivered', True, 1),
        ('failed_first', 'failed', False, 0),
        ('failed_waiting_cancel', 'failed', False, 0),
    ],
)
def test_publish_lock_checks_combined_cancel_before_publishing_ready(
    tmp_path: Path, order: str, expected_status: str, expect_ready: bool, expected_collected: int,
):
    clip = _seed_clip()
    source, entered, release, closed = (threading.Event() for _ in range(4))

    class Client(_OfflineBaseClient):
        def _request_function(self, *, prompt_text, **_kw):
            self.calls += 1
            entered.set()
            assert release.wait(10)
            if order in ('failed_first', 'failed_waiting_cancel'):
                raise RuntimeError(SECRET)
            frame = json.loads(prompt_text)['displayed_frame_ids'][-1]
            return json.dumps(valid_incident_payload(frame))

        def close(self):
            super().close()
            closed.set()

    client = Client()
    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    bank = DetectorBank()
    learner = ir.IncidentLearner(lambda: client, source, 'offline')
    learner.consult(ep, threading.Condition(), bank, 3, {})
    assert entered.wait(10)

    if order in ('cancel_waiting', 'normal_waiting', 'failed_waiting_cancel'):
        with learner.lock:
            release.set()
            assert closed.wait(10)
            until = monotonic() + 8
            while monotonic() < until:
                frame = sys._current_frames()[learner._thread.ident]
                if (
                    frame.f_locals.get('self') is learner
                    and linecache.getline(frame.f_code.co_filename, frame.f_lineno).strip().startswith('with self.lock:')
                ):
                    break
                source.wait(0.005)
            else:
                raise AssertionError('worker did not reach publication lock')
            assert learner.active['status'] == 'processing' and learner.ready is None
            if order in ('cancel_waiting', 'failed_waiting_cancel'):
                source.set()
            assert not learner.stop.is_set()
    else:
        release.set()

    learner._thread.join(10)
    assert not learner._thread.is_alive() and client.calls == client.closed == 1 and learner.active is None
    if order in ('done_first', 'failed_first'):
        source.set()

    assert (learner.ready is not None) is expect_ready
    event, = learner.close()
    assert event['status'] == expected_status and learner.close() == [event]
    strategy = Strategy()
    learner.collect_after_play(ep, strategy)
    assert len(strategy.incidents) == expected_collected
    assert ep.learned_through == (clip.samples[-1].frame if expect_ready else -1)
    _verify_receipt(event, tmp_path)


@pytest.mark.parametrize('window', ['none', 'send', 'recv', 'shutdown', 'local_recv', 'local_shutdown'])
@pytest.mark.parametrize('bad_close', [False, True])
@pytest.mark.parametrize('repair', [False, True])
def test_ws_cancel_windows_preserve_cancelled_close_error_and_skip_learning(
    monkeypatch, tmp_path: Path, window: str, bad_close: bool, repair: bool,
):
    clip = _seed_clip()
    cancel, blocked, resume = (threading.Event() for _ in range(3))
    end = 2 if repair else 1
    seq: list[str] = []
    observed = {
        ir.fingerprint.__code__: 'fingerprint',
        MotorMemory.advance.__code__: 'motor',
        DetectorBank.advance.__code__: 'detector',
        vision_client.OpenAIResponsesFastVisionClient.close.__code__: 'client_close',
        vision_client.OpenAIResponsesFastVisionClient.consume_close_error.__code__: 'consume',
    }

    def observe(frame, ev, _arg):
        if ev == 'call' and frame.f_code in observed:
            seq.append(observed[frame.f_code])

    def gate(point: str):
        if window.removeprefix('local_') == point:
            blocked.set()
            assert resume.wait(10)

    class Channel:
        sent = closed = 0
        frame: int = 0

        def send(self, wire: str):
            self.sent += 1
            if self.sent == 1:
                sys.setprofile(observe)
                req = json.loads(wire)
                self.frame = json.loads(req['input'][0]['content'][0]['text'])['displayed_frame_ids'][-1]
            if self.sent == end:
                gate('send')

        def recv(self, timeout):
            if self.sent == end:
                gate('recv')
            obj = valid_incident_payload(self.frame)
            if self.sent < end:
                del obj['verify']
            return json.dumps({
                'type': 'response.completed',
                'response': {
                    'status': 'completed',
                    'output': [{'type': 'function_call', 'name': 'review_incident', 'arguments': json.dumps(obj)}],
                },
            })

        def close(self):
            self.closed += 1
            gate('shutdown')
            if bad_close:
                raise RuntimeError(SECRET)

    class NoHttp:
        calls = 0

        def request(self, **_kw):
            self.calls += 1
            raise AssertionError('unexpected HTTP fallback')

    channel = Channel()
    http = NoHttp()
    cfg = SimpleNamespace(provider_id='offline', model='offline', use_websocket=True, reasoning_effort=None)
    client = vision_client.OpenAIResponsesFastVisionClient(
        cfg, provider_config={'apiStyle': 'responses', 'responsesWebSocket': True},
    )
    client._transport = http
    monkeypatch.setattr(
        vision_client, 'resolve_provider_request_credentials',
        lambda _c: SimpleNamespace(base_url='https://offline.invalid/v1', headers={}),
    )
    monkeypatch.setattr(vision_ws, 'open_responses_websocket', lambda **_kw: channel)

    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    bank = DetectorBank()
    worker = ir.IncidentLearner(lambda: client, cancel, 'offline')
    worker.consult(ep, threading.Condition(), bank, 4, {})

    early = None
    if window != 'none':
        assert blocked.wait(10)
        if window.startswith('local_'):
            early = json.dumps(worker.close(), sort_keys=True)
        else:
            cancel.set()
            assert worker.cancel.is_set() and not worker.stop.is_set()
        resume.set()

    worker._thread.join(10)
    assert not worker._thread.is_alive()
    event, = worker.close()
    if early is not None:
        assert json.dumps([event], sort_keys=True) == early

    assert channel.sent == end and channel.closed == 1 and http.calls == 0
    assert client.consume_close_error() is None and worker.active is None
    assert seq.count('client_close') == 1 and seq.count('consume') == 1
    assert client.last_structured_review.attempts == end and client.last_structured_review.retries == end - 1

    success = window == 'none' and not bad_close
    learning_calls = [c for c in seq if c in {'fingerprint', 'motor', 'detector'}]
    if success:
        assert event['status'] == 'undelivered' and worker.ready is not None and 'lesson' in event
        assert learning_calls == ['fingerprint', 'motor', 'detector']
    else:
        assert not learning_calls and worker.ready is None and 'lesson' not in event
        strategy = Strategy()
        worker.collect_after_play(ep, strategy)
        assert not strategy.incidents and ep.learned_through == -1 and not bank.rules
        if window == 'none':
            assert event['status'] == 'failed' and event['error'] == 'RuntimeError'
            assert event['failure']['stage'] == 'client_close' and event.get('close_error') is None
        else:
            expected_close = 'RuntimeError' if bad_close and window in ('send', 'recv', 'shutdown') else None
            assert event['status'] == 'cancelled' and event.get('close_error') == expected_close
    _verify_receipt(event, tmp_path)


@pytest.mark.parametrize('primary', ['request', 'cancel', 'valid'])
@pytest.mark.parametrize('mode', ['absent_plain', 'absent_noop', 'read_lookup', 'call_lookup', 'read_attr', 'call_attr'])
def test_consume_close_error_attribute_and_call_faults_are_equally_isolated(
    tmp_path: Path, primary: str, mode: str,
):
    clip = _seed_clip()
    cancel = threading.Event()
    observed: list[bool] = []

    def _run_request(self, *, prompt_text, **_kw):
        self.calls += 1
        if primary == 'request':
            raise VisualRequestError(SECRET, http_status=502)
        if primary == 'cancel':
            cancel.set()
            raise CancellationRequested(SECRET)
        frame = json.loads(prompt_text)['displayed_frame_ids'][-1]
        return json.dumps(valid_incident_payload(frame))

    def _fault(_self):
        observed.append(True)
        if mode.endswith('_attr'):
            raise AttributeError(SECRET)
        raise LookupError(SECRET)

    if mode == 'absent_plain':
        class PlainClient:
            calls = closed = 0
            structured_review = vision_client.OpenAIResponsesFastVisionClient.structured_review
            _request_function = _run_request

            def close(self):
                self.closed += 1

        client = PlainClient()
    else:
        class Client(_OfflineBaseClient):
            _request_function = _run_request

        if mode.startswith('read_'):
            Client.consume_close_error = property(_fault)
        elif mode.startswith('call_'):
            Client.consume_close_error = _fault
        client = Client()

    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    bank = DetectorBank()
    learner = ir.IncidentLearner(lambda: client, cancel, 'offline')
    learner.consult(ep, threading.Condition(), bank, 2, {})
    learner._thread.join(10)
    assert not learner._thread.is_alive() and learner.active is None
    event, = learner.close()

    assert client.calls == client.closed == 1 and len(observed) == int(not mode.startswith('absent_'))
    expected_err = None if mode.startswith('absent_') else ('AttributeError' if mode.endswith('_attr') else 'LookupError')
    failure = event.get('failure', {})
    close_err = event.get('close_error', failure.get('close_error'))
    if primary == 'request':
        assert event['status'] == 'failed' and event['error'] == 'VisualRequestError http=502'
        assert failure['http_status'] == 502 and close_err == expected_err and learner.ready is None
    elif primary == 'cancel':
        assert event['status'] == 'cancelled' and event.get('error') is None
        assert close_err == expected_err and learner.ready is None
    elif expected_err is not None:
        assert event['status'] == 'failed' and event['error'] == expected_err
        assert failure['stage'] == 'client_close' and learner.ready is None
    else:
        assert event['status'] == 'undelivered' and learner.ready is not None
    _verify_receipt(event, tmp_path)


@pytest.mark.parametrize(
    ('kind', 'expected_http', 'expected_diag'),
    [
        ('http', 429, None),
        ('explicit', 502, None),
        ('inferred', None, None),
        ('flag_lookup', None, 'LookupError'),
        ('flag_attr', None, 'AttributeError'),
        ('flag_property_attr', None, 'AttributeError'),
        ('code_attr', None, 'AttributeError'),
    ],
)
def test_ws_event_flag_attribute_fault_never_falls_back_to_inferred_status_code(
    tmp_path: Path, kind: str, expected_http: int | None, expected_diag: str | None,
):
    clip = _seed_clip()
    reads: list[str] = []
    enabled = False

    if kind == 'flag_property_attr':
        class PropTransport(OpenAIHttpError):
            @property
            def _from_ws_event(self):
                reads.append('_from_ws_event')
                raise AttributeError(SECRET)

        err: OpenAIHttpError = PropTransport(429, SECRET)
    else:
        class Transport(OpenAIHttpError):
            def __getattribute__(self, key: str):
                if key in ('_from_ws_event', '_explicit_http_status', 'status_code') and enabled:
                    reads.append(key)
                    if kind == 'flag_attr' and key == '_from_ws_event':
                        raise AttributeError(SECRET)
                    if kind == 'flag_lookup' and key == '_from_ws_event':
                        raise LookupError(SECRET)
                    if kind == 'code_attr' and key == '_explicit_http_status':
                        raise AttributeError(SECRET)
                return super().__getattribute__(key)

        err = Transport(429, SECRET)
        if kind != 'http':
            err._from_ws_event = True
            err._explicit_http_status = 502 if kind != 'inferred' else None
        enabled = True

    class Client(_OfflineBaseClient):
        def _request_function(self, **_kw):
            self.calls += 1
            raise err

    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    learner = ir.IncidentLearner(Client, threading.Event(), 'offline')
    learner.consult(ep, threading.Condition(), DetectorBank(), 2, {})
    learner._thread.join(10)
    event, = learner.close()

    expected_label = f'OpenAIHttpError http={expected_http}' if expected_http is not None else 'OpenAIHttpError'
    failure = event['failure']
    assert event['status'] == 'failed' and event['error'] == expected_label
    assert failure.get('http_status') == expected_http and failure.get('diagnostic_error') == expected_diag
    assert len(set(reads)) == len(reads)
    if kind in ('flag_lookup', 'flag_attr', 'flag_property_attr'):
        assert 'status_code' not in reads
    _verify_receipt(event, tmp_path)
