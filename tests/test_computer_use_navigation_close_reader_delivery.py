"""Offline regressions for Navigator close-reader dynamic forwarding, contract faults, and consult delivery."""
from __future__ import annotations

import json
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client as vc
from src.computer_use.fast_actor import vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning import navigation as navlib
from src.computer_use.fast_actor.learning.navigation import Navigator, PlanSnapshot
from src.providers.curl_transport import CurlHttpTransport
from src.runtime_cancellation import CancellationRequested

_SECRET = 'SYNTHETIC-CANARY-DO-NOT-ECHO'
_CFG = {'apiStyle': 'responses', 'responsesWebSocket': True}
_CREDS = NS(base_url='https://example.invalid/v1', headers={'Authorization': 'Bearer test'})
_COURSE = dict(status='on_course', objective='advance', verify='doorway', evidence='corridor')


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


@pytest.mark.parametrize('status', ['on_course', 'uncertain'])
@pytest.mark.parametrize('mode', [
    'absent',
    'clean',
    'forwarded_clean',
    'declared_deferred',
    'forwarded_deferred',
    'not_callable',
    'bad_result_dict',
    'bad_result_empty_str',
    'getter_fault',
])
def test_consult_delivery_blocks_on_forwarded_or_contract_broken_close_reader(status, mode):
    underlying = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=True), provider_config=dict(_CFG),
    )
    failure = RuntimeError(_SECRET)
    pending: list[Exception] = []
    research_calls: list[str] = []
    workers, escaped, spawn_thread = _spawn_recorder()
    counts = dict(send=0, close=0, read=0, call=0)
    should_deliver = mode in ('absent', 'clean', 'forwarded_clean')

    def consume():
        counts['call'] += 1
        if mode == 'bad_result_dict':
            return {'detail': _SECRET}
        if mode == 'bad_result_empty_str':
            return ''
        return pending.pop() if pending else None

    class BaseWrapper:
        def structured_review(self, *args, **kwargs):
            return underlying.structured_review(*args, **kwargs)

        def close(self):
            try:
                underlying.close()
            except RuntimeError as exc:
                assert exc is failure
                pending.append(exc)

    class DeclaredWrapper(BaseWrapper):
        @property
        def consume_close_error(self):
            counts['read'] += 1
            if mode == 'getter_fault':
                raise AttributeError(_SECRET)
            return 7 if mode == 'not_callable' else consume

    class ForwardedWrapper(BaseWrapper):
        def __getattr__(self, name):
            if name != 'consume_close_error':
                raise AttributeError(name)
            counts['read'] += 1
            return consume

    class Socket:
        def send(self, payload):
            counts['send'] += 1
            assert json.loads(payload)['tools'][0]['name'] == 'plan_course'

        def recv(self, timeout):
            return _completed_plan_call(dict(_COURSE, status=status, public_question=0))

        def close(self):
            counts['close'] += 1
            if not should_deliver:
                raise failure

    wrapper = (
        BaseWrapper() if mode == 'absent'
        else ForwardedWrapper() if mode.startswith('forwarded')
        else DeclaredWrapper()
    )
    nav = _make_nav(lambda: wrapper, research=research_calls.append)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=_CREDS), \
         patch.object(vw, 'open_responses_websocket', return_value=Socket()), \
         patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')), \
         patch.object(navlib, 'Thread', spawn_thread):
        assert nav.consult(1, [], []) is None and len(workers) == 1
        workers[0].join(15)
        assert not workers[0].is_alive() and not escaped and nav.active is None

        first_event = dict(nav.events[0])
        delivered = nav.consult(2, [], [])
        nav.close()

    assert counts['send'] == 1 and counts['close'] == 1
    assert counts['read'] <= 1 and counts['call'] <= 1
    assert underlying.consume_close_error() is None
    assert _SECRET not in json.dumps([first_event, delivered, nav.events, nav.error, research_calls])

    if should_deliver:
        expected_state = 'delivered' if status == 'on_course' else 'probe_delivered'
        assert first_event['state'] == 'ready' and 'cleanup_error' not in first_event
        assert delivered is not None and nav.events[0]['state'] == expected_state
        assert research_calls == ['topic']
        assert (nav.stage is not None) is (status == 'on_course')
        assert nav.probes.current is not None
    else:
        assert first_event['state'] == 'failed' and first_event['retryable'] is False
        assert delivered is None and not research_calls
        assert nav.stage is None and nav.probes.current is None
        if mode in ('declared_deferred', 'forwarded_deferred'):
            assert not pending
            assert first_event['cleanup_error'] == dict(
                stage='client_close', reason='client_close_failed', error_type='RuntimeError',
            )
        else:
            expected_type = 'AttributeError' if mode == 'getter_fault' else 'TypeError'
            assert first_event['cleanup_error'] == dict(
                stage='client_close', reason='close_error_read_failed', error_type=expected_type,
            )


