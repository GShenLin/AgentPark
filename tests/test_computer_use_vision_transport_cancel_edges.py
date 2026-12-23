"""Offline regressions for pre-send and post-recv cancellation boundaries across visual transports."""
from __future__ import annotations

from contextlib import ExitStack
import json
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

from pydantic import BaseModel
import pytest

from src.computer_use.fast_actor import vision_chat_compat as vchat, vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.vision_response import VisualResponseError
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse
from src.providers.responses_websocket_handshake import ResponsesWebSocketUnavailable
from src.runtime_cancellation import CancellationRequested

CANARY = 'SECRET_CANCEL_EDGE'
CREDS = NS(base_url='https://offline.invalid/v1', headers={'Authorization': 'Bearer ' + CANARY})
TOOL = dict(type='function', name='check_step', parameters={'type': 'object'})


class _StepResult(BaseModel):
    ok: bool


def _ws_completed(name: str = 'check_step', args: dict | None = None) -> str:
    payload = {'ok': True} if args is None else args
    return json.dumps(dict(
        type='response.completed',
        response=dict(status='completed', output=[dict(type='function_call', name=name, arguments=json.dumps(payload))]),
    ))


def _chat_completed(name: str = 'check_step', args: dict | None = None) -> str:
    payload = {'ok': True} if args is None else args
    return json.dumps(dict(
        choices=[dict(message=dict(tool_calls=[dict(function=dict(name=name, arguments=json.dumps(payload)))]))],
    ))


@pytest.mark.parametrize('channel', ('http', 'ws', 'chat'))
def test_cancel_during_credential_resolution_prevents_send_and_socket_open(channel: str) -> None:
    cfg = dict(
        apiStyle='chat_completions' if channel == 'chat' else 'responses',
        responsesWebSocket=(channel == 'ws'),
    )
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=(channel == 'ws')), provider_config=cfg)
    cancel = Event()
    sends = [0]
    ws_opens = [0]

    def resolve(_raw):
        cancel.set()
        return CREDS

    def open_ws(**_kwargs):
        ws_opens[0] += 1
        raise AssertionError('must not open socket after cancellation')

    def http(_self, **_kwargs):
        sends[0] += 1
        raise AssertionError('must not send HTTP after cancellation')

    with patch.object(vc, 'resolve_provider_request_credentials', resolve), \
            patch.object(vw, 'open_responses_websocket', open_ws), \
            patch.object(CurlHttpTransport, 'request', http):
        with pytest.raises(CancellationRequested):
            client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=cancel)
        client.close()
    assert sends[0] == 0 and ws_opens[0] == 0 and client.consume_close_error() is None


@pytest.mark.parametrize('close_fault', (False, True))
def test_cancel_during_ws_connect_blocks_send_and_preserves_single_close(close_fault: bool) -> None:
    cfg = dict(apiStyle='responses', responsesWebSocket=True)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    cancel = Event()
    counts = dict(open=0, send=0, close=0)
    close_err = RuntimeError(CANARY)

    def open_ws(**_kwargs):
        counts['open'] += 1
        cancel.set()

        def send(_raw: str) -> None:
            counts['send'] += 1
            raise AssertionError('must not send after connect cancellation')

        def close_sock() -> None:
            counts['close'] += 1
            if close_fault:
                raise close_err

        return NS(send=send, recv=lambda timeout: _ws_completed(), close=close_sock)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws):
        with pytest.raises(CancellationRequested):
            client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=cancel)
        client.close()
        cleanup = client.consume_close_error()
        assert client.consume_close_error() is None
    assert counts == dict(open=1, send=0, close=1)
    assert cleanup is (close_err if close_fault else None)


@pytest.mark.parametrize('cancel_on_upgrade', (False, True))
def test_cancel_during_ws_upgrade_fallback_blocks_http_send_while_healthy_fallback_succeeds(
    cancel_on_upgrade: bool,
) -> None:
    cfg = dict(apiStyle='responses', responsesWebSocket=True)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    cancel = Event()
    http_sends = [0]

    def open_ws(**_kwargs):
        if cancel_on_upgrade:
            cancel.set()
        raise ResponsesWebSocketUnavailable('upgrade unsupported')

    def http(_self, **_kwargs):
        http_sends[0] += 1
        return CurlResponse('data: ' + _ws_completed(), 200)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws), \
            patch.object(CurlHttpTransport, 'request', http):
        if cancel_on_upgrade:
            with pytest.raises(CancellationRequested):
                client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=cancel)
            assert http_sends[0] == 0
        else:
            args = client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=cancel)
            assert json.loads(args) == {'ok': True} and http_sends[0] == 1
        client.close()


