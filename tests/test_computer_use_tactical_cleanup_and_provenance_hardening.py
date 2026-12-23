"""Offline regressions for repeated close preservation, unowned WS isolation, cleanup reader faults, and field provenance."""
from __future__ import annotations

from dataclasses import fields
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
from src.computer_use.fast_actor.vision_response import VisualRequestError, VisualResponseError
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.providers.openai_transport_errors import OpenAIHttpError, OpenAITransportError

CANARY = 'SECRET_HARDEN_94AF'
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
COMPLETED = json.dumps(dict(
    type='response.completed',
    response=dict(status='completed', output=[dict(
        type='function_call', name='choose_timing_trial', arguments=json.dumps(CHOICE),
    )]),
))
TOOL = dict(type='function', name='choose_timing_trial', parameters={'type': 'object'})


def test_repeated_client_close_preserves_unconsumed_close_error_until_consumed_once() -> None:
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    err1 = RuntimeError(CANARY)
    closes = [0]

    def open_ws(**_kwargs):
        def close_sock() -> None:
            closes[0] += 1
            raise err1

        return NS(send=lambda _d: None, recv=lambda timeout: (_ for _ in ()).throw(OSError('drop')), close=close_sock)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'open_responses_websocket', open_ws):
        with pytest.raises(OpenAITransportError):
            client._request_function(instructions='i', tool=TOOL, prompt_text='p', images=[], cancel=None)
        assert client.last_close_error is err1
        client.close()
        assert client.last_close_error is err1
        client.close()  # Second close must NOT erase an unconsumed error.
        assert client.last_close_error is err1
        assert client.consume_close_error() is err1
        assert client.consume_close_error() is None
        assert client.last_close_error is None
    assert closes[0] == 1


@pytest.mark.parametrize('second_fails', (False, True))
def test_unowned_ws_session_requests_do_not_inherit_prior_unread_close_error(second_fails: bool) -> None:
    session = vw.ResponsesWebSocketSession()
    flags = [RuntimeError('first_' + CANARY), ValueError('second_' + CANARY)]
    opened = [0]
    closes = [0]

    def open_ws(**_kwargs):
        idx = opened[0]
        opened[0] += 1

        def recv(timeout: float) -> str:
            if idx == 0 or second_fails:
                raise OSError('drop')
            return COMPLETED

        def close_sock() -> None:
            closes[0] += 1
            if idx == 0 or second_fails:
                raise flags[idx]

        return NS(send=lambda _d: None, recv=recv, close=close_sock)

    with patch.object(vw, 'open_responses_websocket', open_ws):
        with pytest.raises(OpenAITransportError):
            session.request_function(
                http_url=CREDS.base_url + '/responses', headers={}, payload={},
                function_name='choose_timing_trial', timeout_sec=4.0, cancel=None,
            )
        assert session.last_close_error is flags[0]
        # Do NOT consume flags[0]; start an independent unowned second request.
        if second_fails:
            with pytest.raises(OpenAITransportError):
                session.request_function(
                    http_url=CREDS.base_url + '/responses', headers={}, payload={},
                    function_name='choose_timing_trial', timeout_sec=4.0, cancel=None,
                )
            assert session.last_close_error is flags[1]
            with pytest.raises(ValueError) as exc_info:
                session.close()
            assert exc_info.value is flags[1]
        else:
            args, _ = session.request_function(
                http_url=CREDS.base_url + '/responses', headers={}, payload={},
                function_name='choose_timing_trial', timeout_sec=4.0, cancel=None,
            )
            assert json.loads(args)['reason'] == 'observed'
            assert session.last_close_error is None
            session.close()
        assert session.consume_close_error() is None
        session.close()
    assert opened[0] == 2 and closes[0] == 2


@pytest.mark.parametrize('primary', ('success', 'http', 'cancel', 'expired', 'cancel_close'))
@pytest.mark.parametrize('mode', ('clean', 'direct', 'pending', 'one_lookup', 'attr', 'getter', 'invoke'))
def test_tactical_cleanup_reader_reads_at_most_once_and_isolates_faults(primary: str, mode: str) -> None:
    epoch = Event()
    counts = dict(closes=0, getters=0, reads=0)

    class Client(vc.OpenAIResponsesFastVisionClient):
        def close(self) -> None:
            counts['closes'] += 1
            super().close()
            if primary == 'cancel_close':
                epoch.set()
            if mode == 'direct':
                raise RuntimeError(CANARY)

        @property
        def consume_close_error(self):
            counts['getters'] += 1
            if mode == 'attr':
                raise AttributeError(CANARY)
            if mode == 'getter' or (mode == 'one_lookup' and counts['getters'] > 1):
                raise LookupError(CANARY)

            def _consume():
                counts['reads'] += 1
                if mode == 'invoke':
                    raise LookupError(CANARY)
                if mode == 'pending':
                    return RuntimeError(CANARY)
                return None

            return _consume

    client = Client(FastActorConfig(use_websocket=False), provider_config=dict(WS_CFG, responsesWebSocket=False))
    actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=10, policy=2, status='running')

    def http(_self, **_kwargs):
        if primary == 'cancel':
            epoch.set()
        if primary == 'http':
            return CurlResponse('{}', 429)
        if primary == 'expired':
            return CurlResponse('data: {"type":"response.incomplete"}', 200)
        return CurlResponse('data: ' + COMPLETED, 200)

    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(CurlHttpTransport, 'request', http):
        started = monotonic() - (100.0 if primary == 'expired' else 0.0)
        actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, started, CONTEXT, event, epoch)
    assert counts['closes'] == 1 and counts['getters'] <= 1 and counts['reads'] <= 1
    assert CANARY not in json.dumps(event)
    if mode in ('clean', 'one_lookup'):
        expected_status = dict(success='ready', http='failed', cancel='cancelled', expired='obsolete', cancel_close='cancelled')[primary]
        assert event['status'] == expected_status and 'cleanup_error' not in event
    elif primary == 'success':
        assert event['status'] == 'failed' and not actor.completed
        assert event['failure']['stage'] == 'client_close'
    else:
        expected_status = dict(http='failed', cancel='cancelled', expired='obsolete', cancel_close='cancelled')[primary]
        assert event['status'] == expected_status and not actor.completed
        assert event['cleanup_error']['stage'] == 'client_close'
        if primary == 'http':
            assert event['failure']['http_status'] == 429


