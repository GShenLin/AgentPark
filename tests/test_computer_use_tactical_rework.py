"""Offline Chat & Responses rework regression tests for short-horizon tactical diagnostics."""
from __future__ import annotations

import json
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor import vision_client as vc
from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning import tactics as ta
from src.computer_use.fast_actor.learning.tactics_contracts import INSTRUCTIONS
from src.computer_use.fast_actor.vision_response import VisualRequestError, VisualResponseError
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlNetworkError, CurlResponse, CurlTransportTimeout
from src.runtime_cancellation import CancellationRequested

MARKER = 'REWORK_CANARY_9F1C'
VALID = dict(reason='ok', used_note=False, recall=[], experiment=None, interaction=None)
CTX = dict(
    goal=MARKER + '_goal',
    advice=None,
    moves=[dict(id=5)],
    labels={1: ['combat', 'f', 'hold', MARKER, 'observed', None]},
)


def _wire_response(style: str, *, name: str = 'choose_timing_trial', arguments: str | None = None) -> CurlResponse:
    args = json.dumps(VALID) if arguments is None else arguments
    fn = dict(name=name, arguments=args)
    if style == 'chat':
        body = json.dumps(dict(choices=[dict(message=dict(tool_calls=[dict(type='function', function=fn)]))]))
        return CurlResponse(body, 200)
    completion = dict(output=[dict(type='function_call', **fn)], status='completed')
    return CurlResponse('data: ' + json.dumps(dict(type='response.completed', response=completion)), 200)


def _run_wire(style: str, send_fn, *, now_box=None, close_exc=None, extra_patches=()):
    clock = [1.0] if now_box is None else now_box
    epoch = Event()
    client = vc.OpenAIResponsesFastVisionClient(
        FastActorConfig(use_websocket=False),
        provider_config={'apiStyle': 'chat_completions' if style == 'chat' else 'responses'},
    )
    orig_close = client.close

    def close_hook():
        orig_close()
        if close_exc is not None:
            raise close_exc

    actor = ta.TacticalActor(lambda: client, MARKER, NS(fast_note=None), None)
    event = dict(frame=123, policy=2, status='running', advice_source=8)
    with patch.object(vc, 'resolve_provider_request_credentials',
                      return_value=NS(base_url='https://offline.invalid/v1', headers={})), \
         patch.object(CurlHttpTransport, 'request', lambda _self, **kw: send_fn(epoch, clock, kw)), \
         patch.object(ta, 'monotonic', lambda: clock[0]), \
         patch.object(client, 'close', close_hook):
        contexts = [p.__enter__() for p in extra_patches]
        try:
            actor._choose(NS(frame=123, policy=2, jpeg=b'img'), epoch, clock[0], CTX, event, epoch)
        finally:
            for p in reversed(extra_patches):
                p.__exit__(None, None, None)
    return actor, event, epoch


@pytest.mark.parametrize('style', ['chat', 'responses'])
@pytest.mark.parametrize('builder_attr,first_reply', [
    ('build_validation_retry_prompt', lambda style: _wire_response(style, arguments=json.dumps({**VALID, 'reason': MARKER * 12}))),
    ('build_tool_retry_prompt', lambda style: _wire_response(style, name='wrong_' + MARKER)),
])
def test_cancel_and_error_during_retry_prompt_preserve_actual_retry_count_and_prior_error(style, builder_attr, first_reply):
    # 1) Cancel during prompt build: 1 call => attempts=1, retries=0, outcome='cancelled'.
    calls_cancel = []
    orig_builder = getattr(vc, builder_attr)
    epoch_ref = []

    def cancel_builder(*args, **kwargs):
        out = orig_builder(*args, **kwargs)
        epoch_ref[0].set()
        return out

    def send_cancel(ep, _clock, _kw):
        epoch_ref.append(ep)
        calls_cancel.append(1)
        return first_reply(style)

    _, ev_cancel, _ = _run_wire(style, send_cancel, extra_patches=[patch.object(vc, builder_attr, cancel_builder)])
    assert len(calls_cancel) == 1
    assert ev_cancel['status'] == 'cancelled'
    assert ev_cancel['cancellation'] == {'stage': 'retry_prompt', 'reason': 'epoch_changed'}
    assert ev_cancel['review']['attempts'] == 1 and ev_cancel['review']['retries'] == 0
    assert ev_cancel['review']['outcome'] == 'cancelled'
    assert len(ev_cancel['review']['attempt_errors']) == 1
    assert MARKER not in json.dumps(ev_cancel)

    # 2) Builder throws RuntimeError: 1 call => attempts=1, retries=0, outcome='failed', stage='retry_prompt'.
    calls_err = []

    def send_err(_ep, _clock, _kw):
        calls_err.append(1)
        return first_reply(style)

    _, ev_err, _ = _run_wire(style, send_err, extra_patches=[patch.object(vc, builder_attr, side_effect=RuntimeError(MARKER))])
    assert len(calls_err) == 1
    assert ev_err['status'] == 'failed' and ev_err['error'] == 'RuntimeError'
    assert ev_err['failure'] == {'stage': 'retry_prompt', 'error_type': 'RuntimeError', 'reason': 'retry_prompt_build_error'}
    assert ev_err['review']['attempts'] == 1 and ev_err['review']['retries'] == 0
    assert ev_err['review']['outcome'] == 'failed'
    assert len(ev_err['review']['attempt_errors']) == 1
    assert MARKER not in json.dumps(ev_err)


