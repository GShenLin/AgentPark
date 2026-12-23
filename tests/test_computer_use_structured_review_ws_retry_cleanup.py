"""Offline regressions for WebSocket cleanup ownership across retries inside one structured_review."""
from __future__ import annotations

from contextlib import ExitStack
import gc
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from unittest.mock import patch
import weakref

from pydantic import BaseModel
import pytest

from src.computer_use.fast_actor import vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.tactics import TacticalActor
from src.computer_use.fast_actor.vision_response import VisualResponseError
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.providers.openai_transport_errors import OpenAIHttpError
from src.runtime_cancellation import CancellationRequested

CANARY = 'SECRET_IN_REVIEW_CLEANUP'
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


class _SimpleDecision(BaseModel):
    ok: bool
    note: str


def _completed_event(tool: str, payload: dict) -> dict:
    return dict(
        type='response.completed',
        response=dict(
            status='completed',
            output=[dict(type='function_call', name=tool, arguments=json.dumps(payload))],
        ),
    )


def _run_in_review_ws(*, mode: str, close_at: int, ambient: bool = False, fallback_404_on_second: bool = False) -> dict:
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    sockets: list[int] = []
    socket_closes: list[int] = []
    sends = [0]
    cancel = Event()
    close_err = RuntimeError(CANARY)

    def deliver() -> dict:
        attempt = sends[0]
        if mode == 'incomplete_always' or (mode.startswith('incomplete') and attempt == 1):
            return dict(type='response.incomplete', response=dict(status='incomplete'))
        if mode == 'incomplete_429':
            return dict(type='error', error=dict(status_code=429, code='rate_limit_exceeded', message=CANARY))
        if mode == 'incomplete_cancel':
            cancel.set()
            return dict(type='response.created')
        return _completed_event('check_step', dict(ok=True, note='done'))

    def open_ws(**_kwargs):
        idx = len(sockets) + 1
        if idx == 2 and fallback_404_on_second:
            raise OpenAIHttpError(404, 'upgrade unsupported')
        sockets.append(idx)

        def close_sock() -> None:
            socket_closes.append(idx)
            if idx == close_at:
                raise close_err

        def send(_text: str) -> None:
            sends[0] += 1

        return NS(send=send, recv=lambda timeout: json.dumps(deliver()), close=close_sock)

    def http_fallback(_self, **_kwargs):
        assert fallback_404_on_second
        sends[0] += 1
        return CurlResponse('data: ' + json.dumps(_completed_event('check_step', dict(ok=True, note='done'))), 200)

    def execute() -> tuple[object | None, Exception | None, Exception | None, Exception | None]:
        res = primary = close_raised = consumed = None
        try:
            try:
                res = client.structured_review(
                    'check_step', _SimpleDecision, 'Return decision.', 'Check one step.',
                    prompt_text='{}', images=[], cancel=cancel,
                )
            except BaseException as exc:
                primary = exc
            finally:
                try:
                    client.close()
                except Exception as exc:
                    close_raised = exc
                consumed = client.consume_close_error()
        finally:
            # Second close and consume must be idempotent and never re-deliver.
            client.close()
            assert client.consume_close_error() is None
        return res, primary, close_raised, consumed

    with ExitStack() as stack:
        stack.enter_context(patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS))
        stack.enter_context(patch.object(vw, 'open_responses_websocket', open_ws))
        stack.enter_context(patch.object(CurlHttpTransport, 'request', http_fallback))
        if ambient:
            try:
                raise LookupError('unrelated outer exception')
            except LookupError:
                res, primary, close_raised, consumed = execute()
        else:
            res, primary, close_raised, consumed = execute()

    trace = client.last_structured_review
    assert trace is not None
    assert sockets == socket_closes
    return dict(
        result=res,
        primary=primary,
        close_raised=close_raised,
        consumed=consumed,
        close_err=close_err,
        sends=sends[0],
        sockets=sockets,
        trace=trace.to_receipt(),
    )


@pytest.mark.parametrize('ambient', (False, True))
@pytest.mark.parametrize('close_at', (0, 1, 2))
def test_in_review_repaired_retry_surfaces_first_or_second_socket_close_error_once(
    ambient: bool, close_at: int,
) -> None:
    out = _run_in_review_ws(mode='incomplete_once', close_at=close_at, ambient=ambient)
    assert out['primary'] is None
    assert out['sends'] == 2 and out['sockets'] == [1, 2]
    assert out['trace']['attempts'] == 2 and out['trace']['retries'] == 1
    assert out['trace']['outcome'] == 'repaired'
    if close_at == 0:
        assert out['result'] == _SimpleDecision(ok=True, note='done')
        assert out['close_raised'] is None and out['consumed'] is None
    else:
        assert out['close_raised'] is out['close_err']
        assert out['consumed'] is None


