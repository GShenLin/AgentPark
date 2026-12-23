"""Offline regressions for Navigator lock-wait cancellation, proposal build faults, and unhashable close types."""
from __future__ import annotations

from contextlib import ExitStack
import json
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client as vc
from src.computer_use.fast_actor import vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning import navigation as navlib
from src.computer_use.fast_actor.learning.navigation import Navigator, PlanSnapshot, ResearchCourse
from src.providers.curl_transport import CurlHttpTransport
from src.runtime_cancellation import CancellationRequested

_SECRET = 'SYNTHETIC-CANARY-DO-NOT-ECHO'
_CFG = {'apiStyle': 'responses', 'responsesWebSocket': True}
_CREDS = NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'})
_COURSE = dict(status='on_course', objective='advance', verify='doorway', evidence='corridor')


class _UnhashableMeta(type):
    __hash__ = None


class _UnhashableCloseError(RuntimeError, metaclass=_UnhashableMeta):
    pass


def _make_nav(client_factory, cancel=None, *, research=None):
    strategy = NS(
        prerequisites=[], incidents=[], plan=None, journeys=[], lessons=[], answers={},
        atlas=NS(images=lambda: []),
    )
    return Navigator(
        client_factory,
        cancel or Event(),
        'goal',
        strategy,
        questions=['topic'],
        research=research or (lambda _topic: None),
    )


def _completed_plan_call(body: dict) -> str:
    fn = dict(type='function_call', name='plan_course', arguments=json.dumps(body))
    return json.dumps(dict(type='response.completed', response=dict(status='completed', output=[fn])))


def _spawn_recorder():
    workers: list[Thread] = []
    escaped: list[str] = []

    def spawn(*, target, args, **kwargs):
        def run():
            try:
                target(*args)
            except Exception as exc:
                escaped.append(type(exc).__name__)
        t = Thread(target=run, **kwargs)
        workers.append(t)
        return t

    return workers, escaped, spawn


@pytest.mark.parametrize('close_mode', ['direct', 'pending', 'access', 'call'])
def test_cancel_while_waiting_on_lock_preserves_cancel_and_cleanup_error_across_close_modes(close_mode):
    epoch = Event()
    entered_lock = Event()
    real_lock = Lock()
    errors: list[Exception] = []

    class Client:
        def structured_review(self, name, schema, *args, **kwargs):
            return schema(**_COURSE, public_question=0)

        def close(self):
            if close_mode == 'direct':
                raise RuntimeError(_SECRET)

        @property
        def consume_close_error(self):
            if close_mode == 'access':
                raise AttributeError(_SECRET)

            def read():
                if close_mode == 'call':
                    raise LookupError(_SECRET)
                return RuntimeError(_SECRET)

            return read

    class GateLock:
        def __enter__(self):
            entered_lock.set()
            real_lock.acquire()

        def __exit__(self, *args):
            real_lock.release()

    nav = _make_nav(Client, epoch)
    nav.lock = GateLock()
    ev = dict(source=1, state='pending')
    nav.active = ev
    nav.events.append(ev)

    def run():
        try:
            nav._plan(ev, monotonic(), PlanSnapshot('{}', (), None, {0: 'topic'}))
        except Exception as exc:
            errors.append(exc)

    with real_lock:
        t = Thread(target=run, daemon=True)
        t.start()
        assert entered_lock.wait(15) and ev['state'] == 'pending' and nav.ready is None
        epoch.set()
    t.join(15)

    assert not t.is_alive() and not errors
    assert nav.active is None and nav.ready is None and nav.error is None
    assert ev['state'] == 'cancelled' and 'error' not in ev and 'retryable' not in ev
    assert _SECRET not in json.dumps(ev)
    expected_reason = 'client_close_failed' if close_mode in ('direct', 'pending') else 'close_error_read_failed'
    expected_type = {'direct': 'RuntimeError', 'pending': 'RuntimeError',
                     'access': 'AttributeError', 'call': 'LookupError'}[close_mode]
    assert ev['cleanup_error'] == dict(stage='client_close', reason=expected_reason, error_type=expected_type)