def test_grounding_retry_prompt_cancel_and_failure_preserve_attempt_count_and_terminal_outcome():
    client = vc.OpenAIResponsesFastVisionClient.__new__(vc.OpenAIResponsesFastVisionClient)
    client._ws_session = None
    calls = []
    cancel = Event()
    client._request_function = lambda **kw: (calls.append(1) or json.dumps(VALID))
    orig = vc.build_grounding_retry_prompt

    def cancel_grounding(*args, **kwargs):
        out = orig(*args, **kwargs)
        cancel.set()
        return out

    with patch.object(vc, 'build_grounding_retry_prompt', cancel_grounding):
        with pytest.raises(CancellationRequested):
            client.structured_review(
                'demo', ta.Choice, 'inst', 'desc', prompt_text='p', images=[], cancel=cancel,
                validate=lambda _r: (_ for _ in ()).throw(ValueError('bad grounding')),
            )
    assert len(calls) == 1
    assert client.last_structured_review.attempts == 1
    assert client.last_structured_review.retries == 0
    assert client.last_structured_review.outcome == 'cancelled'
    assert len(client.last_structured_review.attempt_errors) == 1

    calls.clear()
    with patch.object(vc, 'build_grounding_retry_prompt', side_effect=RuntimeError(MARKER)):
        with pytest.raises(RuntimeError):
            client.structured_review(
                'demo', ta.Choice, 'inst', 'desc', prompt_text='p', images=[], cancel=Event(),
                validate=lambda _r: (_ for _ in ()).throw(ValueError('bad grounding')),
            )
    assert len(calls) == 1
    assert client.last_structured_review.attempts == 1
    assert client.last_structured_review.retries == 0
    assert client.last_structured_review.outcome == 'failed'
    assert client.last_structured_review.last_stage == 'retry_prompt'


def test_setup_failure_and_transport_unsent_retry_are_distinguished_from_structured_retries():
    # Setup failure -> 0 calls, terminal outcome='failed', stage='setup' (never 'running' or 'provider_unavailable').
    calls = []
    _, ev_setup, _ = _run_wire(
        'chat',
        lambda _ep, _clk, _kw: (calls.append(1) or _wire_response('chat')),
        extra_patches=[patch.object(ta, 'constrain_choice_schema', side_effect=RuntimeError(MARKER))],
    )
    assert len(calls) == 0
    assert ev_setup['status'] == 'failed'
    assert ev_setup['failure'] == {'stage': 'setup', 'error_type': 'RuntimeError', 'reason': 'schema_setup_error'}
    assert ev_setup['review'] == {'attempts': 0, 'max_attempts': 4, 'retries': 0, 'outcome': 'failed'}
    assert MARKER not in json.dumps(ev_setup)

    # Unsent transport retry inside one structured attempt -> 1 structured attempt, 0 structured retries.
    transport_calls = []

    def unsent_once(_ep, _clk, _kw):
        transport_calls.append(1)
        if len(transport_calls) == 1:
            raise CurlNetworkError('connection reset', unsent=True, curl_exit_code=56)
        return _wire_response('chat')

    with patch('src.computer_use.fast_actor.vision_chat_compat.sleep_with_cancel', lambda *a, **k: None):
        actor, ev_ok, _ = _run_wire('chat', unsent_once)
    assert len(transport_calls) == 2 and len(actor.completed) == 1
    assert ev_ok['status'] == 'deferred'
    assert ev_ok['review'] == {'attempts': 1, 'max_attempts': 4, 'retries': 0, 'outcome': 'succeeded'}


