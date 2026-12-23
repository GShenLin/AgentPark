"""Offline regressions for _review stage cancel gates and safe validation error_count derivation."""
from __future__ import annotations

import json
from pathlib import Path
import threading
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from src.computer_use.fast_actor.learning import incident_diagnostics, incident_review as ir
from src.computer_use.fast_actor.learning.field_trials import DetectorBank
from src.computer_use.fast_actor.learning.incident_schema_issues import (
    MAX_DIAGNOSTIC_ISSUES,
    MAX_SCANNED_VALIDATION_ERRORS,
)
from src.computer_use.fast_actor.learning.motor_learning import MotorMemory
from src.computer_use.fast_actor.learning.receipt import handoff
from src.computer_use.fast_actor.learning.recording import Episode
from src.computer_use.fast_actor.learning.strategy import Strategy
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from tests.test_computer_use_incident_diagnostics import SECRET, valid_incident_payload
from tests.test_computer_use_incident_learning import BAR, SIZE, sample


def _seed_clip():
    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    sample(ep)
    return ep.incidents.ready[0]


def _verify_handoff(event: dict, tmp_path: Path) -> None:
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


@pytest.mark.parametrize('signal', ['none', 'external', 'local'])
@pytest.mark.parametrize('stop_point', ['complete', 'init', 'consume', 'fingerprint', 'motor', 'detector'])
def test_review_phase_cancel_gates_prevent_late_steps_and_preserve_cleanup(
    tmp_path: Path, signal: str, stop_point: str,
):
    clip = _seed_clip()
    cancel, arrived, resume = (threading.Event() for _ in range(3))
    calls: list[str] = []
    after: list[str] = []
    errors: list[str] = []

    class Client(OpenAIResponsesFastVisionClient):
        def __init__(self):
            super().__init__(SimpleNamespace(provider_id='offline'), provider_config={})

        def _request_function(self, *, prompt_text, **_kw):
            frame = json.loads(prompt_text)['displayed_frame_ids'][-1]
            return json.dumps(valid_incident_payload(frame))

    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    prior = DetectorBank()
    worker = ir.IncidentLearner(Client, cancel, 'offline')
    codes = {
        Episode.complete_shadow_clip.__code__: 'complete',
        Client.__init__.__code__: 'init',
        Client._request_function.__code__: 'request',
        Client.close.__code__: 'close',
        Client.consume_close_error.__code__: 'consume',
        ir.fingerprint.__code__: 'fingerprint',
        MotorMemory.advance.__code__: 'motor',
        DetectorBank.advance.__code__: 'detector',
    }

    def observe(frame, ev, _arg):
        if frame.f_code not in codes or threading.current_thread() is not worker._thread:
            return
        name = codes[frame.f_code]
        if ev == 'call':
            calls.append(name)
            if cancel.is_set() or worker.stop.is_set():
                after.append(name)
        if ev == 'return' and name == stop_point and not arrived.is_set():
            arrived.set()
            if not resume.wait(12):
                errors.append('timeout')

    early = None
    prev = threading.getprofile()
    threading.setprofile(observe)
    try:
        worker.consult(ep, threading.Condition(), prior, 3, {})
        assert arrived.wait(12)
        if signal == 'external':
            cancel.set()
        elif signal == 'local':
            early = json.dumps(worker.close(), sort_keys=True)
        assert worker.cancel.is_set() is (signal != 'none')
        resume.set()
        worker._thread.join(12)
        assert not worker._thread.is_alive()
    finally:
        resume.set()
        threading.setprofile(prev)

    event, = worker.close()
    assert not errors and worker.active is None and not prior.motor.reviewed and ep.learned_through == -1
    assert calls.count('init') == calls.count('close') == calls.count('consume') <= 1
    if early is not None:
        assert early == json.dumps([event], sort_keys=True)
    if signal == 'none':
        assert event['status'] == 'undelivered' and worker.ready is not None
        assert calls == ['complete', 'init', 'request', 'close', 'consume', 'fingerprint', 'motor', 'detector']
    else:
        assert event['status'] == 'cancelled' and worker.ready is None
        assert not ({'lesson', 'changes', 'motor', 'source'} & event.keys())
        strategy = Strategy()
        worker.collect_after_play(ep, strategy)
        assert ep.learned_through == -1 and not strategy.incidents
    late = [c for c in after if c not in ('close', 'consume')]
    assert late == []
    _verify_handoff(event, tmp_path)


