"""Independent offline regression tests for WebSocket close retention, cancellation timing, and transport diagnostics."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig
from src.computer_use.fast_actor.learning.goal_contracts import GoalVerifierSpec
from src.computer_use.fast_actor.learning.goal_error_format import MAX_VERIFICATION_ERROR_CHARS
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.learning.study import PageStudy
from src.computer_use.fast_actor.structured_review_trace import StructuredReviewExpired
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse, CurlTransportError
from src.providers.openai_transport_errors import OpenAIHttpError
from src.runtime_cancellation import CancellationRequested
from tests.test_computer_use_goal_verification import (
    _B64_FINAL_54,
    _JPEG_EPISODE_47,
    _make_actor,
    _make_campaign,
    _make_done_result,
    _make_episode,
    _make_sample,
    _post_release_obs,
)

_MARK = 'synthetic_ws_marker_6361d5b2'
_CLAIM = 'private_actor_claim_6361d5b2'
_GOAL = 'Confirm the final target indicator.'
_STUDY, _VERIFY = 'read_control_labels', 'verify_goal_completion'
_VALID = dict(
    verdict='satisfied',
    visible_facts=['Target indicator visible in final frame.'],
    goal_alignment='Every requirement of the original goal is met.',
    missing_or_contradicting='',
    cited_sources=['final_observation'],
)


def _completed_event(tool_name: str, payload: dict | None = None) -> dict:
    data = payload if payload is not None else (_VALID if tool_name == _VERIFY else {'labels': []})
    call = {'type': 'function_call', 'name': tool_name, 'arguments': json.dumps(data)}
    return {'type': 'response.completed', 'response': {'output': [call]}}


def _run_offline_case(
    tmp_path: Path,
    *,
    use_ws: bool = False,
    with_study: bool = False,
    ambient_exc: bool = False,
    http_handler=None,
    ws_open_handler=None,
    on_close_hook=None,
    on_guard_exit=None,
):
    stop_event = Event()
    created: list[str] = []
    closed: list[str] = []
    sent: list[str] = []
    progress: list[dict] = []
    ws_closes: list[bool] = []

    goal_result = _make_done_result(summary=_CLAIM, final_observation=_post_release_obs())
    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    if with_study:
        actor.attempt.study = PageStudy()
        actor.attempt.study.keep(47, ('control label', 'image/jpeg', _B64_FINAL_54))

    def record_payload(payload: dict) -> str:
        assert _CLAIM not in json.dumps(payload)
        name = payload['tools'][0]['name']
        assert name in (_STUDY, _VERIFY)
        if name == _VERIFY:
            first_obj, _ = json.JSONDecoder().raw_decode(payload['input'][0]['content'][0]['text'])
            assert first_obj['original_goal'] == _GOAL
        sent.append(name)
        return name

    def mock_http(_self, **kwargs):
        name = record_payload(json.loads(kwargs['body']))
        if http_handler is not None:
            return http_handler(name, camp, stop_event)
        return CurlResponse(status_code=200, body='data: ' + json.dumps(_completed_event(name)) + '\n\n')

    def mock_ws_open(**kwargs):
        if ws_open_handler is not None:
            return ws_open_handler(record_payload, ws_closes, sent, stop_event)
        return NS(
            send=lambda text: record_payload(json.loads(text)),
            recv=lambda **kw: json.dumps(_completed_event(sent[-1])),
            close=lambda: ws_closes.append(True),
        )

    def make_client(role: str):
        created.append(role)
        client = OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=use_ws),
            provider_config={'type': 'openai', 'responsesWebSocket': use_ws},
        )
        orig_close = client.close

        def wrapped_close():
            closed.append(role)
            orig_close()
            if on_close_hook is not None:
                on_close_hook(role, camp, stop_event)

        client.close = wrapped_close
        return client

    @contextmanager
    def guard_session(*_args, **_kwargs):
        try:
            yield
        finally:
            if on_guard_exit is not None:
                on_guard_exit(camp, stop_event)

    actor.human_guard = NS(session=guard_session)
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch('src.computer_use.fast_actor.vision_ws.open_responses_websocket', mock_ws_open), \
            patch.object(CurlHttpTransport, 'request', mock_http):
        camp, _ = _make_campaign(tmp_path, goal=_GOAL, cancel_event=stop_event)

        def invoke():
            camp.complete(
                actor, goal_result, {},
                lambda: make_client('study'),
                GoalVerifierSpec(factory=lambda: make_client('verifier')),
            )

        if ambient_exc:
            try:
                raise LookupError('unrelated outer exception')
            except LookupError:
                invoke()
        else:
            invoke()

        row = camp.rounds[-1]
        receipt = apply_learning_outcome(dict(goal_result.to_tool_payload(), assistance={}, learning=camp.payload()))
        brief = handoff(dict(receipt), tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))

    assert created == closed and len(set(created)) == len(created)
    assert receipt['status'] == brief['status'] == detail['status']
    assert receipt['goal_verification']['status'] == brief['goal_verification']['status'] == detail['goal_verification']['status']
    assert receipt['goal_verification']['error'] == brief['goal_verification']['error'] == detail['goal_verification']['error']
    for surface in (row, receipt, detail, brief, progress):
        assert _MARK not in json.dumps(surface)
    return dict(
        created=created, closed=closed, sent=sent, ws_closes=len(ws_closes),
        progress=[ev['state'] for ev in progress], stop=camp.stop,
        status=brief['status'], gv=receipt['goal_verification'],
    )


def _ws_socket_factory(mode: str):
    def opener(record_payload, ws_closes, sent, stop_event):
        if mode == 'upgrade_401':
            raise OpenAIHttpError(401, _MARK)

        def recv(**_kw):
            if mode in ('cancel_socket', 'study_cancel_socket'):
                stop_event.set()
                return json.dumps({'type': 'response.created'})
            if mode in ('valid', 'valid_socket', 'study_valid', 'study_valid_socket'):
                return json.dumps(_completed_event(sent[-1]))
            if mode == 'stale_socket':
                return json.dumps(_completed_event(_VERIFY, dict(_VALID, cited_sources=['episode_frame:47'])))
            err = {'message': _MARK + ' (HTTP 418) invalid_function_parameters'}
            if mode in ('429', '429_socket'):
                err.update(status_code=429, code='temporary_failure')
            elif mode == '400':
                err.update(status_code=400, code='invalid_function_parameters')
            elif mode == 'rate_derived':
                err.update(code='rate_limit_exceeded')
            elif mode == 'type_only':
                err.update(type='invalid_function_parameters')
            return json.dumps({'type': 'error', 'error': err})

        def close_sock():
            ws_closes.append(True)
            if mode.endswith('_socket') and len(ws_closes) == 1:
                raise RuntimeError(_MARK)

        return NS(send=lambda text: record_payload(json.loads(text)), recv=recv, close=close_sock)

    return opener


@pytest.mark.parametrize('mode,with_study,ambient,expected_outcome,expected_stage', [
    ('valid', False, True, ('success', 'verified', 'goal_verified'), None),
    ('valid_socket', False, False, ('unverified', 'verification_failed', 'goal_verification_failed'), 'verifier_close'),
    ('valid_socket', False, True, ('unverified', 'verification_failed', 'goal_verification_failed'), 'verifier_close'),
    ('study_valid', True, True, ('success', 'verified', 'goal_verified'), None),
    ('study_valid_socket', True, True, ('unverified', 'verification_failed', 'goal_verification_failed'), 'study_close'),
    ('stale_socket', False, False, ('unverified', 'verification_failed', 'goal_verification_failed'), 'verifier_close'),
    ('429_socket', False, False, ('unverified', 'verification_failed', 'goal_verification_failed'), 'verifier_close'),
    ('cancel_socket', False, False, ('stopped', 'verification_cancelled', 'cancelled'), 'verifier_close'),
    ('study_cancel_socket', True, False, ('stopped', 'verification_cancelled', 'cancelled'), 'study_close'),
])
def test_ws_retained_close_errors_block_success_and_record_once(
    tmp_path, mode, with_study, ambient, expected_outcome, expected_stage,
):
    res = _run_offline_case(
        tmp_path,
        use_ws=True,
        with_study=with_study,
        ambient_exc=ambient,
        ws_open_handler=_ws_socket_factory(mode),
    )
    assert (res['status'], res['gv']['status'], res['stop']) == expected_outcome
    expected_terminal = 'goal_verified' if expected_outcome[1] == 'verified' else 'goal_unverified'
    assert res['progress'] == ['verifying_goal', expected_terminal]
    assert res['ws_closes'] == len(res['created'])
    err = res['gv']['error'] or ''
    if expected_stage is not None:
        assert 0 < len(err) <= MAX_VERIFICATION_ERROR_CHARS
        assert err.count(expected_stage) == 1 and 'RuntimeError' in err
    if mode == 'stale_socket':
        assert len(res['sent']) == 4 and 'cited_sources' in err and 'final_observation' in err
    if mode == '429_socket':
        assert '429' in err and 'invalid_tool_schema' not in err
    if with_study and expected_stage == 'study_close':
        assert res['created'] == ['study'] and res['sent'] == [_STUDY]


@pytest.mark.parametrize('case,with_study,expected_outcome,expected_stage', [
    ('cancel_late_expiry', False, ('stopped', 'verification_cancelled', 'goal_verification_cancelled'), 'verifier_close'),
    ('cancel_guard_expiry', False, ('stopped', 'verification_cancelled', 'goal_verification_cancelled'), 'verifier_close'),
    ('study_cancel_late_expiry', True, ('stopped', 'verification_cancelled', 'goal_verification_cancelled'), 'study_close'),
    ('expire_before_check', False, ('unverified', 'verification_expired', 'goal_verification_expired'), None),
    ('expired_close_error', False, ('unverified', 'verification_expired', 'goal_verification_expired'), 'verifier_close'),
    ('deadline_close_error', False, ('unverified', 'verification_expired', 'goal_verification_expired'), 'verifier_close'),
    ('human_close_error', False, ('interrupted_by_user', 'verification_cancelled', 'double_escape'), 'verifier_close'),
    ('study_steered', True, ('stopped', 'skipped', 'steered'), None),
    ('steer_close_error', False, ('stopped', 'skipped', 'steered'), 'verifier_close'),
    ('study_steer_close_error', True, ('stopped', 'skipped', 'steered'), 'study_close'),
])
def test_primary_cancellation_and_steering_survive_cleanup_expiry_and_close_errors(
    tmp_path, case, with_study, expected_outcome, expected_stage,
):
    def http_handler(name, camp, _stop):
        if case in ('cancel_late_expiry', 'cancel_guard_expiry', 'study_cancel_late_expiry'):
            raise CancellationRequested(_MARK)
        if case == 'expire_before_check':
            camp.review_cancel.deadline = 0
        if case == 'expired_close_error':
            raise StructuredReviewExpired(_MARK)
        return CurlResponse(status_code=200, body='data: ' + json.dumps(_completed_event(name)) + '\n\n')

    def on_close(role, camp, _stop):
        if case in ('cancel_late_expiry', 'study_cancel_late_expiry', 'deadline_close_error'):
            camp.review_cancel.deadline = 0
            raise RuntimeError(_MARK)
        if case in ('cancel_guard_expiry', 'expired_close_error'):
            raise RuntimeError(_MARK)
        if case == 'human_close_error':
            camp.run.token.trigger('double_escape', _MARK)
            raise RuntimeError(_MARK)
        if case == 'study_steered' and role == 'study':
            camp.run.steering.push('New goal')
        if case in ('steer_close_error', 'study_steer_close_error'):
            camp.run.steering.push('New goal')
            raise RuntimeError(_MARK)

    def on_guard_exit(camp, _stop):
        if case == 'cancel_guard_expiry':
            camp.review_cancel.deadline = 0

    res = _run_offline_case(
        tmp_path, with_study=with_study,
        http_handler=http_handler, on_close_hook=on_close, on_guard_exit=on_guard_exit,
    )
    assert (res['status'], res['gv']['status'], res['stop']) == expected_outcome
    assert res['progress'] == ['verifying_goal', 'goal_unverified']
    err = res['gv']['error'] or ''
    assert 0 < len(err) <= MAX_VERIFICATION_ERROR_CHARS
    if expected_stage is not None:
        assert err.count(expected_stage) == 1 and 'RuntimeError' in err
    if with_study:
        assert res['created'] == ['study'] and res['sent'] == [_STUDY]


def test_explicit_sse_ws_status_and_safe_curl_metadata_boundaries(tmp_path):
    # 1) Explicit SSE statuses vs text-only SSE failure.
    for kind, expect_code, expect_schema in [('503', '503', False), ('400', '400', True), ('text', None, False)]:
        def sse_handler(_name, _camp, _stop, k=kind):
            err = {'message': _MARK + ' (HTTP 418) invalid_function_parameters'}
            if k == '503':
                err['http_status'] = 503
            elif k == '400':
                err.update(status_code=400, code='invalid_function_parameters')
            ev = {'type': 'response.failed', 'response': {'error': err}}
            return CurlResponse(status_code=200, body='data: ' + json.dumps(ev) + '\n\n')

        res = _run_offline_case(tmp_path, http_handler=sse_handler)
        err_text = res['gv']['error'] or ''
        assert res['progress'] == ['verifying_goal', 'goal_unverified']
        assert ('invalid_tool_schema' in err_text) is expect_schema
        if expect_code:
            assert expect_code in err_text
        else:
            assert '418' not in err_text

    # 2) Explicit WS statuses vs derived/type-only/text-only WS errors.
    for mode, expect_code, expect_schema in [
        ('429', '429', False), ('400', '400', True), ('upgrade_401', '401', False),
        ('rate_derived', None, False), ('type_only', None, False), ('text', None, False),
    ]:
        res = _run_offline_case(tmp_path, use_ws=True, ws_open_handler=_ws_socket_factory(mode))
        err_text = res['gv']['error'] or ''
        assert res['progress'] == ['verifying_goal', 'goal_unverified']
        assert ('invalid_tool_schema' in err_text) is expect_schema
        if expect_code:
            assert expect_code in err_text
        else:
            assert not any(tok in err_text for tok in ('418', 'HTTP 429', 'invalid_tool_schema'))

    # 3) Hostile property, huge int, fake curl attr, out-of-range curl code, and real curl 28.
    def make_curl_handler(kind: str):
        def handler(_name, _camp, _stop):
            if kind == 'foreign':
                class ForeignError(Exception):
                    @property
                    def curl_exit_code(self):
                        raise RuntimeError(_MARK)

                raise ForeignError(_MARK)
            if kind == 'huge':
                raise CurlTransportError(_MARK, curl_exit_code=10 ** 5500)
            if kind == 'fake':
                e = RuntimeError(_MARK)
                e.curl_exit_code = 28
                raise e
            if kind == 'bad':
                raise CurlTransportError(_MARK, curl_exit_code=987654321)
            raise CurlTransportError(_MARK, curl_exit_code=28)

        return handler

    for kind in ('foreign', 'huge', 'fake', 'bad', 'real'):
        res = _run_offline_case(tmp_path, http_handler=make_curl_handler(kind))
        assert (res['status'], res['gv']['status'], res['stop']) == ('unverified', 'verification_failed', 'goal_verification_failed')
        assert res['progress'] == ['verifying_goal', 'goal_unverified']
        err_text = res['gv']['error'] or ''
        assert 0 < len(err_text) <= MAX_VERIFICATION_ERROR_CHARS
        if kind == 'fake':
            assert 'curl=28' not in err_text and 'timeout' not in err_text
        elif kind == 'bad':
            assert '987654321' not in err_text
        elif kind == 'real':
            assert 'curl=28' in err_text and 'timeout' in err_text
