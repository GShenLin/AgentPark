"""Offline regressions for shared WebSocket close lifecycle across Navigator and TacticalActor."""
from __future__ import annotations

from contextlib import ExitStack
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.navigation import Navigator, PlanSnapshot
from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError

CANARY = 'OFFLINE_SECRET_CLOSE_WS'
CREDS = NS(base_url='https://offline.invalid/v1', headers={'Authorization': 'Bearer ' + CANARY})
WS_CFG = dict(apiStyle='responses', responsesWebSocket=True)
CHOICE = dict(
    recall=[], interaction=None, used_note=False, reason='observed',
    experiment=dict(
        binding=1, companion=None, earliest_ms=180, latest_ms=80, hold_ms=100,
        interrupt=True, fallback_binding=None, fallback_companion=None, fallback_hold_ms=None,
    ),
)
CONTEXT = dict(goal=CANARY, labels={1: ['combat', 'f', 'hold', CANARY, 'observed', None]}, moves=[], advice=None)
COURSE = dict(status='uncertain', evidence='No movement', objective='Where?', verify='Look ahead')


def _run_paired_close(role: str, case: str, fail_close: bool) -> dict:
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=WS_CFG)
    counts = dict(open=0, sent=0, close=0)
    epoch, clock = Event(), [0.0]
    tool = 'plan_course' if role == 'navigation' else 'choose_timing_trial'

    class Connection:
        def send(self, data: str) -> None:
            counts['sent'] += 1
            assert json.loads(data)['tools'][0]['name'] == tool
            if case == 'cancel':
                epoch.set()

        def recv(self, timeout: float) -> str:
            if case == 'receive':
                raise OSError(CANARY)
            if case == 'timeout':
                clock[0] += 46
                raise TimeoutError(CANARY)
            if case == 'stream':
                return json.dumps(dict(
                    type='response.failed',
                    response=dict(status='failed', error=dict(code='server_error', message=CANARY)),
                ))
            if case == 'provider':
                return json.dumps(dict(type='error', error=dict(code='offline', status_code=503, message=CANARY)))
            obj = {} if (case == 'invalid' or (case == 'repair' and counts['sent'] == 1)) else (
                COURSE if role == 'navigation' else CHOICE
            )
            fn = dict(type='function_call', name=tool, arguments=json.dumps(obj))
            return json.dumps(dict(type='response.completed', response=dict(status='completed', output=[fn])))

        def close(self) -> None:
            counts['close'] += 1
            if case == 'cancel_on_close':
                epoch.set()
            if fail_close:
                raise RuntimeError(CANARY)

    def connect(**kwargs):
        counts['open'] += 1
        assert kwargs['url'] == 'wss://offline.invalid/v1/responses'
        return Connection()

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', connect), \
            patch.object(vw, 'time', NS(perf_counter=lambda: clock[0])), \
            patch.object(CurlHttpTransport, 'request', side_effect=AssertionError('unexpected HTTP')) as http:
        if role == 'navigation':
            strategy = NS(prerequisites=[], incidents=[], plan=None, journeys=[], lessons=[], answers={}, atlas=None)
            nav = Navigator(lambda: client, epoch, CANARY, strategy)
            event = dict(state='pending')
            snapshot = PlanSnapshot(prompt_text='{}', images=(), probe_evidence=None, public_questions=None)
            nav._plan(event, monotonic(), snapshot)
            secondary_close = client.consume_close_error()
            out = dict(
                status=event['state'], error=event.get('error'), retryable=event.get('retryable'),
                blocked=nav.error is not None, ready=nav.ready is not None,
                cleanup=event.get('cleanup_error'),
                secondary_close=type(secondary_close).__name__ if secondary_close is not None else None,
            )
        else:
            actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
            event = dict(frame=10, policy=2, status='running')
            actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
            out = dict(
                status=event['status'], error=event.get('error'), failure=event.get('failure'),
                cleanup=event.get('cleanup_error'), cancelled=event.get('cancellation'),
                review=event.get('review'), ready=bool(actor.completed), plan=bool(event.get('plan')),
            )
        assert CANARY not in json.dumps(event)
        assert not http.called
        client.close()  # Repeated manual close must be idempotent and never double-close.
    assert counts == dict(open=1, sent={'invalid': 4, 'repair': 2}.get(case, 1), close=1)
    return dict(**out, **counts)