def test_close_errors_never_overwrite_primary_outcome_or_publish_incomplete_proposals():
    dyn_close = type(MARKER + '_Close', (RuntimeError,), {})(MARKER)

    # 1) Primary 4-attempt validation failure preserved + sanitized cleanup_error recorded.
    actor1, ev1, _ = _run_wire(
        'chat',
        lambda _ep, _clk, _kw: _wire_response('chat', arguments=json.dumps({**VALID, 'reason': MARKER * 12})),
        close_exc=dyn_close,
    )
    assert len(actor1.completed) == 0 and ev1['status'] == 'failed' and ev1['error'] == 'ValidationError'
    assert ev1['failure']['stage'] == 'choice_validation' and ev1['failure']['reason'] == 'reason_too_long'
    assert ev1['cleanup_error'] == {'stage': 'client_close', 'error_type': 'UnknownError', 'reason': 'client_close_error'}
    assert MARKER not in json.dumps(ev1)

    # 2) Primary cancellation preserved + sanitized cleanup_error recorded.
    def cancel_req(ep, _clk, _kw):
        ep.set()
        raise CancellationRequested(MARKER)

    actor2, ev2, _ = _run_wire('chat', cancel_req, close_exc=RuntimeError(MARKER))
    assert len(actor2.completed) == 0 and ev2['status'] == 'cancelled'
    assert ev2['cancellation'] == {'stage': 'request', 'reason': 'epoch_changed'}
    assert ev2['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}
    assert MARKER not in json.dumps(ev2)

    # 3) Standalone close error after valid review fails at stage='client_close' and publishes no proposal.
    actor3, ev3, _ = _run_wire('chat', lambda _ep, _clk, _kw: _wire_response('chat'), close_exc=RuntimeError(MARKER))
    assert len(actor3.completed) == 0 and ev3['status'] == 'failed'
    assert ev3['failure'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}
    assert 'cleanup_error' not in ev3 and ev3['review']['outcome'] == 'succeeded'
    assert MARKER not in json.dumps(ev3)


@pytest.mark.parametrize('style', ['chat', 'responses'])
def test_untrusted_substrings_timeouts_dynamic_exceptions_and_omitted_extra_keys(style):
    # 1) Wrong tool name embedding 'response.incomplete non-empty' cannot hijack classification.
    _, ev_tool, _ = _run_wire(style, lambda _ep, _clk, _kw: _wire_response(style, name='response.incomplete non-empty ' + MARKER))
    assert ev_tool['failure'] == {'stage': 'tool_response', 'error_type': 'VisualResponseError', 'reason': 'wrong_or_missing_tool_call'}
    assert MARKER not in json.dumps(ev_tool)

    # 2) HTTP 503 detail containing 'invalid_function_parameters' stays provider_http_error with http_status=503.
    _, ev_503, _ = _run_wire(
        style,
        lambda _ep, _clk, _kw: CurlResponse(json.dumps(dict(error=dict(message=MARKER + ' invalid_function_parameters'))), 503),
    )
    assert ev_503['error'] == 'VisualRequestError HTTP 503'
    assert ev_503['failure'] == {'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error', 'http_status': 503}
    assert MARKER not in json.dumps(ev_503)

    # 3) Real CurlTransportTimeout without curl_exit_code stays CurlTransportTimeout / transport_timeout.
    _, ev_to, _ = _run_wire(style, lambda _ep, _clk, _kw: (_ for _ in ()).throw(CurlTransportTimeout(MARKER, phase='first_byte')))
    assert ev_to['error'] == 'CurlTransportTimeout'
    assert ev_to['failure'] == {'stage': 'request', 'error_type': 'CurlTransportTimeout', 'reason': 'transport_timeout', 'timeout_phase': 'first_byte'}
    assert MARKER not in json.dumps(ev_to)

    # 4) Dynamic untrusted exception class names are never echoed in any receipt layer.
    dyn_exc = type(MARKER, (Exception,), {})(MARKER)
    _, ev_dyn, _ = _run_wire(style, lambda _ep, _clk, _kw: (_ for _ in ()).throw(dyn_exc))
    assert ev_dyn['error'] == 'UnknownError'
    assert ev_dyn['failure'] == {'stage': 'request', 'error_type': 'UnknownError', 'reason': 'request_error'}
    assert ev_dyn['review']['attempt_errors'][0]['error_type'] == 'UnknownError'
    assert MARKER not in json.dumps(ev_dyn)

    # 5) 75 unknown extra keys stay bounded to 6 issues and report total + omitted counts.
    many_extra = dict(VALID)
    many_extra.update({f'{MARKER}_{i}': MARKER for i in range(75)})
    _, ev_many, _ = _run_wire(style, lambda _ep, _clk, _kw: _wire_response(style, arguments=json.dumps(many_extra)))
    assert len(ev_many['failure']['issues']) == 6
    assert ev_many['failure']['issue_total'] == 75
    assert ev_many['failure']['omitted_issues'] == 69
    assert ev_many['review']['attempt_errors'][0]['issue_total'] == 75
    assert ev_many['review']['attempt_errors'][0]['omitted_issues'] == 69
    assert MARKER not in json.dumps(ev_many)


def test_stale_short_horizon_stops_retries_while_timely_repair_and_other_tools_stay_intact():
    # 1) First attempt returns invalid after 11s (>10s window) -> stops immediately, status='obsolete', not 'cancelled'.
    stale_calls = []

    def stale_send(_ep, clock, _kw):
        stale_calls.append(1)
        clock[0] = 12.0
        return _wire_response('chat', arguments=json.dumps({**VALID, 'reason': MARKER * 12}))

    actor_s, ev_s, _ = _run_wire('chat', stale_send, close_exc=RuntimeError(MARKER))
    assert len(stale_calls) == 1 and len(actor_s.completed) == 0
    assert ev_s['status'] == 'obsolete' and 'cancellation' not in ev_s
    assert ev_s['expiry'] == {'stage': 'retry', 'reason': 'stale_timeout'}
    assert ev_s['review']['attempts'] == 1 and ev_s['review']['retries'] == 0 and ev_s['review']['outcome'] == 'expired'
    assert ev_s['review']['attempt_errors'][0]['reason'] == 'reason_too_long'
    assert ev_s['cleanup_error'] == {'stage': 'client_close', 'error_type': 'RuntimeError', 'reason': 'client_close_error'}
    assert MARKER not in json.dumps(ev_s)

    # 2) Timely attempt (3s <= 10s) still repairs on attempt 2.
    timely_calls = []

    def timely_send(_ep, clock, _kw):
        timely_calls.append(1)
        clock[0] += 2.0
        if len(timely_calls) == 1:
            return _wire_response('chat', arguments=json.dumps({**VALID, 'reason': ''}))
        return _wire_response('chat')

    actor_t, ev_t, _ = _run_wire('chat', timely_send)
    assert len(timely_calls) == 2 and len(actor_t.completed) == 1
    assert ev_t['status'] == 'deferred' and ev_t['review']['outcome'] == 'repaired'

    # 3) Other structured_review callers (no should_stop_retry) retain full 4-attempt budget regardless of clock.
    other_client = vc.OpenAIResponsesFastVisionClient.__new__(vc.OpenAIResponsesFastVisionClient)
    other_client._ws_session = None
    other_calls = []
    other_client._request_function = lambda **kw: (other_calls.append(1) or json.dumps({**VALID, 'reason': ''}))
    with pytest.raises(Exception):
        other_client.structured_review('other_tool', ta.Choice, 'inst', 'desc', prompt_text='p', images=[], cancel=Event())
    assert len(other_calls) == 4 and other_client.last_structured_review.outcome == 'failed'


def test_instructions_clarify_null_object_semantics_without_relaxing_literal_null_rejection():
    assert 'experiment=null' in INSTRUCTIONS
    assert 'interaction=null' in INSTRUCTIONS or 'interaction independent' in INSTRUCTIONS
    assert 'moves list shown in this request' in INSTRUCTIONS
    assert 'used_note=false' in INSTRUCTIONS
    assert 'return null.' not in INSTRUCTIONS.lower()

    # Literal 'null' is still strictly rejected across all 4 attempts; valid object with experiment=null passes on 1.
    null_calls = []
    _, ev_null, _ = _run_wire('chat', lambda _ep, _clk, _kw: (null_calls.append(1) or _wire_response('chat', arguments='null')))
    assert len(null_calls) == 4 and ev_null['status'] == 'failed' and ev_null['failure']['reason'] == 'schema_constraint_violation'

    ok_calls = []
    actor_ok, ev_ok, _ = _run_wire('chat', lambda _ep, _clk, _kw: (ok_calls.append(1) or _wire_response('chat')))
    assert len(ok_calls) == 1 and len(actor_ok.completed) == 1 and ev_ok['status'] == 'deferred'
