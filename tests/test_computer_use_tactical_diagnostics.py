"""Offline regression tests for choose_timing_trial diagnostics, retry telemetry, lifecycle, and sanitization."""
from __future__ import annotations

import base64
from dataclasses import replace
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS

import pytest

from src.computer_use.fast_actor.learning.tactics import Choice, Interaction, TacticalActor, TimingWindow
from src.computer_use.fast_actor.learning.tactics_diagnostics import (
    _CHOICE_SCHEMA,
    _GUARD_FALLBACK_SCHEMA,
    _GUARD_PLAN_SCHEMA,
    _INTERACTION_SCHEMA,
    _RECTANGLE_SCHEMA,
    _TIMING_WINDOW_SCHEMA,
)
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.fast_actor.vision_response import VisualRequestError, VisualResponseError, VisualStreamError
from src.computer_use.realtime.move_clock import GuardFallback, GuardPlan, Move
from src.computer_use.realtime.short_horizon import ShortHorizon
from src.computer_use.realtime.visual_pattern import Rectangle
from src.providers.curl_types import CurlTransportError
from tests.test_computer_use_teaching import footage


def _offline_client(responder):
    client = OpenAIResponsesFastVisionClient.__new__(OpenAIResponsesFastVisionClient)
    client._ws_session = None
    calls = []

    def request(**kwargs):
        calls.append(kwargs)
        return responder(len(calls), kwargs)

    client._request_function = request
    return client, calls


def _base_context(*, advice=None, labels=None, moves=None):
    return {
        'goal': 'USER_GOAL_TEXT_SECRET',
        'labels': labels or {
            1: ['combat', 'f', 'hold', 'block', 'observed', None],
            2: ['combat', 'f', 'press', 'parry', 'label', None],
            3: ['play', 'w', 'hold', 'forward', 'observed', None],
            4: ['play', 's', 'hold', 'back', 'observed', None],
            5: ['combat', 'shift', 'press', 'dodge', 'observed', None],
            6: ['combat', 'e', 'press', 'finisher', 'label', None],
        },
        'moves': moves if moves is not None else [{'id': 5, 'name': 'SECRET_MOVE_NAME'}],
        'advice': advice,
    }


def _valid_payload(**overrides):
    return {'recall': [], 'interaction': None, 'experiment': None, 'used_note': False, 'reason': 'local', **overrides}


def _run_choose(responder, *, context=None, cancel=None, epoch=None, jpeg=b'RAW_JPEG_SECRET_BYTES'):
    client, calls = _offline_client(responder)
    actor = TacticalActor(lambda: client, 'USER_GOAL_TEXT_SECRET', NS(fast_note=None), None)
    event = dict(frame=30, policy=3, status='running')
    ctx = _base_context() if context is None else context
    actor._choose(
        NS(frame=30, policy=3, jpeg=jpeg),
        epoch if epoch is not None else Event(),
        monotonic(),
        ctx,
        event,
        cancel if cancel is not None else Event(),
    )
    return actor, event, calls


def test_allowlist_schema_trees_stay_in_sync_with_pydantic_contracts():
    assert set(_CHOICE_SCHEMA) == set(Choice.model_fields)
    assert set(_TIMING_WINDOW_SCHEMA) == set(TimingWindow.model_fields)
    assert set(_INTERACTION_SCHEMA) == set(Interaction.model_fields)
    assert set(_RECTANGLE_SCHEMA) == set(Rectangle.model_fields)
    assert set(_GUARD_PLAN_SCHEMA) == set(GuardPlan.model_fields)
    assert set(_GUARD_FALLBACK_SCHEMA) == set(GuardFallback.model_fields)