@pytest.mark.parametrize('case', ('cancel', 'receive', 'timeout', 'stream', 'provider', 'invalid', 'valid', 'repair'))
def test_navigation_paired_ws_close_preserves_primary_outcome_and_retryable(case: str) -> None:
    normal = _run_paired_close('navigation', case, False)
    failed = _run_paired_close('navigation', case, True)
    if case in ('valid', 'repair'):
        assert normal['status'] == 'ready' and normal['ready'] and normal['cleanup'] is None
        assert failed['status'] == 'failed' and not failed['ready']
        assert failed['error'] == 'RuntimeError'
        assert failed['cleanup'] == {'stage': 'client_close', 'reason': 'client_close_failed', 'error_type': 'RuntimeError'}
        assert failed['secondary_close'] is None
        return
    assert normal['status'] == ('cancelled' if case == 'cancel' else 'failed')
    for key in ('status', 'error', 'retryable', 'blocked', 'ready'):
        assert normal[key] == failed[key], (case, key, normal, failed)
    assert normal['secondary_close'] is None and normal['cleanup'] is None
    assert failed['secondary_close'] is None
    assert failed['cleanup'] == {'stage': 'client_close', 'reason': 'client_close_failed', 'error_type': 'RuntimeError'}
    if case in ('receive', 'timeout', 'stream'):
        assert failed['retryable'] is True and failed['blocked'] is False
    if case == 'cancel':
        assert failed['blocked'] is False and failed['error'] is None


@pytest.mark.parametrize(
    'case',
    ('cancel', 'receive', 'timeout', 'stream', 'provider', 'invalid', 'valid', 'repair', 'cancel_on_close'),
)
def test_tactical_paired_ws_close_preserves_primary_and_blocks_publish(case: str) -> None:
    normal = _run_paired_close('tactical', case, False)
    failed = _run_paired_close('tactical', case, True)
    if case in ('valid', 'repair'):
        assert normal['status'] == 'ready' and normal['ready'] and normal['plan']
        assert failed['status'] == 'failed' and failed['failure']['stage'] == 'client_close'
        assert failed['cleanup'] is None and not failed['ready'] and not failed['plan']
        assert failed['review']['outcome'] == ('repaired' if case == 'repair' else 'succeeded')
        return
    assert normal['status'] == ('cancelled' if case.startswith('cancel') else 'failed')
    assert normal['cleanup'] is None
    assert failed['cleanup'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}
    assert not failed['ready'] and not failed['plan']
    for key in ('status', 'error', 'failure', 'cancelled', 'review'):
        assert normal[key] == failed[key]


def test_ws_session_reuse_clears_prior_close_error_and_close_is_idempotent() -> None:
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=WS_CFG)
    turn = [0]
    closes = [0]

    class Conn:
        def __init__(self, fail_recv: bool, fail_close: bool) -> None:
            self._fail_recv, self._fail_close = fail_recv, fail_close

        def send(self, _data: str) -> None:
            pass

        def recv(self, timeout: float) -> str:
            if self._fail_recv:
                raise OSError('drop')
            fn = dict(type='function_call', name='choose_timing_trial', arguments=json.dumps(CHOICE))
            return json.dumps(dict(type='response.completed', response=dict(status='completed', output=[fn])))

        def close(self) -> None:
            closes[0] += 1
            if self._fail_close:
                raise RuntimeError('close_fail_turn1')

    def connect(**_kwargs):
        turn[0] += 1
        return Conn(fail_recv=(turn[0] == 1), fail_close=(turn[0] == 1))

    tool = dict(type='function', name='choose_timing_trial', parameters={'type': 'object'})
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', connect):
        with pytest.raises(Exception):
            client._request_function(instructions='i', tool=tool, prompt_text='p', images=[], cancel=None)
        args = client._request_function(instructions='i', tool=tool, prompt_text='p', images=[], cancel=None)
        assert json.loads(args)['reason'] == 'observed'
        # Turn 2 succeeded and its close succeeds: stale Turn 1 close failure must NOT leak.
        client.close()
        assert client.consume_close_error() is None
        client.close()
    assert closes[0] == 2


