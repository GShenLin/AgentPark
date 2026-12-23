"""Independent offline regression tests for in-flight steering invalidation and factory-init cancellation."""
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

_MARK = 'SYNTHETIC_STEER_MARKER_135B5A46'
_CLAIM = 'private_actor_claim_135b5a46'
_GOAL = 'Verify the original visible target mark.'
_STUDY, _VERIFY = 'read_control_labels', 'verify_goal_completion'
_VALID = dict(
    verdict='satisfied',
    visible_facts=['Original target mark visible on final image.'],
    goal_alignment='Matches every requirement of the original goal.',
    missing_or_contradicting='',
    cited_sources=['final_observation'],
)


def _completed_event(tool: str, payload: dict | None = None) -> dict:
    data = payload if payload is not None else (_VALID if tool == _VERIFY else {'labels': []})
    call = {'type': 'function_call', 'name': tool, 'arguments': json.dumps(data)}
    return {'type': 'response.completed', 'response': {'output': [call]}}


def _run_scenario(
    tmp_path: Path,
    *,
    role: str = 'verifier',
    use_ws: bool = False,
    mode: str = 'ok',
    action: str = '',
):
    created: list[str] = []
    closed: list[str] = []
    sent: list[tuple[str, int]] = []
    sockets: list[int] = []
    socket_closes: list[int] = []
    progress: list[dict] = []
    stop_event = Event()

    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    result = _make_done_result(summary=_CLAIM, final_observation=_post_release_obs())
    if role == 'study':
        actor.attempt.study = PageStudy()
        actor.attempt.study.keep(47, ('control label', 'image/jpeg', _B64_FINAL_54))
    target_tool = _STUDY if role == 'study' else _VERIFY

    def record_send(payload: dict) -> None:
        assert _CLAIM not in json.dumps(payload)
        tool = payload['tools'][0]['name']
        assert tool in (_STUDY, _VERIFY)
        if tool == _VERIFY:
            first_obj, _ = json.JSONDecoder().raw_decode(payload['input'][0]['content'][0]['text'])
            assert first_obj['original_goal'] == _GOAL
        sent.append((tool, camp.run.steering.revision))

    def deliver_event() -> dict:
        tool, _ = sent[-1]
        attempt = sum(1 for name, _ in sent if name == target_tool)
        if tool != target_tool:
            return _completed_event(tool)
        if attempt == 1:
            if action.startswith('steer_reply'):
                camp.run.steering.push('Changed objective')
            elif action == 'external_reply':
                stop_event.set()
            elif action == 'human_reply':
                camp.run.token.trigger('double_escape', _MARK)
            elif action == 'expire_reply':
                camp.review_cancel.deadline = 0
            elif action == 'cancel_reply':
                raise CancellationRequested(_MARK)
        if mode == 'incomplete_once' and attempt == 1:
            return {'type': 'response.incomplete', 'response': {'status': 'incomplete'}}
        ev = _completed_event(tool)
        if mode.endswith('_once') and attempt > 1:
            return ev
        fn = ev['response']['output'][0]
        if mode.startswith('stale'):
            fn['arguments'] = json.dumps(dict(_VALID, cited_sources=['episode_frame:47']))
        elif mode.startswith('schema'):
            fn['arguments'] = '{}'
        elif mode.startswith('wrong'):
            fn['name'] = _MARK
        return ev

    def mock_http(_self, **kwargs):
        record_send(json.loads(kwargs['body']))
        return CurlResponse(status_code=200, body='data: ' + json.dumps(deliver_event()) + '\n\n')

    def mock_ws(**_kwargs):
        idx = len(sockets) + 1
        sockets.append(idx)
        return NS(
            send=lambda text: record_send(json.loads(text)),
            recv=lambda **_kw: json.dumps(deliver_event()),
            close=lambda: socket_closes.append(idx),
        )

    def make_client(kind: str):
        if kind == role and action == 'init_cancel_late_expiry':
            raise CancellationRequested(_MARK)
        client = OpenAIResponsesFastVisionClient(
            FastActorConfig(use_websocket=use_ws),
            provider_config={'type': 'openai', 'responsesWebSocket': use_ws},
        )
        created.append(kind)
        if kind == role and action == 'steer_init':
            camp.run.steering.push('Changed objective')
        orig_close = client.close

        def wrapped_close():
            closed.append(kind)
            orig_close()
            if kind != role:
                return
            if action in ('steer_reply_close', 'cancel_reply'):
                raise RuntimeError(_MARK)
            if action == 'close_steer':
                camp.run.steering.push('Changed objective')
            if action == 'close_steer_error':
                camp.run.steering.push('Changed objective')
                raise RuntimeError(_MARK)

        client.close = wrapped_close
        return client

    @contextmanager
    def guard_session(*_args, **_kwargs):
        try:
            yield
        finally:
            if action in ('init_cancel_late_expiry', 'cancel_reply', 'steer_reply_late_expiry'):
                camp.review_cancel.deadline = 0

    actor.human_guard = NS(session=guard_session)
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch('src.computer_use.fast_actor.vision_ws.open_responses_websocket', mock_ws), \
            patch.object(CurlHttpTransport, 'request', mock_http):
        camp, _ = _make_campaign(tmp_path, goal=_GOAL, cancel_event=stop_event)
        camp.complete(
            actor, result, {},
            lambda: make_client('study'),
            GoalVerifierSpec(factory=lambda: make_client('verifier')),
        )
        row = camp.rounds[-1]
        tool = apply_learning_outcome(dict(result.to_tool_payload(), assistance={}, learning=camp.payload()))
        brief = handoff(dict(tool), tmp_path)
        detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))

    assert created == closed and len(closed) == len(set(closed))
    assert sockets == socket_closes
    assert tool['status'] == brief['status'] == detail['status']
    assert tool['goal_verification'] == brief['goal_verification']
    assert detail['goal_verification'] == json.loads(json.dumps(tool['goal_verification']))
    for surface in (row, tool, brief, detail, progress):
        assert _MARK not in json.dumps(surface)
    return dict(
        created=created, sent=sent, progress=[ev['state'] for ev in progress],
        outcome=(tool['status'], tool['goal_verification']['status'], camp.stop),
        error=tool['goal_verification']['error'] or '',
    )


