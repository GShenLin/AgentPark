"""Independent offline regression tests for WS close isolation, preflight errors, and structured HTTP/SSE/WS codes."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_chat_compat as chat, vision_client as vc, vision_ws as vw
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning import tactics as ta
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
from src.providers.openai_transport_errors import OpenAIHttpError
from src.providers.provider_errors import ProviderHttpError

CANARY = 'TRANSPORT_CANARY_E139'
TOOL = 'choose_timing_trial'
BASE = 'https://offline.invalid/v1'
CTX = dict(
    goal=CANARY + '_goal',
    advice=None,
    moves=[dict(id=5)],
    labels={1: ['combat', 'f', 'hold', CANARY, 'observed', None]},
)
DEFERRED = dict(recall=[], experiment=None, interaction=None, reason='ok', used_note=False)
GUARD_EXP = dict(
    binding=1, companion=None, earliest_ms=180, latest_ms=80, hold_ms=100,
    interrupt=True, fallback_binding=None, fallback_companion=None, fallback_hold_ms=None,
)
GUARD_CHOICE = dict(DEFERRED, experiment=GUARD_EXP)
INVALID = dict(DEFERRED, reason=CANARY * 14)


def _ws_event(payload: dict) -> str:
    return json.dumps(dict(
        type='response.completed',
        response=dict(
            status='completed',
            output=[dict(type='function_call', name=TOOL, arguments=json.dumps(payload))],
        ),
    ))


def _run_ws(
    *,
    recv_fn,
    send_fn=None,
    close_fails=False,
    open_exc=None,
    now_box=None,
    use_real_creds=False,
):
    clock = [1.0] if now_box is None else now_box
    epoch = Event()
    counts = dict(open=0, send=0, close=0, creds=0)
    cfg = dict(apiStyle='responses', responsesWebSocket=True, baseUrl=BASE, authMode='api_key', apiKey='')
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=True), provider_config=cfg)
    real_resolve = vc.resolve_provider_request_credentials

    def creds(conf):
        counts['creds'] += 1
        if use_real_creds:
            return real_resolve(conf)
        return NS(base_url=BASE, headers={'Authorization': 'Bearer ' + CANARY})

    class FakeSocket:
        def send(self, raw):
            counts['send'] += 1
            if send_fn is not None:
                send_fn(counts['send'], epoch, clock, raw)

        def recv(self, timeout):
            return recv_fn(counts['send'], epoch, clock)

        def close(self):
            counts['close'] += 1
            if close_fails:
                raise RuntimeError(CANARY + '_close')

    def fake_open(**_kw):
        counts['open'] += 1
        if open_exc is not None:
            raise open_exc
        return FakeSocket()

    actor = ta.TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=50, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', creds), \
         patch.object(vw, 'open_responses_websocket', fake_open), \
         patch.object(ta, 'monotonic', lambda: clock[0]):
        actor._choose(NS(frame=50, policy=2, jpeg=b'img'), epoch, clock[0], CTX, event, epoch)
    assert CANARY not in json.dumps(event)
    return actor, event, counts, client


@pytest.mark.parametrize('payload,expected_ok_status', [(DEFERRED, 'deferred'), (GUARD_CHOICE, 'ready')])
def test_ws_close_failure_blocks_publishing_without_double_close(payload, expected_ok_status):
    # Normal close publishes proposal.
    actor_ok, ev_ok, counts_ok, client_ok = _run_ws(recv_fn=lambda _n, _ep, _clk: _ws_event(payload), close_fails=False)
    assert counts_ok['open'] == 1 and counts_ok['close'] == 1
    assert ev_ok['status'] == expected_ok_status and len(actor_ok.completed) == 1
    client_ok.close()  # Idempotent second close.
    assert counts_ok['close'] == 1

    # Failing socket close prevents queueing and reports stage='client_close'.
    actor_bad, ev_bad, counts_bad, client_bad = _run_ws(recv_fn=lambda _n, _ep, _clk: _ws_event(payload), close_fails=True)
    assert counts_bad['open'] == 1 and counts_bad['close'] == 1
    assert len(actor_bad.completed) == 0 and 'plan' not in ev_bad
    assert ev_bad['status'] == 'failed' and ev_bad['error'] == 'RuntimeError'
    assert ev_bad['failure'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}
    assert 'cleanup_error' not in ev_bad and ev_bad['review']['outcome'] == 'succeeded'
    client_bad.close()  # Idempotent second close does not re-raise or double-close.
    assert counts_bad['close'] == 1


def test_ws_close_failure_preserves_primary_failure_cancel_expiry_repair_and_internal_errors():
    # 1) Repaired choice whose close fails is NOT published, keeps review.outcome='repaired'.
    actor_rep, ev_rep, c_rep, _ = _run_ws(
        recv_fn=lambda n, _ep, _clk: _ws_event(INVALID if n == 1 else GUARD_CHOICE),
        close_fails=True,
    )
    assert c_rep['open'] == 1 and c_rep['close'] == 1 and len(actor_rep.completed) == 0
    assert ev_rep['status'] == 'failed' and ev_rep['failure']['stage'] == 'client_close'
    assert ev_rep['review']['outcome'] == 'repaired' and ev_rep['review']['attempts'] == 2

    # 2) Exhausted validation + failing close preserves primary ValidationError and attaches cleanup_error.
    actor_inv, ev_inv, c_inv, _ = _run_ws(recv_fn=lambda _n, _ep, _clk: _ws_event(INVALID), close_fails=True)
    assert c_inv['open'] == 1 and c_inv['close'] == 1 and len(actor_inv.completed) == 0
    assert ev_inv['status'] == 'failed' and ev_inv['failure']['reason'] == 'reason_too_long'
    assert ev_inv['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}

    # 3) Cancel during WS request + failing internal close preserves cancelled and records cleanup_error once.
    actor_can, ev_can, c_can, _ = _run_ws(
        send_fn=lambda _n, ep, _clk, _raw: ep.set(),
        recv_fn=lambda _n, _ep, _clk: _ws_event(GUARD_CHOICE),
        close_fails=True,
    )
    assert c_can['open'] == 1 and c_can['close'] == 1 and len(actor_can.completed) == 0
    assert ev_can['status'] == 'cancelled' and ev_can['cancellation'] == {'stage': 'request', 'reason': 'epoch_changed'}
    assert ev_can['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}

    # 4) Stale expiry (>10s) + failing close preserves obsolete expiry and records cleanup_error.
    def expire_recv(_n, _ep, clk):
        clk[0] = 12.0
        return _ws_event(INVALID)

    actor_exp, ev_exp, c_exp, _ = _run_ws(recv_fn=expire_recv, close_fails=True)
    assert c_exp['open'] == 1 and c_exp['close'] == 1 and len(actor_exp.completed) == 0
    assert ev_exp['status'] == 'obsolete' and ev_exp['expiry'] == {'stage': 'retry', 'reason': 'stale_timeout'}
    assert ev_exp['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}

    # 5) Internal send failure + failing close preserves OpenAITransportError and records cleanup_error once.
    def fail_send(_n, _ep, _clk, _raw):
        raise OSError(CANARY + '_send')

    actor_snd, ev_snd, c_snd, _ = _run_ws(send_fn=fail_send, recv_fn=lambda *_a: '', close_fails=True)
    assert c_snd['open'] == 1 and c_snd['close'] == 1 and len(actor_snd.completed) == 0
    assert ev_snd['status'] == 'failed' and ev_snd['failure']['error_type'] == 'OpenAITransportError'
    assert ev_snd['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}


@pytest.mark.parametrize('style', ['chat', 'responses', 'ws'])
def test_empty_api_key_preflight_runs_once_without_retry_or_fake_stream_corruption(style):
    cfg = dict(
        apiStyle='chat_completions' if style == 'chat' else 'responses',
        responsesWebSocket=style == 'ws',
        baseUrl=BASE,
        authMode='api_key',
        apiKey='',
    )
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=style == 'ws'), provider_config=cfg)
    real_resolve = vc.resolve_provider_request_credentials
    counts = dict(creds=0, http=0, open=0, built=0)

    def creds(conf):
        counts['creds'] += 1
        return real_resolve(conf)

    orig_grounding = vc.build_grounding_retry_prompt

    def track_grounding(*a, **k):
        counts['built'] += 1
        return orig_grounding(*a, **k)

    actor = ta.TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=60, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', creds), \
         patch.object(vc, 'build_grounding_retry_prompt', track_grounding), \
         patch.object(CurlHttpTransport, 'request', lambda *_a, **_k: (counts.__setitem__('http', counts['http'] + 1) or CurlResponse('', 200))), \
         patch.object(vw, 'open_responses_websocket', lambda **_k: (counts.__setitem__('open', counts['open'] + 1) or None)):
        actor._choose(NS(frame=60, policy=2, jpeg=b'img'), Event(), 1.0, CTX, event, Event())

    assert counts == {'creds': 1, 'http': 0, 'open': 0, 'built': 0}
    assert len(actor.completed) == 0 and event['status'] == 'failed'
    assert event['error'] == 'ProviderConfigError'
    assert event['failure'] == {
        'stage': 'request_preflight', 'error_type': 'ProviderConfigError', 'reason': 'credential_error',
    }
    assert event['review'] == {
        'attempts': 1, 'max_attempts': 4, 'retries': 0, 'outcome': 'failed',
        'attempt_errors': [{
            'attempt': 1, 'stage': 'request_preflight', 'error_type': 'ProviderConfigError', 'reason': 'credential_error',
        }],
    }


def test_real_malformed_response_json_still_reports_malformed_stream_payload_without_retrying():
    cfg = dict(apiStyle='chat_completions', baseUrl=BASE, authMode='api_key', apiKey='k')
    client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
    sent = []
    actor = ta.TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
    event = dict(frame=61, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=NS(base_url=BASE, headers={})), \
         patch.object(CurlHttpTransport, 'request', lambda *_a, **_k: (sent.append(1) or CurlResponse('{not-json', 200))):
        actor._choose(NS(frame=61, policy=2, jpeg=b'img'), Event(), 1.0, CTX, event, Event())

    assert len(sent) == 1 and event['status'] == 'failed'
    assert event['error'] == 'JSONDecodeError'
    assert event['failure'] == {'stage': 'request', 'error_type': 'JSONDecodeError', 'reason': 'malformed_stream_payload'}
    assert event['review']['attempts'] == 1 and event['review']['retries'] == 0


@pytest.mark.parametrize('style', ['chat', 'responses'])
def test_http_400_verified_error_code_distinguished_from_message_only_mentions(style):
    cfg = dict(apiStyle='chat_completions' if style == 'chat' else 'responses', baseUrl=BASE, authMode='api_key', apiKey='k')

    def run_http(status_code, body):
        client = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
        actor = ta.TacticalActor(lambda: client, CANARY, NS(fast_note=None), None)
        ev = dict(frame=70, policy=2, status='running')
        with patch.object(vc, 'resolve_provider_request_credentials', return_value=NS(base_url=BASE, headers={})), \
             patch.object(CurlHttpTransport, 'request', lambda *_a, **_k: CurlResponse(body, status_code)):
            actor._choose(NS(frame=70, policy=2, jpeg=b'img'), Event(), 1.0, CTX, ev, Event())
        assert CANARY not in json.dumps(ev)
        return ev

    ev_schema = run_http(400, json.dumps({'error': {'code': 'invalid_function_parameters', 'message': CANARY}}))
    assert ev_schema['error'] == 'VisualRequestError HTTP 400'
    assert ev_schema['failure'] == {
        'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'invalid_tool_schema', 'http_status': 400,
    }
    assert ev_schema['review']['attempt_errors'][0]['http_status'] == 400
    assert ev_schema['review']['attempt_errors'][0]['reason'] == 'invalid_tool_schema'

    for code_num in (400, 503):
        ev_text = run_http(code_num, json.dumps({'error': {'code': 'other', 'message': f'{CANARY} invalid_function_parameters'}}))
        assert ev_text['error'] == f'VisualRequestError HTTP {code_num}'
        assert ev_text['failure'] == {
            'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error', 'http_status': code_num,
        }


def test_ws_and_sse_structured_status_and_nested_schema_events_without_fake_zero_status():
    # 1) WS handshake 401 keeps OpenAIHttpError + http_status=401, ignores message-only schema mention.
    _, ev_401, _, _ = _run_ws(
        recv_fn=lambda *_a: '',
        open_exc=OpenAIHttpError(401, CANARY + ' invalid_function_parameters'),
    )
    assert ev_401['error'] == 'OpenAIHttpError HTTP 401'
    assert ev_401['failure'] == {
        'stage': 'request', 'error_type': 'OpenAIHttpError', 'reason': 'provider_http_error', 'http_status': 401,
    }

    # 2) WS error event with explicit status_code=503 preserves 503 and OpenAIHttpError.
    ws_503 = json.dumps({'type': 'error', 'error': {'code': 'temporarily_unavailable', 'message': CANARY, 'status_code': 503}})
    _, ev_ws_503, _, _ = _run_ws(recv_fn=lambda *_a: ws_503)
    assert ev_ws_503['error'] == 'OpenAIHttpError HTTP 503'
    assert ev_ws_503['failure'] == {
        'stage': 'request', 'error_type': 'OpenAIHttpError', 'reason': 'provider_http_error', 'http_status': 503,
    }

    # 3) WS error event with invalid_function_parameters and statusless 0 omits http_status (never 0!).
    ws_schema = json.dumps({'type': 'error', 'error': {'code': 'invalid_function_parameters', 'message': CANARY}})
    _, ev_ws_schema, _, _ = _run_ws(recv_fn=lambda *_a: ws_schema)
    assert ev_ws_schema['error'] == 'OpenAIHttpError'
    assert ev_ws_schema['failure'] == {'stage': 'request', 'error_type': 'OpenAIHttpError', 'reason': 'invalid_tool_schema'}
    assert 'http_status' not in ev_ws_schema['failure']

    # 4) WS & SSE nested response.failed -> response.error.code == 'invalid_function_parameters'.
    nested = {'type': 'response.failed', 'response': {'status': 'failed', 'error': {'code': 'invalid_function_parameters', 'message': CANARY}}}
    _, ev_ws_nested, _, _ = _run_ws(recv_fn=lambda *_a: json.dumps(nested))
    assert ev_ws_nested['failure'] == {'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'invalid_tool_schema'}

    cfg = dict(apiStyle='responses', baseUrl=BASE, authMode='api_key', apiKey='k')
    client_sse = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
    actor_sse = ta.TacticalActor(lambda: client_sse, CANARY, NS(fast_note=None), None)
    ev_sse_nested = dict(frame=71, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=NS(base_url=BASE, headers={})), \
         patch.object(CurlHttpTransport, 'request', lambda *_a, **_k: CurlResponse('data: ' + json.dumps(nested), 200)):
        actor_sse._choose(NS(frame=71, policy=2, jpeg=b'img'), Event(), 1.0, CTX, ev_sse_nested, Event())
    assert ev_sse_nested['failure'] == {'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'invalid_tool_schema'}

    # 5) SSE error event with explicit status_code=503 preserves http_status=503.
    client_err = vc.OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config=cfg)
    actor_err = ta.TacticalActor(lambda: client_err, CANARY, NS(fast_note=None), None)
    ev_sse_503 = dict(frame=72, policy=2, status='running')
    with patch.object(vc, 'resolve_provider_request_credentials', return_value=NS(base_url=BASE, headers={})), \
         patch.object(CurlHttpTransport, 'request', lambda *_a, **_k: CurlResponse('data: ' + ws_503, 200)):
        actor_err._choose(NS(frame=72, policy=2, jpeg=b'img'), Event(), 1.0, CTX, ev_sse_503, Event())
    assert ev_sse_503['error'] == 'VisualStreamError HTTP 503'
    assert ev_sse_503['failure'] == {
        'stage': 'request', 'error_type': 'VisualStreamError', 'reason': 'provider_http_error', 'http_status': 503,
    }

    # 6) ProviderHttpError(0, ...) never fabricates http_status=0.
    _, ev_zero, _, _ = _run_ws(recv_fn=lambda *_a: '', open_exc=ProviderHttpError(0, CANARY))
    assert ev_zero['error'] == 'ProviderHttpError'
    assert ev_zero['failure'] == {'stage': 'request', 'error_type': 'ProviderHttpError', 'reason': 'request_error'}
    assert 'http_status' not in ev_zero['failure']