@pytest.mark.parametrize(('payload', 'expected_reason', 'expected_field', 'expected_type'), [
    (_valid_payload(reason='SENSITIVE_TEST_' * 16), 'reason_too_long', 'reason', 'string_too_long'),
    (_valid_payload(reason=''), 'reason_empty', 'reason', 'string_too_short'),
    (_valid_payload(experiment=dict(binding=1, earliest_ms=60, latest_ms=60, hold_ms=90, interrupt=True)),
     'empty_timing_interval', 'experiment', 'value_error'),
    (_valid_payload(experiment=dict(binding=1, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True, fallback_hold_ms=120)),
     'fallback_requires_binding', 'experiment', 'value_error'),
    (_valid_payload(interaction=dict(bindings=[6], region=dict(left=400, top=100, right=400, bottom=200), hold_ms=90)),
     'invalid_interaction_region', 'interaction.region', 'value_error'),
    (_valid_payload(experiment=dict(binding=1, earliest_ms=200, latest_ms=60, hold_ms=90)),
     'missing_required_field', 'experiment.interrupt', 'missing'),
    ('{broken RAW_SECRET_TEXT', 'invalid_json', 'root', 'json_invalid'),
])
def test_choice_validation_failures_exhaust_budget_and_report_sanitized_fields(
    payload, expected_reason, expected_field, expected_type,
):
    raw = payload if isinstance(payload, str) else json.dumps(payload)
    actor, event, calls = _run_choose(lambda _n, _kw: raw)

    assert len(calls) == 4 and len(actor.completed) == 0
    assert event['status'] == 'failed' and event['error'] == 'ValidationError'
    assert event['failure'] == {
        'stage': 'choice_validation',
        'error_type': 'ValidationError',
        'reason': expected_reason,
        'issues': [{'field': expected_field, 'error_type': expected_type, 'reason': expected_reason}],
    }
    assert event['review']['attempts'] == 4 and event['review']['retries'] == 3
    assert event['review']['outcome'] == 'failed'
    assert [entry['attempt'] for entry in event['review']['attempt_errors']] == [1, 2, 3, 4]
    dumped = json.dumps(event)
    assert 'SENSITIVE_TEST_' not in dumped and 'RAW_SECRET_TEXT' not in dumped


@pytest.mark.parametrize(('payload', 'advice', 'expected_stage', 'expected_error', 'expected_reason', 'expected_field'), [
    (_valid_payload(experiment=dict(binding=1, companion=1, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True)),
     None, 'plan_build', 'ValidationError', 'duplicate_primary_control', 'experiment.companion'),
    (_valid_payload(experiment=dict(binding=1, companion=2, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True)),
     None, 'plan_build', 'ValidationError', 'duplicate_primary_control', 'experiment.companion'),
    (_valid_payload(experiment=dict(binding=3, companion=4, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True)),
     None, 'plan_build', 'ValidationError', 'opposing_primary_directions', 'experiment.companion'),
    (_valid_payload(experiment=dict(binding=1, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True, fallback_binding=5, fallback_companion=5)),
     None, 'plan_build', 'ValidationError', 'duplicate_fallback_control', 'experiment.fallback_companion'),
    (_valid_payload(experiment=dict(binding=1, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True, fallback_binding=3, fallback_companion=4)),
     None, 'plan_build', 'ValidationError', 'opposing_fallback_directions', 'experiment.fallback_companion'),
    (_valid_payload(experiment=dict(binding=99, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True)),
     None, 'plan_build', 'ValueError', 'unknown_binding', 'experiment.binding'),
    (_valid_payload(experiment=dict(binding=1, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True, fallback_binding=5, fallback_companion=88)),
     None, 'plan_build', 'ValueError', 'unknown_fallback_companion_binding', 'experiment.fallback_companion'),
    (_valid_payload(used_note=True), None, 'context_validation', 'ValueError', 'used_note_without_advice', 'used_note'),
    (_valid_payload(used_note=True), '   ', 'context_validation', 'ValueError', 'used_note_without_advice', 'used_note'),
    (_valid_payload(recall=[5, 5]), None, 'context_validation', 'ValueError', 'duplicate_recall', 'recall'),
    (_valid_payload(recall=[999]), None, 'context_validation', 'ValueError', 'unknown_recall_move', 'recall'),
    (_valid_payload(interaction=dict(bindings=[1], region=dict(left=100, top=100, right=400, bottom=400), hold_ms=90)),
     None, 'interaction_build', 'ValueError', 'invalid_interaction_binding', 'interaction.bindings'),
])
def test_post_review_validation_failures_stay_single_attempt_and_distinguish_stage_and_reason(
    payload, advice, expected_stage, expected_error, expected_reason, expected_field,
):
    actor, event, calls = _run_choose(lambda _n, _kw: json.dumps(payload), context=_base_context(advice=advice))

    assert len(calls) == 1 and len(actor.completed) == 0
    assert event['status'] == 'failed' and event['error'] == expected_error and 'recall' not in event
    assert event['failure']['stage'] == expected_stage
    assert event['failure']['error_type'] == expected_error
    assert event['failure']['reason'] == expected_reason
    assert event['failure']['issues'][0]['field'] == expected_field
    assert event['review'] == {'attempts': 1, 'max_attempts': 4, 'retries': 0, 'outcome': 'succeeded'}