@pytest.mark.parametrize('primary', ['receive', 'http', 'invalid', 'cancel', 'reject', 'success'])
def test_forwarded_ws_wrapper_consumes_close_error_identically_to_declared_client(primary):
    def run_variant(forwarded: bool):
        cancel = Event()
        client = vc.OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=True), provider_config=dict(_CFG),
        )
        exc = RuntimeError(_SECRET)
        stat = dict(closes=0, reads=0, calls=0)

        def read_err():
            stat['calls'] += 1
            return client.consume_close_error()

        class Forward:
            def __getattr__(self, name):
                if name == 'consume_close_error':
                    stat['reads'] += 1
                    return read_err
                return getattr(client, name)

        class Declared(Forward):
            @property
            def consume_close_error(self):
                stat['reads'] += 1
                return read_err

        class Socket:
            def send(self, data):
                if primary == 'cancel':
                    cancel.set()

            def recv(self, timeout):
                if primary == 'receive':
                    raise OSError(_SECRET)
                if primary == 'http':
                    return json.dumps(dict(type='error', error=dict(status_code=429, message=_SECRET)))
                body = {} if primary == 'invalid' else dict(_COURSE, public_question=5 if primary == 'reject' else 0)
                return _completed_plan_call(body)

            def close(self):
                stat['closes'] += 1
                raise exc

        nav = _make_nav(lambda: Forward() if forwarded else Declared(), cancel)
        ev = dict(source=1, state='pending')
        nav.active = ev
        nav.events.append(ev)
        with patch.object(vc, 'resolve_provider_request_credentials', return_value=_CREDS), \
             patch.object(vw, 'open_responses_websocket', return_value=Socket()), \
             patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')):
            nav._plan(ev, monotonic(), PlanSnapshot('{}', (), None, {0: 'topic'}))

        assert stat['closes'] == 1 and stat['reads'] <= 1 and stat['calls'] <= 1
        assert client.consume_close_error() is None
        row = {k: v for k, v in ev.items() if k != 'elapsed_ms'}
        row.update(blocked=nav.error is not None, ready=nav.ready is not None)
        return row

    declared_row = run_variant(False)
    forwarded_row = run_variant(True)
    assert forwarded_row == declared_row
    assert forwarded_row['cleanup_error'] == dict(
        stage='client_close', reason='client_close_failed', error_type='RuntimeError',
    )


@pytest.mark.parametrize('primary', ['reject', 'request', 'cancel'])
@pytest.mark.parametrize('mode', ['not_callable', 'bad_result'])
def test_reader_contract_fault_preserves_primary_outcome_with_sanitized_cleanup_error(primary, mode):
    class Client:
        def structured_review(self, name, schema, *args, **kwargs):
            if primary == 'cancel':
                raise CancellationRequested(_SECRET)
            if primary == 'request':
                raise TimeoutError(_SECRET)
            return schema(**_COURSE, public_question=9)

        def close(self):
            pass

        @property
        def consume_close_error(self):
            return 7 if mode == 'not_callable' else (lambda: {'secret': _SECRET})

    nav = _make_nav(Client)
    ev = dict(source=1, state='pending')
    nav.active = ev
    nav.events.append(ev)
    nav._plan(ev, monotonic(), PlanSnapshot('{}', (), None, {0: 'topic'}))

    assert _SECRET not in json.dumps([ev, nav.error])
    assert nav.active is None and nav.ready is None
    assert ev['cleanup_error'] == dict(
        stage='client_close', reason='close_error_read_failed', error_type='TypeError',
    )
    if primary == 'cancel':
        assert ev['state'] == 'cancelled' and nav.error is None
    elif primary == 'reject':
        assert ev['state'] == 'failed' and ev['retryable'] is True and nav.error is None
    else:
        assert ev['state'] == 'failed' and ev['error'] == 'TimeoutError' and nav.error == 'TimeoutError'