def test_tactical_cleanup_accepts_minimal_client_without_consume_close_error() -> None:
    epoch = Event()
    closed = [0]

    class MinimalClient:
        def structured_review(self, *_args, **_kwargs):
            from src.computer_use.fast_actor.learning.tactics_contracts import Choice
            return Choice.model_validate(CHOICE)

        def close(self) -> None:
            closed[0] += 1

    actor = TacticalActor(lambda: MinimalClient(), CANARY, NS(fast_note=None), None)
    event = dict(frame=10, policy=2, status='running')
    actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
    assert closed[0] == 1 and event['status'] == 'ready' and len(actor.completed) == 1


@pytest.mark.parametrize(
    ('field_name', 'err_cls', 'legacy'),
    (
        ('http_status', AttributeError, False),
        ('http_status', AttributeError, True),
        ('http_status', LookupError, True),
        ('provider_code', AttributeError, False),
        ('reason_code', AttributeError, False),
    ),
)
def test_declared_field_attribute_error_is_recorded_and_never_falls_through_to_template_status(
    field_name: str, err_cls: type[Exception], legacy: bool,
) -> None:
    class BrokenField(VisualRequestError):
        def __init__(self) -> None:
            msg = 'Responses choose_timing_trial request failed (HTTP 502): ' + CANARY
            super().__init__(msg, **({} if legacy else dict(reason_code='provider_http_error', http_status=429)))
            self.reads = 0

        def __getattribute__(self, name: str):
            if name == field_name:
                self.reads += 1
                raise err_cls(CANARY)
            return super().__getattribute__(name)

    err = BrokenField()
    client = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=False), provider_config=dict(WS_CFG, responsesWebSocket=False),
    )
    epoch = Event()
    actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=10, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(CurlHttpTransport, 'request', side_effect=err):
        actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
    assert err.reads == 1 and CANARY not in json.dumps(event)
    assert event['failure']['metadata_error'] == {'field': field_name, 'error_type': err_cls.__name__}
    if field_name == 'http_status':
        assert 'http_status' not in event['failure']


@pytest.mark.parametrize('mode', ('constant', 'changes', 'fault'))
def test_ws_origin_read_once_and_origin_fault_never_promotes_inferred_status(mode: str) -> None:
    observed: list[OpenAIHttpError] = []

    class OriginError(OpenAIHttpError):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.reads = 0
            observed.append(self)

        def __getattribute__(self, name: str):
            if name == '_from_ws_event':
                self.reads += 1
                if mode == 'changes' and self.reads > 1:
                    return False
                if mode == 'fault':
                    raise LookupError(CANARY)
            return super().__getattribute__(name)

    body = json.dumps(dict(type='error', error=dict(type='rate_limit_exceeded', message=CANARY)))
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=dict(WS_CFG))
    epoch = Event()
    actor = TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=10, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=CREDS), \
            patch.object(vw, 'OpenAIHttpError', OriginError), \
            patch.object(vw, 'open_responses_websocket', return_value=NS(
                send=lambda _d: None, recv=lambda timeout: body, close=lambda: None,
            )):
        actor._choose(NS(frame=10, policy=2, jpeg=b'x'), epoch, monotonic(), CONTEXT, event, epoch)
    assert len(observed) == 1 and observed[0].reads == 1 and observed[0].status_code == 429
    assert CANARY not in json.dumps(event)
    assert 'http_status' not in event['failure']
    assert event['failure']['reason'] == 'request_error'
    if mode == 'fault':
        assert event['failure']['metadata_error'] == {'field': '_from_ws_event', 'error_type': 'LookupError'}


def test_structured_review_trace_does_not_retain_raw_exception_or_images_after_repair() -> None:
    class Reply(BaseModel):
        ok: bool

    class Images(list):
        pass

    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(), provider_config={})
    sent = [0]

    def request(**_kwargs) -> str:
        sent[0] += 1
        if sent[0] == 1:
            raise VisualResponseError(CANARY, reason_code='incomplete_tool_call')
        return '{"ok":true}'

    client._request_function = request
    images = Images([('offline', 'image/jpeg', 'eA==')])
    ref = weakref.ref(images)
    result = client.structured_review('check', Reply, 'i', 'd', prompt_text='{}', images=images, cancel=None)
    assert result.ok
    client.close()
    del images
    gc.collect()
    trace = client.last_structured_review
    assert trace is not None and trace.outcome == 'repaired'
    assert not any(f.name == 'last_error_exc' for f in fields(trace))
    assert not isinstance(getattr(trace, 'last_error_exc', None), BaseException)
    assert ref() is None
    assert CANARY not in json.dumps(trace.to_receipt())
