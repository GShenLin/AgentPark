"""Independent offline regression tests for close_client_once lookup/timing and single-pass cancel sampling."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import patch

import pytest

from src.computer_use.fast_actor.contracts import FastActorConfig, SteeringQueue
from src.computer_use.fast_actor.learning.goal_contracts import GoalVerifierSpec
from src.computer_use.fast_actor.learning.goal_error_format import MAX_VERIFICATION_ERROR_CHARS
from src.computer_use.fast_actor.learning.goal_verification_lifecycle import GoalVerificationCancellation
from src.computer_use.fast_actor.learning.receipt import apply_learning_outcome, handoff
from src.computer_use.fast_actor.learning.study import PageStudy
from src.computer_use.fast_actor.turn_control import RunCancellation, TurnCancellation
from src.computer_use.fast_actor.vision_client import OpenAIResponsesFastVisionClient
from src.computer_use.human_guard import HumanInterruptToken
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

_MARK = 'SYNTHETIC_CLEANUP_SAMPLING_A6357160'
_CLAIM = 'private_actor_claim_a6357160'
_GOAL = 'Verify the final target indicator.'
_STUDY, _VERIFY = 'read_control_labels', 'verify_goal_completion'
_VALID = dict(
    verdict='satisfied',
    visible_facts=['Target indicator visible on final image.'],
    goal_alignment='Matches every requirement of the original goal.',
    missing_or_contradicting='',
    cited_sources=['final_observation'],
)
_OUTCOMES = {
    'valid': ('success', 'verified', 'goal_verified'),
    'failure': ('unverified', 'verification_failed', 'goal_verification_failed'),
    'cancelled': ('stopped', 'verification_cancelled', 'goal_verification_cancelled'),
    'expired': ('unverified', 'verification_expired', 'goal_verification_expired'),
    'steered': ('stopped', 'skipped', 'steered'),
    'external': ('stopped', 'verification_cancelled', 'cancelled'),
}


def _completed_sse(tool: str) -> CurlResponse:
    data = _VALID if tool == _VERIFY else {'labels': []}
    call = {'type': 'function_call', 'name': tool, 'arguments': json.dumps(data)}
    ev = {'type': 'response.completed', 'response': {'output': [call]}}
    return CurlResponse(status_code=200, body='data: ' + json.dumps(ev) + '\n\n')


def _assert_receipt_surfaces(camp, result, tmp_path: Path, progress: list[dict], expected_key: str) -> str:
    row = camp.rounds[-1]
    rec = row['goal_verification']
    tool = apply_learning_outcome(dict(result.to_tool_payload(), assistance={}, learning=camp.payload()))
    brief = handoff(dict(tool), tmp_path)
    detail = json.loads(Path(brief['detail_file']).read_text(encoding='utf-8'))
    assert _MARK not in json.dumps([row, tool, brief, detail, progress])
    expected_gv = json.loads(json.dumps(rec))
    for view in (tool, brief, detail):
        assert view['status'] == tool['status'] and view['learning']['stop'] == camp.stop
        assert json.loads(json.dumps(view['goal_verification'])) == expected_gv
        round_gv = view['learning']['rounds'][-1]['goal_verification']
        for key in ('status', 'verified', 'error', 'verdict', 'missing_or_contradicting'):
            assert round_gv[key] == rec[key]
    assert (tool['status'], rec['status'], camp.stop) == _OUTCOMES[expected_key]
    terminal = 'goal_verified' if expected_key == 'valid' else 'goal_unverified'
    assert [ev['state'] for ev in progress] == ['verifying_goal', terminal]
    assert progress[-1]['transition'] == camp.stop and progress[-1]['verification_status'] == rec['status']
    err = rec['error'] or ''
    assert len(err) <= MAX_VERIFICATION_ERROR_CHARS
    return err


def _run_cleanup_case(tmp_path: Path, *, role: str, first: str, later: str, error: str, expected: str):
    created, closed, sent, lookup, read, progress = [], [], [], [], [], []
    stop_event = Event()
    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    if role == 'study':
        actor.attempt.study = PageStudy()
        actor.attempt.study.keep(47, ('label', 'image/jpeg', _B64_FINAL_54))
    result = _make_done_result(summary=_CLAIM, final_observation=_post_release_obs())

    def trigger_signal(which: str) -> None:
        if which == 'expired':
            camp.review_cancel.deadline = 0
        elif which == 'human':
            camp.run.token.trigger('double_escape', _MARK)
        elif which == 'external':
            stop_event.set()
        elif which == 'steered':
            camp.run.steering.push('Changed objective.')

    def mock_http(_self, **kw):
        payload = json.loads(kw['body'])
        assert _CLAIM not in json.dumps(payload)
        tool = payload['tools'][0]['name']
        sent.append(tool)
        if created[-1] == role:
            if first == 'request_cancel':
                raise CancellationRequested(_MARK)
            if first == 'request_error':
                raise TimeoutError(_MARK)
        return _completed_sse(tool)

    class Client(OpenAIResponsesFastVisionClient):
        def __init__(self, kind: str):
            super().__init__(FastActorConfig(use_websocket=False), provider_config={'type': 'openai'})
            self.kind = kind
            created.append(kind)

        def close(self):
            closed.append(self.kind)
            super().close()
            if self.kind != role:
                return
            if first in ('close_cancel', 'expired_then_cancel'):
                if first == 'expired_then_cancel':
                    trigger_signal('expired')
                raise CancellationRequested(_MARK)
            if first in ('steered', 'expired', 'external', 'human'):
                trigger_signal(first)
            if first == 'close_error':
                raise OSError(_MARK)

        @property
        def consume_close_error(self):
            lookup.append(self.kind)
            if self.kind == role:
                if error == 'getter_attribute':
                    raise AttributeError(_MARK)
                if error == 'getter_runtime':
                    raise RuntimeError(_MARK)
            return self._consume

        def _consume(self):
            read.append(self.kind)
            retained = super().consume_close_error()
            if self.kind != role:
                return retained
            if later in ('expired', 'external', 'human', 'steered'):
                trigger_signal(later)
            if error == 'retained':
                return RuntimeError(_MARK)
            if error == 'reader':
                raise RuntimeError(_MARK)
            return retained

    @contextmanager
    def guard_session(*_a, **_kw):
        try:
            yield
        finally:
            if later == 'guard':
                trigger_signal('expired')

    actor.human_guard = NS(session=guard_session)
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch.object(CurlHttpTransport, 'request', mock_http):
        camp, _ = _make_campaign(tmp_path, goal=_GOAL, cancel_event=stop_event)
        camp.complete(actor, result, {}, lambda: Client('study'), GoalVerifierSpec(factory=lambda: Client('verifier')))
        err = _assert_receipt_surfaces(camp, result, tmp_path, progress, expected)

    assert closed == created and len(set(closed)) == len(closed) and lookup == created
    assert read == [k for k in created if k != role or not error.startswith('getter_')]
    if role == 'study' and expected != 'valid':
        assert 'verifier' not in created and _VERIFY not in sent
    if error != 'none':
        exc_name = 'AttributeError' if error == 'getter_attribute' else 'RuntimeError'
        assert err.count(f'{role}_close: {exc_name}') == 1
    if first == 'request_error':
        assert 'TimeoutError' in err
    if first == 'close_error':
        assert 'OSError' in err


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('error', ['getter_attribute', 'getter_runtime'])
@pytest.mark.parametrize('first,expected', [
    ('none', 'failure'),
    ('close_cancel', 'cancelled'),
    ('request_cancel', 'cancelled'),
    ('request_error', 'failure'),
    ('steered', 'steered'),
    ('close_error', 'failure'),
])
def test_consume_close_error_lookup_failures_never_verify_or_mask_primary(tmp_path, role, error, first, expected):
    _run_cleanup_case(tmp_path, role=role, first=first, later='none', error=error, expected=expected)


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('first,later,error,expected', [
    ('close_cancel', 'expired', 'none', 'cancelled'),
    ('close_cancel', 'expired', 'retained', 'cancelled'),
    ('close_cancel', 'expired', 'reader', 'cancelled'),
    ('steered', 'expired', 'none', 'steered'),
    ('steered', 'expired', 'retained', 'steered'),
    ('steered', 'expired', 'reader', 'steered'),
    ('close_cancel', 'external', 'retained', 'cancelled'),
    ('close_cancel', 'human', 'retained', 'cancelled'),
    ('close_cancel', 'steered', 'retained', 'cancelled'),
    ('none', 'expired', 'retained', 'expired'),
    ('expired_then_cancel', 'none', 'retained', 'expired'),
    ('none', 'none', 'none', 'valid'),
])
def test_close_interruption_latched_before_consume_close_error_side_effects(tmp_path, role, first, later, error, expected):
    _run_cleanup_case(tmp_path, role=role, first=first, later=later, error=error, expected=expected)


def test_client_without_optional_consume_close_error_still_verifies_cleanly(tmp_path):
    closed, progress = [], []

    class MinimalVerifier:
        def structured_review(self, _name, result_type, *_a, validate=None, **_kw):
            ans = result_type.model_validate(_VALID)
            if validate is not None:
                validate(ans)
            return ans

        def close(self):
            closed.append(True)

    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    result = _make_done_result(summary=_CLAIM, final_observation=_post_release_obs())
    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)):
        camp, _ = _make_campaign(tmp_path, goal=_GOAL)
        camp.complete(actor, result, {}, MinimalVerifier)
        err = _assert_receipt_surfaces(camp, result, tmp_path, progress, 'valid')
    assert closed == [True] and err == ''


@pytest.mark.parametrize('role', ['study', 'verifier'])
@pytest.mark.parametrize('phase', ['reply', 'close'])
@pytest.mark.parametrize('mode,expected', [
    ('clock_edge', 'steered'),
    ('steered', 'steered'),
    ('expired', 'expired'),
    ('sticky', 'external'),
    ('pulse', 'external'),
])
def test_single_pass_sampling_prevents_clock_edge_and_pulse_reclassification(tmp_path, role, phase, mode, expected):
    created, closed, sent, progress = [], [], [], []
    actor = _make_actor(_make_episode([_make_sample(47, 2900, _JPEG_EPISODE_47)]))
    if role == 'study':
        actor.attempt.study = PageStudy()
        actor.attempt.study.keep(47, ('label', 'image/jpeg', _B64_FINAL_54))
    result = _make_done_result(summary=_CLAIM, final_observation=_post_release_obs())
    old_revision = SteeringQueue.revision.fget
    enabled = observed = checked_before = False

    class PulseEvent(Event):
        def is_set(self):
            val = super().is_set()
            if val and mode == 'pulse':
                self.clear()
            return val

    cancel = PulseEvent()

    def clock():
        nonlocal checked_before
        if not enabled:
            return 1.0
        if mode == 'expired' or (mode == 'clock_edge' and checked_before and observed):
            return 2.0
        checked_before = True
        return 1.0

    def revision(queue):
        nonlocal observed
        val = old_revision(queue)
        if enabled and val != camp.steering:
            observed = True
        return val

    def inject():
        nonlocal enabled
        camp.review_cancel.deadline = 2.0
        if mode in ('pulse', 'sticky'):
            cancel.set()
        else:
            camp.run.steering.push('Changed target')
        enabled = True

    def mock_http(_self, **kw):
        tool = json.loads(kw['body'])['tools'][0]['name']
        sent.append(tool)
        if phase == 'reply':
            inject()
        return _completed_sse(tool)

    def make_client(kind: str):
        cli = OpenAIResponsesFastVisionClient(FastActorConfig(use_websocket=False), provider_config={'type': 'openai'})
        created.append(kind)
        orig_close = cli.close

        def wrapped_close():
            closed.append(kind)
            orig_close()
            if phase == 'close':
                inject()

        cli.close = wrapped_close
        return cli

    with patch('src.computer_use.fast_actor.learning.goal_verification.report_tool_progress',
               lambda ev, **kw: progress.append(ev)), \
            patch('src.computer_use.fast_actor.vision_client.resolve_provider_request_credentials',
                  return_value=NS(base_url='https://example.invalid/v1', headers={})), \
            patch.object(CurlHttpTransport, 'request', mock_http), \
            patch('src.computer_use.fast_actor.turn_control.perf_counter', clock), \
            patch.object(SteeringQueue, 'revision', property(revision)):
        camp, _ = _make_campaign(tmp_path, goal=_GOAL, cancel_event=cancel)
        camp.complete(actor, result, {}, lambda: make_client('study'), GoalVerifierSpec(factory=lambda: make_client('verifier')))
        _assert_receipt_surfaces(camp, result, tmp_path, progress, expected)

    assert enabled and closed == created == [role] and sent == [_STUDY if role == 'study' else _VERIFY]


def test_goal_verification_cancellation_check_and_is_set_stay_consistent():
    cancel = Event()
    token = HumanInterruptToken()
    steering = SteeringQueue()
    review_cancel = RunCancellation(cancel, token, deadline=None)
    scope = GoalVerificationCancellation(
        cancel=cancel, token=token, review_cancel=review_cancel, steering=steering, revision=steering.revision,
    )
    assert isinstance(scope, TurnCancellation)
    assert scope.is_set() is False
    scope.check()
    steering.push('New goal')
    with pytest.raises(CancellationRequested):
        scope.check()
    assert scope.is_set() is True and scope.captured is not None and scope.captured[0] == 'steered'