def test_in_review_first_socket_close_error_survives_second_attempt_404_http_fallback() -> None:
    out = _run_in_review_ws(mode='incomplete_once', close_at=1, fallback_404_on_second=True)
    assert out['primary'] is None and out['sends'] == 2 and out['sockets'] == [1]
    assert out['trace']['outcome'] == 'repaired'
    assert out['close_raised'] is out['close_err']
    assert out['consumed'] is None


@pytest.mark.parametrize(
    ('mode', 'expected_primary', 'expected_sends', 'expected_outcome'),
    (
        ('incomplete_always', VisualResponseError, 4, 'failed'),
        ('incomplete_429', OpenAIHttpError, 2, 'failed'),
        ('incomplete_cancel', CancellationRequested, 2, 'cancelled'),
    ),
)
@pytest.mark.parametrize('close_at', (0, 1))
def test_in_review_terminal_failure_preserves_primary_budget_and_first_close_error(
    mode: str, expected_primary: type[BaseException], expected_sends: int, expected_outcome: str, close_at: int,
) -> None:
    out = _run_in_review_ws(mode=mode, close_at=close_at)
    assert isinstance(out['primary'], expected_primary)
    assert out['sends'] == expected_sends and out['sockets'] == list(range(1, expected_sends + 1))
    assert out['trace']['attempts'] == expected_sends
    assert out['trace']['retries'] == expected_sends - 1
    assert out['trace']['outcome'] == expected_outcome
    assert out['close_raised'] is None
    if close_at == 1:
        assert out['consumed'] is out['close_err']
    else:
        assert out['consumed'] is None


@pytest.mark.parametrize('mode', ('incomplete_once', 'incomplete_429', 'incomplete_cancel'))
def test_tactical_actor_blocks_publish_or_records_cleanup_on_in_review_first_close_error(mode: str) -> None:
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    epoch = Event()
    sends = [0]
    sockets: list[int] = []
    socket_closes: list[int] = []

    def deliver() -> dict:
        if sends[0] == 1:
            return dict(type='response.incomplete', response=dict(status='incomplete'))
        if mode == 'incomplete_429':
            return dict(type='error', error=dict(status_code=429, code='rate_limit_exceeded', message=CANARY))
        if mode == 'incomplete_cancel':
            epoch.set()
            return dict(type='response.created')
        return _completed_event('choose_timing_trial', CHOICE)

    def open_ws(**_kwargs):
        idx = len(sockets) + 1
        sockets.append(idx)

        def close_sock() -> None:
            socket_closes.append(idx)
            if idx == 1:
                raise RuntimeError(CANARY)

        def send(_text: str) -> None:
            sends[0] += 1

        return NS(send=send, recv=lambda timeout: json.dumps(deliver()), close=close_sock)

    actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=10, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws):
        actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
    assert CANARY not in json.dumps(event)
    assert sockets == socket_closes == [1, 2] and sends[0] == 2
    assert not actor.completed and client.consume_close_error() is None
    if mode == 'incomplete_once':
        assert event['status'] == 'failed' and event['failure']['stage'] == 'client_close'
        assert event['review']['outcome'] == 'repaired' and 'cleanup_error' not in event
    elif mode == 'incomplete_429':
        assert event['status'] == 'failed' and event['failure']['http_status'] == 429
        assert event['cleanup_error']['stage'] == 'client_close'
    else:
        assert event['status'] == 'cancelled' and event['cleanup_error']['stage'] == 'client_close'