@pytest.mark.parametrize('channel', ('responses_http', 'chat_http'))
@pytest.mark.parametrize('cancel_on_backoff', (False, True))
def test_cancel_at_unsent_retry_backoff_boundary_blocks_retry_while_healthy_retry_recovers(
    channel: str, cancel_on_backoff: bool,
) -> None:
    is_chat = channel == 'chat_http'
    cfg = dict(apiStyle='chat_completions' if is_chat else 'responses', responsesWebSocket=False)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
    cancel = Event()
    attempts = [0]

    def http(_self, **_kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise CurlNetworkError(CANARY, unsent=True, curl_exit_code=6)
        body = _chat_completed() if is_chat else ('data: ' + _ws_completed())
        return CurlResponse(body, 200)

    def fake_sleep(_seconds: float, _cancel) -> None:
        if cancel_on_backoff:
            cancel.set()

    with ExitStack() as stack:
        stack.enter_context(patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS))
        stack.enter_context(patch.object(vc, 'sleep_with_cancel', fake_sleep))
        stack.enter_context(patch.object(vchat, 'sleep_with_cancel', fake_sleep))
        stack.enter_context(patch.object(CurlHttpTransport, 'request', http))
        if cancel_on_backoff:
            with pytest.raises(CancellationRequested):
                client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=cancel)
            assert attempts[0] == 1
        else:
            args = client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=cancel)
            assert json.loads(args) == {'ok': True} and attempts[0] == 2
        client.close()


@pytest.mark.parametrize('mode', ('schema', 'wrong_tool', 'incomplete'))
@pytest.mark.parametrize('close_fault', (False, True))
def test_ws_last_reply_cancel_during_recv_preserves_cancel_and_cleanup(mode: str, close_fault: bool) -> None:
    cfg = dict(apiStyle='responses', responsesWebSocket=True)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    cancel = Event()
    sends = [0]
    opened: list[int] = []
    closed: list[int] = []
    close_err = RuntimeError(CANARY)

    def reply() -> str:
        if sends[0] == 4:
            cancel.set()
        if mode == 'incomplete':
            return json.dumps(dict(type='response.incomplete', response=dict(status='incomplete')))
        if mode == 'wrong_tool':
            return _ws_completed(name='wrong_tool')
        return _ws_completed(args={})

    def open_ws(**_kwargs):
        idx = len(opened) + 1
        opened.append(idx)

        def send(_raw: str) -> None:
            sends[0] += 1

        def close_sock() -> None:
            closed.append(idx)
            if close_fault and sends[0] == 4:
                raise close_err

        return NS(send=send, recv=lambda timeout: reply(), close=close_sock)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws):
        with pytest.raises(CancellationRequested):
            client.structured_review(
                'check_step', _StepResult, 'Return ok.', 'Check step.',
                prompt_text='{}', images=[], cancel=cancel,
            )
        client.close()
        cleanup = client.consume_close_error()
        assert client.consume_close_error() is None
    assert sends[0] == 4 and opened == closed
    assert client.last_structured_review is not None and client.last_structured_review.outcome == 'cancelled'
    assert cleanup is (close_err if close_fault else None)


@pytest.mark.parametrize('fourth_succeeds', (True, False))
def test_ws_fourth_attempt_without_cancel_still_repairs_or_exhausts_budget(fourth_succeeds: bool) -> None:
    cfg = dict(apiStyle='responses', responsesWebSocket=True)
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    sends = [0]
    opened: list[int] = []
    closed: list[int] = []

    def open_ws(**_kwargs):
        idx = len(opened) + 1
        opened.append(idx)

        def send(_raw: str) -> None:
            sends[0] += 1

        def recv(timeout: float) -> str:
            if fourth_succeeds and sends[0] == 4:
                return _ws_completed(args={'ok': True})
            return json.dumps(dict(type='response.incomplete', response=dict(status='incomplete')))

        return NS(send=send, recv=recv, close=lambda: closed.append(idx))

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws):
        if fourth_succeeds:
            result = client.structured_review(
                'check_step', _StepResult, 'Return ok.', 'Check step.',
                prompt_text='{}', images=[], cancel=Event(),
            )
            assert result == _StepResult(ok=True)
            assert client.last_structured_review.outcome == 'repaired'
        else:
            with pytest.raises(VisualResponseError):
                client.structured_review(
                    'check_step', _StepResult, 'Return ok.', 'Check step.',
                    prompt_text='{}', images=[], cancel=Event(),
                )
            assert client.last_structured_review.outcome == 'failed'
        client.close()
    assert sends[0] == 4 and opened == closed and client.last_structured_review.attempts == 4