@pytest.mark.parametrize('role', ('navigation', 'tactical'))
@pytest.mark.parametrize('case', ('valid', 'repair', 'cancel', 'receive', 'invalid'))
@pytest.mark.parametrize('fail_close', (False, True))
def test_unrelated_outer_exception_never_changes_close_outcome(role: str, case: str, fail_close: bool) -> None:
    regular = _run_paired_close(role, case, fail_close)
    try:
        raise LookupError('unrelated outer failure')
    except LookupError:
        inside = _run_paired_close(role, case, fail_close)
    assert inside == regular
    if case in ('valid', 'repair') and fail_close:
        assert not regular['ready'] and not inside['ready']


@pytest.mark.parametrize('route', ('ws', '404', 'sse', 'chat', 'config'))
@pytest.mark.parametrize('consume_first', (True, False))
def test_client_reuse_isolates_prior_ws_close_error_across_routes(route: str, consume_first: bool) -> None:
    cfg = dict(WS_CFG)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    counts = dict(connect=0, close=0)
    first_close = RuntimeError(CANARY)
    fn = dict(name='choose_timing_trial', arguments=json.dumps(CHOICE))
    completed = json.dumps(dict(type='response.completed', response=dict(
        status='completed', output=[dict(type='function_call', **fn)],
    )))
    chat_body = json.dumps(dict(choices=[dict(message=dict(tool_calls=[dict(function=fn)]))]))

    class Socket:
        def __init__(self, first: bool) -> None:
            self._first = first

        def send(self, _data: str) -> None:
            pass

        def recv(self, timeout: float) -> str:
            if self._first:
                raise OSError('drop')
            return completed

        def close(self) -> None:
            counts['close'] += 1
            if self._first:
                raise first_close

    def connect(**_kwargs):
        counts['connect'] += 1
        if counts['connect'] == 2 and route == '404':
            raise OpenAIHttpError(404, 'upgrade refused')
        return Socket(counts['connect'] == 1)

    def http(_self, **_kwargs):
        return CurlResponse(chat_body if route == 'chat' else ('data: ' + completed), 200)

    tool = dict(type='function', name='choose_timing_trial', parameters={'type': 'object'})
    with ExitStack() as stack:
        stack.enter_context(patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS))
        stack.enter_context(patch.object(vw, 'open_responses_websocket', connect))
        stack.enter_context(patch.object(CurlHttpTransport, 'request', http))
        with pytest.raises(OpenAITransportError):
            client._request_function(instructions='i', tool=tool, prompt_text='p', images=[], cancel=None)
        if consume_first:
            assert client.consume_close_error() is first_close
            assert client.consume_close_error() is None
        if route == 'sse':
            cfg['responsesWebSocket'] = False
        elif route == 'chat':
            cfg['apiStyle'] = 'chat_completions'
        elif route == 'config':
            stack.enter_context(patch.object(client, '_load_provider_config', side_effect=ValueError('offline')))
        actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
        epoch = Event()
        event = dict(frame=10, policy=2, status='running')
        actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
        assert CANARY not in json.dumps(event)
        assert client.consume_close_error() is None
        client.close()
    assert counts['close'] == 1 + int(route == 'ws')
    if route == 'config':
        assert event['status'] == 'failed' and event['failure']['stage'] == 'request_preflight'
        assert 'cleanup_error' not in event
    else:
        assert event['status'] == 'ready' and bool(actor.completed) and 'cleanup_error' not in event


@pytest.mark.parametrize('early_consume', (True, False))
def test_ws_session_close_error_is_delivered_exactly_once(early_consume: bool) -> None:
    session = vw.ResponsesWebSocketSession()
    cleanup = RuntimeError(CANARY)
    closes = [0]

    class Socket:
        def send(self, _data: str) -> None:
            pass

        def recv(self, timeout: float) -> str:
            raise OSError('drop')

        def close(self) -> None:
            closes[0] += 1
            raise cleanup

    with patch.object(vw, 'open_responses_websocket', return_value=Socket()):
        with pytest.raises(OpenAITransportError):
            session.request_function(
                http_url=CREDS.base_url + '/responses', headers={}, payload={},
                function_name='choose_timing_trial', timeout_sec=5.0, cancel=None,
            )
    first_read = session.consume_close_error() if early_consume else None
    raised = None
    try:
        session.close()
    except Exception as exc:
        raised = exc
    final_read = session.consume_close_error()
    session.close()
    assert closes[0] == 1 and session.consume_close_error() is None
    if early_consume:
        assert first_read is cleanup and raised is None and final_read is None
    else:
        assert first_read is None and raised is cleanup and final_read is None