def test_two_independent_structured_reviews_do_not_leak_first_socket_close_error() -> None:
    cfg = dict(WS_CFG)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    sockets: list[int] = []
    socket_closes: list[int] = []
    first_close_err = RuntimeError(CANARY)

    def open_ws(**_kwargs):
        idx = len(sockets) + 1
        sockets.append(idx)

        def recv(timeout: float) -> str:
            if idx == 1:
                return json.dumps(dict(type='error', error=dict(status_code=429, code='rate_limit_exceeded')))
            return json.dumps(_completed_event('check_step', dict(ok=True, note='second')))

        def close_sock() -> None:
            socket_closes.append(idx)
            if idx == 1:
                raise first_close_err

        return NS(send=lambda _text: None, recv=recv, close=close_sock)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws):
        # First independent review fails and leaves its cleanup error unconsumed on the client.
        with pytest.raises(OpenAIHttpError):
            client.structured_review(
                'check_step', _SimpleDecision, 'Return decision.', 'First request.',
                prompt_text='{}', images=[], cancel=None,
            )
        # Second independent review on the same client succeeds and closes cleanly without inheriting first_close_err.
        result = client.structured_review(
            'check_step', _SimpleDecision, 'Return decision.', 'Second request.',
            prompt_text='{}', images=[], cancel=None,
        )
        assert result == _SimpleDecision(ok=True, note='second')
        client.close()
        assert client.consume_close_error() is None
    assert sockets == socket_closes == [1, 2]


@pytest.mark.parametrize('primary', ('repaired', 'failed'))
@pytest.mark.parametrize('final_route', ('ws', 'sse', 'chat'))
@pytest.mark.parametrize('consume_each', (False, True))
def test_repeated_independent_reviews_release_past_close_errors_and_images_on_new_operation(
    primary: str, final_route: str, consume_each: bool,
) -> None:
    class Picture(str):
        pass

    class CleanupError(RuntimeError):
        def __init__(self, ordinal: int) -> None:
            super().__init__('offline')
            self.ordinal = ordinal

    cfg = dict(WS_CFG)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    pic_refs: list[weakref.ReferenceType] = []
    err_refs: list[weakref.ReferenceType] = []
    created, closed = [], []
    turn = attempt = 0
    fn = dict(type='function_call', name='check_step', arguments='{"ok":true,"note":"ok"}')
    valid_ev = dict(type='response.completed', response=dict(status='completed', output=[fn]))
    inc_ev = dict(type='response.incomplete', response=dict(status='incomplete'))
    err_429 = dict(type='error', error=dict(status_code=429, code='rate_limit_exceeded', message=CANARY))

    def open_ws(**_kwargs):
        sock = len(created) + 1
        created.append(sock)

        def send(_raw: str) -> None:
            nonlocal attempt
            attempt += 1

        def recv(timeout: float) -> str:
            if turn <= 12 and attempt == 1:
                return json.dumps(inc_ev if primary == 'repaired' else err_429)
            return json.dumps(valid_ev)

        def close_sock() -> None:
            closed.append(sock)
            if turn <= 12:
                fault = CleanupError(turn)
                err_refs.append(weakref.ref(fault))
                raise fault

        return NS(send=send, recv=recv, close=close_sock)

    def http(_self, **_kwargs):
        nonlocal attempt
        attempt += 1
        if final_route == 'sse':
            return CurlResponse('data: ' + json.dumps(valid_ev) + '\n\n', 200)
        return CurlResponse(json.dumps(dict(choices=[dict(message=dict(tool_calls=[dict(function=fn)]))])), 200)

    def run_review() -> _SimpleDecision:
        pic = Picture('eA==' * 8)
        if turn <= 12:
            pic_refs.append(weakref.ref(pic))
        return client.structured_review(
            'check_step', _SimpleDecision, 'Return decision.', 'Check one step.',
            prompt_text='{}', images=[('frame', 'image/jpeg', pic)], cancel=None,
        )

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws), \
            patch.object(CurlHttpTransport, 'request', http):
        for turn in range(1, 13):
            attempt = 0
            if primary == 'repaired':
                assert run_review().ok
            else:
                with pytest.raises(OpenAIHttpError):
                    run_review()
            assert getattr(client.last_close_error, 'ordinal', None) == turn
            if consume_each:
                assert getattr(client.consume_close_error(), 'ordinal', None) == turn
                assert client.consume_close_error() is None

        turn = 13
        attempt = 0
        if final_route == 'sse':
            cfg['responsesWebSocket'] = False
        elif final_route == 'chat':
            cfg['apiStyle'] = 'chat_completions'
        assert run_review().ok
        assert client.last_close_error is None
        assert client.consume_close_error() is None
        gc.collect()
        assert [r() for r in pic_refs if r() is not None] == []
        assert [r() for r in err_refs if r() is not None] == []
        client.close()
        assert client.consume_close_error() is None
    assert created == closed