def test_repaired_success_distinguishes_from_first_try_and_arms_guard_normally():
    def responder(attempt, _kw):
        if attempt == 1:
            return json.dumps(_valid_payload(reason=''))
        return json.dumps(_valid_payload(
            experiment=dict(binding=1, earliest_ms=200, latest_ms=70, hold_ms=160, interrupt=True),
            reason='repaired guard timing',
        ))

    client, calls = _offline_client(responder)
    bindings = NS(context=lambda controls: [['combat', 'f', 'hold', 'block', 'observed', None]])
    actor = TacticalActor(lambda: client, 'test', NS(fast_note=None), bindings)
    short = ShortHorizon(frozenset(), {'f'}, lambda *args: None)
    episode = NS(short=short, clock=NS(moves={3: Move.model_construct(number=3, name='arc', prefixes=[])}))
    sample, epoch = replace(footage().samples[1], policy=0), Event()

    actor.tick(episode, sample, epoch, Event())
    actor.workers[0].join(2)
    actor.tick(episode, sample, epoch, Event())
    short.publish(1, None, allow_experiment=True)
    actor.apply(short, epoch, 1, 3)

    events = actor.close()
    assert len(calls) == 2 and short.guard is not None and short.guard.control == 'f'
    assert events[0]['status'] == 'armed' and 'failure' not in events[0]
    assert events[0]['review'] == {
        'attempts': 2,
        'max_attempts': 4,
        'retries': 1,
        'outcome': 'repaired',
        'attempt_errors': [{
            'attempt': 1,
            'stage': 'choice_validation',
            'error_type': 'ValidationError',
            'reason': 'reason_empty',
            'issues': [{'field': 'reason', 'error_type': 'string_too_short', 'reason': 'reason_empty'}],
        }],
    }


@pytest.mark.parametrize(('mode', 'expected_status', 'expected_expiry'), [
    ('tick_epoch', 'obsolete', {'stage': 'tick', 'reason': 'epoch_changed'}),
    ('tick_timeout', 'obsolete', {'stage': 'tick', 'reason': 'stale_timeout'}),
    ('tick_superseded_frame', 'obsolete', {'stage': 'tick', 'reason': 'superseded_frame'}),
    ('apply_encounter', 'expired_encounter', {'stage': 'apply', 'reason': 'encounter_advanced'}),
    ('apply_epoch', 'obsolete', {'stage': 'apply', 'reason': 'epoch_changed'}),
    ('apply_timeout', 'obsolete', {'stage': 'apply', 'reason': 'stale_timeout'}),
    ('apply_policy', 'obsolete', {'stage': 'apply', 'reason': 'policy_mismatch'}),
])
def test_expiry_outcomes_preserve_repair_telemetry_and_report_exact_expiry_reason(
    mode, expected_status, expected_expiry,
):
    def responder(attempt, _kw):
        if attempt == 1:
            return json.dumps(_valid_payload(reason=''))
        return json.dumps(_valid_payload(
            experiment=dict(binding=1, earliest_ms=200, latest_ms=70, hold_ms=160, interrupt=True),
            reason='repaired plan',
        ))

    client, _ = _offline_client(responder)
    bindings = NS(context=lambda controls: [['combat', 'f', 'hold', 'block', 'observed', None]])
    actor = TacticalActor(lambda: client, 'test', NS(fast_note=None), bindings)
    short = ShortHorizon(frozenset(), {'f'}, lambda *args: None)
    episode = NS(short=short, clock=NS(moves={3: Move.model_construct(number=3, name='arc', prefixes=[])}))
    sample, epoch = replace(footage().samples[1], policy=0), Event()

    actor.tick(episode, sample, epoch, Event())
    actor.workers[0].join(2)
    if mode == 'tick_epoch':
        actor.tick(episode, sample, Event(), Event())
    elif mode == 'tick_timeout':
        actor.completed[0] = replace(actor.completed[0], started=monotonic() - 11)
        actor.tick(episode, sample, epoch, Event())
    elif mode == 'tick_superseded_frame':
        actor.accepted_frame = sample.frame
        actor.tick(episode, sample, epoch, Event())
    else:
        actor.tick(episode, sample, epoch, Event())
        gen = 2 if mode == 'apply_policy' else 1
        short.publish(gen, None, allow_experiment=True)
        if mode == 'apply_epoch':
            epoch.set()
        elif mode == 'apply_timeout':
            actor.proposal = replace(actor.proposal, started=monotonic() - 11)
        actor.apply(short, epoch, gen, sample.frame + 2, after=sample.frame + 1 if mode == 'apply_encounter' else -1)

    event = actor.close()[0]
    assert event['status'] == expected_status and event['expiry'] == expected_expiry
    assert event['review']['outcome'] == 'repaired' and event['review']['attempts'] == 2
    assert 'failure' not in event and short.guard is None