@pytest.mark.parametrize('broken_schema', [False, True])
@pytest.mark.parametrize('kind', ['normal', 'wrong', 'negative', 'bool', 'large', 'huge', 'text', 'raises', 'transient'])
def test_validation_error_count_uses_raw_errors_sequence_and_ignores_corrupt_error_count(
    monkeypatch, tmp_path: Path, broken_schema: bool, kind: str,
):
    clip = _seed_clip()
    counts: list[int] = []
    normal_count = ValidationError.error_count

    def _corrupt_count(exc: ValidationError):
        counts.append(normal_count(exc))
        if kind == 'raises':
            raise LookupError(SECRET)
        if kind == 'transient' and len(counts) == 1:
            raise AttributeError(SECRET)
        return {
            'wrong': 4,
            'negative': -1,
            'bool': True,
            'large': 10**800,
            'huge': 10**5500,
            'text': SECRET,
        }.get(kind, normal_count(exc))

    class Client(OpenAIResponsesFastVisionClient):
        requests = closed = 0
        frame: int = 0

        def __init__(self):
            super().__init__(SimpleNamespace(provider_id='offline'), provider_config={})

        def _request_function(self, *, prompt_text, **_kw):
            self.requests += 1
            if self.requests == 1:
                self.frame = json.loads(prompt_text)['displayed_frame_ids'][-1]
            payload = valid_incident_payload(self.frame)
            del payload['verify']
            return json.dumps(payload)

        def close(self):
            self.closed += 1
            raise RuntimeError(SECRET)

    if kind != 'normal':
        monkeypatch.setattr(ValidationError, 'error_count', _corrupt_count)
    if broken_schema:
        monkeypatch.setattr(ir, '_incident_review_schema', lambda: (_ for _ in ()).throw(RuntimeError(SECRET)))

    client = Client()
    ep = Episode(SIZE, BAR, (), frozenset(), ['w'])
    ep.incidents.ready.append(clip)
    worker = ir.IncidentLearner(lambda: client, threading.Event(), 'offline')
    worker.consult(ep, threading.Condition(), DetectorBank(), 4, {})
    worker._thread.join(12)
    assert not worker._thread.is_alive() and worker.active is None
    event, = worker.close()

    assert client.requests == 4 and client.closed == 1 and len(counts) == 0
    assert client.last_structured_review.attempts == 4 and client.last_structured_review.retries == 3
    assert event['status'] == 'failed' and event['error'] == 'ValidationError' and 'lesson' not in event
    detail = event['failure']
    assert detail['stage'] == 'schema_validation' and detail['close_error'] == 'RuntimeError'
    assert type(detail['error_count']) is int and detail['error_count'] == 1
    if broken_schema:
        assert detail.get('diagnostic_error') == 'RuntimeError'
    else:
        assert detail.get('diagnostic_error') is None
        assert detail['issues'] == [{'path': 'verify', 'type': 'missing'}]
    _verify_handoff(event, tmp_path)


@pytest.mark.parametrize('mode', ['raises', 'non_sequence', 'over_scan_limit'])
def test_validation_errors_accessor_boundaries_and_scan_truncation(monkeypatch, tmp_path: Path, mode: str):
    with pytest.raises(ValidationError) as exc_info:
        ir.IncidentReview.model_validate({'state': 'bad'})
    real_exc = exc_info.value

    reads = 0

    def _custom_errors(_self):
        nonlocal reads
        reads += 1
        if mode == 'raises':
            raise LookupError(SECRET)
        if mode == 'non_sequence':
            return SECRET
        return [{'loc': (f'unknown_{i}',), 'type': 'extra_forbidden'} for i in range(MAX_SCANNED_VALIDATION_ERRORS + 44)]

    monkeypatch.setattr(ValidationError, 'errors', _custom_errors)
    tracker = incident_diagnostics.IncidentFailureTracker(phase='review_request')
    tracker.record_close_error(real_exc, RuntimeError(SECRET))
    result = incident_diagnostics.build_failed_incident_result(
        real_exc,
        tracker,
        schema_provider=ir._incident_review_schema,
        review_model_name=ir.IncidentReview.__name__,
    )
    failure = result['failure']
    assert reads == 1
    assert result['status'] == 'failed' and result['error'] == 'ValidationError'
    assert failure['stage'] == 'schema_validation' and failure['close_error'] == 'RuntimeError'
    if mode == 'raises':
        assert 'error_count' not in failure and failure['diagnostic_error'] == 'LookupError'
    elif mode == 'non_sequence':
        assert 'error_count' not in failure and failure['diagnostic_error'] == 'TypeError'
    else:
        assert failure['error_count'] == MAX_SCANNED_VALIDATION_ERRORS + 44
        assert failure.get('truncated') is True and len(failure['issues']) <= MAX_DIAGNOSTIC_ISSUES
    event = {'first': 0, 'last': 1, 'started_at': 0, **result}
    _verify_handoff(event, tmp_path)
