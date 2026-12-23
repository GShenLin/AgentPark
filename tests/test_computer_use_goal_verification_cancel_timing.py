"""Independent offline regression tests for goal-verification cancellation timing and priority."""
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
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.providers.curl_transport import CurlHttpTransport
from src.providers.curl_types import CurlResponse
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

_MARK = 'SYNTHETIC_TIMING_MARKER_B59F30FE'
_CLAIM = 'private_actor_claim_b59f30fe'
_GOAL = 'Verify the original visible target mark.'
_STUDY, _VERIFY = 'read_control_labels', 'verify_goal_completion'
_VALID = dict(
    verdict='satisfied',
    visible_facts=['Original target mark visible on final image.'],
    goal_alignment='Matches every requirement of the original goal.',
    missing_or_contradicting='',
    cited_sources=['final_observation'],
)


def _completed_event(tool: str) -> dict:
    data = _VALID if tool == _VERIFY else {'labels': []}
    call = {'type': 'function_call', 'name': tool, 'arguments': json.dumps(data)}
    return {'type': 'response.completed', 'response': {'output': [call]}}


def _run_timing_case(
    tmp_path: Path,
    *,
    role: str,
    use_ws: bool,
    trigger: str,
    expiry: str = 'none',
    fault: bool = False,
    prior_stop: str = '',
):
    created, closed, sent, sockets, socket_closes, progress = [], [], [], [], [], []
    stop_event = Event()
    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    result = _make_done_result(summary=_CLAIM, final_observation=_post_release_obs())
    if role == 'study':
        actor.attempt.study = PageStudy()
        actor.attempt.study.keep(47, ('control label', 'image/jpeg', _B64_FINAL_54))

    def trigger_prior_then_steer() -> None:
        if prior_stop == 'expired':
            camp.review_cancel.deadline = 0
        elif prior_stop == 'human':
            camp.run.token.trigger('double_escape', _MARK)
        elif prior_stop == 'external':
            stop_event.set()
        camp.run.steering.push('Changed objective')

    def record_send(payload: dict) -> None:
        assert _CLAIM not in json.dumps(payload)
        tool = payload['tools'][0]['name']
        if tool == _VERIFY:
            first_obj, _ = json.JSONDecoder().raw_decode(payload['input'][0]['content'][0]['text'])
            assert first_obj['original_goal'] == _GOAL
        sent.append((tool, camp.run.steering.revision))

    def deliver_event() -> dict:
        if created[-1] == role and trigger == 'stream':
            trigger_prior_then_steer() if prior_stop else camp.run.steering.push('Changed objective')
            return {'type': 'response.created'}
        return _completed_event(sent[-1][0])

    def mock_http(_self, **kwargs):
        record_send(json.loads(kwargs['body']))
        return CurlResponse(status_code=200, body='data: ' + json.dumps(deliver_event()) + '\n\n')

    def mock_ws(**_kwargs):
        idx = len(sockets) + 1
        sockets.append(idx)

        def close_sock():
            socket_closes.append(idx)
            if created[-1] != role:
                return
            if expiry == 'socket':
                camp.review_cancel.deadline = 0
            if trigger == 'closing_priority':
                trigger_prior_then_steer()
            if fault and trigger in ('stream', 'closing_priority'):
                raise RuntimeError(_MARK)

        return NS(send=lambda t: record_send(json.loads(t)), recv=lambda **_k: json.dumps(deliver_event()), close=close_sock)

    def make_client(kind: str):
        client = OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=use_ws),
            provider_config={'type': 'openai', 'responsesWebSocket': use_ws},
        )
        created.append(kind)
        orig_close = client.close

        def wrapped_close():
            closed.append(kind)
            orig_close()
            if kind != role:
                return
            if trigger == 'close_cancel':
                raise CancellationRequested(_MARK)
            if trigger == 'close_steer':
                camp.run.steering.push('Changed objective')
            if fault and trigger not in ('stream', 'closing_priority'):
                raise RuntimeError(_MARK)

        client.close = wrapped_close
        return client

    @contextmanager
    def guard_session(*_args, **_kwargs):
        try:
            yield
        finally:
            if expiry == 'guard':
                camp.review_cancel.deadline = 0

    actor.human_guard = NS(session=guard_session)
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch('src.computer_use.fast_actor.vision_ws.open_responses_websocket', mock_ws), \
            patch.object(CurlHttpTransport, 'request', mock_http):
        camp, _ = _make_campaign(tmp_path, goal=_GOAL, cancel_event=stop_event)
        camp.complete(actor, result, {}, lambda: make_client('study'), GoalVerifierSpec(factory=lambda: make_client('verifier')))
        row = camp.rounds[-1]
        tool = apply_learning_outcome(dict(result.to_tool_payload(), assistance={}, learning=camp.payload()))
        brief = handoff(dict(tool), tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))

    assert created == closed and len(closed) == len(set(closed)) and sockets == socket_closes
    assert tool['status'] == brief['status'] == detail['status']
    assert tool['goal_verification'] == brief['goal_verification']
    assert detail['goal_verification'] == json.loads(json.dumps(tool['goal_verification']))
    terminal = 'goal_verified' if tool['goal_verification']['verified'] else 'goal_unverified'
    assert [ev['state'] for ev in progress] == ['verifying_goal', terminal]
    assert progress[-1]['transition'] == camp.stop and progress[-1]['verification_status'] == row['goal_verification']['status']
    for surface in (row, tool, brief, detail, progress):
        assert _MARK not in json.dumps(surface)
    err = tool['goal_verification']['error'] or ''
    assert len(err) <= MAX_VERIFICATION_ERROR_CHARS
    if fault:
        assert err.count(f'{role}_close') == 1 and 'RuntimeError' in err
    if role == 'study' and trigger != 'none':
        assert 'verifier' not in created and all(name != _VERIFY for name, _ in sent)
    return (tool['status'], tool['goal_verification']['status'], camp.stop), err


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('fault', [False, True])
def test_ws_stream_steering_survives_socket_close_late_expiry(tmp_path, role, fault):
    outcome, _ = _run_timing_case(tmp_path, role=role, use_ws=True, trigger='stream', expiry='socket', fault=fault)
    assert outcome == ('stopped', 'skipped', 'steered')


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('use_ws', [False, True], ids=['sse', 'ws'])
@pytest.mark.parametrize('trigger,fault,expected', [
    ('close_cancel', False, ('stopped', 'verification_cancelled', 'goal_verification_cancelled')),
    ('close_steer', False, ('stopped', 'skipped', 'steered')),
    ('close_steer', True, ('stopped', 'skipped', 'steered')),
    ('none', False, ('unverified', 'verification_expired', 'goal_verification_expired')),
])
def test_close_cancel_and_close_steering_survive_guard_exit_expiry(tmp_path, role, use_ws, trigger, fault, expected):
    outcome, _ = _run_timing_case(tmp_path, role=role, use_ws=use_ws, trigger=trigger, expiry='guard', fault=fault)
    assert outcome == expected


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('use_ws', [False, True], ids=['sse', 'ws'])
def test_uninterrupted_verification_still_publishes_goal_verified(tmp_path, role, use_ws):
    outcome, err = _run_timing_case(tmp_path, role=role, use_ws=use_ws, trigger='none', expiry='none', fault=False)
    assert outcome == ('success', 'verified', 'goal_verified') and err == ''


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('trigger', ['stream', 'closing_priority'])
@pytest.mark.parametrize('prior_stop,expected', [
    ('expired', ('unverified', 'verification_expired', 'goal_verification_expired')),
    ('human', ('interrupted_by_user', 'verification_cancelled', 'double_escape')),
    ('external', ('stopped', 'verification_cancelled', 'cancelled')),
])
@pytest.mark.parametrize('fault', [False, True])
def test_existing_priority_preserved_when_prior_stop_and_steering_both_visible(
    tmp_path, role, trigger, prior_stop, expected, fault,
):
    outcome, _ = _run_timing_case(
        tmp_path, role=role, use_ws=True, trigger=trigger, fault=fault, prior_stop=prior_stop,
    )
    assert outcome == expected