def test_cancellation_stops_retries_immediately_and_distinguishes_stages():
    ep1 = Event()
    ep1.set()
    _, ev1, calls1 = _run_choose(lambda _n, _kw: json.dumps(_valid_payload()), epoch=ep1, cancel=ep1)
    assert len(calls1) == 0 and ev1['status'] == 'cancelled'
    assert ev1['cancellation'] == {'stage': 'request', 'reason': 'epoch_changed'}
    assert ev1['review'] == {'attempts': 0, 'max_attempts': 4, 'retries': 0, 'outcome': 'cancelled'}

    ep2 = Event()
    _, ev2, calls2 = _run_choose(lambda _n, _kw: (ep2.set() or json.dumps(_valid_payload(reason=''))), epoch=ep2, cancel=ep2)
    assert len(calls2) == 1 and ev2['status'] == 'cancelled'
    assert ev2['cancellation'] == {'stage': 'choice_validation', 'reason': 'epoch_changed'}
    assert ev2['review']['attempts'] == 1 and ev2['review']['retries'] == 0 and ev2['review']['outcome'] == 'cancelled'
    assert ev2['review']['attempt_errors'][0]['reason'] == 'reason_empty'

    ep3 = Event()
    _, ev3, calls3 = _run_choose(lambda _n, _kw: (ep3.set() or json.dumps(_valid_payload())), epoch=ep3, cancel=ep3)
    assert len(calls3) == 1 and ev3['status'] == 'cancelled'
    assert ev3['cancellation'] == {'stage': 'post_review', 'reason': 'epoch_changed'}
    assert ev3['review'] == {'attempts': 1, 'max_attempts': 4, 'retries': 0, 'outcome': 'succeeded'}


def test_mock_client_without_real_structured_review_never_fabricates_retry_telemetry():
    class FakeClient:
        def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain):
            return Choice(recall=[5, 5], interaction=None, experiment=None, used_note=False, reason='ok')

        def close(self):
            pass

    actor = TacticalActor(lambda: FakeClient(), 'test', NS(fast_note=None), None)
    event = dict(frame=30, policy=3, status='running')
    actor._choose(NS(frame=30, policy=3, jpeg=b'x'), Event(), monotonic(), _base_context(), event, Event())
    assert event['status'] == 'failed' and event['failure']['reason'] == 'duplicate_recall' and 'review' not in event

    class FakeInvalidClient:
        def structured_review(self, name, model, instructions, description, *, images, prompt_text, cancel, constrain):
            Choice.model_validate_json(json.dumps(_valid_payload(reason='')))

        def close(self):
            pass

    actor2 = TacticalActor(lambda: FakeInvalidClient(), 'test', NS(fast_note=None), None)
    event2 = dict(frame=31, policy=3, status='running')
    actor2._choose(NS(frame=31, policy=3, jpeg=b'x'), Event(), monotonic(), _base_context(), event2, Event())
    assert event2['status'] == 'failed' and event2['failure']['reason'] == 'reason_empty' and 'review' not in event2