@pytest.mark.parametrize('use_ws', [False, True], ids=['sse', 'ws'])
@pytest.mark.parametrize('mode,action,expected_outcome,expected_sends,want_close', [
    ('ok', '', ('success', 'verified', 'goal_verified'), 1, False),
    ('wrong_once', '', ('success', 'verified', 'goal_verified'), 2, False),
    ('schema_once', '', ('success', 'verified', 'goal_verified'), 2, False),
    ('stale_once', '', ('success', 'verified', 'goal_verified'), 2, False),
    ('incomplete_once', '', ('success', 'verified', 'goal_verified'), 2, False),
    ('stale', '', ('unverified', 'verification_failed', 'goal_verification_failed'), 4, False),
    ('ok', 'steer_init', ('stopped', 'skipped', 'steered'), 0, False),
    ('ok', 'steer_reply', ('stopped', 'skipped', 'steered'), 1, False),
    ('wrong_once', 'steer_reply', ('stopped', 'skipped', 'steered'), 1, False),
    ('schema_once', 'steer_reply', ('stopped', 'skipped', 'steered'), 1, False),
    ('stale_once', 'steer_reply', ('stopped', 'skipped', 'steered'), 1, False),
    ('incomplete_once', 'steer_reply', ('stopped', 'skipped', 'steered'), 1, False),
    ('stale', 'steer_reply', ('stopped', 'skipped', 'steered'), 1, False),
    ('stale', 'steer_reply_late_expiry', ('stopped', 'skipped', 'steered'), 1, False),
    ('stale', 'steer_reply_close', ('stopped', 'skipped', 'steered'), 1, True),
    ('stale', 'external_reply', ('stopped', 'verification_cancelled', 'cancelled'), 1, False),
    ('stale', 'human_reply', ('interrupted_by_user', 'verification_cancelled', 'double_escape'), 1, False),
    ('stale', 'expire_reply', ('unverified', 'verification_expired', 'goal_verification_expired'), 1, False),
])
def test_steering_stops_initial_and_retry_sends_across_sse_and_ws(
    tmp_path, use_ws, mode, action, expected_outcome, expected_sends, want_close,
):
    res = _run_scenario(tmp_path, use_ws=use_ws, mode=mode, action=action)
    assert res['outcome'] == expected_outcome
    assert len(res['sent']) == expected_sends
    assert all(rev == 0 for _, rev in res['sent'])
    terminal = 'goal_verified' if expected_outcome[1] == 'verified' else 'goal_unverified'
    assert res['progress'] == ['verifying_goal', terminal]
    assert len(res['error']) <= MAX_VERIFICATION_ERROR_CHARS
    if want_close:
        assert res['error'].count('verifier_close') == 1 and 'RuntimeError' in res['error']


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('action,expected_outcome,expected_sends,want_close', [
    ('init_cancel_late_expiry', ('stopped', 'verification_cancelled', 'goal_verification_cancelled'), 0, False),
    ('cancel_reply', ('stopped', 'verification_cancelled', 'goal_verification_cancelled'), 1, True),
    ('close_steer', ('stopped', 'skipped', 'steered'), 1, False),
    ('close_steer_error', ('stopped', 'skipped', 'steered'), 1, True),
])
def test_factory_init_cancellation_and_close_steering_preserve_primary_cause(
    tmp_path, role, action, expected_outcome, expected_sends, want_close,
):
    res = _run_scenario(tmp_path, role=role, action=action)
    assert res['outcome'] == expected_outcome
    assert len(res['sent']) == expected_sends
    assert res['progress'] == ['verifying_goal', 'goal_unverified']
    assert len(res['error']) <= MAX_VERIFICATION_ERROR_CHARS
    if action == 'init_cancel_late_expiry':
        assert res['created'] == []
    if role == 'study':
        assert 'verifier' not in res['created']
        assert all(tool != _VERIFY for tool, _ in res['sent'])
    if want_close:
        stage = f'{role}_close'
        assert res['error'].count(stage) == 1 and 'RuntimeError' in res['error']