@pytest.mark.parametrize('primary', ['success', 'reject'])
@pytest.mark.parametrize('close_fail', [False, True])
@pytest.mark.parametrize('repair', [False, True])
def test_cancel_while_waiting_for_publication_lock_respects_primary_precedence(primary, close_fail, repair):
    epoch = Event()
    in_close, release_close, blocked_on_lock = Event(), Event(), Event()
    workers, escaped, spawn_thread = _spawn_recorder()
    research_calls: list[str] = []
    sends, closes = 0, 0
    client = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=True), provider_config=dict(_CFG),
    )
    nav = _make_nav(lambda: client, epoch, research=research_calls.append)
    real_lock = nav.lock

    class ContendedLock:
        def __enter__(self):
            if not real_lock.acquire(blocking=False):
                if workers and current_thread() is workers[0]:
                    blocked_on_lock.set()
                real_lock.acquire()

        def __exit__(self, *args):
            real_lock.release()

    nav.lock = ContendedLock()

    class Socket:
        def send(self, data):
            nonlocal sends
            sends += 1

        def recv(self, timeout):
            body = {} if repair and sends == 1 else dict(_COURSE, public_question=5 if primary == 'reject' else 0)
            return _completed_plan_call(body)

        def close(self):
            nonlocal closes
            closes += 1
            in_close.set()
            assert release_close.wait(15)
            if close_fail:
                raise RuntimeError(_SECRET)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=_CREDS), \
         patch.object(vw, 'open_responses_websocket', return_value=Socket()), \
         patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')), \
         patch.object(navlib, 'Thread', spawn_thread):
        try:
            assert nav.consult(1, [], []) is None and len(workers) == 1
            assert in_close.wait(15)
            with real_lock:
                release_close.set()
                assert blocked_on_lock.wait(15)
                assert nav.active is nav.events[0] and nav.active['state'] == 'pending' and nav.ready is None
                epoch.set()
        finally:
            release_close.set()
            for t in workers:
                t.join(15)

        assert not escaped and nav.active is None and nav.ready is None
        assert nav.consult(2, [], []) is None and not research_calls
        nav.close()

    ev = nav.events[0]
    assert sends == 1 + int(repair) and closes == 1
    assert client.consume_close_error() is None
    assert _SECRET not in json.dumps([ev, nav.error])
    if close_fail:
        assert ev['cleanup_error'] == dict(
            stage='client_close', reason='client_close_failed', error_type='RuntimeError',
        )
    else:
        assert 'cleanup_error' not in ev
    if primary == 'success':
        assert ev['state'] == 'cancelled' and nav.error is None
        assert 'error' not in ev and 'retryable' not in ev
    else:
        assert ev['state'] == 'failed' and ev['retryable'] is True and nav.error is None
        assert 'unknown public' in ev['error']


@pytest.mark.parametrize('dump_exc', [LookupError(_SECRET), CancellationRequested(_SECRET)])
@pytest.mark.parametrize('close_fail', [False, True])
def test_proposal_model_dump_failure_finalizes_event_and_clears_active(dump_exc, close_fail):
    client = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=True), provider_config=dict(_CFG),
    )
    nav = _make_nav(lambda: client)
    workers, escaped, spawn_thread = _spawn_recorder()

    class Socket:
        def send(self, data):
            pass

        def recv(self, timeout):
            return _completed_plan_call(dict(_COURSE, public_question=0))

        def close(self):
            if close_fail:
                raise RuntimeError(_SECRET)

    with ExitStack() as stack:
        stack.enter_context(patch.object(vc, 'resolve_provider_request_credentials', return_value=_CREDS))
        stack.enter_context(patch.object(vw, 'open_responses_websocket', return_value=Socket()))
        stack.enter_context(patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')))
        stack.enter_context(patch.object(navlib, 'Thread', spawn_thread))
        stack.enter_context(patch.object(ResearchCourse, 'model_dump', side_effect=dump_exc))
        assert nav.consult(1, [], []) is None and len(workers) == 1
        workers[0].join(15)

    ev = nav.events[0]
    assert not escaped and nav.active is None and nav.ready is None
    assert client.consume_close_error() is None
    assert _SECRET not in json.dumps([ev, nav.error])
    if isinstance(dump_exc, CancellationRequested):
        assert ev['state'] == 'cancelled' and nav.error is None
        assert 'error' not in ev and 'retryable' not in ev
    else:
        assert ev['state'] == 'failed' and ev['retryable'] is False
        assert ev['error'] == 'LookupError' and nav.error == 'LookupError'
    if close_fail:
        assert ev['cleanup_error'] == dict(
            stage='client_close', reason='client_close_failed', error_type='RuntimeError',
        )
    else:
        assert 'cleanup_error' not in ev


@pytest.mark.parametrize('primary', ['success', 'request', 'reject'])
@pytest.mark.parametrize('unhashable', [False, True])
def test_unhashable_dynamic_close_exception_maps_to_unknown_error_without_hanging_pending(primary, unhashable):
    client = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=True), provider_config=dict(_CFG),
    )
    nav = _make_nav(lambda: client)
    workers, escaped, spawn_thread = _spawn_recorder()

    class Socket:
        def send(self, data):
            pass

        def recv(self, timeout):
            if primary == 'request':
                raise OSError(_SECRET)
            return _completed_plan_call(dict(_COURSE, public_question=5 if primary == 'reject' else 0))

        def close(self):
            raise _UnhashableCloseError(_SECRET) if unhashable else RuntimeError(_SECRET)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=_CREDS), \
         patch.object(vw, 'open_responses_websocket', return_value=Socket()), \
         patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')), \
         patch.object(navlib, 'Thread', spawn_thread):
        assert nav.consult(1, [], []) is None and len(workers) == 1
        workers[0].join(15)

    ev = nav.events[0]
    expected_label = 'UnknownError' if unhashable else 'RuntimeError'
    assert not escaped and nav.active is None and nav.ready is None
    assert client.consume_close_error() is None
    assert _SECRET not in json.dumps([ev, nav.error])
    assert '_UnhashableCloseError' not in json.dumps([ev, nav.error])
    assert ev['cleanup_error'] == dict(
        stage='client_close', reason='client_close_failed', error_type=expected_label,
    )
    if primary == 'success':
        assert ev['state'] == 'failed' and ev['retryable'] is False
        assert ev['error'] == expected_label and nav.error == expected_label
    else:
        assert ev['state'] == 'failed' and ev['retryable'] is True and nav.error is None