def test_adversarial_untrusted_keys_credentials_and_exceptions_never_leak():
    jpeg = b'RAW_IMAGE_SECRET_987654'
    secrets = [
        'UNTRUSTED_TOP_KEY', 'UNTRUSTED_EXP_KEY', 'UNTRUSTED_RECT_KEY',
        'Bearer sk-secret-token-1234567890abcdef', 'sk-secret-token-1234567890abcdef',
        'USER_GOAL_TEXT_SECRET', 'USER_ADVICE_SECRET', 'SECRET_MOVE_NAME',
        'EVIL_TOOL_NAME_SECRET', 'UPSTREAM_PROVIDER_SECRET', 'https://internal.secret.invalid/v1',
        'RAW_IMAGE_SECRET_987654', base64.b64encode(jpeg).decode('ascii'),
    ]
    bad_extra = _valid_payload(
        UNTRUSTED_TOP_KEY='Bearer sk-secret-token-1234567890abcdef',
        experiment=dict(binding=1, earliest_ms=200, latest_ms=60, hold_ms=90, interrupt=True, UNTRUSTED_EXP_KEY='x'),
        interaction=dict(bindings=[6], region=dict(left=10, top=10, right=200, bottom=200, UNTRUSTED_RECT_KEY='y'), hold_ms=90),
    )
    _, ev_extra, _ = _run_choose(lambda _n, _kw: json.dumps(bad_extra), context=_base_context(advice='USER_ADVICE_SECRET'), jpeg=jpeg)
    assert ev_extra['failure']['reason'] == 'extra_field_forbidden'
    assert {issue['field'] for issue in ev_extra['failure']['issues']} == {'root', 'experiment', 'interaction.region'}
    assert all(token not in json.dumps(ev_extra) for token in secrets)

    _, ev_tool, calls_tool = _run_choose(
        lambda _n, _kw: (_ for _ in ()).throw(VisualResponseError("Expected function choose_timing_trial, got 'EVIL_TOOL_NAME_SECRET'.")),
        jpeg=jpeg,
    )
    assert len(calls_tool) == 4 and ev_tool['error'] == 'VisualResponseError'
    assert ev_tool['failure'] == {'stage': 'tool_response', 'error_type': 'VisualResponseError', 'reason': 'wrong_or_missing_tool_call'}
    assert all(token not in json.dumps(ev_tool) for token in secrets)

    _, ev_http, calls_http = _run_choose(
        lambda _n, _kw: (_ for _ in ()).throw(VisualRequestError(
            'Responses choose_timing_trial request failed (HTTP 502): UPSTREAM_PROVIDER_SECRET Bearer sk-secret-token-1234567890abcdef'
        )),
        jpeg=jpeg,
    )
    assert len(calls_http) == 1 and ev_http['error'] == 'VisualRequestError HTTP 502'
    assert ev_http['failure'] == {'stage': 'request', 'error_type': 'VisualRequestError', 'reason': 'provider_http_error', 'http_status': 502}
    assert all(token not in json.dumps(ev_http) for token in secrets)

    for exc, expected_err, expected_reason in [
        (VisualStreamError('UPSTREAM_PROVIDER_SECRET'), 'VisualStreamError', 'stream_error'),
        (CurlTransportError('https://internal.secret.invalid/v1', curl_exit_code=28), 'CurlTransportError curl=28', 'transport_error'),
        (RuntimeError("Provider 'offline' is unavailable."), 'RuntimeError', 'provider_unavailable'),
        (RuntimeError('Bearer sk-secret-token-1234567890abcdef'), 'RuntimeError', 'request_error'),
    ]:
        _, ev_req, calls_req = _run_choose(lambda _n, _kw, err=exc: (_ for _ in ()).throw(err), jpeg=jpeg)
        assert len(calls_req) == 1 and ev_req['error'] == expected_err
        assert ev_req['failure']['stage'] == 'request' and ev_req['failure']['reason'] == expected_reason
        assert all(token not in json.dumps(ev_req) for token in secrets)
